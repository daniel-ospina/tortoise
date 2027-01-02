#!/usr/bin/env bash
# registry-cron.test.sh — self-check for .github/scripts/registry-cron.sh (#2796).
#
# Run: bash .github/scripts/registry-cron.test.sh
# Exits 0 when ALL assertions pass, 1 on any failure. Self-contained: stubs
# aws / curl / date on PATH and drives the driver with simulated /status,
# sweep and direct-R2 fixtures. No network, no R2, no GitHub.
#
# Coverage (the #2796 taxonomy):
#   1. deliberately off (measured-fresh pool)              → exit 0, silent
#   2. off because config broken (config_error non-null)   → incident + RED
#   3. off while the pool goes stale (age > driver-down)   → incident + RED
#   4. off because storage is down (storage_error)         → R2_UNLISTABLE + RED
#   5. enabled but 0 teams backed up while R2 has teams    → incident + RED
#      (the #2823 shape) — and it must NOT self-heal WATCHER_DOWN
#   6. enabled, 0 teams, R2 pool also empty (pre-beta)     → exit 0, silent
#   7. enabled + backed_up                                 → exit 0, self-heals
#   8. enabled + no_work (teams enumerated, none backed)   → incident + RED
#   9. dedup recurrence: 412 + object with no issue → re-files
#  10. dedup repeat:    412 + object with an OPEN issue → adopts (no duplicate)
#  11. R2 listing fails  → pool UNKNOWN, never read as empty/fresh
#  12. R2 listing fails while OFF → SWEEP_OFF_STALE + RED (unconfirmed pause)
#  13. R2 preflight down + 0 teams → R2_DOWN stays OPEN (no self-close loop);
#      R2_DOWN is WATCHER-owned (#3147), so the driver can never self-close it
#  14. lock held + stale last_sweep → SWEEP_NO_COVERAGE + RED
#  15. lock held + fresh last_sweep → healthy, silent
# 14b-14e. lock held + FUTURE-dated last_sweep → corruption, never healthy;
#      the +300s skew grace is symmetric and bounded on this arm too, and the
#      corruption red does not depend on the pool (#10234 r20)
#  16. no_work + empty R2 pool → silent (pre-beta)
#  17. missing/non-JSON .enabled → SWEEP_NO_COVERAGE (fail CLOSED) + RED
#  18. watcher.running=false → WATCHER_DOWN filed (jq `//` false bug, #2843)
#  19. prefix without DEFAULT archive while OFF → SWEEP_OFF_STALE + RED
#  20. config_error secret redacted before PUBLICATION (#2796 review R2/R4)
#  21. 412 + R2 object with OPEN issue_number + empty search → NO duplicate
#  22. 412 + R2 object with CLOSED issue_number → re-files
#  23. WATCHER_DOWN self-heals on watcher EVIDENCE even on no_work (R3)
#  24. purge ride-along failure → RED
#  25. reconcile ride-along failure → RED
#  26. unquoted/bare secret runs are redacted too (security review)
#  27. last_sweep (graph_failures[].error) is redacted before publication
#  28. a 404 (deleted) tracked issue re-files; a 500 blip does not duplicate
#  29. resolve deletes BOTH spellings of the sentinel: canonical _.json
#      (the AlertStore's) and the legacy global.json (#2844)
#  30. a missing .watcher block neither files nor self-heals WATCHER_DOWN
#  31. degraded is healthy; no_eligible_teams is the no-coverage family
#  32. lock held with no usable last_sweep + pool data → SWEEP_NO_COVERAGE
#  33. sweep error / non-JSON body → SWEEP_NO_COVERAGE + RED (catch-all)
#  34. missing GITHUB_TOKEN → fail closed (no silent-deaf alerting)
#  35. a per-team listing failure is unmeasured, not a false stale
#  36. positive self-heals: SWEEP_CONFIG_ERROR / SWEEP_OFF_STALE resolve
#  37. multi-team pool: `--output text` is ONE tab-separated line (review P1)
#  38. held lock + UNMEASURED pool → SWEEP_NO_COVERAGE (review P1)
#  39. redaction of DSN/URI/Basic/lowercase/numbered secrets (security review)
#  40. the purge failure body is redacted (security review)
#  41. storage_error while ENABLED is loud, and blocks R2_UNLISTABLE self-heal
#  42. no_work with graph_totals.backed_up>0 is not a coverage gap
#  43. APP_DOWN is RED (any filing is RED)
#  44. an index read failure is unmeasured, not "no index"
#  45. a measured-fresh off pool resolves a stale R2_UNLISTABLE (#3147) but
#      leaves a WATCHER-owned R2_DOWN untouched
#  46. SWEEP_NO_COVERAGE self-heals on a degraded/backed_up sweep
#  47. a per-team STALE filed while ENABLED also makes the run RED
#  48. `enum_failed` is the catch-all family → SWEEP_NO_COVERAGE + RED
#  49. no_eligible_teams + measured-EMPTY pool → silent (pre-beta)
#  50. redaction: prefixed/newline-split/schemeless-DSN shapes; no false
#      positives on `compatible:`/`patch:`/`author:`/graph ids/`TimeoutError`
#  51. the success branch backfills the R2 object with its issue_number (F7)
#  52. a failed listing blocks the R2_UNLISTABLE self-heal (F2)
#  53. a failed legacy-flat listing is unmeasured (R2_UNLISTABLE + RED)
#  54. an unparseable archive timestamp is never read as fresh
#  55. a stale watcher AGE alone (running=true, age>30) files WATCHER_DOWN
#  56. the measurable-empty lock branch is the silent one
#  57. an empty default prefix is a MEASURED-EMPTY result, not a global
#      R2_DOWN (#3659 defects 1+3)
#  58. a failed default listing still consumes the legacy-flat leg (#3659
#      defect 2)
#  59. a genuine listing failure surfaces the CLI stderr (#3659 defect 4)
#  60. an empty top-level pool (JSON `null`, absent CommonPrefixes) is a
#      measured-EMPTY pool, and a team genuinely named "None" survives
#  61. an empty legacy-flat prefix (JSON `null`) is measured-empty — it must
#      not enter flat classification and blank a measured default archive
#  62. an unparseable top-level listing is UNKNOWN, never an empty pool
#  63. the top-level listing stderr is captured (not /dev/null'd)
#  64. #3029: a FAILED search is not "no incident" — defer, never duplicate
#  65. #3029: an ERROR BODY (403 rate-limit) is not an empty result
#  66. #3029: an issue that merely MENTIONS the kind is never adopted
#  67. #3029: the kind must follow `[DR] ` immediately (boundary)
#  68. #3029: the subject must be the EXACT ` — ` segment
#  69. #3032: unsupported IfNoneMatch + ambiguous HEAD → LOUD, never a blind put
#  69b. #3032: a bare `412` in an unrelated error is NOT "already exists"
#  70. #3032: unsupported IfNoneMatch + EXISTING object → adopt, no duplicate
#  71. #3032: an UNRESOLVED dedup write fails LOUD, never search-only
#  64. a subject-less incident is written ONCE, under the CANONICAL `_.json`
#      (the AlertStore's spelling) — never the legacy `global.json` (#2844)
#  65. a legacy sentinel holding a CLOSED issue still lets the incident re-file
#      (#2844), so the alias does not swallow a recurrence
#  66. the driver's OWNERSHIP refusal in `resolve_global` is pinned (#3127): a
#      watcher-owned kind is refused (no search, no close); a driver-owned
#      kind resolves normally. #3147 exercises it on the tier split: R2_DOWN is
#      refused (watcher-owned) and R2_UNLISTABLE resolves (driver-owned)
#  67. `alert_key` canonicalizes the EMPTY (subject-less) id ONLY: a real
#      subject literally named `global`/`_` keeps its own single key and is
#      never an alias set — the round-7 P2 that otherwise gave one real team
#      two create-once points across bash and AlertStore (#2844)
#  68. a dedup no-op RECORDS the recurrence on the tracked issue (#3907) — a
#      repeat is never a silent no-op, and never a second issue
#  69. the recurrence counter is read from the ISSUE's own marked comments, so
#      it advances (#3 after two) and cannot be reset by the shared R2 object
#  70. the safety properties survive: a FIRST-TIME fault still files (and
#      records no recurrence), and a RECOVERED fault still self-heals (closes
#      the incident and deletes its dedup object)
#  71. a FAILED recurrence comment is never fatal and never duplicates: the run
#      stays RED, no second issue is filed, and the driver says the record did
#      not happen (so it cannot claim a comment it did not post). The failure is
#      modelled as the shape that ACTUALLY occurs — HTTP 403 with curl exit 0
#      (secondary rate limit / missing issues:write) — not a transport failure;
#      a stub that exits 1 makes the "no false record" assertion vacuous for
#      every error a real GitHub returns.
#  72. an OUTSIDER marker comment cannot inflate the recurrence counter (P2:
#      the marker is public; only the Actions bot's marked comments count)
#  77. #5028: the ride-along skip names the ACTUAL status — already_running is
#      the lock case; a non-lock skip (driver_timeout/empty_response) must
#      never assert a held lock
#  78. #5028/#10234: a sweep --max-time timeout (curl rc 28) names
#      driver_timeout and reports the elapsed seconds AND the completion age it
#      gated on; a timeout over a FRESH last COMPLETED sweep is NOT red; the
#      ride-along stays skipped
#  78b. #10234: a timeout over a STALE last COMPLETED sweep (> driver-down) IS
#      red, and the filed body carries the age rather than a bare timeout claim
#  78c. #10234: a timeout with NO usable last_sweep_at and a pool holding team
#      prefixes IS red — unknown is not healthy (#2790)
#  78d. #10234: the sweep ceiling is an overridable knob (default derived from
#      the job timeout); the 600s literal that killed healthy sweeps is gone.
#      d-ii refuses a non-numeric value; d-iii refuses 0, an over-budget value,
#      and a value too WIDE for `[ -gt ]` to compare (which would otherwise skip
#      the validator entirely)
#  78e. #10234: `curl rc=56` is a TRANSPORT failure, not a budget timeout — it
#      stays red even over a fresh completion, and names curl's own rc
#  78f. #10234: a future-dated last_sweep_at is corruption — it reds regardless
#      of the pool (f-ii pins the measured-empty-pool case, where round 1 had it
#      silently green)
#  78g. #10234: a fresh stamp does NOT prove the pool is servable — an
#      unparseable archive timestamp reds AND files POOL_STALE (never a silent red)
#  78h. #10234: an archive-LESS team (the custom-only shape this leg cannot see,
#      #2375) does NOT red — round 3's broader guard would have red every run
#  78c-ii. #10234: a rc=0 `empty_response` with no completion evidence reds with a
#      title that says "no report body", never "timed out"
#  78j. #10234: no report + ABSENT stamp + measured-EMPTY pool is the pre-beta
#      envelope — silent, no filing (an edit that reds it would recreate #10234)
#  78k. #10234: the unparseable COUNT is real (two teams => "2 team(s)"), not a
#      hardcoded 1
#  78l. #10234: an UNMEASURABLE pool never reads as measured-empty
#  78m/78n. #10234: the arm's bound is DRIVER_DOWN_MIN (150m green, red at 120m)
#  78o. #10234: a 2-minute-old stamp is USABLE — pins the skew grace's lower side
#  78p. #10234: a stamp 120s AHEAD is usable (the grace's tolerated band), and the
#      run reports 0m instead of an impossible negative age
#  78i. #10234: a MIXED pool (one stale team AND one unparseable timestamp) files
#      a POOL_STALE whose body names the corrupt stamp and whose title covers both
#      causes — the placeholder bullet must not be gated on the stale count
#  79. #5028: an empty sweep body names empty_response (not a held lock); it is
#      judged on the same completion gate as a timeout
#  80. #5028: the sweep OUTCOME is logged untruncated even when `per_team`
#      (the org census) precedes it in the payload
#  81. #5028: the outcome's org census is `unknown` (never blank) when /status
#      carries no object `per_team`; an object still reports the real count
#  82. #4612: a purge `-m` timeout (curl rc 28) is named truthfully — `HTTP 000`
#      + `curl_rc=28` + `shape=driver_timeout`, and the pre-fix concatenated
#      `000000` appears in neither the log nor the filed body
#  83. #4612: the same for a reconcile timeout
#  84. #4612: BOTH legs failing in one run files BOTH incidents (the reason
#      filing is inline at detection, not at the first terminal exit arm)
#  85. #4612: a completed purge (`status:ok`) resolves an open PURGE_FAILED and
#      delete-to-resolves its dedup object
#  86. #4612: `already_running` is NOT erasure evidence — it neither files nor
#      resolves, and says so
#  87. #4612: a 2xx reconcile resolves an open RECONCILE_FAILED
#  88. #4612: a SKIPPED ride-along gathers no evidence — it files and resolves
#      nothing, and the log states that
#  89. #4612: the ride-along curl-outcome vocabulary is declared ONCE
#      (leg_shape), so the two ride-along legs cannot drift into private tokens
#  90. #4612: the OBSERVED failure shape — a wait-bound 504 answered WITH a body
#      (shape=http) — is named as an over-budget refusal from a control plane
#      that IS answering, never a general outage; both ride-along legs
#  91. #4612 review P1: a 2xx received before a `-m` transport timeout (rc 28) is
#      NOT success — the reconcile resolve requires the exchange to complete
#      (rc 0 + shape=http + 2xx), and the purge gate likewise
#  92. #4612 review P2: empty_response (rc 0, no body) and transport_error (non-zero
#      rc) are DIFFERENT facts and the filed body says so
#  93. #3944: a /status with NO analytics block leaves the kind untouched
#  94. #3944: a STALE heartbeat (age > threshold) files ANALYTICS_SINK_DEGRADED
#  95. #3944: a FRESH heartbeat resolves the open incident
#  96. #3944: cold start (no delivery yet, uptime under threshold) files nothing
#  97. #3944: age null + uptime past threshold (the emitter never ran) files
#  98. #3944: an UNCONFIGURED deployment never fires (the D5a principle)
#  99. #3944: the HALF-CONFIGURED shape (#3677) DOES fire (`intended` gate)
#  100. #3944 x #3820 D5a: the sink check fires with BACKUP_SWEEP_ENABLED=false
#  101. #3944: a cold start must NOT RESOLVE an open incident (no delivered
#      write yet — resolving would delete the dedup object on zero evidence)
#  102. #3944: an unmeasurable/malformed block must NOT RESOLVE one either
#  103. #3944: an exponent-notation age is NOT a measurement (truncation must
#      not read as fresh) — changes NOTHING: no file, no resolve (R4: a
#      present-but-unmeasurable age must not take the 'no delivery' arm)
#  104. #3944: an ALL-DIGIT age beyond int64 must not resolve either (a failed
#      `[ -gt ]` is not freshness)
#  105. #3944: the boundary is strict — age == threshold is HEALTHY (resolves)
#  106. #3944: a NEGATIVE age must not be read as "no delivery since boot" (a
#      present age proves a delivery; the pre-clamp app can publish one)
#  107. #3944: the threshold is the BODY's `silent_threshold_s`, not a hardcoded
#      900 (the period is never re-typed in bash)
#  108. #3944: the 18-DIGIT bound is load-bearing in the int64-FITTING band — a
#      19-digit magnitude compares successfully, so without the bound it files
#  109. #4994: a stale multi-team pool files ONE pooled POOL_STALE naming EVERY
#      tenant and ZERO per-tenant [DR] STALE issues (cardinality, not dedupe)
#  110. #4994: the pooled incident clears only on N consecutive measured-fresh
#      runs; a stale run in between resets the count, and a single fresh
#      reading never resolves
#  111. #4994: an UNMEASURED (partially listed) pool still names what WAS
#      measured, and the body says so rather than reading as the whole pool
#  112. #9361: the filed body names WHAT the sweep did with each graph — an
#      all-`empty_skipped` run is glossed as "the pool is residue", not as an
#      outage it never measured, and the log line carries the distribution
#  113. #9361: an all-`error` run publishes `error=N` and the storage/sw-written
#      gloss, so the two runs above can never be read as the same fact
#  114. #9361 review P1: the org-level fallback is PER RESULT — a mixed run (one
#      team resolved its graphs, one hit a held lock, one failed to resolve its
#      graph list) must keep BOTH org-level `error`s in the distribution. The
#      pre-fix (per-RUN) fallback dropped them and published an all-clear.
#  115. #9361 review P2: the body's gloss discriminates by operator response —
#      `error` = the write was attempted and failed, while
#      data_loss_candidate/aborted_size_guard/p0_guard_failed = a guard FIRED
#      and blocked the write (the pre-fix sentence claimed those were attempted)
#  116. #9361: a payload with no `results` still says `unreported` (no blank, no
#      invented distribution) and logs no per-graph line
#  117. #9361 review P2: an app-controlled status string is REDACTED before it
#      is published (the file's contract for every app-derived value), and the
#      20-char secret rule does not swallow legitimate long status names
#  118. #12135: the `aws` CLI is an UNDECLARED runtime dependency. With no `aws`
#      on PATH (the actual state of a self-hosted pool runner) the run is RED and
#      names the CLI at the TOP, does not probe R2 or publish an R2_DOWN it never
#      measured, attempts no filing (so no "conditional write rejected" — the
#      message that sent the operator after Cloudflare instead of a missing
#      binary), and STILL RUNS THE SWEEP, which is the only hourly backup trigger
#  123. #14981: the direct leg's freshness accounting is scoped to the DR-COVERED
#      pool. A pool /status reports as `per_team: not_eligible` is measured and
#      logged but NOT asserted — pre-fix it red the whole pool for ever (measured
#      2026-12-02: 77 declared stale against 28 eligible orgs in the same run, so
#      POOL_MEASURED_FRESH was unreachable and the recovery window INERT)
#  124. #14981: the pooled title/body name ONLY the DR-covered tenants, and the
#      body discloses how many were excluded and why
#  125. #14981 fail-open toward alerting: no `not_eligible` labels (an old app, a
#      schema drift — NOT a dead watcher: its labels are present and REJECTED by
#      the liveness clause, which is case 129's half) ⇒ the WHOLE pool is
#      asserted, exactly as before #14981 — an unconfirmed eligibility read can
#      never silence the leg
#  126. #14981: an out-of-scope prefix with NO default archive is logged, not
#      counted (pre-fix it set POOL_STALE for a pool the sweep never serves)
#  127. #14981: an out-of-scope UNPARSEABLE stamp is logged, not asserted (it is
#      a corrupt-metadata defect, not a DR failure of a pool nobody writes)
#
#  119. #12135: the declaration side — the workflow's ensure-aws-cli.sh is a
#      strict no-op when a working `aws` is present (no network on GitHub-hosted
#      runners) and carries a well-formed pinned version + 64-hex digests
#
# Fixtures are simulated; the real driver defers nothing.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRIVER="$SCRIPT_DIR/registry-cron.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ✅ $1"; }
bad() { FAIL=$((FAIL + 1)); echo "  ❌ $1"; }
assert_eq() { # <actual> <expected> <label>
  if [ "$1" = "$2" ]; then ok "$3"; else bad "$3 (got '$1', want '$2')"; fi
}
assert_contains() { # <haystack> <needle> <label>
  if grep -qF -- "$2" <<<"$1"; then ok "$3"; else bad "$3 (missing: $2)"; fi
}
assert_not_contains() { # <haystack> <needle> <label>
  if grep -qF -- "$2" <<<"$1"; then bad "$3 (unexpected: $2)"; else ok "$3"; fi
}
assert_match() { # <haystack> <regex> <label>
  if grep -qE -- "$2" <<<"$1"; then ok "$3"; else bad "$3 (no match: $2)"; fi
}
# Grep a FILE rather than a string: `grep -q <<<"$huge"` is racy under
# `set -o pipefail` — grep -q exits at the first match, printf takes SIGPIPE, and
# the pipeline's status becomes the failed printf even though grep MATCHED. A
# whole-source scan must therefore never pipe the source through printf.
assert_file_match() { # <file> <regex> <label>
  if grep -qE -- "$2" "$1"; then ok "$3"; else bad "$3 (no match: $2)"; fi
}
assert_not_match() { # <haystack> <regex> <label>
  if grep -qE -- "$2" <<<"$1"; then bad "$3 (unexpected match: $2)"; else ok "$3"; fi
}
assert_filed() { # <log> <KIND> <label> — a create POST whose body carries KIND
  if grep -qE "GH POST .*/issues .*${2}" <<<"$1"; then ok "$3"; else bad "$3 (no incident POST for ${2})"; fi
}
# Extract named bash function definitions from the shipping driver into a file
# (so the harness runs the real code — deleting a function from the driver must
# break the case, not pass vacuously).
extract_driver_funcs() { # <out-file> <name>...
  local out="$1" name; shift
  : > "$out"
  for name in "$@"; do
    awk -v fn="$name" '$0 ~ "^" fn "\\(\\) \\{" { p=1 } p { print } p && /^}$/ { p=0 }' "$DRIVER" >> "$out"
  done
}

FIX="$(mktemp -d)"
trap 'rm -rf "$FIX"' EXIT
BIN="$FIX/bin"
mkdir -p "$BIN"
LOG="$FIX/calls.log"
: > "$LOG"

# ── stub: aws ───────────────────────────────────────────────────────────────
cat > "$BIN/aws" <<'AWS_EOF'
#!/usr/bin/env bash
op="${2:-}"
args=("$@")
argval() { # <flag> -> next arg
  local i
  for ((i=0; i<${#args[@]}; i++)); do
    if [ "${args[$i]}" = "$1" ]; then printf '%s' "${args[$((i+1))]}"; return 0; fi
  done
}
echo "AWS $op key=$(argval --key) prefix=$(argval --prefix)" >> "$STUB_LOG"
# Record the put body so a test can PROVE the backfilled issue_number (as
# opposed to the create-once attempt, which writes issue_number:null —
# review: the bare key match was vacuous).
b="$(argval --body)"
[ -n "$b" ] && [ -f "$b" ] && echo "AWS $op body=$(cat "$b" 2>/dev/null)" >> "$STUB_LOG"
case "$op" in
  head-bucket)  [ "${STUB_R2_DOWN:-0}" = "1" ] && exit 1 || exit 0 ;;
  list-objects-v2)
    p="$(argval --prefix)"
    case "$p" in
      "backups/")
        [ "${STUB_LIST_FAIL:-0}" = "1" ] && { echo "An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied" >&2; exit 1; }
        # STUB_TOP_NOT_JSON: an exit-0 body the driver's jq cannot decode — the
        # top-level listing must read as UNKNOWN, never as an empty pool.
        [ "${STUB_TOP_NOT_JSON:-0}" = "1" ] && { printf 'not json at all'; exit 0; }
        if [ "$(argval --output)" = "json" ]; then
          # #3659: model the CLI faithfully — an absent CommonPrefixes renders
          # as JSON `null`; otherwise the tab-separated fixture prefixes are
          # rendered as a JSON array.
          if [ -z "${R2_TEAMS:-}" ]; then printf 'null'; else
            printf '%s' "$R2_TEAMS" | tr '\t' '\n' | jq -Rsc 'split("\n") | map(select(. != ""))'
          fi
        else
          # `--output text` renders a null JMESPath result as the literal
          # "None" — mirror it so the pre-fix text path is faithfully modelled
          # (and case 60 actually discriminates).
          if [ -z "${R2_TEAMS:-}" ]; then printf 'None'; else printf '%s' "$R2_TEAMS"; fi
        fi ;;
      */default/)
        [ "${STUB_LIST_FAIL_TEAM:-0}" = "1" ] && { echo "An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied" >&2; exit 1; }
        # Per-team override so a multi-team case can distinguish WHICH team the
        # driver measured (review R1 test-integrity): with one shared listing
        # every prefix returns the same value and the tab-split regression is
        # invisible (the buggy loop measures only the LAST team).
        case "$p" in
          "backups/teamZ/default/") dval="${R2_DEFAULT_LIST_Z:-${R2_DEFAULT_LIST:-}}" ;;
          "backups/teamA/default/") dval="${R2_DEFAULT_LIST_A:-${R2_DEFAULT_LIST:-}}" ;;
          *) dval="${R2_DEFAULT_LIST:-}" ;;
        esac
        # #3659: emulate awscli's JMESPath evaluation faithfully. An empty
        # prefix means S3 omits `Contents` entirely, so a sort_by()/max_by()
        # aggregator over it raises JMESPathTypeError and the CLI exits
        # non-zero (the driver read that as a storage outage). A total query
        # (plain projection, no aggregator) returns `null`/`[]` instead, and
        # `--output json` renders the result as JSON. Simplification: the
        # fixture has no Contents-level detail, so "prefix has objects but no
        # dump.enc" is not modelled — the empty fixture stands in for an
        # absent Contents (the production empty-prefix path).
        if [ -z "$dval" ]; then
          case "$(argval --query)" in
            *sort_by*|*max_by*)
              echo "JMESPathTypeError: In function sort_by(), invalid type for value: None, expected one of: ['array'], received: \"null\"" >&2
              exit 255 ;;
          esac
        fi
        case "$(argval --output)" in
          json) if [ -z "$dval" ]; then printf 'null'; else printf '[\"%s\"]' "$dval"; fi ;;
          *)    printf '%s' "$dval" ;;
        esac ;;
      backups/*/2)
        [ "${STUB_FLAT_FAIL:-0}" = "1" ] && { echo "An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied" >&2; exit 1; }
        # #3659: an EMPTY flat prefix renders as JSON `null` (absent Contents),
        # not `[]` — mirror the real CLI so the empty-prefix path is exercised.
        if [ -n "${R2_FLAT_LIST:-}" ]; then printf '%s' "$R2_FLAT_LIST"; else printf 'null'; fi ;;
      *)            printf '' ;;
    esac
    ;;
  put-object)
    # #11154: a state-object-specific write failure (the ride-along skip
    # counter must fail LOUD rather than silently reset on write error).
    if [ "${STUB_RIDE_ALONG_STATE_PUT_FAIL:-0}" = "1" ] && [ "$(argval --key)" = "ops/ride-along-state.json" ]; then
      echo "An error occurred (InternalError) when calling the PutObject operation" >&2
      exit 1
    fi
    # #3032 knobs: a client that rejects the conditional flag, a store that
    # fails the write outright, and an unrelated error that merely contains the
    # digits 412. All three are distinguished from the real 412 race.
    if [ "${STUB_NO_IFNONEMATCH:-0}" = "1" ] && grep -q -- '--if-none-match' <<<"${args[*]}"; then
      echo "Unknown options: --if-none-match" >&2
      exit 2
    fi
    if [ "${STUB_PUT_412_SUBSTRING:-0}" = "1" ] && grep -q -- '--if-none-match' <<<"${args[*]}"; then
      echo "An error occurred (InternalError) when calling the PutObject operation: RequestId 4120xyz" >&2
      exit 1
    fi
    if [ "${STUB_PUT_FAIL:-0}" = "1" ]; then
      echo "An error occurred (InternalError) when calling the PutObject operation" >&2
      exit 1
    fi
    [ "${STUB_412:-0}" = "1" ] && exit 1 || exit 0 ;;
  head-object)  [ "${STUB_HEAD_EXISTS:-${STUB_412:-0}}" = "1" ] && exit 0 || exit 1 ;;
  get-object)
    # Mirror the real CLI: the BODY goes to the outfile argument (the last arg),
    # while the CLI's response-metadata JSON is printed on stdout. A caller that
    # writes the body to /dev/stdout gets body + metadata concatenated on stdout
    # — the #17259 defect this stub previously hid by printing only the body.
    emit_get_body() { # <body>
      local body="$1" out_pos
      out_pos="${args[$((${#args[@]}-1))]}"
      if [ "$out_pos" = "/dev/stdout" ]; then
        printf '%s' "$body"
      else
        printf '%s' "$body" > "$out_pos"
      fi
      printf '%s' '{"ContentLength":0,"ContentType":"application/json","Metadata":{}}'
    }
    # #11154: the durable ride-along skip state has its own knob so a case can
    # seed BOTH an incident sentinel (STUB_GET_BODY) and the skip counter, and
    # model an absent object as NoSuchKey (exit 254) or an unreadable one.
    if [ "$(argval --key)" = "ops/ride-along-state.json" ]; then
      if [ "${STUB_RIDE_ALONG_STATE_READ_FAIL:-0}" = "1" ]; then
        echo "An error occurred (InternalError) when calling the GetObject operation: service unavailable" >&2
        exit 1
      fi
      if [ "${STUB_RIDE_ALONG_STATE+x}" = "x" ]; then
        emit_get_body "$STUB_RIDE_ALONG_STATE"
        exit 0
      fi
      echo "An error occurred (NoSuchKey) when calling the GetObject operation: The specified key does not exist." >&2
      exit 254
    fi
    # STUB_INDEX_FAIL emulates a NON-404 failure reading the legacy-flat index
    # (a transient S3 error) so the driver must treat the pool as unmeasured.
    if [ "${STUB_INDEX_FAIL:-0}" = "1" ] && case "$(argval --key)" in *legacy-flat-index*) true ;; *) false ;; esac; then
      echo "An error occurred (InternalError) when calling the GetObject operation" >&2
      exit 1
    fi
    # STUB_GET_ONLY_CANONICAL: answer STUB_GET_BODY for the CANONICAL `_.json`
    # object only. A test that must exercise the create-once write
    # (`r2_put_once`) uses this so `file_alert`'s #2844 legacy-alias pre-read
    # (which consults `global.json`) does not adopt the object first.
    # #3402: a DIFFERENT body for the legacy alias spelling, so a case can hold
    # one incident's object on each of the two spellings (the cross-talk shape).
    if [ -n "${STUB_GET_BODY_ALIAS:-}" ] && ! grep -q '/_\.json' <<<"${args[*]}"; then
      emit_get_body "$STUB_GET_BODY_ALIAS"
      exit 0
    fi
    if [ "${STUB_GET_ONLY_CANONICAL:-0}" = "1" ] && ! grep -q '/_\.json' <<<"${args[*]}"; then
      # #3402: a key this fixture does not hold is either ABSENT (the CLI says
      # NoSuchKey — the arm the driver must skip SILENTLY) or a FAILED read (a
      # generic error — the arm it must keep and report). Default ABSENT, which
      # is what a real bucket answers for an unheld key; STUB_GET_READ_FAIL
      # models the outage.
      if [ "${STUB_GET_READ_FAIL:-0}" = "1" ]; then
        echo "An error occurred (InternalError) when calling the GetObject operation: service unavailable" >&2
      else
        echo "An error occurred (NoSuchKey) when calling the GetObject operation: The specified key does not exist." >&2
      fi
      exit 254
    fi
    emit_get_body "${STUB_GET_BODY:-}" ;;
  delete-object) exit 0 ;;
  *) exit 0 ;;
esac
exit 0
AWS_EOF

# ── stub: date (GNU-compatible enough for the driver) ───────────────────────
cat > "$BIN/date" <<'DATE_EOF'
#!/usr/bin/env bash
if [ "${1:-}" = "-d" ]; then
  arg="${2:-}"
  python3 -c "import sys,datetime;print(int(datetime.datetime.fromisoformat(sys.argv[1].replace('Z','+00:00')).timestamp()))" "$arg" 2>/dev/null \
    || /bin/date -u -d "$arg" +%s 2>/dev/null \
    || echo 0
  exit 0
fi
exec /bin/date "$@"
DATE_EOF

# ── stub: curl ──────────────────────────────────────────────────────────────
cat > "$BIN/curl" <<'CURL_EOF'
#!/usr/bin/env bash
out_file=""; write_fmt=""; url=""; data=""; urlenc=""; method="GET"; fail=0
args=("$@"); i=0
while [ $i -lt ${#args[@]} ]; do
  a="${args[$i]}"
  case "$a" in
    -o) out_file="${args[$((i+1))]:-}"; i=$((i+2)) ;;
    -w) write_fmt="${args[$((i+1))]:-}"; i=$((i+2)) ;;
    -X) method="${args[$((i+1))]:-GET}"; i=$((i+2)) ;;
    -d) data="${args[$((i+1))]:-}"; i=$((i+2)) ;;
    --data-urlencode) urlenc="${urlenc:+$urlenc&}${args[$((i+1))]:-}"; i=$((i+2)) ;;
    -H|-m|--data|--header|--max-time|-u) i=$((i+2)) ;;
    -f|--fail) fail=1; i=$((i+1)) ;;
    -s|-sS|-S|-L|-k) i=$((i+1)) ;;
    *) url="$a"; i=$((i+1)) ;;
  esac
done

emit() { # body code
  local body="$1" code="${2:-200}"
  [ -n "$out_file" ] && printf '%s' "$body" > "$out_file"
  if [ -n "$write_fmt" ]; then printf '%s' "$code"; else [ -z "$out_file" ] && printf '%s' "$body"; fi
}
# NB: defaults live in variables — a literal JSON object inside ${VAR:-{...}}
# is mis-parsed (the first '}' closes the expansion, leaking the rest).
DEFAULT_STATUS='{}'
DEFAULT_SWEEP='{"status":"backed_up"}'
DEFAULT_PURGE='{"status":"ok","teams_purged":0}'
gh_log() { # line
  if [ -n "$data" ]; then echo "GH $method $url $data" >> "$STUB_LOG"; else echo "GH $method $url" >> "$STUB_LOG"; fi
}

case "$url" in
  # #15957 review P3: log the TELEGRAM leg too. It is the channel that actually
  # pages a human for a DRIVER-filed kind (`file_alert`'s own `telegram` call),
  # and it previously left no trace, so "the dual-channel contract" was asserted
  # only on the app-side store test for a kind the app never opens. The prefix is
  # distinct from `GH `/`AWS `, so no existing assertion is perturbed.
  *api.telegram.org*) echo "TELEGRAM $url $urlenc" >> "$STUB_LOG"; exit 0 ;;
  *api.github.com*)
    gh_log
    case "$url" in
      */issues\?*)
        # #15132: the driver reads open `dr:backup` issues through the plain
        # REST list endpoint (ONE per-run snapshot), not /search/issues.
        # Knobs: a transport failure (STUB_GH_LIST_FAIL), an error body / a
        # hand-written page-1 snapshot (STUB_GH_LIST_BODY + STUB_LIST_CODE),
        # or the GH_ISSUE_<KIND> fixtures rendered as the open-issue array.
        # `emit` carries the HTTP status: the driver reads it through _gh_curl,
        # so a stub that printed a body raw would be read as a code-less failure.
        if [ "${STUB_GH_LIST_FAIL:-0}" = "1" ]; then
          exit 1
        elif [ -n "${STUB_GH_LIST_BODY:-}" ]; then
          emit "$STUB_GH_LIST_BODY" "${STUB_LIST_CODE:-200}"
        else
          # GH_LIST_FILLER=1: page 1 is a FULL page of 100 machine-authored
          # look-alikes, so the exact match can only be found on page 2 — a
          # truncated single-page read files a duplicate. NB the match must be
          # `&page=1`: `page=1` is also a substring of `per_page=100`.
          if [ "${GH_LIST_FILLER:-0}" = "1" ]; then
            case "$url" in
              *'&page=1')
                filler="$(python3 -c 'import json;print(",".join(json.dumps({"number":1000+i,"title":"[DR] OTHER — filler %d" % i}) for i in range(100)))')"
                emit "[$filler]" "${STUB_LIST_CODE:-200}"
                exit 0 ;;
            esac
          fi
          items=""
          for kind in SWEEP_CONFIG_ERROR SWEEP_OFF_STALE SWEEP_NO_COVERAGE WATCHER_DOWN APP_DOWN R2_DOWN R2_UNLISTABLE POOL_STALE STALE PURGE_FAILED RECONCILE_FAILED RIDE_ALONG_UNVERIFIED; do
            var="GH_ISSUE_$kind"
            val="${!var:-}"
            [ -n "$val" ] || continue
            title="${GH_ISSUE_TITLE:-[DR] $kind}"
            # jq -Rs encodes the title safely (em dashes / quotes in fixtures)
            entry="$(printf '{"number":%s,"title":%s}' "$val" "$(printf '%s' "$title" | jq -Rs .)")"
            items="${items:+$items,}$entry"
          done
          emit "[$items]" "${STUB_LIST_CODE:-200}"
        fi ;;
      */issues/*/comments*)
        # #3907: occurrence counting GETs the issue's comments; the comment
        # POST is the recording write. Distinguish by method so the counting
        # walk is actually exercised (a stub that answered the POST shape here
        # would make the counter read 0 forever).
        if [ "$method" = "GET" ]; then
          # emit honours -o/-w: the counter reads the body through the
          # status-checked primitive, so a stub that printed the body raw would
          # hand the JSON to the code parser and silently count 0.
          emit "${STUB_COMMENTS_JSON:-[]}" "${STUB_COMMENTS_CODE:-200}"
        else
          # REAL curl exits 0 on an HTTP 4xx/5xx; only `--fail` turns that into
          # exit 22. This stub therefore models the HTTP STATUS (default 201),
          # NOT the exit code: a stub that `exit 1`s here is a TRANSPORT failure
          # and makes case 71's assertion vacuous for the shape that actually
          # occurs (a 403 from the comments endpoint, exit 0).
          #   STUB_COMMENT_CODE=403  → HTTP 403, exit 0 (the real failure shape)
          #   STUB_COMMENT_FAIL=1    → transport failure, exit 1 (curl itself died)
          [ "${STUB_COMMENT_FAIL:-0}" = "1" ] && exit 1
          emit '{}' "${STUB_COMMENT_CODE:-201}"
          case "${STUB_COMMENT_CODE:-201}" in
            2[0-9][0-9]) ;;
            *) [ "$fail" = "1" ] && exit 22 ;;
          esac
        fi ;;
      */issues/*)
        if [ "$method" = "GET" ]; then
          # emit honours -o/-w: gh_issue_open asks for the code AND the body in
          # ONE status-checked call.
          emit "{\"state\":\"${GH_ISSUE_STATE:-open}\"}" "${STUB_ISSUE_CODE:-200}"
        else
          # PATCH (close). emit honours -w so gh_close's HTTP-code check works;
          # STUB_GH_CLOSE_CODE / STUB_CLOSE_CODE both simulate a rate-limit/5xx
          # close failure (the two suites spell the knob differently).
          cbody='{}'; emit "$cbody" "${STUB_GH_CLOSE_CODE:-${STUB_CLOSE_CODE:-200}}"
        fi ;;
      */issues)
        # A real POST returns the created issue; the HTTP status (not the exit
        # code) is what the status-checked primitive reads. STUB_CREATE_CODE
        # models a 403/5xx answered with exit 0.
        emit "{\"number\":${GH_NEW_ISSUE:-900}}" "${STUB_CREATE_CODE:-201}" ;;
      *) printf '{}' ;;
    esac
    ;;
  *"/v1/internal/backups/status"*)
    [ "${STUB_APP_DOWN:-0}" = "1" ] && exit 0
    sbody="${STUB_STATUS_BODY:-$DEFAULT_STATUS}"; emit "$sbody" ;;
  *"/v1/internal/backups/sweep"*)
    # STUB_SWEEP_RC models curl's OWN exit for the sweep call. 28 = --max-time
    # exceeded (a real timeout writes NO body and returns non-zero); 0 with an
    # empty body models the empty_response shape. Without this the driver's
    # driver_timeout / empty_response arms are unreachable and any assertion
    # about them is vacuous (#5028).
    call_file="${STUB_LOG}.sweep_calls"
    call_n=0
    if [ -f "$call_file" ]; then call_n="$(wc -l < "$call_file" | tr -d ' ')"; fi
    printf 'call\n' >> "$call_file"
    if [ "${STUB_SWEEP_FAIL_FIRST:-0}" = "1" ] && [ "$call_n" = "0" ]; then
      printf ''; exit "${STUB_SWEEP_FAIL_FIRST_RC:-0}"
    fi
    if [ -n "${STUB_SWEEP_RC:-}" ]; then
      [ -n "${STUB_SWEEP_RC_BODY:-}" ] && printf '%s' "$STUB_SWEEP_RC_BODY"
      exit "$STUB_SWEEP_RC"
    fi
    sbody="${STUB_SWEEP_BODY:-$DEFAULT_SWEEP}"; emit "$sbody" ;;
  *"/v1/internal/backups/purge"*)
    # #4612: STUB_PURGE_RC models curl's OWN exit for the purge call. A real
    # `-m` timeout writes `000` to the `-w` stream (no trailing newline) AND
    # exits 28 — without this knob the driver's ride-along timeout shape is
    # unreachable and any assertion about it is vacuous (the #5028 precedent
    # for STUB_SWEEP_RC).
    if [ -n "${STUB_PURGE_RC:-}" ]; then printf '%s' "${STUB_PURGE_CODE:-000}"; exit "$STUB_PURGE_RC"; fi
    sbody="${STUB_PURGE_BODY:-$DEFAULT_PURGE}"; emit "$sbody" "${STUB_PURGE_CODE:-200}" ;;
  *"/v1/internal/reconcile"*)
    if [ -n "${STUB_RECONCILE_RC:-}" ]; then printf '%s' "${STUB_RECONCILE_CODE:-000}"; exit "$STUB_RECONCILE_RC"; fi
    emit '{}' "${STUB_RECONCILE_CODE:-200}" ;;
  *"/v1/internal/driver/heartbeat"*) printf '%s\n' "$data" >> "${STUB_LOG}.heartbeat"; printf '{}' ;;
  *) printf '{}' ;;
esac
exit 0
CURL_EOF

# Sweep retry backoff sleeps only in production; the test harness is synchronous.
cat > "$BIN/sleep" <<'SLEEP_EOF'
#!/usr/bin/env bash
exit 0
SLEEP_EOF

chmod +x "$BIN/aws" "$BIN/date" "$BIN/curl" "$BIN/sleep"
# The REAL PATH, captured before the stub dir is prepended: case 118 has to run
# the driver on a PATH where `aws` genuinely does not exist.
BASE_PATH="$PATH"
export PATH="$BIN:$PATH"
export STUB_LOG="$LOG"

# ── fixture timestamps ──────────────────────────────────────────────────────
TS_RECENT="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
TS_STALE="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=500)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
# #10234 review P2 (round 14): an age strictly BETWEEN STALE_MIN (90) and
# DRIVER_DOWN_MIN (240). Without one, the arm's central comparison could be
# mutated to STALE_MIN — or to a hardcoded literal — and every case stayed green.
TS_MID="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=150)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"

export TS_RECENT TS_STALE TS_MID

# ── driver env ──────────────────────────────────────────────────────────────
export INTERNAL_API_URL="https://api.example.test"
export FASTAPI_INTERNAL_KEY="test-key"
export R2_ACCOUNT_ID="acct"
export R2_BUCKET="tortoise-backups"
export GH_REPO="daniel-ospina/tortoise"
export GITHUB_TOKEN="test-token"
export BACKUP_STALE_THRESHOLD_MIN="90"
export BACKUP_DRIVER_DOWN_THRESHOLD_MIN="240"
unset TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID || true
export SWEEP_RETRY_DELAY_S=0

reset_case() {
  : > "$LOG"
  rm -f "${LOG}.sweep_calls"
  unset STUB_STATUS_BODY STUB_SWEEP_BODY STUB_SWEEP_RC STUB_SWEEP_RC_BODY STUB_SWEEP_FAIL_FIRST STUB_SWEEP_FAIL_FIRST_RC \
        STUB_PURGE_BODY STUB_PURGE_CODE \
        STUB_PURGE_RC STUB_RECONCILE_CODE STUB_RECONCILE_RC STUB_412 STUB_APP_DOWN STUB_R2_DOWN STUB_GET_BODY \
        SIMULATE_APP_DOWN STUB_GH_LIST_FAIL STUB_GH_LIST_BODY \
        STUB_NO_IFNONEMATCH STUB_HEAD_EXISTS STUB_PUT_FAIL STUB_PUT_412_SUBSTRING \
        STUB_GET_ONLY_CANONICAL STUB_GET_READ_FAIL STUB_GET_BODY_ALIAS \
        STUB_GH_CLOSE_CODE \
        STUB_LIST_FAIL STUB_LIST_FAIL_TEAM STUB_FLAT_FAIL STUB_INDEX_FAIL GH_ISSUE_STATE STUB_ISSUE_CODE \
        STUB_TOP_NOT_JSON \
        STUB_LIST_CODE STUB_CREATE_CODE STUB_CLOSE_CODE GH_LIST_FILLER \
        GH_ISSUE_TITLE STUB_COMMENTS_CODE \
        GH_SEARCH_JSON GH_NEW_ISSUE R2_TEAMS R2_DEFAULT_LIST R2_FLAT_LIST \
        R2_DEFAULT_LIST_Z R2_DEFAULT_LIST_A \
        GH_ISSUE_SWEEP_CONFIG_ERROR GH_ISSUE_SWEEP_OFF_STALE GH_ISSUE_SWEEP_NO_COVERAGE \
        GH_ISSUE_WATCHER_DOWN GH_ISSUE_APP_DOWN GH_ISSUE_R2_DOWN GH_ISSUE_R2_UNLISTABLE GH_ISSUE_STALE \
        GH_ISSUE_POOL_STALE \
        GH_ISSUE_PURGE_FAILED GH_ISSUE_RECONCILE_FAILED \
        GH_ISSUE_RIDE_ALONG_UNVERIFIED \
        STUB_RIDE_ALONG_STATE STUB_RIDE_ALONG_STATE_READ_FAIL STUB_RIDE_ALONG_STATE_PUT_FAIL \
        RIDE_ALONG_MAX_SKIP_RUNS \
        STUB_COMMENTS_JSON STUB_COMMENT_FAIL STUB_COMMENT_CODE \
        BACKUP_POOL_RESOLVE_STREAK BACKUP_WATCHER_STALE_MIN \
        ALERT_DEFERRED_WINDOW_MIN TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID || true
  export R2_FLAT_LIST="[]"
}

run_driver() { # -> sets RC
  # Invoke the driver directly (it carries a shebang + the exec bit) rather
  # than `bash "$DRIVER"`: a $(bash <script>) command substitution is read by
  # the agent-infra worktree guard as unverifiable "git content" and blocks the
  # harness locally (#1484 false positive — filed separately).
  set +e
  OUT="$("$DRIVER" 2>&1)"
  RC=$?
  set -e
}

status_body() { # enabled config storage [watcher_running] [watcher_age] [last_sweep_at]
  printf '{"enabled":%s,"config_error":%s,"storage_error":%s,"per_team":{},"last_sweep":{"last_sweep_at":"%s","last_team_count":0},"watcher":{"running":%s,"age_minutes":%s}}' \
    "$1" "$2" "$3" "${6:-2026-08-09T23:30:00Z}" "${4:-true}" "${5:-1}"
}

# #3944: a /status body carrying the analytics heartbeat block. `age` and
# `uptime` accept the literal `null` (jq then reports the `unknown` string, so
# the "no delivered write yet" and "unmeasurable" arms are reachable).
analytics_status_body() { # enabled intended configured age uptime [threshold] [attempts]
  printf '{"enabled":%s,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"%s","last_team_count":0},"watcher":{"running":true,"age_minutes":1},"analytics":{"configured":%s,"intended":%s,"canary_period_s":300,"silent_threshold_s":%s,"uptime_s":%s,"canary_attempts":%s,"last_delivered_at":null,"age_s":%s}}' \
    "$1" "$TS_RECENT" "$3" "$2" "${6:-900}" "$5" "${7:-40}" "$4"
}

# #3412: a /status body carrying the app-side ALERT-PATH block. `age` and
# `window` accept `null` (the app's own "no deferral since boot" / "no window"
# shapes), and `count`/`kinds` are the diagnostics a triager reads.
# ⛔ `last_error` is `GithubApiError` — the ONE type `github_issue._request`
# raises for every HTTP and transport failure. The fixture used to seed
# `GitHubSearchQuotaError`, a name that occurs NOWHERE in the tree, which is how
# the triage text kept promising a distinction the producer cannot make: the
# discriminating datum is the numeric `last_error_status` (6th arg, default 403).
alert_deferred_status_body() { # enabled age window [count] [uptime_s] [last_error_status]
  printf '{"enabled":%s,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"%s","last_team_count":0},"watcher":{"running":true,"age_minutes":1},"alert_deferred":{"count":%s,"last_at":"2026-08-09T23:59:00Z","age_s":%s,"kinds":{"P0_GUARD_FAIL":%s},"last_error":"GithubApiError","last_error_status":%s,"window_s":%s,"uptime_s":%s}}' \
    "$1" "$TS_RECENT" "${4:-1}" "$2" "${4:-1}" "${6:-403}" "$3" "${5:-120}"
}

echo "registry-cron.test.sh — #2796 taxonomy"

# ── 1. deliberately off (no config error, fresh pool) → silent exit 0 ───────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
run_driver
assert_eq "$RC" 0 "1. deliberate-off exits 0"
assert_not_contains "$(cat "$LOG")" "GH POST" "1. deliberate-off files nothing"
assert_contains "$OUT" "deliberately disabled" "1. deliberate-off logs the kill-switch as deliberate"

# ── 2. off because config broken → SWEEP_CONFIG_ERROR + RED ─────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
run_driver
assert_eq "$RC" 1 "2. config-broken off exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_CONFIG_ERROR "2. config-broken files SWEEP_CONFIG_ERROR"
assert_contains "$OUT" "kill-switch is NOT an operator decision" "2. config-broken is not treated as a pause"

# ── 3. off while the pool goes stale → SWEEP_OFF_STALE + RED ────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "3. off-while-stale exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "3. off-while-stale files SWEEP_OFF_STALE"
assert_contains "$OUT" "newest archive" "3. direct leg still reports the measured age"

# ── 3b. #14981 round-14 F3: the OFF-while-stale body names the population it JUDGES ─
# Every arm that can set `POOL_STALE` is gated on `org_scoped = 1`, so the finding
# can only come from a DR-covered prefix — but the body said "among
# ${R2_TEAM_COUNT} team prefix(es)", the whole measured pool. Here 2 prefixes are
# measured and 1 is `not_eligible`, so the arm judges ONE; the old body announced
# two, overstating the population the same way the pool-freshness leg used to.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":false,"config_error":null,"storage_error":null,"per_team":{"teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 1 "3b. off + a stale IN-SCOPE pool still reds"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "3b. … and still files SWEEP_OFF_STALE"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*among 1 team prefix\(es\) inside the sweep.s eligible set \(1 more are outside it' \
  "3b. the body names the population the arm judges, and the excluded count beside it"
assert_not_match "$(cat "$LOG")" 'among 2 team prefix\(es\)' \
  "3b. … so the whole measured pool is never reported as the asserted population"

# ── 4. off because storage is down → R2_UNLISTABLE + RED ────────────────────
# #3147: the app ANSWERED and reports broken storage — the listing/measurement
# tier, not unreachability. (The reachability tier, R2_DOWN, is filed only by
# the head-bucket preflight — case 13.)
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null '"bucket unreachable"')"
run_driver
assert_eq "$RC" 1 "4. storage-broken off exits RED (1)"
assert_filed "$(cat "$LOG")" R2_UNLISTABLE "4. storage-broken files R2_UNLISTABLE"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] R2_DOWN' \
  "4. the reachability kind is not filed for an app-reported storage error"

# ── 5. enabled but 0 teams backed up while R2 has teams → SWEEP_NO_COVERAGE ─
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null false 999)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
export GH_ISSUE_WATCHER_DOWN=55
run_driver
assert_eq "$RC" 1 "5. enabled-no-coverage exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "5. enabled-no-coverage files SWEEP_NO_COVERAGE"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/WATCHER_DOWN/_.json" "5. the stale watcher incident is recorded"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/55" "5. enabled-no-coverage does NOT self-heal WATCHER_DOWN"

# ── 6. enabled, 0 teams, R2 pool also empty (chronic pre-beta) → silent ─────
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
run_driver
assert_eq "$RC" 0 "6. pre-beta 0-teams exits 0"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "6. pre-beta 0-teams files nothing"

# ── 7. enabled + backed_up → self-heal closes WATCHER_DOWN ──────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_WATCHER_DOWN=77
run_driver
assert_eq "$RC" 0 "7. healthy run exits 0"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/77" "7. healthy run closes the incident"

# ── 8. enabled + no_work (teams enumerated, none backed up) → RED ───────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "8. no_work exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "8. no_work files SWEEP_NO_COVERAGE"

# ── 9. dedup recurrence: 412 + no open issue → re-files ─────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
run_driver
assert_eq "$RC" 1 "9. recurrence exits RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" "9. recurrence with a closed issue RE-FILES (not swallowed)"

# ── 10. dedup repeat: 412 + open issue → adopt, no duplicate ────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export GH_ISSUE_SWEEP_CONFIG_ERROR=42
run_driver
assert_eq "$RC" 1 "10. repeat is still RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "10. repeat adopts the open issue (no duplicate)"

# ── 11. R2 listing failure → pool UNKNOWN, not empty ────────────────────────
reset_case
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "11. unmeasurable pool + no_teams exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "11. unmeasurable pool files SWEEP_NO_COVERAGE"
assert_contains "$OUT" "pool state is UNKNOWN" "11. the failed listing is recorded as unknown"

# ── 12. R2 listing failure while OFF → SWEEP_OFF_STALE + RED ────────────────
# Review R5/Agent1: an unmeasurable pool is NOT a confirmed deliberate pause,
# so the driver files and goes RED (unknown ≠ fresh).
reset_case
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "12. off + unmeasurable pool exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "12. an unmeasured pool while off files SWEEP_OFF_STALE"
assert_contains "$OUT" "cannot be confirmed" "12. the driver says the pause is unconfirmed"

# ── 13. R2 preflight down + 0 teams → R2_DOWN stays OPEN ────────────────────
reset_case
export STUB_R2_DOWN=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
export GH_ISSUE_R2_DOWN=88
run_driver
assert_eq "$RC" 1 "13. R2 down + 0 teams exits RED (1)"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/R2_DOWN/_.json" "13. R2_DOWN is recorded"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "13. a failed R2 probe does NOT self-close the R2_DOWN it filed"

# ── 14. 202 lock held + stale last_sweep → SWEEP_NO_COVERAGE ────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_STALE")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 1 "14. stuck lock exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "14. stuck lock files SWEEP_NO_COVERAGE"
# Round 21 (fresh-context re-review): the terminal line is BEHAVIOUR and was
# unpinned — reverting `already_running` out of the no-report case arm left the
# suite fully green (610/0), so a revert would re-make "sweep backed up nothing"
# for a held lock, the exact claim this change exists to stop. Every sibling
# shape in that arm is pinned (78c, 78c-ii, 78e); pin this one the same way.
assert_contains "$OUT" "no sweep report was read (status=already_running)" "14. the exit line names the missing report, not a coverage failure"
assert_not_contains "$OUT" "sweep backed up nothing" "14. (control) a held lock never claims the sweep backed up nothing"

# ── 15. 202 lock held + fresh last_sweep → healthy ──────────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 0 "15. healthy lock exits 0"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "15. healthy lock files nothing"

# ── 14b. #10234 review P2 (round 20): the held-lock arm must not read a ─────
# FUTURE-dated last_sweep_at as HEALTHY. Cases 14/15 drove this arm with a
# past-dated stamp only, so the round-2 future-stamp guard (which lives in the
# driver_timeout/empty_response arm) had no equivalent here and deleting every
# future-stamp handling from THIS arm left the suite green. A negative age is
# never `> DRIVER_DOWN_MIN`, so a corrupt ops/state.json took the `healthy`
# else, filed nothing and exited 0 — while printing an age that cannot be true.
# Stamp it INLINE (as 78f/78o do): a suite-start fixture drifts under load.
LOCK_FUTURE_TS="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(hours=6)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$LOCK_FUTURE_TS")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 1 "14b. a held lock with a future-dated last_sweep_at fails CLOSED, not open"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "14b. the corrupt stamp files SWEEP_NO_COVERAGE"
assert_contains "$OUT" "dated in the FUTURE" "14b. the future stamp is reported as corruption"
assert_not_contains "$OUT" "— healthy" "14b. a corrupt stamp is NEVER called healthy"
assert_contains "$(cat "$LOG")" 'last_sweep_at is in the future' "14b. the TITLE names the corrupt stamp"
assert_not_contains "$(cat "$LOG")" 'sweep timed out' "14b. (control) no budget claim on corruption"
assert_contains "$OUT" "no sweep report was read (status=already_running)" "14b. the exit line names the missing report, not a coverage failure"

# ── 14c. the 300s skew grace is the SAME on this arm, and clamps the age ────
# A stamp 120s AHEAD is ordinary app<->runner skew: it must stay healthy (or
# every skewed-but-fine run reds), and the green line must report a real age —
# never the impossible `-2m`.
LOCK_AHEAD_TS="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=120)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$LOCK_AHEAD_TS")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 0 "14c. a stamp 120s AHEAD (inside the grace) is usable, not corruption"
assert_not_contains "$(cat "$LOG")" "in the future" "14c. it does NOT file a future-stamp incident"
assert_not_match "$OUT" 'last real sweep -[0-9]+m' "14c. the green line does NOT publish a negative age"
assert_contains "$OUT" "inside the 300s skew grace" "14c. it names the skew instead"
assert_contains "$OUT" "0m ago" "14c. the age is clamped to 0m"
assert_contains "$OUT" "— healthy" "14c. a skewed-but-inside-grace lock is still healthy"

# ── 14d. the grace is BOUNDED on this arm too (300s, not "any future") ──────
# Without this, tightening 300 -> 30 survives here (14b only pins a +6h stamp)
# and a 400s skew would silently read healthy.
LOCK_NEAR_FUTURE="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=400)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$LOCK_NEAR_FUTURE")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 1 "14d. a stamp 400s in the future is already corruption on the held-lock arm"
assert_not_contains "$OUT" "— healthy" "14d. a bounded grace: 400s ahead is not healthy"
assert_contains "$OUT" "no sweep report was read (status=already_running)" "14d. the exit line names the missing report, not a coverage failure"

# ── 14e. the corruption red does NOT depend on the pool ────────────────────
# 78f-ii pins this for the timeout arm: round 1 routed a future stamp into the
# benign pre-beta envelope, so corrupt state went SILENT whenever the pool
# happened to be measured empty. The held-lock arm's guard must not be gated on
# pool state either — its neighbouring `elif` reads R2_TEAMS/R2_LIST_OK, so an
# edit that moved the corruption check inside that arm would look correct on
# 14b (fresh pool) and green here. (Reuses 14b's inline stamp: +6h, drift-safe.)
reset_case
export R2_TEAMS=""                    # a measured-EMPTY pool
export R2_DEFAULT_LIST=""
export STUB_STATUS_BODY="$(status_body true null null true 1 "$LOCK_FUTURE_TS")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 1 "14e. a future-dated stamp reds on a held lock even when the pool is measured empty"
assert_contains "$OUT" "dated in the FUTURE" "14e. the corruption is named, not swallowed as pre-beta"
assert_not_contains "$OUT" "— healthy" "14e. a measured-empty pool never makes corruption healthy"
assert_contains "$OUT" "no sweep report was read (status=already_running)" "14e. the exit line names the missing report, not a coverage failure"

# ── 16. no_work + empty R2 pool → silent (pre-beta) ─────────────────────────
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0}'
run_driver
assert_eq "$RC" 0 "16. no_work + empty pool exits 0"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "16. no_work + empty pool files nothing"

# ── 17. missing / non-JSON .enabled → fail CLOSED ───────────────────────────
reset_case
export STUB_STATUS_BODY='{"config_error":null,"storage_error":null}'
run_driver
assert_eq "$RC" 1 "17a. missing .enabled exits RED (1)"
assert_contains "$(cat "$LOG")" "unclassifiable" "17a. missing .enabled files the unclassifiable incident"
reset_case
export STUB_STATUS_BODY='Internal Server Error'
run_driver
assert_eq "$RC" 1 "17b. non-JSON 200 exits RED (1)"
assert_contains "$(cat "$LOG")" "unclassifiable" "17b. non-JSON 200 files the unclassifiable incident"

# ── 18. watcher.running=false → WATCHER_DOWN (jq `//` false bug, #2843) ─────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null false 1)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 1 "18. backed_up is RED while the staleness watcher is dead (loud)"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*WATCHER_DOWN' "18. running=false is honored and files WATCHER_DOWN"
assert_contains "$OUT" "exiting RED" "18. the run is RED because it filed an incident"

# ── 19. prefix without DEFAULT archive while OFF → SWEEP_OFF_STALE ───────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST=""
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "19. never-backed-up pool + OFF exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "19. never-backed-up pool files SWEEP_OFF_STALE"

# ── 20. config_error secret is redacted before publication ──────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY='{"enabled":false,"config_error":"must be base64 (got '"'"'SECRETKEY9'"'"'...)","storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"2026-08-09T23:30:00Z","last_team_count":0},"watcher":{"running":true,"age_minutes":1}}'
run_driver
assert_eq "$RC" 1 "20. config-broken off exits RED (1)"
assert_contains "$(cat "$LOG")" "<redacted>" "20. the published body carries the redaction marker"
assert_not_contains "$(cat "$LOG")" "SECRETKEY9" "20. the key prefix is NOT published"
assert_not_contains "$OUT" "SECRETKEY9" "20. the key prefix is NOT logged either"

# ── 21. 412 + R2 object with an OPEN issue_number → no duplicate ────────────
# After #2844 this path is reached via the alias pre-check: the stub's r2_get
# answers for the legacy `global.json` too, so a legacy sentinel holding an OPEN
# issue is adopted before the driver ever attempts its own create-once.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=open
run_driver
assert_eq "$RC" 1 "21. object-tracked incident is still RED (1)"
assert_contains "$OUT" "already tracked by open issue #42" "21. the object is trusted over the search"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "21. no duplicate issue is filed"

# ── 21b. an alias whose sentinel NAMES a subject is never adopted (#3402) ───
# The sentinel BODY decides whose object it is: a real subject literally named
# `global` lives at the platform spelling (pre-#3402 shape), so adopting it here
# would silence that subject's filing under the platform incident and leave its
# issue tracked by an incident it does not belong to. Mirrors
# `AlertStore._alias_states`. An object naming no subject — the platform's own
# shape, `team_id:""` since #3402 — is still adopted (case 21).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","team_id":"global","issue_number":42}'
export GH_ISSUE_STATE=open
run_driver
assert_eq "$RC" 1 "21b. the platform incident is still filed RED (1)"
assert_not_contains "$OUT" "already tracked by open issue #42" \
  "21b. a subject-scoped alias is not adopted as the platform incident"
assert_contains "$OUT" "not adopting ops/alerts/SWEEP_CONFIG_ERROR/global.json" \
  "21b. the skip is recorded (a silent skip is the #2796 swallow)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" \
  "21b. the platform incident files its OWN issue"

# ── 21c. a FOREIGN-body object on the create-once key is never adopted (#3402)
# The mirror of 21b, on the create path: `_.json` is the platform incident's write
# key, and a pre-#3402 sentinel for a real subject named `_` occupies it. Pre-fix
# the 412 branch adopted that object, so the platform-wide DR incident was never
# filed (and its recurrence comment landed on the team's issue) — the exact
# silent-loss the body discrimination exists to stop. Refusing LOUDLY is the
# correct outcome; a silent adopt is not.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","team_id":"_","issue_number":42}'
export GH_ISSUE_STATE=open
run_driver
assert_eq "$RC" 1 "21c. the platform incident is still RED (1)"
assert_not_contains "$OUT" "already tracked by open issue #42" \
  "21c. a foreign-body sentinel is never adopted as the platform incident"
assert_contains "$OUT" "occupied by ANOTHER incident's sentinel" \
  "21c. the refusal is LOUD (a silent adopt is the defect)"
assert_not_contains "$OUT" "recorded recurrence" \
  "21c. the platform recurrence is not pinned onto the team's issue"
assert_not_match "$(cat "$LOG")" "AWS put-object body=\{\"kind\":\"SWEEP_CONFIG_ERROR\",\"issue_number\":[0-9]" \
  "21c. neither sentinel is OVERWRITTEN with an issue number (the team's object survives)"

# ── 21d. a READ FAILURE is not diagnosed as a foreign writer (#3402 review) ──
# `_.json` holds a readable foreign body while `global.json`'s GET fails. Both
# spellings are unusable, but the reason differs — and telling an operator that
# "another incident" holds the key when R2 simply did not answer sends them after
# the wrong surface (and repeats hourly for the outage's duration).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","team_id":"_","issue_number":42}'
export STUB_GET_ONLY_CANONICAL=1     # `global.json`'s GET fails…
export STUB_GET_READ_FAIL=1          # …with a REAL failure, not NoSuchKey
export GH_ISSUE_STATE=open
run_driver
assert_eq "$RC" 1 "21d. the platform incident is still RED (1)"
assert_contains "$OUT" "its body could not be read" \
  "21d. the unreadable spelling is named, not silently skipped"
assert_contains "$OUT" "could not establish a dedup point" \
  "21d. the refusal fires"
assert_not_contains "$OUT" "occupied by ANOTHER incident's sentinel" \
  "21d. a failed read is NOT diagnosed as a foreign writer"
assert_not_match "$(cat "$LOG")" "AWS put-object body=\{\"kind\":\"SWEEP_CONFIG_ERROR\",\"issue_number\":[0-9]" \
  "21d. nothing is overwritten on an unattributable spelling"

# ── 22. 412 + R2 object with a CLOSED issue_number → re-files ───────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=closed
run_driver
assert_eq "$RC" 1 "22. closed-issue recurrence exits RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" "22. a closed issue RE-FILES (not swallowed)"
assert_match "$(cat "$LOG")" "AWS put-object body=\{\"kind\":\"SWEEP_CONFIG_ERROR\",\"issue_number\":[0-9]" "22. the re-filed issue number is backfilled (body proven)"

# ── 22b. #15132: a 412 recurrence whose open-issue read FAILS defers, LOUD ──
# The 412 branch's failed-read refusal is the sibling of the create-once branch
# (case 64): a failed read must never become a duplicate issue, and the log
# line names the HTTP status.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=closed
export STUB_LIST_CODE=403
export STUB_GH_LIST_BODY='{"message":"API rate limit exceeded"}'
run_driver
assert_eq "$RC" 1 "22b. a failed read on the 412 recurrence exits RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "22b. a failed read files NO duplicate"
assert_contains "$OUT" "filing DEFERRED (412 branch)" "22b. the 412-branch deferral is loud and explicit"
assert_match "$OUT" 'dedup: the issue search FAILED for SWEEP_CONFIG_ERROR/_.*HTTP 403' \
  "22b. the deferral line names the HTTP status"

# ── 23. WATCHER_DOWN self-heals on watcher EVIDENCE even on no_work (R3) ────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0}'
export GH_ISSUE_WATCHER_DOWN=66
run_driver
assert_eq "$RC" 1 "23. no_work is still RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "23. no_work files SWEEP_NO_COVERAGE"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/66" "23. a fresh heartbeat still clears WATCHER_DOWN"

# ── 24. purge ride-along failure → RED **and** a dedup'd incident (#4612) ───
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_CODE=500
run_driver
assert_eq "$RC" 1 "24. purge failure exits RED (1)"
assert_contains "$OUT" "purge ride-along failed" "24. the failure names the purge leg"
# #4612: pre-fix this class was log-only. The incident is the durable half.
assert_filed "$(cat "$LOG")" PURGE_FAILED "24. purge failure files PURGE_FAILED"

# ── 25. reconcile ride-along failure → RED **and** an incident (#4612) ─────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_CODE=500
run_driver
assert_eq "$RC" 1 "25. reconcile failure exits RED (1)"
assert_contains "$OUT" "reconcile ride-along failed" "25. the failure names the reconcile leg"
assert_filed "$(cat "$LOG")" RECONCILE_FAILED "25. reconcile failure files RECONCILE_FAILED"

# ── 26. bare/unquoted secret runs are redacted too (security review) ────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false "load_config failed: ghp_16C7e42F292c6912E7710c838347Ae178B4a at /home/runner/app/x.py" null)"
run_driver
assert_eq "$RC" 1 "26. bare-run secret + broken config exits RED (1)"
assert_not_contains "$(cat "$LOG")" "ghp_16C7e42F292c6912E7710c838347Ae178B4a" "26. an unquoted PAT is NOT published"
assert_not_contains "$OUT" "ghp_16C7e42F292c6912E7710c838347Ae178B4a" "26. an unquoted PAT is NOT logged"

# ── 27. last_sweep error text is redacted before publication ────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"%s","last_team_count":1,"graph_failures":[{"error":"boom ghp_16C7e42F292c6912E7710c838347Ae178B4a"}]},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "27. 0-team + pool data exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "27. no-coverage is filed"
assert_not_contains "$(cat "$LOG")" "ghp_16C7e42F292c6912E7710c838347Ae178B4a" "27. last_sweep error text is NOT published"

# ── 28. a 404 (deleted) tracked issue re-files; a 500 blip does not duplicate
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export STUB_ISSUE_CODE=404
run_driver
assert_eq "$RC" 1 "28a. 404 tracked issue is still RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" "28a. a deleted issue re-files the recurrence"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export STUB_ISSUE_CODE=500
run_driver
assert_eq "$RC" 1 "28b. transient 500 exits RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "28b. a transient 500 assumes open (no duplicate)"

# ── 29. resolve deletes BOTH spellings: canonical _.json + legacy global.json ─
reset_case
# The driver's post-#2844 sentinel is the canonical spelling…
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_APP_DOWN=99
run_driver
assert_eq "$RC" 0 "29. healthy run exits 0"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/_.json" "29. the driver dedup object is deleted on resolve"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/global.json" "29. the legacy spelling is deleted too (#2844)"
# #3402 review: the guard must not cry wolf. The alias set names a spelling this
# incident does not hold, and an ABSENT key is not a suspected foreign sentinel —
# a false "could not be read" on every resolve makes the real warning worthless.
assert_not_contains "$OUT" "could not be read" \
  "29. an unheld spelling emits NO false foreign-sentinel warning"

# ── 29d. an ABSENT spelling is skipped SILENTLY — the NoSuchKey arm (#3402) ──
# The alias set names a spelling this incident does not hold; the CLI answers
# NoSuchKey, and folding that into "unreadable" would keep every sentinel forever
# (delete-to-resolve could never finish). Pinned against a REAL NoSuchKey answer,
# so removing the classifier in `r2_get_state` reds this case.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_APP_DOWN=99
export STUB_GET_BODY='{"kind":"APP_DOWN","issue_number":99,"healthy_streak":1}'
export STUB_GET_ONLY_CANONICAL=1     # everything but `_.json` answers NoSuchKey
run_driver
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/_.json" \
  "29d. the owned sentinel is deleted (delete-to-resolve completes)"
assert_not_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/global.json" \
  "29d. the ABSENT spelling is not deleted (nothing there)"
assert_not_contains "$OUT" "could not be read" \
  "29d. absence is NOT reported as a failed read"
assert_not_contains "$OUT" "keeping ops/alerts/APP_DOWN/global.json" \
  "29d. …and no keep line either — absence is silent"

# ── 29e. a DELETE never takes an object that NAMES another incident (#3402) ──
# The two spellings hold TWO different incidents: the platform's on `_.json` (the
# one being resolved) and a real subject `_`'s on `global.json`. The resolve must
# clear its own object and LEAVE the other, or that subject's open issue is
# stranded and its next recurrence files a duplicate — #2844 inverted, on the
# delete side. This is the guard's only coverage anywhere: nothing else seeds two
# different bodies (the Python window harness stubs `gh_close` out).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_APP_DOWN=99
export STUB_GET_BODY='{"kind":"APP_DOWN","issue_number":99,"healthy_streak":1}'
export STUB_GET_BODY_ALIAS='{"kind":"APP_DOWN","team_id":"_","issue_number":41}'
run_driver
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/_.json" \
  "29e. the resolved incident's OWN sentinel is deleted"
assert_not_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/global.json" \
  "29e. another incident's sentinel on the alias spelling is KEPT"
assert_contains "$OUT" "keeping ops/alerts/APP_DOWN/global.json" \
  "29e. …and the keep is recorded, naming why"
assert_contains "$OUT" "names ANOTHER incident" \
  "29e. the diagnosis is attribution, not a read failure"

# ── 29b. a FAILED close keeps the dedup object (cycle-2 review P1) ─────────
# The shell twin of the Python P0: deleting the object on a failed PATCH leaves
# the object gone while the issue stays OPEN, so the next run re-creates it,
# adopts the still-open issue and pages again — while the run reports green.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_APP_DOWN=99
export STUB_GH_CLOSE_CODE=500
run_driver
assert_eq "$RC" 1 "29b. a failed self-heal close exits RED (1), not a silent green"
assert_match "$OUT" "closing issue #99 returned HTTP 500" "29b. the failed close is LOUD"
assert_not_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/global.json" "29b. the driver dedup object is KEPT"
assert_not_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/_.json" "29b. the server-side dedup object is KEPT"

# ── 29c. a sentinel whose READ FAILED is never deleted (#3402 review) ──────
# The delete guard's whole value is the body `r2_get` returned, and `r2_get`
# collapses "absent" and "UNREADABLE" into "". A GET that fails on a platform
# spelling holding a REAL subject's sentinel must not license the delete — that
# would take another incident's only dedup point while the run reports a clean
# resolve. `r2_get_state` separates the two, so only a READ that happened can
# clear the guard.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_APP_DOWN=99
# The canonical sentinel is READABLE (and is the platform's, so it resolves);
# every other spelling's GET fails. `_.json` matches the stub's canonical
# filter, so STUB_GET_BODY is what it answers there.
# ...and it carries the LAST healthy reading, so this run is the second of the
# declared window and actually resolves (otherwise the run only counts, §3146).
export STUB_GET_BODY='{"kind":"APP_DOWN","issue_number":99,"healthy_streak":1}'
export STUB_GET_ONLY_CANONICAL=1     # GET fails for every non-`_.json` key…
export STUB_GET_READ_FAIL=1          # …with a REAL failure, not NoSuchKey
run_driver
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/_.json" \
  "29c. the readable, owned sentinel is still deleted (delete-to-resolve)"
assert_not_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/APP_DOWN/global.json" \
  "29c. a sentinel whose read FAILED is kept — it is not proven ours"
assert_contains "$OUT" "its body could not be read" \
  "29c. the keep is recorded, never silent"

# ── 30. missing .watcher block neither files nor self-heals WATCHER_DOWN ────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_WATCHER_DOWN=66
run_driver
assert_eq "$RC" 0 "30. healthy sweep with an unclassifiable watcher exits 0"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*WATCHER_DOWN" "30. no WATCHER_DOWN is filed from a missing block"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/66" "30. a missing block does NOT close WATCHER_DOWN"

# ── 31. degraded is healthy; no_eligible_teams is the no-coverage family ────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"degraded","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "31a. degraded exits 0"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*SWEEP_NO_COVERAGE" "31a. degraded files no no-coverage"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_eligible_teams","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "31b. no_eligible_teams + pool data exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "31b. no_eligible_teams files SWEEP_NO_COVERAGE"

# ── 32. lock held with no usable last_sweep + pool data → RED ───────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 1 "32. unverifiable lock + pool data exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "32. unverifiable lock files SWEEP_NO_COVERAGE"

# ── 33. sweep error / non-JSON body → SWEEP_NO_COVERAGE + RED ───────────────
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"error"}'
run_driver
assert_eq "$RC" 1 "33a. sweep error exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "33a. sweep error files SWEEP_NO_COVERAGE"
# #12264: the OTHER direction of the split, which had no pin at all. `{"status":"error"}`
# IS a report the app made, so the categorical sentence and the measured-zero incident
# body are CORRECT here. Collapsing either arm to the UNMEASURED sentence is a
# one-line edit; without these assertions it stays green while asserting
# "carried no status" about a body that carried one — the same defect the change
# exists to prevent, mirrored.
assert_contains "$OUT" "sweep backed up nothing (status=error)" \
  "33a. a REPORTED error keeps the categorical terminal line"
assert_not_contains "$OUT" "no readable sweep report" \
  "33a. … and is never called an unread body"
assert_contains "$(cat "$LOG")" "backups are NOT running" \
  "33a. … and the filed incident states the measured zero"
assert_not_contains "$(cat "$LOG")" "UNMEASURED" \
  "33a. … never as an unread body"
assert_contains "$OUT" "sweep status: error" \
  "33a. … and the operator's first log line names the status the app sent"
# The claim split lives on FOUR operator-visible strings (reported log, reported
# incident TITLE, unreadable log, unreadable TITLE). `$LOG` is the STUB-CALL log
# (GH/AWS lines); the driver's own `log()` output is `$OUT` — asserting a run-log
# phrase against `$LOG` passes on the incident title echoed inside the POST body and
# silently leaves the run log unpinned (#12264 round 8). Pin both surfaces.
assert_contains "$OUT" "sweep did not back up (status=error)" \
  "33a. … and the run log names the report it read"
assert_not_contains "$(cat "$LOG")" "returned no readable report" \
  "33a. … and the incident TITLE never calls a reported error an unreadable body"
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='not json at all'
run_driver
assert_eq "$RC" 1 "33b. non-JSON sweep body exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "33b. non-JSON sweep body files SWEEP_NO_COVERAGE"
# #12264: this is the NORMAL path — the CLI is present (the stub bin provides it),
# so `SWEEP_REPORT_READ` is never consulted and the terminal arm's catch-all is
# what speaks. `error` is DERIVED for a body that is not a JSON object, so the run
# must not file a categorical "backups are NOT running" off it: no report was read,
# which is why the incident exists, and the aggregate's state is unmeasured.
assert_not_contains "$(cat "$LOG")" "backups are NOT running" \
  "33b. … and the filed incident does NOT claim backups are not running off a body it could not read"
assert_contains "$(cat "$LOG")" "UNMEASURED" \
  "33b. … stating instead that whether anything was backed up is UNMEASURED"
assert_contains "$(cat "$LOG")" "returned no readable report" \
  "33b. … and the incident TITLE names what was actually wrong with the call"
assert_contains "$OUT" "sweep returned no readable report" \
  "33b. … and the run log says so too"
assert_not_contains "$OUT" "did not back up" \
  "33b. … never as 'did not back up', which is the claim the fix removes"
assert_contains "$OUT" "no readable sweep report" \
  "33b. … and the TERMINAL line says so too, instead of 'backed up nothing'"
assert_not_contains "$OUT" "sweep backed up nothing" \
  "33b. … which would be a zero this run never measured"
# Review round 4 (P2-2): the FIRST log line must not print the derived `error` as if
# the app had said it. Pairs with 33a's positive assertion on the same line.
assert_contains "$OUT" "sweep status: <unreadable>" \
  "33b. … and the operator's first log line says unreadable, not the derived status"
assert_not_contains "$OUT" "sweep status: error" \
  "33b. … never crediting the app with a status the driver derived itself"
# #12264 round 6: the first log line must name the SHAPE for the three shapes the
# driver substitutes — a budget timeout arrived with NO body, so "the body carried no
# readable status" would describe a body that never came (and the pre-existing rule
# this file states is "name the SHAPE, and do not fold two different faults into
# one"). These are the pins for that line.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_RC=28
run_driver
assert_contains "$OUT" "sweep status: driver_timeout" \
  "33i. a budget timeout names its own shape on the first line"
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_RC=56
run_driver
assert_contains "$OUT" "sweep status: transport_error" \
  "33j. a transport failure names its own shape on the first line"
assert_not_contains "$OUT" "sweep status: <unreadable>" \
  "33j. … not the unreadable-body sentence"
# #12264: a JSON OBJECT with no readable `.status` is the third shape that derives
# `error` — the app sent no status at all, so this must not be reported as the app
# having reported one. Neither the categorical incident nor the "SECOND fault"
# summary claim is available to this run.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{}'
run_driver
assert_eq "$RC" 1 "33c. a JSON object with no status is RED (fail-closed)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "33c. … and still files SWEEP_NO_COVERAGE"
assert_not_contains "$(cat "$LOG")" "backups are NOT running" \
  "33c. … without claiming a zero it never measured"
# #12264 finding 3: a WHITESPACE-ONLY body (a 200 carrying `\r\n` or spaces) used to
# defeat `[ -z "$RUN" ]`, and jq then read pure whitespace as NO input with exit 0 —
# so the `|| echo` fallback never fired, the run published a BLANK status, and the
# catch-all filed a categorical outage. It is the empty exchange it looks like.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='   '
run_driver
assert_eq "$RC" 1 "33d. a whitespace-only sweep body is RED (fail-closed)"
assert_not_contains "$OUT" "status=)" \
  "33d. … and never publishes a blank status"
assert_not_contains "$(cat "$LOG")" "backups are NOT running" \
  "33d. … and does not claim a zero it never measured"
assert_not_contains "$OUT" "did not back up (status=)" \
  "33d. … including the blank-status log line"
# Review round 3 (P2-4): every assertion above is NEGATIVE, so a driver that dies
# on this shape with rc=1 satisfies all four while printing nothing. Anchor the
# arm that must have spoken.
assert_contains "$OUT" "no sweep report was read (status=empty_response)" \
  "33d. … and the empty_response arm actually spoke (not a silent early exit)"
# #12264 round 7: pin the THIRD substituted shape on the first log line too. Without
# this, keying the line on the curl rc instead of `RUN_SUBSTITUTED` folds a completed
# exchange that carried no report back into the generic unreadable sentence, and stays
# fully green (33i/33j only cover the two nonzero-rce shapes).
assert_contains "$OUT" "sweep status: empty_response" \
  "33d. … and the first log line names the substituted SHAPE, not the unreadable sentence"
# #12264 finding 3, the shape the guard's own comment names: `$( )` strips trailing
# newlines but NOT a `\r`, so a CR-only body is the one that proves the guard uses
# `[[:space:]]` rather than a literal space. Narrowing the class stays green on the
# spaces-only fixture above; it would lose the `empty_response` classification here.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY=$'\r'
run_driver
assert_eq "$RC" 1 "33e. a CR-only sweep body is RED (fail-closed)"
assert_contains "$OUT" "status=empty_response" \
  "33e. … and is classified as the empty exchange it is, not as an unknown body"
assert_not_contains "$OUT" "status=)" \
  "33e. … never publishing a blank status"
# #12264 finding 2: `{"status":""}` is the shape nearest to `{}` in meaning but it
# does NOT collapse onto `error` (jq's `//` keeps an empty string), so the flag's
# blank-status conjunct is the only thing standing between it and the categorical
# incident (and, with the CLI missing, "a SECOND fault"). Dropping that conjunct
# stays green on every other fixture. Note it DOES still publish a status —
# `status=<unreadable>` — which is the honest rendering of an empty one, not a
# blank field.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":""}'
run_driver
assert_eq "$RC" 1 "33f. an empty status string is RED (fail-closed)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "33f. … and files SWEEP_NO_COVERAGE"
assert_not_contains "$(cat "$LOG")" "backups are NOT running" \
  "33f. … without claiming a zero it never measured"
assert_contains "$(cat "$LOG")" "UNMEASURED" \
  "33f. … stating that whether anything was backed up is UNMEASURED"
assert_not_contains "$OUT" "status=)" \
  "33f. … and never publishes a blank status field"
assert_contains "$OUT" "status=<unreadable>" \
  "33f. … naming it unreadable instead"
# Review round 3 (P2-1): an all-WHITESPACE status is the same shape one character
# later. A `!= ""` conjunct let `{"status":"   "}` through and it re-made all three
# claims 33f exists to prevent (categorical incident, published `status=   `, and
# "a SECOND fault" with the CLI missing). The flag must agree with the body guard.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"   "}'
run_driver
assert_eq "$RC" 1 "33g. a whitespace-only status is RED (fail-closed)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "33g. … and files SWEEP_NO_COVERAGE"
assert_not_contains "$(cat "$LOG")" "backups are NOT running" \
  "33g. … without claiming a zero it never measured"
assert_contains "$(cat "$LOG")" "UNMEASURED" \
  "33g. … stating that whether anything was backed up is UNMEASURED"
# Review round 3 (P2-1, second half): the same trim makes a PADDED success report a
# success. Untrimmed, `{"status":" backed_up"}` fell to the catch-all and filed
# "backups are NOT running" — the app said the opposite.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":" backed_up "}'
run_driver
assert_eq "$RC" 0 "33h. a PADDED backed_up status is a success, not an outage (exit 0)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues {" \
  "33h. … so no incident is filed against a graph that was backed up"
# Review round 6 (non-finding noted as worth a fixture): the trim's BREADTH is what
# matters, not just the success arm — a padded control status must land on its own
# arm. `" already_running "` reached the catch-all before the trim and filed the
# categorical "backups are NOT running" for a held lock.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":" already_running "}'
run_driver
assert_contains "$OUT" "sweep lock held" \
  "33k. a PADDED control status is recognised as itself, not as an unknown body"
assert_not_contains "$OUT" "did not back up" \
  "33k. … so it does not reach the catch-all's categorical claim"
# Review round 7 (P2): the non-string `.status` family is the whole reason the flag
# tests the TYPE, and no case used it. Its published token comes off the WIRE, so the
# terminal line must not attribute it to the driver.
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":123}'
run_driver
assert_eq "$RC" 1 "33l. a non-string status is RED (fail-closed)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "33l. … and files SWEEP_NO_COVERAGE"
assert_contains "$OUT" "status=123" \
  "33l. … publishing the value the body carried"
assert_not_contains "$OUT" "driver's own classification" \
  "33l. … without crediting the driver with a value that came off the wire"

# ── 34. missing GITHUB_TOKEN → fail closed ─────────────────────────────────
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
unset GITHUB_TOKEN
run_driver
assert_eq "$RC" 1 "34. missing GITHUB_TOKEN exits RED (1)"
assert_contains "$OUT" "GITHUB_TOKEN not set" "34. the driver refuses to run blind"
export GITHUB_TOKEN="test-token"

# ── 35. a per-team listing failure is unmeasured, not a false stale ────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export STUB_LIST_FAIL_TEAM=1
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "35. per-team listing failure while OFF exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "35. an unmeasured team is loud (not a false stale)"
assert_not_contains "$OUT" "no default archive" "35. a failed read is not reported as a missing archive"

# ── 36. positive self-heals (recovered config + measured-fresh pool) ───────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_SWEEP_CONFIG_ERROR=44
export GH_ISSUE_SWEEP_OFF_STALE=45
run_driver
assert_eq "$RC" 0 "36. recovered config + measured-fresh pool exits 0"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/44" "36. SWEEP_CONFIG_ERROR self-heals when the config is readable"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/45" "36. SWEEP_OFF_STALE self-heals on a measured-fresh pool"

# ── 37. multi-team pool: `--output text` is ONE tab-separated line (P1) ────
# Review P1 (bug-deep, conf 98): aws renders a list as a single tab-separated
# line, so a bare `while read` measured only the LAST team. teamZ must still be
# seen — its stale default drives POOL_STALE / SWEEP_OFF_STALE.
# Review R1 (test-integrity, conf 95): the ORIGINAL case put the stale team
# LAST, so the ablated driver measured exactly the team the assertion looked
# for and the suite stayed green (ablation-proven). The stale team is now
# FIRST and the last team is FRESH, so only the tab-split can see it.
reset_case
export R2_TEAMS=$'backups/teamZ/\tbackups/teamA/'
export R2_DEFAULT_LIST_Z=""            # teamZ (first): prefix present, no default archive → stale
export R2_DEFAULT_LIST_A="$TS_RECENT"  # teamA (last): fresh — a bare `read` sees only this
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "37. a 2-team tab-separated pool while OFF exits RED (1)"
assert_match "$OUT" "team teamZ: team prefix present but no default archive" "37. the NON-LAST team is measured too"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "37. the non-last stale team drives SWEEP_OFF_STALE"

# ── 38. held lock + UNMEASURED pool → SWEEP_NO_COVERAGE (review P1) ────────
reset_case
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 1 "38. stuck lock + unmeasurable pool exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "38. unknown pool is never read as empty for a held lock"
assert_not_contains "$OUT" "leaving silent" "38. the unmeasurable lock is never silently dropped"

# ── 39. redaction shapes (security review F1; strengthened review R1) ─────
# Review R1 (test-integrity, conf 90): the original values were all ≥20 chars,
# so the generic ≥20-char rule masked them and 7 of the 9 shape rules could be
# deleted with the suite still green. Every value below is the shortest its own
# shape rule can match (a sub-20 secret for rules 1–6, a 20/21-char value for
# rules 7/8), so deleting the owning rule turns the case red.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"dsn docker://:pwd12345@host:6379 schemeless user:pwdXYZ789@host hdr Authorization: Bearer tokEN123 pat ghp_AB12cd34 assign MY_SECRET_KEY=shrt999 quoted (got '\''qZwXeDcR'\'') long \"AbCdEfGhIjKlMnOpQrSt\" bare BareTokenZz0123456789X qkey \"api_key\":\"shrtpw1\" hkey \"x-api-key\":\"hyphenpw1\" dkey \"client-secret\":\"dotpw1\""' null)"
run_driver
assert_eq "$RC" 1 "39. secret-bearing config error exits RED (1)"
# one short value per shape rule (1 URI, 2 schemeless, 3 header, 4 prefix,
# 5 assignment, 6 single-quoted, 7 quoted ≥20, 8 bare ≥20, 5b quoted-key
# underscore, 5b quoted-key hyphen, 5b quoted-key dot)
for leaked in pwd12345 pwdXYZ789 tokEN123 AB12cd34 shrt999 qZwXeDcR AbCdEfGhIjKlMnOpQrSt BareTokenZz0123456789X shrtpw1 hyphenpw1 dotpw1; do
  assert_not_contains "$(cat "$LOG")" "$leaked" "39. the '$leaked' shape is NOT published"
  assert_not_contains "$OUT" "$leaked" "39. the '$leaked' shape is NOT logged"
done
assert_match "$OUT" "<redacted>" "39. the redaction marker is present"

# ── 40. the purge failure body is redacted ────────────────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_CODE=500
export STUB_PURGE_BODY='{"status":"error","detail":"mirror misconfig with key TESTONLYTOKENAbCdEfGhIjKlMnOpQrSt"}'
run_driver
assert_eq "$RC" 1 "40. a purge failure is RED (1)"
assert_not_contains "$OUT" "TESTONLYTOKENAbCdEfGhIjKlMnOpQrSt" "40. the purge body secret is NOT published"
assert_match "$OUT" "<redacted>" "40. the purge failure body is redacted in the log"
# #4612: the body now also reaches a durable PUBLIC issue, so the redaction must
# hold on the create-POST too — asserting only on stdout would be vacuous for
# the surface that persists.
assert_filed "$(cat "$LOG")" PURGE_FAILED "40. the purge failure files PURGE_FAILED"
assert_not_contains "$(cat "$LOG")" "TESTONLYTOKENAbCdEfGhIjKlMnOpQrSt" "40. the secret is NOT in the create POST"

# ── 41. storage_error while ENABLED is loud and blocks R2_UNLISTABLE self-heal ─
# #3147: the app-reported storage error is the LISTING tier, so it files
# R2_UNLISTABLE and cannot self-close on a sweep that claims success while
# `/status` still reports broken storage.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null '"heartbeat read: boom"')"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_R2_UNLISTABLE=88
run_driver
assert_eq "$RC" 1 "41. storage_error while enabled exits RED (1)"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/R2_UNLISTABLE/_.json" "41. storage_error while enabled records R2_UNLISTABLE"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "41. R2_UNLISTABLE is NOT closed while storage_error is set"

# ── 42. no_work with graph_totals.backed_up>0 is not a coverage gap ───────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":2,"backed_up":1,"failed":1}}'
run_driver
assert_eq "$RC" 0 "42. a custom-graph backup is not a 0-coverage outage"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*SWEEP_NO_COVERAGE" "42. no false SWEEP_NO_COVERAGE"
# Review R1 (P2): this run HAS coverage, so an open SWEEP_NO_COVERAGE must
# close here — otherwise a recovered pipeline keeps a stale incident forever.
export GH_ISSUE_SWEEP_NO_COVERAGE=123
run_driver
assert_eq "$RC" 0 "42. (open incident) a custom-graph backup still exits 0"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/123" "42. SWEEP_NO_COVERAGE self-heals on a covered no_work run"

# ── 43. APP_DOWN is RED (any filing is RED) ──────────────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export SIMULATE_APP_DOWN=true
run_driver
assert_eq "$RC" 1 "43. APP_DOWN exits RED (1)"
assert_filed "$(cat "$LOG")" APP_DOWN "43. APP_DOWN is filed"

# ── 43b. #14981: a SIMULATED app-down must not consult /status at all ──────
# The scope probe short-circuits on SIMULATE_APP_DOWN BEFORE it reads /status,
# because the drill is the one rehearsal for "the app-independent leg still
# asserts the pool when the app is down". During a drill the app IS up, so a
# live watcher makes the labels look trustworthy — the drill would then assert
# only the DR-covered population, while a REAL app-down run (no /status at all)
# asserts the WHOLE pool, and the drill would report silence for an out-of-scope
# stale prefix a real outage files. Deleting that short-circuit is invisible
# unless a TRUSTWORTHY-LOOKING body is supplied here: case 43's stub is `{}`,
# which is untrusted whatever the probe does (round-4 review finding 1).
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export SIMULATE_APP_DOWN=true
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 1 "43b. a simulated app-down run is still RED"
assert_contains "$OUT" "eligibility scope: UNKNOWN (simulate_app_down)" \
  "43b. … the drill never reads /status, so its labels cannot scope the leg"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "43b. … so BOTH tenants stay asserted, exactly as a real app-down run would"

# ── 44. an index read failure is unmeasured, not "no index" ──────────────
# STUB_INDEX_FAIL makes the classification-index get-object fail with a
# non-404 error while the legacy-flat listing succeeds.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_FLAT_LIST='[["backups/teamA/2024/dump.enc","2024-01-01T00:00:00Z"]]'
export STUB_INDEX_FAIL=1
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "44. an unreadable flat index while OFF exits RED (1)"
assert_contains "$OUT" "legacy-flat index read FAILED" "44. the failed index read is surfaced"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "44. unreadable index is unmeasured → no confirmed pause"

# ── 45. a measured-fresh off pool resolves a stale R2_UNLISTABLE, and leaves
#        the WATCHER-owned R2_DOWN untouched (#3147) ─────────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_R2_UNLISTABLE=88
export GH_ISSUE_R2_DOWN=99
run_driver
assert_eq "$RC" 0 "45. recovered storage exits 0"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "45. R2_UNLISTABLE self-heals once the whole pool is measured while OFF"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/99" \
  "45. the watcher-owned R2_DOWN is never cleared by the driver"

# ── 46. SWEEP_NO_COVERAGE self-heals on a degraded/backed_up sweep ────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"degraded","teams_backed_up":1,"graph_totals":{"backed_up":1}}'
export GH_ISSUE_SWEEP_NO_COVERAGE=123
run_driver
assert_eq "$RC" 0 "46. a healthy degraded sweep exits 0"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/123" "46. SWEEP_NO_COVERAGE self-heals on a degraded sweep"

# ── 47. a stale pool while ENABLED also makes the run RED ─────────────────
# #4994: the driver no longer files a per-tenant `[DR] STALE` — the detection is
# the SAME (the pooled POOL_STALE names the tenant), so the run must still be
# RED, and the per-tenant title must provably NOT be filed. A bare `STALE`
# assertion would pass vacuously here ("POOL_STALE" contains "STALE").
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=500)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 1 "47. an enabled run with a stale team exits RED (1)"
assert_filed "$(cat "$LOG")" POOL_STALE "47. the stale pool files the POOLED incident"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] STALE' "47. NO per-tenant [DR] STALE is filed"

# ── 48. enum_failed is the catch-all family → SWEEP_NO_COVERAGE + RED ─────
reset_case
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"enum_failed","error":"boom","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "48. enum_failed exits RED (1)"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "48. enum_failed files SWEEP_NO_COVERAGE"

# ── 49. no_eligible_teams + measured-EMPTY pool → silent ─────────────────
reset_case
export R2_TEAMS=""
export R2_DEFAULT_LIST=""
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_eligible_teams","teams_backed_up":0}'
run_driver
assert_eq "$RC" 0 "49. no_eligible_teams + empty pool exits 0 (pre-beta)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*SWEEP_NO_COVERAGE" "49. no false SWEEP_NO_COVERAGE"

# ── 50. redaction shapes + false-positive guards ─────────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"boom ghp_ABCDEFGH\nIJKLMNOPQRSTUVWXYZ0123456789 dsn=user:SuperSecret123@db.internal:6379 redis://:EmptyUserPw123@db:6379 falkor://user:p/ssw0rd@db:6379 compatible: true patch: 3 author: bob password='\''x sekritTail1'\'' key=\"y sekritTail2\" PGPASSWORD=pgPw9 dbpassword=dbPw9 accessToken=accTok9 passwd=\"unterm sekritTail6 secret='\''unterm sekritTail7"' null)"
run_driver
assert_eq "$RC" 1 "50. a secret-bearing config error exits RED (1)"
for leaked in SuperSecret123 ghp_ABCDEFGH EmptyUserPw123; do
  assert_not_contains "$OUT" "$leaked" "50. '$leaked' is NOT logged"
done
assert_not_contains "$OUT" "ssw0rd" "50. a password containing '/' does not leak its tail"
assert_not_contains "$OUT" "IJKLMNOPQRSTUVWXYZ0123456789" "50. the newline-split token fragment is redacted"
assert_contains "$OUT" "compatible: true" "50. 'compatible:' is not a false positive"
assert_contains "$OUT" "patch: 3" "50. 'patch:' is not a false positive"
assert_contains "$OUT" "author: bob" "50. 'author:' is not a false positive"
# Review R4 (P3): a quoted value containing whitespace must be consumed whole
# (the old rule-5 value class stopped at the first space and left the tail).
assert_not_contains "$OUT" "sekritTail1" "50. a single-quoted value with spaces leaves no tail"
assert_not_contains "$OUT" "sekritTail2" "50. a double-quoted value with spaces leaves no tail"
# Review R5 (P2 regression): an UNTERMINATED quoted value must still redact —
# the balanced-quote value class alone failed the whole rule and leaked.
assert_not_contains "$OUT" "sekritTail6" "50. an unterminated double-quoted value is redacted"
assert_not_contains "$OUT" "sekritTail7" "50. an unterminated single-quoted value is redacted"
# Review R5 (P3 regression): separator-less credential keys must still match
# (the word-segment boundary dropped PGPASSWORD/dbpassword/accessToken).
assert_not_contains "$OUT" "pgPw9" "50. a PGPASSWORD-style key is redacted"
assert_not_contains "$OUT" "dbPw9" "50. a concatenated lowercase key is redacted"
assert_not_contains "$OUT" "accTok9" "50. a camelCase key is redacted"

# ── 51. the success branch backfills the R2 object with its issue_number ─
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
run_driver
assert_eq "$RC" 1 "51. a fresh config incident exits RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" "51. the incident is created"
assert_match "$(cat "$LOG")" "AWS put-object body=\{\"kind\":\"SWEEP_CONFIG_ERROR\",\"issue_number\":[0-9]" "51. the object is rewritten with a real issue number"

# ── 52. a failed listing blocks the R2_UNLISTABLE self-heal (F2) ──────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_R2_UNLISTABLE=88
run_driver
assert_eq "$RC" 1 "52. a backed_up sweep with a failed listing exits RED (1)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "52. R2_UNLISTABLE is NOT closed while the pool is unmeasured"

# ── 53. a failed legacy-flat listing is unmeasured ──────────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_FLAT_LIST='[["backups/teamA/2024/dump.enc","2024-01-01T00:00:00Z"]]'
export STUB_FLAT_FAIL=1
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "53. a failed flat listing while OFF exits RED (1)"
assert_match "$OUT" "legacy-flat listing FAILED" "53. the failed flat listing is surfaced"

# ── 54. an unparseable archive timestamp is unmeasurable → loud ─────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="not-a-timestamp"
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "54. an unparseable archive timestamp while OFF exits RED (1)"
assert_match "$OUT" "unparseable archive timestamp" "54. the unparseable timestamp is surfaced"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "54. an unparseable timestamp is never read as fresh"

# ── 55. a stale watcher AGE alone (running=true) is WATCHER_DOWN ────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 999)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 1 "55. a stale watcher AGE alone exits RED (1)"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*WATCHER_DOWN' "55. running=true but age>30 files WATCHER_DOWN"

# ── 56. lock + no last_sweep + measured-EMPTY pool is the silent branch ─
reset_case
export R2_TEAMS=""
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 0 "56. a lock with a measured-empty pool exits 0"
assert_contains "$OUT" "leaving silent" "56. the measured-empty lock is the silent branch"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*SWEEP_NO_COVERAGE" "56. no incident for a measured-empty lock"

# ── 57. an empty default prefix is measured-empty, not a storage outage ───
# #3659: S3 omits `Contents` on an empty listing, so `sort_by()` raised and the
# CLI exited non-zero — an EMPTY prefix set the GLOBAL R2_LIST_OK=0 and filed a
# platform-wide R2_DOWN while the top-level listing had succeeded. It must be
# a measured result instead: no R2_DOWN / R2_UNLISTABLE, and the honest "prefix
# present but no default archive" branch (which exists for exactly this) is
# reached.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST=""          # prefix exists, zero objects under default/
export R2_FLAT_LIST="[]"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "57. an empty default prefix is a healthy measured pool (exit 0)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*R2_DOWN" "57. an empty prefix files NO R2_DOWN"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*R2_UNLISTABLE" "57. an empty prefix files NO R2_UNLISTABLE"
assert_not_contains "$OUT" "storage is only partially reachable" "57. the pool is not called partially reachable"
assert_contains "$OUT" "team teamA: team prefix present but no default archive" "57. the measured-empty branch is reached"

# ── 58. a failed default call still consumes the legacy-flat leg ──────────
# #3659 defect 2: the old `team_measured=0; continue` bailed out BEFORE
# consuming flat_list, so a pre-#2313 legacy-flat default archive was never
# measured. A genuine per-org default-listing failure must not swallow the
# leg that answered.
reset_case
export R2_TEAMS=$'backups/teamA/'
export STUB_LIST_FAIL_TEAM=1        # the default-archive listing CALL fails
export R2_FLAT_LIST='[["backups/teamA/2024/dump.enc","2024-01-01T00:00:00Z"]]'
export STUB_STATUS_BODY="$(status_body false null null)"
run_driver
assert_eq "$RC" 1 "58. a failed default call with a measured flat leg while OFF exits RED (1)"
assert_contains "$OUT" "pool stale (direct leg)" "58. the legacy-flat archive is measured (direct-leg)"
assert_filed "$(cat "$LOG")" "POOL_STALE" "58. the legacy-flat archive files the POOLED incident"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] STALE' "58. no per-tenant [DR] STALE is filed"
assert_contains "$OUT" "default-archive listing FAILED" "58. the genuine call failure is surfaced"

# ── 59. a genuine listing failure surfaces the CLI stderr ────────────────
# #3659 defect 4: both listings redirected stderr to /dev/null, so the run log
# could not distinguish an empty prefix from an AccessDenied. The failure must
# still be a real R2_UNLISTABLE AND its cause must be visible.
reset_case
export R2_TEAMS=$'backups/teamA/'
export STUB_LIST_FAIL_TEAM=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 1 "59. a genuine failed listing exits RED (1)"
assert_filed "$(cat "$LOG")" R2_UNLISTABLE "59. a genuine call failure is still a real R2_UNLISTABLE"
assert_contains "$OUT" "AccessDenied" "59. the CLI stderr is captured, not discarded"

# ── 60. an empty top-level pool is measured-EMPTY, not "None" ──────────
# #3659: an absent CommonPrefixes renders as JSON `null` (under `--output
# text` it was the literal "None", indistinguishable from a team id).
reset_case
export R2_TEAMS=""              # empty pool → CommonPrefixes absent → JSON null
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
run_driver
assert_eq "$RC" 0 "60. an empty pool (JSON null) is a measured-empty exit 0"
assert_not_contains "$OUT" "team None" "60. no fabricated 'None' team is ever measured"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*SWEEP_NO_COVERAGE" "60. no false coverage incident on an empty pool"
# A team genuinely named "None" must survive the JSON decode (it must not be
# conflated with the null-rendering artifact).
reset_case
export R2_TEAMS=$'backups/None/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 1 "60b. a stale team named 'None' is measured and RED (1)"
assert_contains "$OUT" "team None: newest archive" "60b. the 'None' team is measured, not dropped"

# ── 61. an empty legacy-flat prefix renders as JSON `null`, not `[]` ─────
# botocore returns the literal `null` for an absent Contents; the driver must
# normalize it to the empty list, otherwise it routes into flat classification
# and an index-read error blanks a MEASURED default archive and files a false
# R2_UNLISTABLE.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"   # default leg MEASURED fresh
export R2_FLAT_LIST=""                # empty flat prefix → CLI renders `null`
export STUB_INDEX_FAIL=1              # would fail IF the driver mis-read the null
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "61. a null flat listing with a measured default is healthy (exit 0)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*R2_UNLISTABLE" "61. no false R2_UNLISTABLE from a null flat listing"
assert_not_contains "$OUT" "legacy-flat index read FAILED" "61. the null flat listing never enters flat classification"

# ── 62. an unparseable top-level listing is UNKNOWN, not an empty pool ──
# An exit-0 body the decoder cannot read must not collapse to a measured-empty
# pool (which would suppress every downstream freshness/coverage signal).
reset_case
export R2_TEAMS=$'backups/teamA/'
export STUB_TOP_NOT_JSON=1             # exit-0 body the driver's jq cannot read
export R2_DEFAULT_LIST="$TS_STALE"     # a stale archive that must not be ignored
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 1 "62. an unparseable top-level listing exits RED (1)"
assert_contains "$OUT" "R2 top-level listing UNPARSEABLE" "62. the unparseable listing is surfaced"
assert_filed "$(cat "$LOG")" R2_UNLISTABLE "62. unknown is never read as a measured-empty pool"

# ── 63. the top-level listing stderr is captured, not discarded ──────────
reset_case
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "63. a failed top-level listing exits RED (1)"
assert_contains "$OUT" "AccessDenied" "63. the top-level CLI stderr is captured, not discarded"

# ── 64. #3029: a FAILED open-issue read is not "no incident" — defer, never duplicate ─
# The alerter's dedup authority is the create-once object; the open-issue read
# (the per-run REST list snapshot since #15132; the Search API before) is the
# fallback that decides whether an issue already exists. When the read does not
# run, treating it as empty files a DUPLICATE — so filing is deferred (the
# placeholder object keeps issue_number:null, so the next run's 412 branch
# retries) and the run goes RED rather than silent.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_GH_LIST_FAIL=1
run_driver
assert_eq "$RC" 1 "64. a failed search exits RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "64. a failed search never files a duplicate"
assert_contains "$OUT" "filing DEFERRED" "64. the deferral is loud and explicit"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/SWEEP_CONFIG_ERROR" "64. the dedup object is still created (the next run retries)"

# ── 65. #3029: a non-array ERROR BODY is not an empty result ────────────────
# GitHub answers a rate-limited call with a JSON error object (no issue array)
# and curl exits 0 — the pre-#3029 `.items[0] // empty` read that as "no open
# incident". The list reader requires a JSON array, so a non-array body fails
# closed.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_GH_LIST_BODY='{"message":"API rate limit exceeded"}'
run_driver
assert_eq "$RC" 1 "65. a rate-limit body exits RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "65. a rate-limit body is not read as 'no incident'"
assert_contains "$OUT" "filing DEFERRED" "65. the rate-limit body is treated as a search failure"

# ── 66. #3029: an issue that merely MENTIONS the kind is never adopted ───────
# The live production shape: the platform-scoped query for `[DR] R2_DOWN`
# resolved to #2844 — a bug report ABOUT R2_DOWN (title "bug(dr): R2_DOWN is
# deduped under two different R2 keys…"). Adoption would have closed it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_GH_LIST_BODY='[{"number":2844,"title":"bug(dr): R2_DOWN is deduped under two different R2 keys by the driver and the app watcher"},{"number":2845,"title":"bug(dr): SWEEP_CONFIG_ERROR mentions this kind in prose"}]'
run_driver
assert_eq "$RC" 1 "66. a prose mention does not suppress filing (still RED)"
assert_filed "$(cat "$LOG")" "SWEEP_CONFIG_ERROR" "66. the driver files its OWN issue instead of adopting #2844"
assert_not_match "$(cat "$LOG")" "issues/2844" "66. the unrelated issue is never touched (not closed, not commented)"

# ── 67. #3029: the kind must follow `[DR] ` immediately (boundary) ───────────
# `[DR] SWEEP_CONFIG_ERROR_EXTRA` must not be adopted for kind
# SWEEP_CONFIG_ERROR — a bare startswith would accept it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_GH_LIST_BODY='[{"number":777,"title":"[DR] SWEEP_CONFIG_ERROR_EXTRA — a different kind"},{"number":778,"title":"[DR] SWEEP_CONFIG_ERRORish"}]'
run_driver
assert_filed "$(cat "$LOG")" "SWEEP_CONFIG_ERROR" "67. a kind-prefix collision is not adopted"
assert_not_match "$(cat "$LOG")" "issues/777" "67. the colliding kind's issue is untouched"

# ── 68. #3029: the subject must be the EXACT ` — ` segment ────────────────
# A bare team subject is a literal PREFIX of its per-graph subjects, so
# `[DR] STALE — teamA:g_x` must never satisfy a search for subject teamA —
# adopting it would let teamA's recovery close the custom graph's live issue
# (#2413/#2375 cross-talk).
#
# #4994: the DRIVER no longer files a subject-scoped incident (its one
# tenant-scoped leg is pooled), so this case drives the real `gh_find_open`
# directly instead of riding on a filing — asserting it through a filing that
# no longer happens passes VACUOUSLY (a bare `STALE` grep matches
# `POOL_STALE`). The contract still matters: it is what the watcher's per-org
# `STALE` adoption depends on, and it is the R2-side half of the identity rule
# the Python side enforces in `github_issue.incident_title_matches`. Extracted
# from the SHIPPING script, never a copy, so deleting the check fails here.
reset_case
FIND_EXT="$(mktemp)"
extract_driver_funcs "$FIND_EXT" \
  gh_find_open gh_open_dr_snapshot gh_list_open_dr_issues \
  gh_error_snippet gh_open_failure_note gh_search_failure_detail \
  gh_snapshot_add_issue gh_snapshot_remove_issue \
  redact redact_truncate
run_find() { # kind id open-issues-json — the real gh_find_open + list snapshot, HTTP stubbed
  # NB: the fixture variable must NOT be named `items` — bash scopes dynamically,
  # so a `$items` read inside the stub would resolve to gh_find_open's OWN local
  # `items` (unbound at call time) and raise under `set -u`.
  local kind="$1" id="$2" FIND_ITEMS="$3" cache detail
  cache="$(mktemp)"; rm -f "$cache"
  detail="$(mktemp)"; rm -f "$detail"
  (
    GH_TOKEN=test-token
    REPO=daniel-ospina/tortoise
    GH_SEARCH_FAILED_SENTINEL=__gh_search_failed__
    GH_OPEN_LIST_PAGE_CAP=50
    GH_OPEN_SNAPSHOT_FILE="$cache"
    GH_OPEN_SNAPSHOT_DETAIL="$detail"
    # `_gh_curl` is the driver's ONE GitHub primitive; stub it to serve the
    # fixture as a 200 list page (the driver requires a real 2xx).
    _gh_curl() { local out="$1"; printf '%s' "$FIND_ITEMS" > "$out"; printf '200'; }
    # shellcheck disable=SC1090
    . "$FIND_EXT"
    gh_find_open "$kind" "$id"
  ) 2>/dev/null || true
  rm -f "$cache" "$detail"
}
assert_eq "$(run_find STALE teamA '[{"number":555,"title":"[DR] STALE — teamA:g_x — last backup 3h"}]')" "" \
  "68. a per-graph subject does not satisfy the team subject"
assert_eq "$(run_find STALE teamA '[{"number":555,"title":"[DR] STALE — teamA"}]')" "555" \
  "68. the EXACT team subject IS adopted"
assert_eq "$(run_find STALE teamA '[{"number":555,"title":"[DR] STALE — teamABC — old"}]')" "" \
  "68. a longer subject is not a prefix match"
assert_eq "$(run_find STALE '' '[{"number":556,"title":"[DR] STALE — some prose"}]')" "556" \
  "68. a subject-less incident accepts any ' — prose' tail"
assert_eq "$(run_find STALE '' '[{"number":557,"title":"[DR] STALEISH — x"}]')" "" \
  "68. a longer KIND is not the subject-less incident"
assert_eq "$(run_find POOL_STALE '' '[{"number":42,"title":"[DR] POOL_STALE — 3 team default archive(s) older than 90m"}]')" "42" \
  "68. the pooled incident is adopted by its own subject-less title shape"
# #3402: a tail whose first segment is a PLATFORM SPELLING is a REAL subject's
# title, so the subject-less read must not adopt it — it would close that
# subject's issue. Mirrors `github_issue.incident_title_matches` (pinned by
# tests/test_github_issue.py), and the subject-scoped read still matches it.
assert_eq "$(run_find STALE '' '[{"number":558,"title":"[DR] STALE — global"}]')" "" \
  "68. a subject-less incident does NOT adopt a real subject named global"
assert_eq "$(run_find STALE '' '[{"number":558,"title":"[DR] STALE — _"}]')" "" \
  "68. …nor one named _"
assert_eq "$(run_find STALE '' '[{"number":558,"title":"[DR] STALE — global — last backup 3h"}]')" "" \
  "68. …nor with a prose segment after it"
assert_eq "$(run_find STALE global '[{"number":559,"title":"[DR] STALE — global"}]')" "559" \
  "68. the SUBJECT-scoped read still matches that title exactly"
# #15132: the issues list endpoint returns PULL REQUESTS as issues too — an
# entry carrying `.pull_request` must never be adopted (and later closed).
assert_eq "$(run_find R2_DOWN '' '[{"number":1,"title":"[DR] R2_DOWN","pull_request":{"url":"https://api.github.com/repos/o/r/pulls/1"}},{"number":2,"title":"[DR] R2_DOWN"}]')" "2" \
  "68. a PR object in the issues list is ignored; the real issue is adopted"
assert_eq "$(run_find R2_DOWN '' '[{"number":3,"title":"[DR] R2_DOWN","pull_request":{"url":"https://api.github.com/repos/o/r/pulls/3"}}]')" "" \
  "68. a PR-only title match adopts nothing"
rm -f "$FIND_EXT"

# ── 68b. #15132: ONE REST list snapshot per run for 8 incident kinds ────────
# The pre-fix driver made one /search/issues call per kind — 8 calls in a few
# seconds against the Search API's 30 req/min, so every resolve leg 403'd.
# The snapshot is fetched once (plain REST list, core 5,000/h), read by every
# later lookup — including across command-substitution subshells — and kept
# accurate by create/close mutations.
reset_case
SNAP_EXT="$(mktemp)"
extract_driver_funcs "$SNAP_EXT" \
  gh_find_open gh_open_dr_snapshot gh_list_open_dr_issues \
  gh_error_snippet gh_open_failure_note gh_search_failure_detail \
  gh_snapshot_add_issue gh_snapshot_remove_issue \
  gh_create_issue gh_request gh_close \
  redact redact_truncate
SNAP_DIR="$(mktemp -d)"
SNAP_CACHE="$SNAP_DIR/snapshot.json"
SNAP_DETAIL="$SNAP_DIR/detail"
SNAP_COUNT="$SNAP_DIR/list_calls"
SNAP_PATHS="$SNAP_DIR/list_paths"
SNAP_CREATE_BODY="$SNAP_DIR/created.json"
: > "$SNAP_COUNT"; : > "$SNAP_PATHS"; : > "$SNAP_DETAIL"
SNAP_BODY='[{"number":101,"title":"[DR] SWEEP_CONFIG_ERROR"},{"number":102,"title":"[DR] SWEEP_OFF_STALE — pool stale"},{"number":103,"title":"[DR] SWEEP_NO_COVERAGE"},{"number":104,"title":"[DR] WATCHER_DOWN"},{"number":105,"title":"[DR] APP_DOWN"},{"number":106,"title":"[DR] R2_UNLISTABLE"},{"number":107,"title":"[DR] POOL_STALE — 2 teams"},{"number":108,"title":"[DR] PURGE_FAILED"},{"number":201,"title":"[DR] RECONCILE_FAILED","pull_request":{"url":"https://api.github.com/repos/o/r/pulls/201"}}]'
SNAP_LIST_BODY=""; SNAP_LIST_CODE="200"
snap_run() { # <shell snippet> — snapshot env + a stubbed _gh_curl (list + create)
  (
    set +e
    GH_TOKEN=test-token
    REPO=daniel-ospina/tortoise
    GH_SEARCH_FAILED_SENTINEL=__gh_search_failed__
    GH_OPEN_LIST_PAGE_CAP="${SNAP_PAGE_CAP:-50}"
    GH_OPEN_SNAPSHOT_FILE="$SNAP_CACHE"
    GH_OPEN_SNAPSHOT_DETAIL="$SNAP_DETAIL"
    _gh_curl() {
      local out="$1" method="$2" path="$3"; shift 3
      case "$path" in
        */issues\?*)
          printf 'list\n' >> "$SNAP_COUNT"
          printf '%s\n' "$path" >> "$SNAP_PATHS"
          if [ -n "$SNAP_LIST_BODY" ]; then
            printf '%s' "$SNAP_LIST_BODY" > "$out"
          else
            printf '%s' "$SNAP_BODY" > "$out"
          fi
          printf '%s' "$SNAP_LIST_CODE" ;;
        */issues)
          local d="" a
          while [ $# -gt 0 ]; do
            case "$1" in -d) shift; d="${1:-}" ;; esac
            shift || true
          done
          printf '%s' "$d" > "$SNAP_CREATE_BODY"
          printf '{"number":900}' > "$out"
          printf '201' ;;
        *) printf '{}' > "$out"; printf '200' ;;
      esac
    }
    # shellcheck disable=SC1090
    . "$SNAP_EXT"
    eval "$1"
  )
}
for _k in SWEEP_CONFIG_ERROR SWEEP_OFF_STALE SWEEP_NO_COVERAGE WATCHER_DOWN APP_DOWN R2_UNLISTABLE POOL_STALE PURGE_FAILED; do
  assert_eq "$(snap_run "gh_find_open $_k ''")" "$(case "$_k" in SWEEP_CONFIG_ERROR) echo 101;; SWEEP_OFF_STALE) echo 102;; SWEEP_NO_COVERAGE) echo 103;; WATCHER_DOWN) echo 104;; APP_DOWN) echo 105;; R2_UNLISTABLE) echo 106;; POOL_STALE) echo 107;; PURGE_FAILED) echo 108;; esac)" \
    "15132a. $_k resolves from the per-run open-issue snapshot"
done
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "1" \
  "15132a. 8 consecutive gh_find_open calls make ONE REST list request"
# Assert the ENDPOINT and required parameters, not a literal parameter order:
# adding e.g. `sort=created` to stabilise pagination is a legitimate improvement
# and must not red this test.
SNAP_PATH1="$(cat "$SNAP_PATHS")"
assert_match "$SNAP_PATH1" '^/repos/daniel-ospina/tortoise/issues\?' \
  "15132a. the read uses the REST issues list endpoint"
assert_not_match "$SNAP_PATH1" 'search/issues' \
  "15132a. ... never /search/issues"
assert_contains "$SNAP_PATH1" 'labels=dr' "15132a. ... filtered to the dr:backup label"
assert_contains "$SNAP_PATH1" 'state=open' "15132a. ... to open issues"
assert_match "$SNAP_PATH1" '[?&]page=1(&|$)' "15132a. ... starting at page 1"
assert_eq "$(snap_run "gh_find_open RECONCILE_FAILED ''")" "" \
  "15132a. a PR-only match in the list is ignored"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "1" \
  "15132a. the lookup read the snapshot, issuing no extra list request"
# Filing: a successful CREATE publishes the new open issue into the snapshot,
# so a later lookup in the same run finds it without a refetch.
created="$(snap_run 'gh_create_issue "[DR] RECONCILE_FAILED — created now" "body"')"
assert_eq "$created" "900" "15132a. the CREATE returned the new issue number"
assert_eq "$(snap_run "gh_find_open RECONCILE_FAILED ''")" "900" \
  "15132a. a CREATE updates the snapshot so the new issue is found"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "1" \
  "15132a. ... without a second REST list request"
# Closing: a confirmed close removes the issue from the snapshot (the real
# gh_close drives the stub curl binary in $BIN), so a later lookup cannot adopt
# the issue this run just closed.
snap_close() {
  (
    set +e
    GH_TOKEN=test-token
    REPO=daniel-ospina/tortoise
    GH_SEARCH_FAILED_SENTINEL=__gh_search_failed__
    GH_OPEN_LIST_PAGE_CAP=50
    GH_OPEN_SNAPSHOT_FILE="$SNAP_CACHE"
    GH_OPEN_SNAPSHOT_DETAIL="$SNAP_DETAIL"
    _gh_curl() { local out="$1"; printf '{}' > "$out"; printf '200'; }
    log() { :; }
    fail() { printf 'FAIL %s\n' "$*" >&2; }
    LOUD=0
    # shellcheck disable=SC1090
    . "$SNAP_EXT"
    gh_close 104 "Resolved — test" "" ""
  )
}
snap_close >/dev/null 2>&1 || true
assert_eq "$(snap_run "gh_find_open WATCHER_DOWN ''")" "" \
  "15132a. a confirmed close removes the issue from the snapshot"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "1" \
  "15132a. ... without a refetch after the close"
# Failure shapes STILL fail closed (#3029): the sentinel is returned and the
# failure detail names the HTTP status (403 rate-limit vs 5xx vs transport 000)
# so the operator can tell them apart in the log line.
snap_fail() { # <http-code> <body> -> prints "<sentinel>|<detail>"
  : > "$SNAP_CACHE"
  : > "$SNAP_COUNT"
  SNAP_LIST_CODE="$1"; SNAP_LIST_BODY="$2"
  local got detail
  got="$(snap_run "gh_find_open R2_UNLISTABLE ''")"
  detail="$(snap_run 'gh_search_failure_detail')"
  printf '%s|%s' "$got" "$detail"
}
SNAP_SENTINEL="__gh_search_failed__"
assert_contains "$(snap_fail 403 '{"message":"API rate limit exceeded"}')" "$SNAP_SENTINEL" \
  "15132b. HTTP 403 still returns GH_SEARCH_FAILED_SENTINEL (#3029 fail-closed)"
assert_contains "$(snap_fail 403 '{"message":"API rate limit exceeded"}')" "HTTP 403" \
  "15132b. a 403 failure detail names HTTP 403"
assert_contains "$(snap_fail 403 '{"message":"API rate limit exceeded"}')" "API rate limit exceeded" \
  "15132b. ... and carries the non-secret GitHub error message"
assert_contains "$(snap_fail 500 '{"message":"Server Error"}')" "$SNAP_SENTINEL" \
  "15132b. HTTP 500 still returns the sentinel"
assert_contains "$(snap_fail 500 '{"message":"Server Error"}')" "HTTP 500" \
  "15132b. a 500 failure detail names HTTP 500"
assert_contains "$(snap_fail 200 'not json at all')" "$SNAP_SENTINEL" \
  "15132b. a malformed 200 body still returns the sentinel"
assert_contains "$(snap_fail 200 'not json at all')" "HTTP 200" \
  "15132b. a malformed body detail names the HTTP status"
assert_contains "$(snap_fail 200 'not json at all')" "malformed" \
  "15132b. ... and that the response was malformed"
assert_not_contains "$(snap_fail 403 '{"message":"connect postgres://u:hunter2@db.internal failed, api_key=abc123xyz"}')" "hunter2" \
  "15132b. a credential in an error body is redacted from the failure detail"
assert_not_contains "$(snap_fail 403 '{"message":"connect postgres://u:hunter2@db.internal failed, api_key=abc123xyz"}')" "abc123xyz" \
  "15132b. ... and the key value is redacted too"
assert_contains "$(snap_fail 200 '{"message":"API rate limit exceeded"}')" "$SNAP_SENTINEL" \
  "15132b. a non-array JSON error body (no items array) returns the sentinel"
assert_contains "$(snap_fail 000 '')" "$SNAP_SENTINEL" \
  "15132b. a transport failure (HTTP 000) still returns the sentinel"
assert_contains "$(snap_fail 000 '')" "HTTP 000" \
  "15132b. a transport failure detail names HTTP 000"
# ── 15132c. the page cap, cache-failure and knob-validation fail-closed paths ─
# A full page at the cap must REFUSE (a silent truncation would miss an exact
# match and file a duplicate); a failed fetch must NOT be cached (a cached []
# reads as "no incident" for the rest of the run); a corrupt cache must be
# discarded, not trusted; and an invalid GH_OPEN_LIST_PAGE_CAP must fail closed
# (a non-numeric/0/negative cap made the walk perform zero requests and return
# [] with exit 0 — the #3029 fail-open class).
: > "$SNAP_CACHE"; : > "$SNAP_COUNT"
SNAP_LIST_CODE=403; SNAP_LIST_BODY='{"message":"API rate limit exceeded"}'
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "$SNAP_SENTINEL" \
  "15132c. a failed list fetch returns the sentinel"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "1" \
  "15132c. ... after one list request"
SNAP_LIST_CODE=200; SNAP_LIST_BODY=""
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "108" \
  "15132c. the next lookup RETRIES (the failure was not cached) and adopts"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "2" \
  "15132c. ... issuing a second list request"
printf 'not json at all' > "$SNAP_CACHE"; : > "$SNAP_COUNT"
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "108" \
  "15132c. a corrupt/unreadable cache is discarded and refetched"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "1" \
  "15132c. ... with one list request"
: > "$SNAP_CACHE"; : > "$SNAP_COUNT"
SNAP_PAGE_CAP=1
SNAP_LIST_BODY="$(python3 -c 'import json;print(json.dumps([{"number":2000+i,"title":"[DR] OTHER — filler %d" % i} for i in range(100)]))')"
SNAP_LIST_CODE=200
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "$SNAP_SENTINEL" \
  "15132c. a full page at the page cap fails closed (no truncated snapshot)"
assert_match "$(snap_run 'gh_search_failure_detail')" 'exceeded 1 pages?' \
  "15132c. ... and the detail names the page cap"
: > "$SNAP_CACHE"; : > "$SNAP_COUNT"; SNAP_LIST_BODY=""
SNAP_PAGE_CAP=abc
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "$SNAP_SENTINEL" \
  "15132c. a non-numeric GH_OPEN_LIST_PAGE_CAP fails closed (never a silent empty snapshot)"
assert_contains "$(snap_run 'gh_search_failure_detail')" "GH_OPEN_LIST_PAGE_CAP" \
  "15132c. ... and names the bad knob"
assert_contains "$(snap_run 'gh_search_failure_detail')" "abc" \
  "15132c. ... quoting the offending value"
assert_eq "$(wc -l < "$SNAP_COUNT" | tr -d ' ')" "0" \
  "15132c. ... with zero list requests (no partial walk)"
SNAP_PAGE_CAP=0
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "$SNAP_SENTINEL" \
  "15132c. GH_OPEN_LIST_PAGE_CAP=0 fails closed"
SNAP_PAGE_CAP=-3
assert_eq "$(snap_run "gh_find_open PURGE_FAILED ''")" "$SNAP_SENTINEL" \
  "15132c. a negative GH_OPEN_LIST_PAGE_CAP fails closed"
SNAP_PAGE_CAP=50
SNAP_LIST_BODY=""; SNAP_LIST_CODE="200"
rm -rf "$SNAP_DIR" "$SNAP_EXT"

# ── 69. #3032: unsupported IfNoneMatch + ambiguous HEAD → LOUD, never a blind put
# The Python twin RAISES in this case (`hosted_backup.create_if_not_exists`:
# "a blind-put would weaken the dedup linearization point"); the shell twin must
# not create an object it cannot prove absent — that could overwrite a
# concurrent writer's object and null its issue_number.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_NO_IFNONEMATCH=1
export STUB_HEAD_EXISTS=0
run_driver
assert_eq "$RC" 1 "69. an ambiguous dedup write exits RED (1)"
assert_match "$(cat "$LOG")" "AWS head-object key=ops/alerts/SWEEP_CONFIG_ERROR" "69. the fallback HEAD-checks the object"
assert_contains "$OUT" "refusing a blind put" "69. an unconfirmable object is never blind-put"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "69. nothing is filed on an unverified dedup"

# ── 69b. #3032: a bare `412` in an unrelated error is NOT "already exists" ──
# The pre-review glob `*412*` matched any request-id/byte-count, reporting
# "exists" without ever HEAD-checking. Only the real AWS markers may shortcut.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_PUT_412_SUBSTRING=1
export STUB_HEAD_EXISTS=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
# The alias pre-read (main's #2844 `file_alert`) would otherwise adopt the
# object from the legacy `global.json` spelling and never reach the create-once
# write this case is guarding.
export STUB_GET_ONLY_CANONICAL=1
run_driver
assert_match "$(cat "$LOG")" "AWS head-object key=ops/alerts/SWEEP_CONFIG_ERROR" "69b. an unrelated 412 substring still HEAD-checks"
assert_contains "$OUT" "already tracked by open issue #42" "69b. the existing object is adopted (not a false exists)"

# ── 70. #3032: unsupported IfNoneMatch + EXISTING object → adopt, no duplicate
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_NO_IFNONEMATCH=1
export STUB_HEAD_EXISTS=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_SWEEP_CONFIG_ERROR=42
run_driver
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "70. an existing object is adopted (no duplicate filed)"
assert_contains "$OUT" "already tracked by open issue #42" "70. the open issue is adopted from the object"

# ── 71. #3032: an UNRESOLVED dedup write fails LOUD, never search-only ──────
# Conditional write rejected AND HEAD cannot confirm the object AND the
# unconditional put fails: dedup is unverifiable, so the run must not proceed
# on the fail-open search.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_PUT_FAIL=1
run_driver
assert_eq "$RC" 1 "71. an unresolved dedup write exits RED (1)"
assert_contains "$OUT" "Dedup is unverified" "71. the failure is loud and names the cause"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "71. nothing is filed on an unverified dedup"

# ── 64. a subject-less incident is written ONCE, under the canonical spelling ─
# #2844: the driver's pre-fix spelling was `global.json` while the server-side
# AlertStore writes `_.json`. Two spellings = two create-once points = two issues
# for one condition, and a resolve that deletes only one strands the other.
reset_case
export STUB_R2_DOWN=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
run_driver
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/R2_DOWN/_.json" "64. the canonical (AlertStore) spelling is written"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/R2_DOWN/global.json" "64. the legacy spelling is NOT written (one create-once point)"

# ── 65. a legacy sentinel holding a CLOSED issue does not block re-filing ───
# The other half of #2844: adopting on sight would swallow a recurrence. The
# alias is adopted only while its issue is still OPEN.
reset_case
export STUB_R2_DOWN=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_teams","teams_backed_up":0}'
export STUB_412=0
export STUB_GET_BODY='{"kind":"R2_DOWN","issue_number":91}'
export GH_ISSUE_STATE=closed
run_driver
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/R2_DOWN/_.json" "65. a closed legacy sentinel still lets the incident re-file"

# ── 66. the driver's ownership refusal is pinned (#3127) ────────────────────
# `resolve_global` must self-heal ONLY kinds the driver owns (KIND_OWNERS). The
# refusal had no test: deleting the whole block kept every other assertion
# green, so a regression could quietly restore driver authority over
# watcher/app kinds — the false recovery #3127 exists to prevent. The full
# driver cannot reach this path (every call site is driver-owned BY CONTRACT,
# pinned by test_kind_owner_contract_with_driver), so the real functions are
# extracted and driven directly with stubbed I/O. Extract from the SHIPPING
# script, never a copy, so deleting the block fails this case. #3147 exercises
# the split directly: R2_DOWN is now WATCHER-owned (refused) while the new
# R2_UNLISTABLE is driver-owned (resolved).
reset_case
RESOLVE_EXT="$(mktemp)"
RESOLVE_LOG="$(mktemp)"
sed -n '/^GH_SEARCH_FAILED_SENTINEL=/p; /^kind_owner()/,/^}/p; /^resolve_global()/,/^}/p' "$DRIVER" > "$RESOLVE_EXT"
run_resolve() { # kind — real kind_owner/resolve_global + stubbed log/gh/r2
  local kind="$1"
  : > "$RESOLVE_LOG"
  (
    set +e
    log() { printf 'REFUSE %s\n' "$1" >> "$RESOLVE_LOG"; }
    gh_find_open() { printf 'FIND %s\n' "$*" >> "$RESOLVE_LOG"; printf '55'; }
    gh_close() { printf 'CLOSE %s\n' "$*" >> "$RESOLVE_LOG"; }
    # shellcheck disable=SC1090
    . "$RESOLVE_EXT"
    resolve_global "$kind" "Resolved — test."
  ) >/dev/null 2>&1 || true
  cat "$RESOLVE_LOG"
}
assert_contains "$(run_resolve STALE)" "refusing to close" "66. a watcher-owned kind is refused"
assert_not_contains "$(run_resolve STALE)" "FIND" "66. the refusal never searches for an issue"
assert_not_contains "$(run_resolve STALE)" "CLOSE" "66. the refusal never closes one"
assert_contains "$(run_resolve R2_DOWN)" "refusing to close" "66. R2_DOWN (#3147) is watcher-owned and refused"
assert_not_contains "$(run_resolve R2_DOWN)" "FIND" "66. the R2_DOWN refusal never searches for an issue"
assert_contains "$(run_resolve R2_UNLISTABLE)" "FIND" "66. R2_UNLISTABLE (#3147) is driver-owned and searched"
assert_contains "$(run_resolve R2_UNLISTABLE)" "CLOSE" "66. the driver-owned listing tier closes its incident"
assert_not_contains "$(run_resolve R2_UNLISTABLE)" "refusing to close" "66. the listing tier does not refuse"
assert_contains "$(run_resolve WATCHER_DOWN)" "FIND" "66. a driver-owned kind searches for the incident"
assert_contains "$(run_resolve WATCHER_DOWN)" "CLOSE" "66. a driver-owned kind closes the incident"
assert_not_contains "$(run_resolve WATCHER_DOWN)" "refusing to close" "66. the driver-owned path does not refuse"
rm -f "$RESOLVE_EXT" "$RESOLVE_LOG"

# ── 67. a REAL subject named `global` is not the platform (subject-less) alias
# #2844 round-7 P2, then #3402: `alert_key` must never canonicalize a NON-EMPTY
# subject named `global` to `_.json`, and the two writers must agree on the KEY
# or one condition gets two create-once points (two sentinels, two issues).
# Canonicalization is for the EMPTY id only; `global.json` stays a READ/DELETE
# alias of the EMPTY id. #3402 added the mirror the Python store already has:
# a REAL subject whose name IS a platform spelling writes the ESCAPED key
# (`{name}#subject.json`, `AlertStore.SUBJECT_ESCAPE`) and keeps the platform
# spelling as its own legacy read alias — so `alert_key`/`alert_keys_all` here
# and `_key`/`_keys` there return the SAME set for the same subject. Extracted
# from the SHIPPING script, never a copy, so re-widening either function — or
# letting either language drift — fails here.
reset_case
KEY_EXT="$(mktemp)"
sed -n '/^alert_key()/,/^}/p; /^alert_keys_all()/,/^}/p' "$DRIVER" > "$KEY_EXT"
run_keys() { # fn id — the real alert_key/alert_keys_all from the shipping driver
  (
    # shellcheck disable=SC1090
    . "$KEY_EXT"
    "$1" STALE "$2"
  )
}
assert_eq "$(run_keys alert_key "")" "ops/alerts/STALE/_.json" \
  "67. the EMPTY (platform) id canonicalizes to _.json"
assert_eq "$(run_keys alert_key global)" "ops/alerts/STALE/global#subject.json" \
  "67. a REAL subject named global writes the escaped key, not the platform one"
assert_eq "$(run_keys alert_key _)" "ops/alerts/STALE/_#subject.json" \
  "67. a REAL subject named _ writes the escaped key, not the platform one"
_keys_empty="$(run_keys alert_keys_all "")"
assert_contains "$_keys_empty" "ops/alerts/STALE/_.json" \
  "67. the platform id lists the canonical spelling"
assert_contains "$_keys_empty" "ops/alerts/STALE/global.json" \
  "67. the platform id still lists the legacy global.json alias (read/delete)"
assert_eq "$(printf '%s\n' "$_keys_empty" | wc -l | tr -d ' ')" "2" \
  "67. the platform id has exactly two spellings"
for _reserved in global _; do
  _keys_reserved="$(run_keys alert_keys_all "$_reserved")"
  assert_contains "$_keys_reserved" "ops/alerts/STALE/${_reserved}#subject.json" \
    "67. a real subject '${_reserved}' lists its OWN escaped key (write)"
  assert_contains "$_keys_reserved" "ops/alerts/STALE/${_reserved}.json" \
    "67. a real subject '${_reserved}' still READS the platform spelling (#3402)"
  assert_eq "$(printf '%s\n' "$_keys_reserved" | wc -l | tr -d ' ')" "2" \
    "67. a real subject '${_reserved}' has exactly two spellings, like AlertStore._keys"
done
rm -f "$KEY_EXT"

# ── 67b. the BODY predicate is the SAME in both languages (#3402 review) ────
# `object_owned_by` mirrors `AlertStore._owns_state`: which incident a sentinel
# belongs to is decided by its body, and the two writers must agree or one of
# them adopts/deletes the other's object. The case that bit: an EMPTY `team_id`
# must fall through to `org_id` — Python's `or` is falsy-based, jq's `//` only
# falls through on null/false, so the naive form reads `""` as an answer and the
# same body belongs to the team in the store and to the PLATFORM here.
reset_case
BODY_EXT="$(mktemp)"
sed -n '/^body_subject()/,/^}/p; /^object_owner_state()/,/^}/p' "$DRIVER" > "$BODY_EXT"
run_owned() { # id body -> owned | foreign | unattributable
  (
    # shellcheck disable=SC1090
    . "$BODY_EXT"
    if object_owner_state "$1" "$2"; then
      echo owned
    else
      st=$?
      if [ "$st" = "1" ]; then echo foreign; else echo unattributable; fi
    fi
  )
}
assert_eq "$(run_owned '' '{"kind":"X"}')" "owned" \
  "67b. the platform owns a body-less sentinel"
assert_eq "$(run_owned '' '{"team_id":"","org_id":""}')" "owned" \
  "67b. an EMPTY team_id still names no subject"
assert_eq "$(run_owned '' '{"team_id":"","org_id":"eldato"}')" "foreign" \
  "67b. an empty team_id FALLS THROUGH to org_id (the store does; jq's // does not)"
assert_eq "$(run_owned '' '{"team_id":"_"}')" "foreign" \
  "67b. the platform does not own a reserved subject's sentinel"
assert_eq "$(run_owned global '{"team_id":"global"}')" "owned" \
  "67b. a reserved subject owns the sentinel that names it"
assert_eq "$(run_owned global '{"team_id":"","org_id":"global"}')" "owned" \
  "67b. …including when the value rode org_id beside an empty team_id"
assert_eq "$(run_owned global '{"kind":"X"}')" "foreign" \
  "67b. a reserved subject does not own the platform's body-less sentinel"
assert_eq "$(run_owned _ '{"team_id":"_"}')" "owned" \
  "67b. the same for _"
assert_eq "$(run_owned teamA '{"kind":"X"}')" "owned" \
  "67b. an ordinary subject owns its own spelling outright"
# A body names a subject ONLY when it carries a non-empty STRING (#3402 review):
# a falsy non-null value and a truthy non-string name NOBODY, exactly as
# `AlertStore._owns_state` answers. jq's `//` alone is not that rule — it falls
# through only on null/false, so the naive form read `0`/`[]`/`{}` as an answer.
for _nameless in '0' '[]' '{}' 'true' '["a"]'; do
  _body="{\"team_id\":${_nameless}}"
  assert_eq "$(run_owned '' "$_body")" "owned" \
    "67b. a non-string team_id names nobody, so the platform owns it (${_nameless})"
  assert_eq "$(run_owned global "$_body")" "foreign" \
    "67b. …and a reserved subject does not (${_nameless})"
  assert_eq "$(run_owned '' "{\"team_id\":${_nameless},\"org_id\":\"eldato\"}")" "foreign" \
    "67b. a nameless team_id FALLS THROUGH to org_id, like the store (${_nameless})"
done
assert_eq "$(run_owned '' '')" "unattributable" \
  "67b. an EMPTY body claims nothing — absence is the caller's case, never ownership"
assert_eq "$(run_owned global '')" "unattributable" \
  "67b. …including for a reserved name, so a failed read can never be read as ownership"
# A body that does not PARSE into a JSON object is nobody's either — `_read_json`
# yields `{}` for the same bytes and `_owns_state` answers False, so answering
# "owned" here would let a DELETE take an object it could not attribute.
for _junk in '{}' 'null' '[1,2]' 'not json' '{"kind":"X"'; do
  assert_eq "$(run_owned '' "$_junk")" "unattributable" \
    "67b. an unparseable body claims nothing, for the platform (${_junk})"
  assert_eq "$(run_owned global "$_junk")" "unattributable" \
    "67b. …and for a reserved subject (${_junk})"
done
rm -f "$BODY_EXT"

# ── 68. a dedup no-op RECORDS the recurrence (#3907) ───────────────────────
# The pre-#3907 dedup branches logged "already tracked … — no-op" and returned,
# so an hourly driver on ONE unchanged fault left NO trace on the issue: the
# finding was filed, but the escalation was invisible. Dedupe that hides the
# escalation converts "noisy" into "blind". The recurrence is now recorded as a
# marked comment, and its NUMBER is read from the issue's own prior occurrence
# comments (not from the R2 object, which the server-side AlertStore rewrites).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=open
export STUB_COMMENTS_JSON='[]'
run_driver
assert_eq "$RC" 1 "68. the repeat is still RED (1) — dedupe never silences the run"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "68. the repeat still files NO duplicate issue"
assert_match "$(cat "$LOG")" "GH GET .*/issues/42/comments" "68. the occurrence count is read from the ISSUE"
assert_match "$(cat "$LOG")" "GH POST .*/issues/42/comments .*Recurrence #1" "68. occurrence #1 is recorded on the issue"
assert_match "$(cat "$LOG")" "GH POST .*/issues/42/comments .*dr-occurrence" "68. the comment carries the counting marker"

# ── 69. the recurrence counter ADVANCES from the issue's own comments ───────
# Two marked comments already on #42 → the next record is #3. This pins that
# the number is derived from the durable, visible record, so a re-run (or the
# AlertStore rewriting the shared R2 object) cannot reset it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=open
export STUB_COMMENTS_JSON='[{"body":"🔁 Recurrence #1 <!-- dr-occurrence -->","user":{"login":"github-actions[bot]","type":"Bot"}},{"body":"a human comment","user":{"login":"someone","type":"User"}},{"body":"🔁 Recurrence #2 <!-- dr-occurrence -->","user":{"login":"github-actions[bot]","type":"Bot"}}]'
run_driver
assert_eq "$RC" 1 "69. the repeat is still RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "69. no duplicate issue is filed"
assert_match "$(cat "$LOG")" "GH POST .*/issues/42/comments .*Recurrence #3" "69. the counter advances to #3 (2 prior + this one)"
assert_eq "$(grep -c 'GH POST .*/issues/42/comments' "$LOG" || true)" "1" "69. exactly ONE occurrence comment is posted per run"

# ── 70. a first-time fault still files; a recovered fault still self-heals ──
# The safety property #3907 must NOT break: the very first incident files (and
# is not mislabelled as a recurrence of itself), and a recovered fault still
# closes its incident and deletes its dedup object so the next occurrence is a
# genuinely new incident.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
run_driver
assert_eq "$RC" 1 "70a. a first-time fault exits RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" "70a. a first-time fault still FILES"
assert_not_match "$(cat "$LOG")" "GH POST .*/comments .*Recurrence" "70a. a first-time fault records no recurrence"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_SWEEP_CONFIG_ERROR=42
run_driver
assert_eq "$RC" 0 "70b. a recovered config error exits 0"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/42" "70b. a recovered fault still self-heals (the incident closes)"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/SWEEP_CONFIG_ERROR/_.json" "70b. the dedup object is deleted on resolve"

# ── 71. a FAILED recurrence comment is never fatal and never duplicates ─────
# The recording is additive: the run is already RED (LOUD was set before any
# dedup branch), so a failed comment must not abort the self-heal or the other
# incidents, and must never be replaced by a duplicate issue. The driver also
# must not claim a record it did not write.
# The failure is an HTTP 403 answered by the comments endpoint with curl exit 0
# — the shape a real GitHub returns under a secondary rate limit or a missing
# `issues: write` permission. The pre-fix `gh_comment` reported that as success
# (a bare `curl -sS` exits 0 on 4xx/5xx) and the driver logged a recorded
# recurrence the issue never carried.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=open
export STUB_COMMENTS_JSON='[]'
export STUB_COMMENT_CODE=403
run_driver
assert_eq "$RC" 1 "71. a 403 recurrence comment still exits RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues/42/comments" "71. the comment POST was actually attempted (the 403 path is live)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "71. a failed comment never produces a duplicate issue"
assert_match "$OUT" "recurrence comment on issue #42 FAILED" "71. the driver does not claim a record it did not write"
assert_not_match "$OUT" "recorded recurrence #1" "71. no false 'recorded' claim on a 403 (exit-0) comment"

# ── 72. an OUTSIDER marker cannot inflate the recurrence counter (P2) ──────
# The occurrence marker is NOT secret: the public comments API returns it
# verbatim, so a bare `contains($m)` let ANY account inflate the number by
# posting the marker. One legitimate bot recurrence plus three outsider
# markers (a human and a foreign bot) once published `Recurrence #5` instead of
# #2 — and the recurrence number is the ONE field of #3907 an outsider can
# corrupt. Only the reserved `github-actions[bot]` login may be counted.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_412=1
export STUB_GET_BODY='{"kind":"SWEEP_CONFIG_ERROR","issue_number":42}'
export GH_ISSUE_STATE=open
export STUB_COMMENTS_JSON='[{"body":"🔁 Recurrence #1 <!-- dr-occurrence -->","user":{"login":"github-actions[bot]","type":"Bot"}},{"body":"<!-- dr-occurrence -->","user":{"login":"attacker","type":"User"}},{"body":"<!-- dr-occurrence -->","user":{"login":"attacker","type":"User"}},{"body":"<!-- dr-occurrence -->","user":{"login":"renovate[bot]","type":"Bot"}}]'
run_driver
assert_eq "$RC" 1 "72. the repeat is still RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues/42/comments .*Recurrence #2" "72. an outsider marker does NOT inflate the counter (1 legit → #2)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues/42/comments .*Recurrence #5" "72. the P2 over-count direction is closed (incl. a foreign bot)"

# ── 73. a FAILED open-issue read refuses to file (P1) ────────────────────
# A 403/429 answered with curl exit 0 previously made
# `jq -r '.items[0].number // empty'` yield empty, which read as "no open
# issue" → a DUPLICATE (the #2706 direction) inside the very guard #3907 exists
# for. The primitive requires a real 2xx, and the file path REFUSES on
# __ERR__ ("no incident" and "cannot see incidents" are different facts).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_LIST_CODE=403
run_driver
assert_eq "$RC" 1 "73. a 403 search exits RED (1)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "73. a failed search files NO duplicate"
assert_contains "$OUT" "refusing to file a possible duplicate" "73. the refusal says why"
assert_match "$OUT" 'dedup: the issue search FAILED for SWEEP_CONFIG_ERROR/_.*HTTP 403' \
  "73. the failed read logs the HTTP status on the file_alert line"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/SWEEP_CONFIG_ERROR/_.json" "73. the create-once sentinel is kept for the next run"

# ── 74. the open-issue list PAGES to an exact match beyond page 1 (P1) ─────
# The REST list returns at most 100 issues per page, and the open `dr:backup`
# set can exceed one page: a truncated single-page read misses the exact match
# and files a duplicate. GH_LIST_FILLER makes page 1 a full page of look-alikes
# so the exact subject can only be found on page 2 — reachable only because the
# walk pages until a page carries fewer than 100 raw entries.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=500)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_LIST_FILLER=1
export GH_ISSUE_POOL_STALE=42
export GH_ISSUE_TITLE='[DR] POOL_STALE — 1 team default archive(s) older than 90m'
export GH_ISSUE_STATE=open
export STUB_COMMENTS_JSON='[]'
run_driver
assert_eq "$RC" 1 "74. a page-2 exact match exits RED (1)"
assert_match "$(cat "$LOG")" 'GH GET [^ ]*/issues\?[^ ]*[?&]page=2(&|$)' "74. the list walk reached page 2"
assert_not_match "$(cat "$LOG")" "search/issues" "74. the driver never calls the Search API"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "74. the page-2 exact match files NO duplicate"
assert_match "$(cat "$LOG")" 'AWS put-object body=\{"kind":"POOL_STALE","issue_number":42' "74. the page-2 issue number is adopted (only the walk could see it)"

# ── 74b. #15132: a failed resolve names the HTTP status in the log line ──────
# Operators must tell a 403 rate-limit from a 5xx or a transport 000. The
# failure stays LOUD and the kind stays OPEN (never a guessed close).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_WATCHER_DOWN=77
export STUB_LIST_CODE=403
export STUB_GH_LIST_BODY='{"message":"API rate limit exceeded"}'
run_driver
assert_eq "$RC" 1 "74b. a failed open-issue read reds the resolve leg"
assert_contains "$OUT" "GitHub search failed for WATCHER_DOWN" "74b. resolve reports the failed read"
assert_contains "$OUT" "HTTP 403" "74b. the log line names the HTTP status (403 rate-limit)"
assert_contains "$OUT" "API rate limit exceeded" "74b. the log line carries the non-secret error message"
assert_not_match "$(cat "$LOG")" "search/issues" "74b. no Search API call is made on the resolve path"
assert_not_match "$(cat "$LOG")" "GH PATCH " "74b. the unverifiable target is never closed (no close attempted at all)"

# ── 75. a FAILED issue CREATE files nothing and claims no filing (P2) ─────
# The pre-fix create was a bare curl whose `.number // empty` conflated an HTTP
# failure with "no number": nothing was filed, no line was logged, and
# finish() still printed "an incident was filed — exiting RED".
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false '"REGISTRY_STREAM_KEY not set"' null)"
export STUB_CREATE_CODE=403
run_driver
assert_eq "$RC" 1 "75. a failed create exits RED (1)"
assert_match "$(cat "$LOG")" "GH POST .*/issues \{" "75. the create POST was attempted"
assert_contains "$OUT" "issue CREATE failed" "75. the failed create is logged loudly"
assert_not_contains "$OUT" "an incident was filed" "75. no false claim of a filing that did not happen"
assert_not_match "$(cat "$LOG")" "issue_number\":[0-9]" "75. no issue number is backfilled into the sentinel"

# ── 76. a FAILED close leaves the issue OPEN and KEEPS the sentinel (P2) ──
# The pre-fix close was `curl … >/dev/null 2>&1 || true`: on 403/5xx the issue
# stayed OPEN while the driver believed it resolved AND deleted the R2
# sentinel, so a human saw "unresolved" indefinitely and the next recurrence
# re-adopted a stale issue.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_SWEEP_CONFIG_ERROR=42
export STUB_CLOSE_CODE=403
run_driver
# The merged runbook (docs/ops/registry-backup-dr.md) states the driver's
# `gh_close` "keeps the dedup object and marks the run red" on a non-2xx PATCH —
# PR #3405's contract, asserted by case 29b. The run is therefore RED even
# though the sweep itself was healthy; the issue is NOT silently green.
assert_eq "$RC" 1 "76. a failed close keeps the sentinel AND marks the run RED (runbook/29b)"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/42" "76. the close was attempted"
assert_not_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/SWEEP_CONFIG_ERROR/_.json" "76. the sentinel is KEPT on a failed close"
assert_contains "$OUT" "could NOT close issue #42" "76. the failed close is reported, not swallowed"

# ── 77. #5028: the ride-along skip names the ACTUAL status (lock case) ─────
# The pre-fix else-branch logged "sweep reported already_running (lock held)"
# for ALL THREE skip statuses; driver_timeout and empty_response are not a
# held lock, and that false line sent an investigation after a lock that was
# then falsified (0 of 14 sampled runs reported already_running).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
run_driver
assert_eq "$RC" 0 "77. a fresh held lock is healthy"
assert_contains "$OUT" "sweep skipped (status=already_running)" "77. a held lock names already_running"
assert_not_contains "$OUT" "already_running (lock held)" "77. the false lock-held claim is gone"
assert_not_contains "$OUT" "ride-along OK" "77. already_running still skips the purge/reconcile ride-along"

# ── 78. #5028/#10234: a sweep timeout names the status AND the elapsed time,
#        and a timeout with a HEALTHY completion history is NOT a red ───────
# #10234: this case used to assert RED on ANY timeout. That is the defect: the
# arm's own body said the sweep might still be running, yet the verdict claimed
# a coverage outage. Measured on `main` 2026-11-05: six consecutive hourly runs
# hit the 600s ceiling (rc=28) while `/status` on the NEXT run showed each
# abandoned sweep had COMPLETED (last_sweep_at advanced one hour at a time,
# graph_totals attempted=84/backed_up=4/errors=0) — 127 false recurrences on
# #10234 and a red trunk from at least 08:26Z. The naming #5028 added is kept
# verbatim; only the verdict changes, and only when completion is PROVEN fresh.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "78. a timeout with a fresh last COMPLETED sweep is NOT red"
assert_contains "$OUT" "sweep skipped (status=driver_timeout)" "78. a timeout names driver_timeout"
assert_not_contains "$OUT" "lock held" "78. a timeout is NOT reported as a held lock"
assert_match "$OUT" "curl rc=28, took [0-9]+s" "78. the timeout reports rc 28 and the elapsed seconds"
assert_contains "$OUT" "the driver's own ceiling was hit" "78. the verdict names the driver's patience, not a coverage outage"
assert_contains "$OUT" "this says nothing about whether the pipeline stopped" "78. the verdict does NOT claim the pipeline is fine"
assert_contains "$OUT" "the last COMPLETED sweep was" "78. the verdict carries the completion age it gated on"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "78. no SWEEP_NO_COVERAGE incident is filed"
assert_not_contains "$OUT" "ride-along OK" "78. a timeout still skips the purge/reconcile ride-along"
assert_contains "$OUT" "ride-alongs are SKIPPED for this run" "78. the green line WARNS that erasure/revocation were not attempted"

# ── 78b. #10234: a timeout PLUS a stale last COMPLETED sweep IS red ────────
# The fail-closed half. A budget timeout proves nothing on its own, but no
# completed sweep inside the declared driver-down window IS coverage evidence:
# sweeps have stopped landing. The bound is `DRIVER_DOWN_MIN` (240 default),
# the SAME one the held-lock arm and the direct-R2 leg use — so this fix
# cannot widen the outage blind spot.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_STALE")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78b. a timeout with a stale last COMPLETED sweep stays RED"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "78b. a stale completion files SWEEP_NO_COVERAGE"
assert_contains "$OUT" "the last COMPLETED sweep was" "78b. the red names the completion age"
assert_match "$(cat "$LOG")" 'COMPLETED sweep is [0-9]+m old' "78b. the filed body carries the age, not just a timeout claim"
# #5028 guard, restored (review P2 finding 6): the elapsed seconds must survive
# into the FILED body, not only the log — the incident is what a human reads
# weeks later, when the run's stdout is gone.
assert_match "$(cat "$LOG")" 'after [0-9]+s \(curl exit 28' "78b. the filed body still carries the elapsed seconds (#5028)"
assert_contains "$(cat "$LOG")" 'no sweep has completed within the driver-down window' "78b. the TITLE names the driver-down window, not a bare timeout"

# ── 78c. #10234: a timeout with NO usable completion evidence IS red ───────
# Unknown is not healthy (#2790). With no `last_sweep` at all the driver has no
# completion evidence, and a pool holding team prefixes means this is not the
# chronic pre-beta empty state.
# Review P1 (round 2): the fixture must express an ABSENT stamp. `status_body … ""`
# does NOT — the helper's `${6:-<default>}` substitutes a concrete STALE date, so
# this case silently re-tested 78b's stale branch and the fail-closed `elif` was
# never reached (deleting it left the suite green). Build the body explicitly and
# assert the branch's OWN log line.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78c. a timeout with no usable last_sweep_at stays RED"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "78c. unverifiable completion files SWEEP_NO_COVERAGE"
assert_contains "$OUT" "no usable last_sweep_at" "78c. the fail-closed branch is the one that ran (not the stale-age branch)"
assert_not_contains "$OUT" "the last COMPLETED sweep was" "78c. (control) the stale-age branch did NOT run"
assert_contains "$OUT" "no sweep report was read (status=driver_timeout)" "78c. the exit line names the missing report, not a coverage failure"
# Round 9: the incident TITLE must name the cause the SHAPE had. Phrase occurs only
# in the title, never in the body, so this pins the title specifically.
assert_contains "$(cat "$LOG")" 'sweep timed out and completion cannot be verified' "78c. the TITLE names the budget ceiling for rc=28"

# ── 78c-ii. #10234 review P2 (round 8): a rc=0 completion is NOT "timed out" ──
# The fail-closed arm's incident TITLE said "sweep timed out" even for
# `empty_response`, where curl exited 0 and the exchange completed. A title that
# contradicts its own body is the #5114 class this PR closes, and no case reached
# this branch (78c uses rc=28, 79 uses a fresh stamp).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_RC=0
run_driver
assert_eq "$RC" 1 "78c-ii. an empty body with no completion evidence stays RED"
assert_contains "$OUT" "no usable last_sweep_at" "78c-ii. the fail-closed branch is the one that ran"
assert_not_contains "$(cat "$LOG")" 'sweep timed out' "78c-ii. the incident TITLE does not claim a budget timeout for an rc=0 completion"
assert_contains "$(cat "$LOG")" 'returned no report body' "78c-ii. the title names the real shape"
assert_contains "$OUT" "no sweep report was read (status=empty_response)" "78c-ii. the exit line names the missing report for THIS shape too"

# ── 78d. #10234: the ceiling knob exists and its default exceeds the 600s ──
# The 600s literal WAS the defect: the sweep needs longer than its client was
# willing to wait, so the driver killed a healthy sweep every run. The default
# is derived from the job's own timeout (45 min) minus the driver's other work;
# the knob exists so ops can retune without a code change.
assert_file_match "$DRIVER" 'SWEEP_TIMEOUT_S="\$\{SWEEP_TIMEOUT_S:-1500\}"' "78d. the sweep ceiling is an overridable knob with the documented default"
# Round 13: the SHAPE alone let 1500 -> 200 (below the measured 19-34 min sweep,
# i.e. #10234 itself) ship green. Pin the magnitude against the documented floor.
assert_file_match "$DRIVER" 'SWEEP_TIMEOUT_S:-1[0-9]{3}' "78d. the default is at least four digits (a 200s default would recreate #10234)"
assert_file_match "$DRIVER" 'curl -sS -m "\$SWEEP_TIMEOUT_S"' "78d. the sweep POST uses the knob, not a literal"
# Review P2 finding 2: the pre-fix assertion grepped only lines containing
# `backups/sweep`, but the URL and the ceiling sit on DIFFERENT physical lines of
# one continued command — so it passed against the code it was meant to disprove.
# Assert on the whole file instead.
assert_not_match "$(cat "$DRIVER")" 'curl[^|]*-m 600' "78d. no literal 600s ceiling survives anywhere in the driver"
# #10234 review P2 (round 5): the knob is only reachable because the WORKFLOW
# binds it — Actions passes only what `env:` enumerates (the #3146 lesson this
# same workflow documents). Nothing else asserts that line exists, so a later
# workflow edit could silently disconnect ops' documented variable.
assert_file_match "$SCRIPT_DIR/../workflows/registry-backup-cron.yml" 'SWEEP_TIMEOUT_S: \$\{\{ vars\.SWEEP_TIMEOUT_S \}\}' "78d. the workflow BINDS the knob (Actions passes only what env: enumerates)"
assert_file_match "$SCRIPT_DIR/../workflows/registry-backup-cron.yml" 'timeout-minutes: 45' "78d. the job ceiling is 45 min (the knob's 1800s upper bound fits inside it)"
# #14981 review P2 (round 5): the watcher-staleness bound the runbook now documents
# is reachable only because the WORKFLOW binds it — Actions passes only what `env:`
# enumerates (#3146, #10234: the same lesson the two bindings above record). Without
# that line an operator sets the documented knob during an incident and the driver
# silently reads the default, which is the failure #3146 was filed about.
assert_file_match "$SCRIPT_DIR/../workflows/registry-backup-cron.yml" '^[[:space:]]+BACKUP_WATCHER_STALE_MIN: \$\{\{ vars\.BACKUP_WATCHER_STALE_MIN \}\}' "78d. the workflow BINDS the watcher-staleness knob (#14981)"
# #14981 round-9 review P2: that match is FILE-WIDE, so it also passes when the
# binding is moved into a STEP's `env:` — which the driver does not inherit, i.e.
# exactly the "operator sets the documented knob and the driver silently reads the
# default" failure the pin exists to close (measured: relocating the line into the
# `ensure-aws-cli` step's env: left both assertions green). Anchor to the JOB:
# everything from the `drive:` job key up to its first `steps:`. The witness line
# keeps the scan from passing vacuously when the anchor matches nothing.
WATCHER_ENV_BLOCK="$(awk '/^  drive:[[:space:]]*$/{f=1} f&&/^    steps:[[:space:]]*$/{exit} f' "$SCRIPT_DIR/../workflows/registry-backup-cron.yml")"
assert_contains "$WATCHER_ENV_BLOCK" "SWEEP_TIMEOUT_S: \${{ vars.SWEEP_TIMEOUT_S }}" \
  "78d. … the driver-JOB env: block scan found the job (a vacuous scan cannot pass)"
assert_contains "$WATCHER_ENV_BLOCK" "BACKUP_WATCHER_STALE_MIN: \${{ vars.BACKUP_WATCHER_STALE_MIN }}" \
  "78d. … and the watcher bound sits in the JOB's env:, not a test step's (a step-scoped env: is not inherited)"
# round-5 review P3: the pin above was a bare `grep -qE`, which a COMMENTED-OUT
# binding satisfies — measured: commenting the line out left the pin green while
# YAML env no longer carried it, i.e. the exact defect the pin exists to catch.
# The `^[[:space:]]+` anchor requires a real indented env key, and this second
# assertion names the comment shape so the hole cannot reopen silently.
assert_not_match "$(cat "$SCRIPT_DIR/../workflows/registry-backup-cron.yml")" '^[[:space:]]*#.*BACKUP_WATCHER_STALE_MIN:' "78d. … and that binding is NOT merely commented out (a '#' line satisfies a bare grep)"
# #15957 review P2: the ALERT-PATH window the runbook now documents is the same
# hazard a fourth time — an operator retuning it during an incident (the one
# shape where the fallback is read at all, i.e. an older app publishing no
# window) would set a variable the driver never receives and silently keep 30m.
# Pinned three ways for the reasons the watcher bound above records: the
# indented key (not a comment), and the JOB's env: block (not a step's, which the
# driver does not inherit).
assert_file_match "$SCRIPT_DIR/../workflows/registry-backup-cron.yml" '^[[:space:]]+ALERT_DEFERRED_WINDOW_MIN: \$\{\{ vars\.ALERT_DEFERRED_WINDOW_MIN \}\}' "78d. the workflow BINDS the alert-path window knob (#15957)"
assert_contains "$WATCHER_ENV_BLOCK" "ALERT_DEFERRED_WINDOW_MIN: \${{ vars.ALERT_DEFERRED_WINDOW_MIN }}" \
  "78d. … and it sits in the driver JOB's env:, not a test step's"
assert_not_match "$(cat "$SCRIPT_DIR/../workflows/registry-backup-cron.yml")" '^[[:space:]]*#.*ALERT_DEFERRED_WINDOW_MIN:' "78d. … and that binding is NOT merely commented out"

# ── 78d-ii. #10234 review P2: a non-numeric knob must not go green ─────────
# A bad value reaches `curl -m` and curl rejects the option (rc=2) with NO
# request sent. It is still refused here, and for a reason that survived the
# classifier change: a legible "SWEEP_TIMEOUT_S must be whole seconds" beats a
# confusing transport fault. (Round 20 note: the ORIGINAL justification — "the
# classifier would read rc=2 as an empty body and go green" — is stale, because
# this same PR maps ANY non-28 non-zero rc to `transport_error`, which reds.
# The refusal is right; only the reason changed, and it is no longer load-bearing
# for fail-closedness.)
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export SWEEP_TIMEOUT_S=abc
run_driver
assert_eq "$RC" 1 "78d-ii. a non-numeric SWEEP_TIMEOUT_S is refused RED, not silently green"
assert_contains "$OUT" "SWEEP_TIMEOUT_S must be whole seconds" "78d-ii. the refusal names the variable"

# ── 78d-iii. #10234 review P2 (round 2): 0 and out-of-range are refused ────
# `curl -m 0` means NO CEILING (verified against a black-hole server), so 0
# reinstates the unbounded POST this change exists to remove; and a value above
# the job ceiling gets the driver killed mid-leg, which the workflow comment
# says must not happen.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export SWEEP_TIMEOUT_S=0
run_driver
assert_eq "$RC" 1 "78d-iii. SWEEP_TIMEOUT_S=0 is refused (it means no ceiling to curl)"
assert_contains "$OUT" "between 60 and 1800" "78d-iii. the refusal names the accepted range"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export SWEEP_TIMEOUT_S=3000
run_driver
assert_eq "$RC" 1 "78d-iii. a ceiling above the job budget is refused"
# Round 13: the COMPARISON constants were unpinned — widening 1800 to 2400 (which
# overruns the 45-min job ceiling) or lowering the 60 floor shipped green, while
# the refusal message still promised "between 60 and 1800".
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export SWEEP_TIMEOUT_S=59
run_driver
assert_eq "$RC" 1 "78d-iii. 59s is below the floor and refused"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export SWEEP_TIMEOUT_S=60
run_driver
assert_eq "$RC" 0 "78d-iii. 60s is accepted (the floor boundary)"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export SWEEP_TIMEOUT_S=1800
run_driver
assert_eq "$RC" 0 "78d-iii. 1800s is accepted (the ceiling boundary)"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export SWEEP_TIMEOUT_S=1801
run_driver
assert_eq "$RC" 1 "78d-iii. 1801s is refused (the ceiling boundary)"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export SWEEP_TIMEOUT_S=99999999999999999999
run_driver
assert_eq "$RC" 1 "78d-iii. a value too wide to compare is refused, not passed to curl"
unset SWEEP_TIMEOUT_S

# ── 78g. #10234 review P1 (round 3) / P2 (round 4): a fresh stamp does not prove
#         the pool is servable — but ONLY the unparseable-timestamp cause reds ──
# `last_sweep_at` is written unconditionally at the end of the roll-up, BEFORE the
# outcome is computed, so it proves the roll-up finished, not that the pool is
# servable. Of the three direct-R2 stale causes only "a stale archive" files
# anything, so an UNPARSEABLE archive timestamp would otherwise leave the run
# green. It reds — and FILES POOL_STALE, because a detectable, fileable condition
# is never allowed to be silent.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST='not-a-timestamp'   # newest archive timestamp unparseable
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78g. a fresh stamp over an UNMEASURABLE pool is NOT green"
assert_contains "$OUT" "could not read an archive timestamp" "78g. the red names the pool evidence, not a coverage claim"
# Round 10: the PURE unparseable case has its own POOL_STALE title — pin it, or a
# wrong-shape summary ("0 team default archive(s) older than 90m") passes CI.
assert_file_match "$LOG" 'POOL_STALE — an archive timestamp could not be parsed \(pool age UNMEASURABLE, 1 team\(s\)\)' "78g. the TITLE names the unparseable stamp AND its count, not a zero-count stale claim"
assert_file_match "$LOG" 'this zero is NOT a healthy reading' "78g. the BODY says the zero is not a healthy measurement"
# "Filed" can take two shapes: a create POST, or a dedup adoption of an already
# open POOL_STALE. Both record the condition; silence records nothing. Accept
# either, and fail only on silence.
if grep -qE "GH POST .*/issues .*POOL_STALE" <<<"$(cat "$LOG")" \
   || grep -qF "dedup: POOL_STALE" <<<"$OUT"; then
  ok "78g. the condition is FILED or adopted, never a silent red"
else
  bad "78g. the condition is FILED or adopted, never a silent red (neither a POST nor a dedup adoption)"
fi
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "78g. it does NOT resurrect the false SWEEP_NO_COVERAGE claim"

# ── 78h. #10234 review P2 (round 4): an archive-LESS team does NOT red ──────
# "team prefix present but no default archive" is exactly what a team whose
# DEFAULT graph is legitimately empty looks like while a CUSTOM graph archives —
# this leg is DEFAULT-only by design (#2375), and the driver's own no_teams/no_work
# arm RESOLVES SWEEP_NO_COVERAGE on that reading. Reding it (round 3's guard did)
# would red every timeout run forever for a healthy custom-only team.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST=""                  # prefix present, NO default archive
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "78h. an archive-less (custom-only) team does not red a budget timeout"
assert_not_contains "$OUT" "could not read an archive timestamp" "78h. (control) the unparseable branch did not run"

# ── 78i. #10234 review P2 (round 6): a MIXED pool still names the corrupt stamp ──
# Gating the placeholder bullet on STALE_TEAM_COUNT=0 hid the unparseable cause
# whenever another team was also stale, so an operator fixed the named tenants
# and the incident stayed open with nothing in its body saying why.
reset_case
export R2_TEAMS=$'backups/teamA/	backups/teamZ/'
export R2_DEFAULT_LIST_A="$TS_STALE"       # teamA: stale by age
export R2_DEFAULT_LIST_Z="not-a-timestamp" # teamZ: unparseable
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78i. a mixed pool stays red"
assert_contains "$OUT" "could not read an archive timestamp" "78i. the unparseable cause is not masked by the stale count"
# Round 7: the create POST logs {title, body}, and round 6 added the phrase to
# BOTH — so a single needle matched either half and the case proved nothing.
# Assert one phrase unique to each.
assert_file_match "$LOG" 'AGE UNMEASURABLE, see the log for the specific team' "78i. the FILED body bullet names the corrupt stamp"
assert_file_match "$LOG" 'and an archive timestamp could not be parsed \(1 team\(s\) age UNMEASURABLE\)' "78i. the TITLE covers both causes and COUNTS the unparseable teams"
assert_file_match "$LOG" "teamZ — newest archive timestamp 'not-a-timestamp' could not be parsed" "78i. the BODY names the offending tenant and its value (#4994)"
# Round 20 (fresh-context review): the caveat's NEGATIVE side was unpinned.
# Deleting the `STALE_TEAM_COUNT = 0` half of the POOL_AGE_CAVEAT condition made a
# MIXED pool emit "this zero is NOT a healthy reading" beside a measured 1 in the
# SAME public body — and the whole suite shipped green (589/0). The caveat is true
# only when there is no stale team to count; a mixed pool must not claim a zero.
assert_not_match "$(cat "$LOG")" 'this zero is NOT a healthy reading' "78i. a MIXED pool does not claim the count is a zero"

# ── 78e. #10234 review P1: a TRANSPORT failure is not a budget timeout ─────
# rc=56 (connection reset) was measured in production at 201s and 480s of a
# 600s budget — the driver still had patience left, so folding it into the
# timeout arm's softening would call it a budget artifact it is not, and would
# make the entire sweep-outcome surface go dark on a green run.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=56
run_driver
assert_eq "$RC" 1 "78e. a transport failure stays RED even with a fresh completion"
assert_contains "$OUT" "sweep transport_error" "78e. the shape is named transport_error, not driver_timeout"
assert_not_contains "$OUT" "budget timeout" "78e. a transport fault is NOT called a budget timeout"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "78e. a transport fault files SWEEP_NO_COVERAGE"
assert_match "$(cat "$LOG")" 'curl exit 56' "78e. the filed body names curl's own rc"
# Round 7: deleting the `transport_error` clause from the ride-along guard survived
# the whole suite. A reset connection says NOTHING about whether the server stopped
# the sweep and released its per-org locks, so the skip is load-bearing.
assert_contains "$OUT" "sweep skipped (status=transport_error)" "78e. a transport fault skips the purge/reconcile ride-alongs"
assert_not_contains "$OUT" "ride-along OK" "78e. (control) neither ride-along ran"
# and the terminal line must not make a coverage claim it cannot measure
assert_contains "$OUT" "no sweep report was read (status=transport_error)" "78e. the exit line names the missing report, not a coverage failure"
assert_contains "$(cat "$LOG")" 'the sweep call failed in transport' "78e. the TITLE names the transport fault, not a timeout"
assert_not_contains "$(cat "$LOG")" 'sweep timed out' "78e. (control) no budget claim on a transport fault"

# ── 78f. #10234 review P2: a FUTURE-dated last_sweep_at is unusable, not fresh ──
# A skewed/corrupt ops/state.json makes the age negative, and a negative age is
# never `> DRIVER_DOWN_MIN` — so without a clamp the run reads fresh forever.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
FUTURE_TS="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(hours=6)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$FUTURE_TS")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78f. a future-dated last_sweep_at fails CLOSED, not open"
assert_contains "$OUT" "dated in the FUTURE" "78f. the future stamp is reported as corruption"
# Round 14 note: the 300s grace was pinned only against a +6h stamp, so any grace
# under 6h survived. A +400s stamp must still be corruption.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
NEAR_FUTURE="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=400)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$NEAR_FUTURE")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78f-iii. a stamp 400s in the future is already corruption (the 300s grace is bounded)"
# Round 10: the TITLE of this arm's own incident must name corruption, not a
# timeout (the phrase occurs only in the title).
assert_contains "$(cat "$LOG")" 'last_sweep_at is in the future' "78f. the TITLE names the corrupt stamp"
assert_not_contains "$(cat "$LOG")" 'sweep timed out' "78f. (control) no budget claim on corruption"

# ── 78f-ii. #10234 review P2 (round 2): future stamp + MEASURED-EMPTY pool ──
# Round 1 routed a future stamp into the same `else` as the benign pre-beta
# envelope, so a corrupt ops/state.json went SILENT whenever the pool happened
# to be measured empty — the exact failure the clamp was added for. Corruption
# must red regardless of the pool.
reset_case
export R2_TEAMS=""                    # a measured-EMPTY pool
export R2_DEFAULT_LIST=""
export STUB_STATUS_BODY="$(status_body true null null true 1 "$FUTURE_TS")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78f-ii. a future-dated stamp reds even when the pool is measured empty"
assert_contains "$OUT" "dated in the FUTURE" "78f-ii. the corruption is named, not swallowed as pre-beta"

# ── 78j. #10234 review P2 (round 12): the PRE-BETA envelope must stay silent ──
# A no-report shape with an ABSENT stamp AND a measured-EMPTY pool is the
# documented chronic pre-beta envelope. Nothing tested it, so an edit that made
# it RED (filing SWEEP_NO_COVERAGE every hour for a pre-beta deployment) shipped
# green — the #10234 defect one layer down.
reset_case
export R2_TEAMS=""
export R2_DEFAULT_LIST=""
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "78j. no report + absent stamp + measured-empty pool is the pre-beta envelope, not a red"
assert_contains "$OUT" "chronic pre-beta envelope" "78j. the run names the envelope it used"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "78j. it files nothing"

# ── 78k. #10234 review P3 (round 12): the unparseable COUNT, not a hardcoded 1 ──
# Both existing fixtures have exactly ONE unparseable team, so `1` could be
# hardcoded and the title would then contradict the body's own tenant bullets.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamZ/'
export R2_DEFAULT_LIST_A="not-a-timestamp"
export R2_DEFAULT_LIST_Z="also-not-a-timestamp"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78k. two unparseable teams red"
assert_file_match "$LOG" 'pool age UNMEASURABLE, 2 team\(s\)' "78k. the TITLE counts BOTH unparseable teams"

# ── 78l. #10234 review P2 (round 13): an UNMEASURABLE pool is never "empty" ──
# The `R2_LIST_OK != 1` term of the timeout arm's fail-closed branch was unpinned:
# deleting it made the run log "the pool is measured empty — leaving silent" from
# a listing that never answered — a pool claim the leg did not measure, which is
# the class this PR closes. The sibling held-lock arm has the same condition
# pinned by case 38; this is the mirror.
reset_case
export R2_TEAMS=$'backups/teamA/'
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":null,"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78l. an unmeasurable pool with no completion evidence reds"
assert_not_contains "$OUT" "leaving silent" "78l. it does NOT call the pool measured-empty"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "78l. it files SWEEP_NO_COVERAGE"

# ── 78m. #10234 review P2 (round 14): the arm's bound is DRIVER_DOWN_MIN ────
# The comparison that decides this arm was unpinned: mutating it to STALE_MIN
# (90) left every case green, so a sweep that completed 150 min ago would have
# red a healthy pipeline with a title ("no sweep has completed within the
# driver-down window") its own body contradicts ("150m old (> 90m)").
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_MID")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "78m. a completion 150m old is INSIDE the driver-down window (green)"
assert_contains "$OUT" "the last COMPLETED sweep was 1" "78m. the green line carries the real age"

# ── 78n. #10234 review P2 (round 14): the bound follows the KNOB ───────────
# Same 150m age, but the declared window is 120m: now it IS outside, so the arm
# must red. This pins the linkage — a hardcoded literal would pass 78m and fail here.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_MID")"
export STUB_SWEEP_RC=28
export BACKUP_DRIVER_DOWN_THRESHOLD_MIN=120
run_driver
assert_eq "$RC" 1 "78n. the same age reds when the declared window is narrower (the bound follows the knob)"
assert_contains "$OUT" "> 120m" "78n. the red names the effective bound, not a literal"
unset BACKUP_DRIVER_DOWN_THRESHOLD_MIN

# ── 78o. #10234 review P2 (round 15): a 2-minute-old stamp is USABLE ────────
# The grace was pinned only from above, so its sign could be inverted (+300 ->
# -300): any stamp minutes old would then read as corruption, filing
# "last_sweep_at is in the future" against a healthy pipeline. This pins the
# lower side — a recent stamp must be usable, and the green line must carry it.
# Round 16: stamp it INLINE, here, exactly as 78f does for FUTURE_TS. An earlier
# revision captured the stamp once at suite start while this case runs ~54s in, and
# asserted an EXACT minute — so the case crossed 2m -> 3m at 60s of elapsed suite
# time and red a CORRECT driver on a slightly slower or loaded runner (measured:
# 91s under load). The age's SHAPE is pinned instead of its integer.
reset_case
FRESH_TS="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=2)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$FRESH_TS")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "78o. a 2-minute-old completion stamp is usable, not corruption"
assert_not_contains "$(cat "$LOG")" "in the future" "78o. it does NOT file a future-stamp incident"
assert_match "$OUT" 'the last COMPLETED sweep was [0-9]+m ago' "78o. the green line carries an age (shape, not an exact integer)"

# ── 78p. #10234 review P2 (round 17): the skew grace's TOLERATED band ──────
# Nothing stamped a `last_sweep` in the future but INSIDE the grace, so tightening
# 300s to 30s shipped green — and would then red a healthy driver on ordinary
# app<->runner skew ("dated in the FUTURE ... corrupt state"), the #10234 class one
# layer down. It also printed an impossible age ("was -2m ago") on a green run.
reset_case
AHEAD_TS="$(python3 -c "import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=120)).strftime('%Y-%m-%dT%H:%M:%SZ'))")"
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$AHEAD_TS")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "78p. a stamp 120s AHEAD (inside the grace) is usable, not corruption"
assert_not_contains "$(cat "$LOG")" "in the future" "78p. it does NOT file a future-stamp incident"
assert_not_match "$OUT" 'was -[0-9]+m ago' "78p. the run does NOT publish an impossible negative age"
assert_contains "$OUT" "inside the 300s skew grace" "78p. it names the skew instead"
# the exact second count carries fixture->NOW drift, so pin the SIGN and shape
assert_not_match "$OUT" '-[0-9]+s AHEAD' "78p. the magnitude is never NEGATIVE (a flipped sign would print -120s AHEAD)"
assert_match "$OUT" '[1-9][0-9]*s AHEAD' "78p. the magnitude is a positive count"
assert_contains "$OUT" "0m ago" "78p. the age is clamped to 0m"

# ── 78q. #10234 review P2 (round 18): the published value is SCRUBBED and BOUND ──
# Round 13 added `redact_truncate "$newest" 80` because that value is app-controlled
# and reaches a PUBLIC issue body — but 78i's fixture ("not-a-timestamp", 15 chars,
# no credential shape) is byte-identical before and after redaction, so replacing
# `$(redact_truncate "$newest" 80)` with `${newest}` shipped green (mutation M11).
# A secret-SHAPED, over-long value pins both halves: scrubbed AND truncated.
SECRET_TS="ghp_$(python3 -c 'print("A"*100)')"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$SECRET_TS"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78q. an unparseable secret-shaped timestamp reds"
# the raw 100-char token must NOT be republished
if grep -qF "$SECRET_TS" "$LOG" 2>/dev/null; then bad "78q. the raw secret-shaped value reached the issue body"; else ok "78q. the raw value does not reach the issue body"; fi
assert_file_match "$LOG" 'could not be parsed' "78q. the cause is still reported"

# ── 78r. #10234 review P3 (round 19): BOTH published channels are BOUNDED ──
# 78q pinned the REDACTION of the filed body, not the WIDTH of the `80`, and
# not the Actions log at all. `redact` leaves a non-secret shape intact, so
# raising the width (or dropping the truncation) shipped green while an
# app-controlled LastModified ran unbounded into a PUBLIC body; and the raw
# value reached the Actions log through the sibling `treating pool as stale`
# line whatever the body did. `a@`x50 survives every redact rule (no 20-char
# alnum run, no quotes, no path shape) and is unparseable as a date, so this
# case measures the WIDTH and the CHANNEL, not the scrubber.
LONG_NONSECRET_TS="$(python3 -c 'print("a@"*50)')"   # 100 chars
LONG_TS_PREFIX="${LONG_NONSECRET_TS:0:80}"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$LONG_NONSECRET_TS"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "78r. an over-long unparseable timestamp still reds"
assert_not_contains "$OUT" "$LONG_NONSECRET_TS" "78r. the ACTIONS LOG does not publish the whole value"
# The prefix assertion pins the width from BELOW (it fails if the bound is
# lowered). The not-contains only fails if the value is published WHOLE, so it
# does NOT catch a WIDENED bound — the `[^']{81}` legs below are what do. (Round
# 21: this comment used to claim the not-contains caught a raised bound; measured,
# it did not — a 90- or 99-char prefix still leaves the whole 100-char value
# absent.)
assert_contains "$OUT" "$LONG_TS_PREFIX" "78r. the Actions log keeps the first 80 chars, so the bound is 80 and not merely some bound"
# Round 20 (fresh-context review): the width's UPPER side was not pinned on EITHER
# channel. The fixture is 100 chars, so a bound of 81-99 still satisfied both
# "the whole value is absent" and "the 80-char prefix is present" — measured
# GREEN at 90 and at 99, i.e. the comment above claimed a guarantee the case did
# not have (the class rounds 4-19 kept closing). `[^']{81}` matches 81 chars
# between the quotes, so it fails for ANY bound above 80 and passes exactly at 80.
assert_not_match "$OUT" "unparseable archive timestamp '[^']{81}" "78r. the Actions log's bound is exactly 80 (an 81st char fails this)"
if grep -qF "$LONG_NONSECRET_TS" "$LOG" 2>/dev/null; then bad "78r. the whole value reached the filed body"; else ok "78r. the filed body does not carry the whole value"; fi
# Round 20: the BODY channel was pinned from above only, so narrowing ITS bound
# (redact_truncate "$newest" 80 -> 40) shipped fully green — and an operator
# holding the incident then sees half the diagnostic prefix the commit message
# says is kept. Pin the body's lower side too.
assert_not_match "$(cat "$LOG")" "newest archive timestamp '[^']{81}" "78r. the filed body's bound is exactly 80 (an 81st char fails this)"
if grep -qF "$LONG_TS_PREFIX" "$LOG" 2>/dev/null; then ok "78r. the filed body keeps the first 80 chars of the value"; else bad "78r. the filed body does NOT keep the first 80 chars (its bound is not 80)"; fi
assert_file_match "$LOG" 'could not be parsed' "78r. the cause is still reported in the body"

# ── 79. #5028: an empty sweep body names empty_response, not a lock ────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=0
run_driver
assert_eq "$RC" 0 "79. an empty response with a fresh completion is NOT red"
assert_contains "$OUT" "sweep skipped (status=empty_response)" "79. an empty response names empty_response"
assert_not_contains "$OUT" "lock held" "79. an empty response is NOT reported as a held lock"
# Round 7: on `empty_response` curl COMPLETED (rc=0) — "patience ran out" is a
# cause the leg never observed, and on a green run this line is the only record.
assert_contains "$OUT" "the exchange COMPLETED (curl rc=0) but carried no report body" "79. an empty body names the REAL cause (no report), not a budget expiry"
assert_not_contains "$OUT" "ceiling was hit" "79. (control) no budget claim on a completed exchange"
assert_contains "$OUT" "not a budget artifact" "79. the verdict says the shape is NOT a budget artifact"
assert_contains "$OUT" "ride-alongs are SKIPPED for this run" "79. the green line WARNS that erasure/revocation were not attempted"

# ── 80. #5028: the sweep OUTCOME is never truncated away ───────────────────
# `per_team` (the org census) is serialized BEFORE `last_sweep`, so the old
# 600-char `raw status` blob always cut the outcome off the end. The outcome
# must be on its own untruncated line.
reset_case
BIG_PER_TEAM="$(python3 -c 'import json;print(json.dumps({("org%03d" % i):"ok" for i in range(78)}))')"
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":%s,"last_sweep":{"last_sweep_at":"%s","last_team_count":78},"watcher":{"running":true,"age_minutes":1}}' "$BIG_PER_TEAM" "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "80. a healthy run with a 78-org census exits 0"
assert_contains "$OUT" "sweep outcome: last_sweep=" "80. the sweep outcome is on its own line"
assert_contains "$OUT" "\"last_sweep_at\":\"$TS_RECENT\"" "80. the outcome line carries last_sweep_at"
assert_contains "$OUT" "orgs=78" "80. the outcome line carries the org census count"
RAW_PREVIEW="$(printf '%s' "$STUB_STATUS_BODY" | head -c 600)"
assert_not_contains "$RAW_PREVIEW" "last_sweep" "80. (control) the 600-char raw blob genuinely cuts last_sweep off"

# ── 81. #5028: the outcome names the org census — `unknown`, never blank ───
# The outcome line must report the real count when `per_team` is an object and
# say `unknown` when it is absent or a non-object. A blank `orgs=` reads as
# "0 orgs" at a glance — the same silent-degradation shape the untruncated
# outcome line exists to prevent. BOTH the jq `else "unknown"` and the
# `[ -n … ] ||` guard are pinned (the else catches a non-object; the guard
# catches the empty output of a jq failure).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
# (a) `per_team` absent entirely.
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"last_sweep":{"last_sweep_at":"%s","last_team_count":0},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 0 "81. a run whose /status omits per_team stays healthy"
assert_contains "$OUT" "sweep outcome: last_sweep=" "81. the outcome line is still emitted"
assert_contains "$OUT" "orgs=unknown" "81. an absent per_team reports orgs=unknown"
assert_not_match "$OUT" "orgs=[0-9]" "81. an absent per_team never reports a numeric count"
# (b) `per_team` present but a non-object (schema drift).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":"drifted","last_sweep":{"last_sweep_at":"%s","last_team_count":0},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 0 "81. a run with a non-object per_team stays healthy"
assert_contains "$OUT" "orgs=unknown" "81. a non-object per_team reports orgs=unknown"
# (c) an object `per_team` still reports the real count.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"orgA":"ok","orgB":"ok"},"last_sweep":{"last_sweep_at":"%s","last_team_count":0},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 0 "81. a run with an object per_team stays healthy"
assert_contains "$OUT" "orgs=2" "81. an object per_team reports the real org count"

# ── 82. #4612: a purge timeout is named truthfully, never `HTTP 000000` ─────
# Pre-#4612 the leg ran `-w '%{http_code}' … || echo '000'`: on a `-m` timeout
# curl writes its OWN `000` (no newline) and exits 28, so the second `000`
# concatenated into `000000` — a server-error claim for a client-side give-up —
# and the empty body left `.status` blank because `jq -r '.status // "error"'`
# prints nothing and exits 0 on empty input.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_RC=28
run_driver
assert_eq "$RC" 1 "82. a purge timeout stays RED (1)"
assert_filed "$(cat "$LOG")" PURGE_FAILED "82. a purge timeout files PURGE_FAILED"
assert_contains "$OUT" "HTTP 000 curl_rc=28 shape=driver_timeout" "82. the timeout names 000 + curl rc 28 + the shape"
assert_contains "$OUT" "status=driver_timeout" "82. the blank-status defect is closed (the shape is named)"
assert_not_contains "$OUT" "000000" "82. the concatenated code is gone from the log"
assert_not_contains "$(cat "$LOG")" "000000" "82. and from the filed body (the durable surface)"
assert_match "$OUT" "purge ride-along FAILED .*took [0-9]+s" "82. the elapsed seconds are reported on the PURGE leg (not the sweep's)"

# ── 83. #4612: a reconcile timeout is named truthfully too ──────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_RC=28
run_driver
assert_eq "$RC" 1 "83. a reconcile timeout stays RED (1)"
assert_filed "$(cat "$LOG")" RECONCILE_FAILED "83. a reconcile timeout files RECONCILE_FAILED"
assert_contains "$OUT" "HTTP 000 curl_rc=28 shape=driver_timeout" "83. the reconcile timeout is named truthfully"
assert_not_contains "$OUT" "000000" "83. no concatenated code"
assert_not_contains "$(cat "$LOG")" "000000" "83. and none in the filed body"

# ── 84. #4612: BOTH legs failing files BOTH incidents ───────────────────────
# The terminal arms are sequential `if`s, so purge's `exit 1` would pre-empt a
# reconcile failure if filing happened there. Filing is inline at detection.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_CODE=500
export STUB_RECONCILE_CODE=500
run_driver
assert_eq "$RC" 1 "84. both legs failing stays RED (1)"
assert_filed "$(cat "$LOG")" PURGE_FAILED "84. purge files"
assert_filed "$(cat "$LOG")" RECONCILE_FAILED "84. reconcile ALSO files (not pre-empted by the first exit arm)"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/PURGE_FAILED/_.json" "84. the purge dedup object exists"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/RECONCILE_FAILED/_.json" "84. the reconcile dedup object exists"

# ── 85. #4612: a completed purge RESOLVES its open incident ─────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_BODY='{"status":"ok","teams_purged":0}'
export GH_ISSUE_PURGE_FAILED=77
run_driver
assert_eq "$RC" 0 "85. a healthy ride-along stays green"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/77" "85. the open PURGE_FAILED incident is closed"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/PURGE_FAILED/_.json" "85. and its dedup object is deleted (delete-to-resolve)"

# ── 86. #4612: `already_running` is not erasure evidence ────────────────────
# A purge that queued behind a held lock proves NOTHING about erasure, so it
# neither files nor resolves — the strongest-evidence gate (#3127).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_BODY='{"status":"already_running","purged":[]}'
export GH_ISSUE_PURGE_FAILED=77
run_driver
assert_eq "$RC" 0 "86. already_running is not a failure"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/77" "86. already_running does NOT resolve PURGE_FAILED"
assert_contains "$OUT" "leaving PURGE_FAILED unchanged" "86. and the reason is logged (not silent)"

# ── 87. #4612: a 2xx reconcile resolves its open incident ───────────────────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_RECONCILE_FAILED=88
run_driver
assert_eq "$RC" 0 "87. a healthy reconcile stays green"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "87. the open RECONCILE_FAILED incident is closed"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/RECONCILE_FAILED/_.json" "87. and its dedup object is deleted"

# ── 88. #4612: a SKIPPED ride-along files and resolves nothing ──────────────
# A skip gathers no leg evidence, so nothing may be filed OR closed.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
export GH_ISSUE_PURGE_FAILED=77
export GH_ISSUE_RECONCILE_FAILED=88
run_driver
assert_eq "$RC" 0 "88. a fresh held lock is healthy"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "88. a skip creates no issue at all"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/PURGE_FAILED" "88. a skip writes no PURGE_FAILED dedup object"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/RECONCILE_FAILED" "88. a skip writes no RECONCILE_FAILED dedup object"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/77" "88. a skip does not resolve PURGE_FAILED"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "88. a skip does not resolve RECONCILE_FAILED"
assert_contains "$OUT" "leaving PURGE_FAILED/RECONCILE_FAILED unchanged" "88. the skip states that it gathered no evidence"

# ── 89. #4612: the ride-along curl-outcome vocabulary is declared ONCE ──────
# leg_shape is the single declaration for the TWO RIDE-ALONG legs, so purge and
# reconcile cannot drift into private tokens. Asserted by BEHAVIOUR — the
# function is EXTRACTED from the shipping script and CALLED — because the source
# contains these tokens in prose too, so a whole-file grep cannot discriminate an
# inverted implementation.
LEG_EXT="$(mktemp)"
sed -n '/^leg_shape()/,/^}/p' "$DRIVER" > "$LEG_EXT"
run_leg_shape() { # <curl_rc> <body> — the real leg_shape from the shipping driver
  (
    # shellcheck disable=SC1090
    . "$LEG_EXT"
    leg_shape "$1" "$2"
  )
}
assert_eq "$(run_leg_shape 28 'x')" "driver_timeout" "89. rc 28 (the caller's own -m ceiling) is driver_timeout"
assert_eq "$(run_leg_shape 7 '')" "transport_error" "89. any other non-zero rc is transport_error"
assert_eq "$(run_leg_shape 0 '')" "empty_response" "89. rc 0 with no body is empty_response"
assert_eq "$(run_leg_shape 0 '{}')" "http" "89. rc 0 with a body is http (the code is then meaningful)"
rm -f "$LEG_EXT"
assert_file_match "$SCRIPT_DIR/registry-cron.sh" 'RIDE_SHAPE="\$\(leg_shape' "89. the ride-along request derives its shape from the shared vocabulary"

# ── 90. #4612: the observed 504 is named, not read as an outage ─────────────
# The production failure the reporter logged is a 504 answered WITH a body —
# curl rc 0, shape=http — so neither the shape `case` nor a transport check can
# name it. The filed body must say it is an over-budget answer from a control
# plane that is answering, NOT a general outage, and that erasure is UNVERIFIED.
# (The app's own wait-bound refusal (#4412) is this shape; #4939 exempted
# `/v1/internal/` from it, so the driver names the shape rather than assuming
# which layer emitted it.) Pinned on the create POST (the durable surface).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_CODE=504
export STUB_PURGE_BODY='{"detail":"The server'"'"'s wait budget for this request was exceeded before a response was ready. The work may still complete on the server."}'
run_driver
assert_eq "$RC" 1 "90. a wait-bound purge 504 stays RED (1)"
assert_filed "$(cat "$LOG")" PURGE_FAILED "90. the 504 files PURGE_FAILED (it has an owner)"
assert_contains "$OUT" "HTTP 504" "90. the log names the 504"
assert_match "$(cat "$LOG")" "not a general control-plane outage" "90. the filed body separates it from a general outage"
assert_match "$(cat "$LOG")" "gateway timeout" "90. and names it a gateway timeout, not a transport failure"
assert_match "$(cat "$LOG")" "erasure is UNVERIFIED" "90. and states erasure is UNVERIFIED, not disproven"
assert_match "$(cat "$LOG")" "wait-bound refusal" "90. and cites the server-side shape (#4412) without over-attributing it"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_CODE=504
run_driver
assert_eq "$RC" 1 "90. a wait-bound reconcile 504 stays RED (1)"
assert_filed "$(cat "$LOG")" RECONCILE_FAILED "90. the reconcile 504 files RECONCILE_FAILED"
assert_match "$(cat "$LOG")" "not a general control-plane outage" "90. the reconcile body carries the same distinction"

# ── 91. #4612 review P1: a 2xx received before a transport failure is NOT success
# curl writes its OWN `%{http_code}` even when `-m` then kills the transfer, so a
# leg can report rc 28 WITH code 200 (headers arrived, body stalled). Resolving on
# the code alone would close a live incident on a TRANSPORT failure; the gate must
# also require the exchange to have COMPLETED.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_CODE=200
export STUB_RECONCILE_RC=28
run_driver
assert_eq "$RC" 1 "91. a reconcile that timed out after 200 headers stays RED (1)"
assert_filed "$(cat "$LOG")" RECONCILE_FAILED "91. it files RECONCILE_FAILED"

# Same shape with an open incident: it must be filed against, never resolved.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_CODE=200
export STUB_RECONCILE_RC=28
export GH_ISSUE_RECONCILE_FAILED=88
run_driver
assert_eq "$RC" 1 "91. the seeded-incident reconcile is still RED (1)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/88" "91. it does NOT resolve the open RECONCILE_FAILED incident"

# The purge leg's gate already requires a body-derived status, so the same
# transport shape cannot read as success there either — pinned for symmetry.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_CODE=200
export STUB_PURGE_RC=28
export GH_ISSUE_PURGE_FAILED=77
run_driver
assert_eq "$RC" 1 "91. a purge that timed out after 200 headers stays RED (1)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/77" "91. it does NOT resolve the open PURGE_FAILED incident"

# ── 92. #4612 review P2: empty_response ≠ transport_error in the filed body ──
# `leg_shape` separates them because they are DIFFERENT facts: empty_response is
# rc 0 (the exchange COMPLETED, a status code came back, only the body is
# missing), transport_error is a non-zero rc (no response at all). The filed body
# must not tell the reader "never reached a response" for the former.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_RC=0
export STUB_PURGE_CODE=200
run_driver
assert_eq "$RC" 1 "92. an empty purge body is RED (1)"
assert_match "$(cat "$LOG")" "answered HTTP 200 without a response body" "92. empty_response is named as a completed exchange with no body"
assert_not_match "$(cat "$LOG")" "never reached a response" "92. and is NOT described as a request that never reached a response"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_RC=7
run_driver
assert_eq "$RC" 1 "92. a transport_error purge is RED (1)"
assert_contains "$(cat "$LOG")" "never reached a response (curl exit 7)" "92. transport_error names the curl exit"
# ── 93. #3944: an ABSENT analytics block leaves the incident unchanged ─────
# `unknown` is NOT `stale`. An older app during a rolling deploy carries no
# `.analytics` block; filing on that would manufacture an outage, and resolving
# on it would erase a real one. This is also the control for every case above:
# their status bodies carry no analytics block, so none of them gained a
# GitHub call from the #3944 check.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(status_body true null null)"
run_driver
assert_eq "$RC" 0 "93. a status body with no analytics block stays healthy"
assert_not_match "$(cat "$LOG")" "GH (POST|PATCH) .*/issues(/[0-9]+)? .*ANALYTICS_SINK_DEGRADED" \
  "93. an absent analytics block files/resolves nothing"
assert_contains "$OUT" "analytics heartbeat unknown/unconfigured" \
  "93. the absence is logged as unknown, not stale"

# ── 94. #3944: a STALE heartbeat files the absence incident ─────────────────
# age_s (1800) exceeds the app's own Period+Grace threshold (900): no write has
# been DELIVERED for three canary periods. This is the D5b absence half — the
# shape the #3820 transition alert cannot see, because there is no write.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body true true true 1800 10000)"
run_driver
assert_eq "$RC" 1 "94. a silent sink reds the run"
assert_filed "$(cat "$LOG")" "ANALYTICS_SINK_DEGRADED" \
  "94. a stale heartbeat files ANALYTICS_SINK_DEGRADED"
assert_contains "$OUT" "analytics sink silent (age=1800s" \
  "94. the log names the age and the threshold"
assert_contains "$OUT" "attempts=40" "94. the log carries the canary attempt count"

# ── 95. #3944: a FRESH heartbeat resolves the incident ─────────────────────
# The driver's self-heal is the backstop the app's in-process gate cannot be:
# the app's resolve flag can be CLEAN while an incident is open, and it only
# revisits that on a delivered write. `unknown`/unmeasurable must NOT resolve.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true 120 10000)"
run_driver
assert_eq "$RC" 0 "95. a fresh heartbeat stays green"
assert_contains "$(cat "$LOG")" \
  "GH PATCH https://api.github.com/repos/daniel-ospina/tortoise/issues/321" \
  "95. a fresh heartbeat self-heals the open incident"

# ── 96. #3944: cold start is NOT an incident ────────────────────────────────
# No delivered write YET (age_s null) but the process is 5 s old: the canary has
# not had its first period. A fabricated boot seed would hide this state; the
# uptime comparison is what keeps a deploy from paging.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body true true true null 5)"
run_driver
assert_eq "$RC" 0 "96. a cold-started app stays green"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*ANALYTICS_SINK_DEGRADED" \
  "96. a cold start files nothing"

# ── 97. #3944: the EMITTER NEVER RAN (age null, uptime past threshold) ──────
# The other absence shape: the canary never delivered anything since boot and
# the process is old. `unknown` age is not freshness here — uptime supplies the
# disambiguation.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body true true true null 10000)"
run_driver
assert_eq "$RC" 1 "97. no delivery since boot past the threshold reds the run"
assert_filed "$(cat "$LOG")" "ANALYTICS_SINK_DEGRADED" \
  "97. the emitter-never-ran arm files ANALYTICS_SINK_DEGRADED"

# ── 98. #3944: an UNCONFIGURED deployment never fires ───────────────────────
# selfhost/dev: the local JSONL IS the intended sink. Even with an arbitrary
# age, `intended` false must keep the kind untouched — the #3820 D5a principle
# that a sink which was never configured is not a degradation.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body true false false 99999 99999)"
run_driver
assert_eq "$RC" 0 "98. an unconfigured deployment stays green"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*ANALYTICS_SINK_DEGRADED" \
  "98. an unconfigured deployment files nothing"

# ── 99. #3944: the HALF-CONFIGURED shape (#3677) DOES fire ──────────────────
# URL set, key resolving to "": `configured` false but `intended` true. This is
# the shape that created #3820, and the reason the absence gate is `intended`.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body true true false 1800 10000)"
run_driver
assert_eq "$RC" 1 "99. a half-configured sink reds the run"
assert_filed "$(cat "$LOG")" "ANALYTICS_SINK_DEGRADED" \
  "99. a half-configured deployment files ANALYTICS_SINK_DEGRADED"

# ── 100. #3944 x #3820 D5a: a stale heartbeat fires with the sweep OFF ───────
# The D5a decision: the sink alert must NOT ride BACKUP_SWEEP_ENABLED. The
# deliberate-pause path (enabled=false, fresh pool) exits silently; the #3944
# check runs BEFORE that gate, so a disabled sweep cannot hide a dead sink.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body false true true 1800 10000)"
run_driver
assert_eq "$RC" 1 "100. a stale heartbeat reds a deliberately-paused sweep"
assert_filed "$(cat "$LOG")" "ANALYTICS_SINK_DEGRADED" \
  "100. the sink check is NOT gated on BACKUP_SWEEP_ENABLED (D5a)"
assert_contains "$OUT" "backups deliberately disabled" \
  "100. the sweep-side deliberate pause still took its own path"

# ── 101. #3944: a cold start must NOT RESOLVE an open incident ───────────────
# The bug-scan P1 shape: `intended` true, no delivered write yet, uptime under
# the threshold. Not stale (nothing to file) — but also NOT fresh, so it must
# not CLOSE an open incident either: resolving here deletes the R2 dedup object
# with zero evidence of a delivered write, and a crash-looping deploy (which
# never reaches its first write) would re-resolve it every hourly run, keeping
# the absence alarm permanently silent on exactly the failure it exists for.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true null 5)"
run_driver
assert_eq "$RC" 0 "101. a cold start with an open incident stays green"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "101. a cold start does NOT resolve the open incident (no delivered write yet)"
assert_contains "$OUT" "analytics heartbeat not established" \
  "101. the log says the heartbeat is not established"

# ── 102. #3944: an UNMEASURABLE block must NOT RESOLVE an open incident ──────
# `intended` true and a threshold present, but neither age_s nor uptime_s is a
# number (a malformed / partial /status). Acceptance criterion 6 — an absent or
# malformed block never files AND never resolves. `unknown` is not freshness,
# and a garbage numeric operand must not be read as `<= threshold` either.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"'"$TS_RECENT"'","last_team_count":0},"watcher":{"running":true,"age_minutes":1},"analytics":{"intended":true,"configured":true,"silent_threshold_s":900}}'
run_driver
assert_eq "$RC" 0 "102. an unmeasurable heartbeat stays green"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "102. an unmeasurable block does NOT resolve the open incident"
assert_contains "$OUT" "analytics heartbeat not established" \
  "102. the log reports the record as unestablished, not fresh"

# ── 103. #3944: an exponent-notation age is NOT a measurement ───────────────
# R2 (bug-scan P3): `${x%.*}` truncates, and jq prints 1.2e16 as `1.2E+16` —
# whose integer part truncates to `1` and would compare UNDER any threshold,
# RESOLVING an open incident on a grossly stale age. The operand shape is now
# validated, so this reads as unmeasurable-for-age and changes NOTHING — R4
# removed the fall-through to the uptime arm, which would FILE on a healthy
# sink whose delivery is merely un-measurable.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true 1.2e16 10000)"
run_driver
assert_eq "$RC" 0 "103. an exponent-notation age changes nothing"
# R4: a PRESENT but unmeasurable age must not fall through to the uptime arm —
# a present age proves a delivery happened, so the arm's premise ("no delivery
# since boot") is false, and a pre-clamp app could publish a negative age (a
# false FILE on a healthy sink). Unmeasurable changes nothing at all.
assert_not_match "$OUT" "analytics sink silent" \
  "103. an uncomparable age is not read as stale (no FILE decision)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "103. a truncated non-decimal age NEVER resolves the open incident"
assert_contains "$OUT" "leaving ANALYTICS_SINK_DEGRADED unchanged" \
  "103. an unmeasurable age leaves the kind untouched"

# ── 104. #3944: an ALL-DIGIT age that overflows bash int64 must not resolve ──
# R3 P1: `[ -gt ]` compares in signed 64-bit, so a longer all-digit operand
# ERRORS (rc=2). With a single `if ... else FRESH`, that error read as
# freshness and RESOLVED the open incident — the same fail-open class as case
# 92, via a different operand. The guard now bounds the digit count and the
# decision requires the comparison to have SUCCEEDED.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true 12000000000000000000000000 10000)"
run_driver
assert_eq "$RC" 0 "104. an int64-overflowing age changes nothing"
assert_not_match "$OUT" "analytics sink silent" \
  "104. an uncomparable magnitude is not read as stale (no FILE decision)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "104. an int64-overflowing age NEVER resolves the open incident"

# ── 105. #3944: the boundary is strict (age == threshold is HEALTHY) ─────────
# The resolve is destructive (it closes the issue and deletes the dedup
# object), so the boundary that decides incident-vs-healthy is pinned: the
# comparison is `>`, not `>=`, and an age of exactly the threshold resolves.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true 900 10000 "" 900)"
run_driver
assert_eq "$RC" 0 "105. age == threshold is treated as healthy"
assert_contains "$(cat "$LOG")" \
  "GH PATCH https://api.github.com/repos/daniel-ospina/tortoise/issues/321" \
  "105. age == threshold self-heals (strict >, not >=)"

# ── 106. #3944: a NEGATIVE age must not be read as "no delivery since boot" ──
# R4 P3: a negative age is shape-rejected, and admitting it into the uptime arm
# FILED a false incident on a demonstrably healthy sink (age_s is only non-null
# when a write was DELIVERED, so a negative value means the delivery is at or
# after the snapshot). A PRESENT-but-unmeasurable age now changes nothing; only
# a genuinely ABSENT one may take the uptime arm.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true -0 10000)"
run_driver
assert_eq "$RC" 0 "106. a negative age does not red the run"
assert_not_match "$OUT" "analytics sink silent" \
  "106. a negative age must NOT file a false incident on a healthy sink"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "106. a negative age leaves an open incident untouched"

# ── 107. #3944: the threshold comes from the BODY, not a hardcoded 900 ──────
# The whole point of publishing `silent_threshold_s` is that bash never
# re-types the period. The app derives it where the period lives (`3 x period`),
# so a change to the period must move the driver's verdict. A body threshold of
# 60 with an age of 120 files; a hardcoded 900 in the driver would not.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_STATUS_BODY="$(analytics_status_body true true true 120 10000 60)"
run_driver
assert_eq "$RC" 1 "107. a non-default threshold from the body reds the run"
assert_filed "$(cat "$LOG")" "ANALYTICS_SINK_DEGRADED" \
  "107. the driver uses the body's silent_threshold_s (not a hardcoded 900)"

# ── 108. #3944: the 18-DIGIT bound is load-bearing in the int64-FITTING band ──
# Case 93 does NOT pin the digit bound, and this is why. Its 26-digit operand
# makes `[ -gt ]` itself ERROR (rc=2), so 93 stays unmeasurable even with the
# bound gone — `[ "${#ANALYTICS_AGE_INT}" -le 18 ]` can be deleted and 93 stays
# green. But a 19-digit operand that still FITS signed 64-bit (1e18 < 9.2e18)
# compares SUCCESSFULLY, so without the bound it reads as a grossly stale sink
# and FILES. The bound is what keeps an over-long magnitude unmeasurable. No
# producer can emit one (the app clamps `age_s` to [0, 1e16)), so this pins the
# defensive contract against a non-compliant /status — the same class as 92/104.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY='[{"number":321,"title":"[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered"}]'
export STUB_STATUS_BODY="$(analytics_status_body true true true 1000000000000000000 10000)"
run_driver
assert_eq "$RC" 0 "108. a 19-digit int64-fitting age changes nothing"
assert_not_match "$OUT" "analytics sink silent" \
  "108. the 18-digit bound keeps an over-long magnitude unmeasurable (no FILE)"
# NB: no separate 'files nothing' assertion in ANY case whose fixture holds
# an OPEN #321 (84, 92, 93, 94, 95, 97): `file_alert` adopts it and creates
# nothing, so a `GH POST .../issues ` regex can never match and would pass
# even on a mutant that decides SILENT — false assurance. The decision is
# pinned instead by RC + the no-'sink silent' assertion (+ the PATCH/unchanged
# clause). Cases 85 and 87 KEEP the line: they set no search fixture, so a
# wrong file would genuinely POST there and the line can fail.
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "108. an over-long magnitude never resolves the open incident"

# ── 109. #4994: ONE pooled incident for N stale tenants ────────────────────
# The acceptance of #4994: one systemic pool fault must produce ONE issue
# naming the N tenants, not N issues. Pre-fix the driver filed one
# `[DR] STALE — <org>` per tenant from inside its freshness loop, so a fault
# affecting 3 tenants opened 3 issues (measured: 51 issues/day, one per
# tenant). The per-tenant residual stays with the WATCHER's own STALE, which
# can resolve per ORG; the driver has no per-org probe, so a per-tenant
# incident filed here could never close.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/\tbackups/teamC/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":3}'
run_driver
assert_eq "$RC" 1 "109. a 3-team stale pool exits RED (1)"
assert_eq "$(grep -cE 'GH POST .*/issues \{' "$LOG" || true)" "1" \
  "109. exactly ONE issue is created for the 3 stale teams"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 3 team' \
  "109. the pooled title carries the tenant COUNT"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*teamA — newest archive' \
  "109. the pooled body names every tenant (teamA)"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*teamB — newest archive' \
  "109. the pooled body names every tenant (teamB)"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*teamC — newest archive' \
  "109. the pooled body names every tenant (teamC)"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] STALE' \
  "109. NO per-tenant [DR] STALE is filed for any of the 3 teams"
assert_match "$(cat "$LOG")" "AWS put-object key=ops/alerts/POOL_STALE/_.json" \
  "109. the pooled incident uses the subject-less canonical key (one create-once point)"

# ── 110. #4994: the pooled incident clears only on N CONSECUTIVE fresh runs ─
# A whole-pool freshness reading can flap at the boundary, so the clear is a
# recovery THRESHOLD (decision on #5047: start N=2), not a single reading — the
# same anti-flap shape as Datadog recovery thresholds / Grafana keep_firing_for.
# The streak rides ON the incident's own dedup object, so it is created with
# the incident and deleted with it; a stale run in between resets it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_POOL_STALE=77
export GH_ISSUE_STATE=open
export STUB_GET_BODY='{"kind":"POOL_STALE","issue_number":77,"filed_at":"2026-09-19T00:00:00Z"}'
run_driver
assert_eq "$RC" 0 "110. a measured-fresh pool with an open POOL_STALE stays green (1)"
assert_contains "$OUT" "POOL_STALE healthy reading 1/2" \
  "110. the FIRST fresh reading does not clear the incident"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/77" \
  "110. a single fresh reading never resolves (no close)"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"healthy_streak":1' \
  "110. the streak is persisted on the incident object"

# …the SECOND consecutive fresh reading DOES clear it (and delete-to-resolve
# drops the sentinel, so a recurrence re-files rather than being swallowed).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_POOL_STALE=77
export GH_ISSUE_STATE=open
export STUB_GET_BODY='{"kind":"POOL_STALE","issue_number":77,"fresh_streak":1}'
run_driver
assert_eq "$RC" 0 "110. the second consecutive fresh run stays green"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/77" \
  "110. the recovery threshold is reached and the incident is closed"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/POOL_STALE/_.json" \
  "110. the sentinel is deleted with the close (a recurrence re-files)"

# …a STALE run between two fresh readings RESETS the count. Without the reset,
# two readings that were never consecutive would clear a pool that is still
# broken on every other run (the flapping case the threshold exists for).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_POOL_STALE=77
export GH_ISSUE_STATE=open
export STUB_GET_BODY='{"kind":"POOL_STALE","issue_number":77,"fresh_streak":1}'
run_driver
assert_eq "$RC" 1 "110. a stale run between two fresh readings is RED (1)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/77" \
  "110. a stale run never resolves the incident"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"healthy_streak":0' \
  "110. the interleaved stale run RESETS the recovery count"

# …an UNMEASURABLE pool is not freshness: no resolve, and the count resets.
reset_case
export R2_TEAMS=$'backups/teamA/'
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_POOL_STALE=77
export GH_ISSUE_STATE=open
export STUB_GET_BODY='{"kind":"POOL_STALE","issue_number":77,"fresh_streak":1}'
run_driver
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/77" \
  "110. an unmeasurable pool never resolves the incident"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"healthy_streak":0' \
  "110. an unmeasurable pool resets the recovery count (no evidence, no credit)"

# …and the threshold is a KNOB (BACKUP_POOL_RESOLVE_STREAK), so N=2 is a start
# value rather than a magic number buried in the comparison.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body false null null)"
export GH_ISSUE_POOL_STALE=77
export GH_ISSUE_STATE=open
export STUB_GET_BODY='{"kind":"POOL_STALE","issue_number":77}'
export BACKUP_POOL_RESOLVE_STREAK=1
run_driver
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/77" \
  "110. BACKUP_POOL_RESOLVE_STREAK=1 resolves on the first fresh reading"

# ── 111. #4994: a partial listing still names what WAS measured ───────────
# The pooled body is the incident's DIAGNOSTIC PAYLOAD (the #5047 direction:
# "a filing that cannot name what broke is a filing defect"). When the listing
# did not complete, the body must say so rather than let a partial measurement
# read as the whole pool.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_FLAT_FAIL=1              # default leg answers, legacy-flat leg does not → R2_LIST_OK=0
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_filed "$(cat "$LOG")" POOL_STALE "111. measured-stale tenants are still named on a partial listing"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*listing did NOT complete' \
  "111. the body says the list is not the whole pool"
assert_filed "$(cat "$LOG")" R2_UNLISTABLE "111. the storage fault is filed as its own incident"
# ── 112. #9361: the body names WHAT the sweep did with each graph ───────────
# The response already carries `results` — one entry per enumerated team, each
# with the per-graph status reached. The driver published only
# `graph_totals.backed_up`, so an incident asserted "backups are NOT running"
# without ever reading the reason, and an all-empty steady state, one guarded
# graph and a total outage all produced that one sentence. This pins the
# distribution in BOTH public surfaces (log line + filed body) — the verdict is
# unchanged, only the reason it publishes.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":2,"backed_up":0,"failed":0},"results":{"teamA":{"status":"no_work","graphs":{"default":{"status":"empty_skipped"},"custom":{"status":"empty_skipped"}}}}}'
run_driver
assert_eq "$RC" 1 "112. all-empty_skipped is still RED (verdict unchanged)"
assert_contains "$OUT" "sweep per-graph outcomes: empty_skipped=2" \
  "112. the log line carries the per-graph distribution"
assert_contains "$(cat "$LOG")" "empty_skipped=2" \
  "112. the FILED body carries the per-graph distribution"
assert_contains "$(cat "$LOG")" "the pool is residue" \
  "112. all-empty_skipped is glossed as residue, not as an outage"
assert_contains "$(cat "$LOG")" "attempted 2" \
  "112. the body publishes graph_totals.attempted next to the distribution"

# ── 113. #9361: an all-`error` run publishes the OTHER story ────────────────
# Same body arm, opposite diagnosis: every write was attempted and failed. The
# assertion is on absence too — a stray empty_skipped would let the reader take
# the residue arm again.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":2,"backed_up":0,"failed":2},"results":{"teamA":{"status":"no_work","graphs":{"default":{"status":"error"},"custom":{"status":"error"}}}}}'
run_driver
assert_eq "$RC" 1 "113. all-error is RED (1)"
assert_match "$(cat "$LOG")" 'Per-graph outcomes on this run: error=2' \
  "113. the body publishes error=2"
assert_contains "$(cat "$LOG")" "the write was attempted and failed" \
  "113. error is glossed as a failed write (storage/sweep broken)"
assert_not_contains "$(cat "$LOG")" "Per-graph outcomes on this run: empty_skipped" \
  "113. an all-error run never reports a residue status"

# ── 114. #9361 review P1: the fallback is PER RESULT, not per run ───────────
# The production shape: teamA resolves its graphs, teamB hit a held team lock
# (`{"status":"error","error":"team lock busy…"}`) and teamC failed to resolve
# its graph list (`{"status":"error","resolution":true}`) — NEITHER carries a
# `graphs` map. A per-RUN fallback ("if ANY result had a graphs map, publish
# only graph statuses") published `empty_skipped=1` alone, i.e. it hid both
# failures and then told the reader "the pool is residue" — the #9361 defect
# (a reason that was not the measured one) reproduced by its own fix.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":1,"backed_up":0,"failed":0},"results":{"teamA":{"status":"no_work","graphs":{"default":{"status":"empty_skipped"}}},"teamB":{"status":"error","error":"team lock busy past the timeout"},"teamC":{"status":"error","resolution":true}}}'
run_driver
assert_eq "$RC" 1 "114. a mixed run is RED (1)"
assert_contains "$(cat "$LOG")" "empty_skipped=1 error=2" \
  "114. the no-graphs results' own statuses stay in the distribution"
assert_contains "$OUT" "sweep per-graph outcomes: empty_skipped=1 error=2" \
  "114. the log line carries the whole mixed distribution too"
assert_not_contains "$OUT" "sweep per-graph outcomes: empty_skipped=1 (graph_totals" \
  "114. the org-level errors are not dropped from the published counts"

# ── 115. #9361 review P2: the gloss discriminates by OPERATOR RESPONSE ─────
# `aborted_size_guard` returns at the pre-dump size check — nothing was
# attempted, the guard blocked it (backup_sweep.py). The pre-fix sentence
# claimed the writes "were attempted and did not happen" for it, sending the
# reader to look for a storage failure for a guard that did its job.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":2,"backed_up":0,"failed":0},"results":{"teamA":{"status":"no_work","graphs":{"default":{"status":"data_loss_candidate"},"custom":{"status":"aborted_size_guard"}}}}}'
run_driver
assert_contains "$(cat "$LOG")" "data_loss_candidate=1" \
  "115. a guard status survives redaction (long names are not secret shapes)"
assert_contains "$(cat "$LOG")" "aborted_size_guard=1" \
  "115. the pre-dump guard status is published"
assert_contains "$(cat "$LOG")" "a data-protection guard fired and blocked the write" \
  "115. the gloss says the guard BLOCKED it (look at the graph, not the storage)"
assert_not_contains "$(cat "$LOG")" "error / data_loss_candidate / aborted_size_guard mean the writes were attempted" \
  "115. the guard statuses are no longer glossed as attempted-and-failed writes"

# ── 116. #9361: no `results` is `unreported`, never a blank or an invention ──
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":0,"backed_up":0}}'
run_driver
assert_eq "$RC" 1 "116. a results-less no_work body is still RED (1)"
assert_contains "$(cat "$LOG")" "Per-graph outcomes on this run: unreported" \
  "116. the body says unreported instead of leaving the field blank"
assert_not_contains "$OUT" "sweep per-graph outcomes" \
  "116. no per-graph log line is emitted with nothing to report"

# ── 117. #9361 review P2: app-controlled status text is REDACTED ───────────
# Every other app-derived value is scrubbed before it reaches the public issue
# body / Actions log (RUN_STATUS_SAFE, STORAGE_ERR_SAFE, LAST_SWEEP_SAFE). The
# status strings are a closed vocabulary TODAY, but the contract exists because
# that is not guaranteed — a status that ever formats an exception (or embeds a
# credential) must not publish verbatim.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"no_work","teams_backed_up":0,"graph_totals":{"attempted":1,"backed_up":0},"results":{"teamA":{"status":"no_work","graphs":{"default":{"status":"error: Bearer ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"}}}}}'
run_driver
assert_eq "$RC" 1 "117. a leaky status does not change the verdict (still RED)"
assert_not_contains "$(cat "$LOG")" "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" \
  "117. no credential shape reaches the filed issue body"
assert_not_contains "$OUT" "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" \
  "117. no credential shape reaches the public Actions log"

# ── 118. #12135: the aws CLI is an UNDECLARED runtime dependency ───────────
# The driver shells out to `aws s3api` for EVERY R2 operation, and nothing used to
# install it — the design inherited it from the runner image. On the fleet's
# self-hosted pool (which advertises the `ubuntu-latest` label without the CLI)
# the first R2 call died with `aws: command not found` INSIDE the dedup error
# ("conditional write rejected"), every incident filing that hour was refused,
# and the run still swept for 20 minutes before going red (run 43208529968).
# This case runs the driver with no `aws` on PATH and pins the corrected
# behaviour end to end.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
# The fixture must make the driver DETECT something (review P2): with a healthy
# /status the `file_alert` guard is never entered, so the two assertions below
# ("no conditional write rejected", "no filing is attempted") would pass because
# nothing was detected rather than because the guard held — deleting the guard
# would leave them green. An enabled app reporting `storage_error` files
# R2_UNLISTABLE at section 1b, which is the shape that used to reach
# r2_put_once and produce the misleading dedup error.
export STUB_STATUS_BODY="$(status_body true null '"storage broken"')"
export STUB_SWEEP_BODY='{"status":"backed_up","graph_totals":{"attempted":1,"backed_up":1}}'
# ⛔ The PATH must be CONTROLLED, not inherited (review P1): filtering only by
# PREPENDING a directory still resolves a real `aws` from the caller's PATH, so on
# a GitHub-hosted runner (which ships the CLI) this case asserted the opposite of
# reality and red the harness. Build a directory that contains every tool the
# driver needs EXCEPT `aws`, and run the driver on THAT PATH alone — the case is
# then a property of the diff on any host, and the suite stays self-contained.
mkdir -p "$FIX/noaws"
for d in "$BIN" /usr/local/bin /usr/bin /bin; do
  for f in "$d"/*; do
    [ -e "$f" ] || continue
    b="$(basename "$f")"
    case "$b" in aws|aws.*) continue ;; esac
    [ -e "$FIX/noaws/$b" ] || ln -s "$f" "$FIX/noaws/$b"
  done
done
if PATH="$FIX/noaws" command -v aws >/dev/null 2>&1; then
  bad "118. the aws-free PATH still resolves an aws (case premise broken)"
fi
# An OPEN incident the self-heal would otherwise close: with the CLI missing it
# must stay open (review P1 — a close could not dispose of its sentinel or
# persist the recovery window).
export GH_ISSUE_APP_DOWN=4242
set +e
OUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
RC=$?
set -e
assert_eq "$RC" 1 "118. missing aws CLI exits RED (1)"
assert_contains "$OUT" "the aws CLI is NOT installed on this runner" \
  "118. the missing dependency is named at the TOP of the run"
assert_contains "$OUT" "Ensure the AWS CLI" "118. the install step that fixes it is named too"
assert_contains "$OUT" "R2 preflight SKIPPED" "118. R2 is not probed by a client that cannot run"
assert_not_contains "$OUT" "filing R2_DOWN" \
  "118. a missing client never publishes an R2_DOWN reachability claim"
assert_not_contains "$OUT" "conditional write rejected" \
  "118. the dedup error no longer blames the conditional write"
assert_not_contains "$OUT" "command not found" \
  "118. no raw shell-level failure leaks from any aws call site"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues' \
  "118. no filing is attempted (its dedup object cannot be written)"
assert_contains "$OUT" "R2_UNLISTABLE DETECTED but NOT FILED" \
  "118. the detected incident is reported as DETECTED-but-unfiled, in the dependency's own words"
assert_contains "$OUT" "sweep status: backed_up" \
  "118. the SWEEP still ran — losing it would be a durability regression"
assert_not_match "$(cat "$LOG")" 'GH PATCH .*/issues/4242' \
  "118. no incident is CLOSED either — its R2 sentinel and recovery window are unmanageable"
assert_contains "$OUT" "leaving APP_DOWN unchanged" \
  "118. … and the driver says it left it open, instead of claiming a resolve"
# Review C4: the pre-existing "closed open incidents for a healthy run" line is
# UNCONDITIONAL, and `resolve_global` is a no-op while the CLI is missing — so a
# RED run listed seven "leaving … unchanged" lines and then claimed it closed
# incidents for a healthy run. Nothing was closed; the operator must be told so.
assert_not_contains "$OUT" "closed open incidents for a healthy run" \
  "118. … and never claims closes it deferred"
assert_contains "$OUT" "incidents left UNCHANGED" \
  "118. … saying instead that self-heal changed nothing"
assert_contains "$OUT" "backed up normally" \
  "118. … and qualifies the sweep arm by what it measured"
# Review C5: the same terminal line used to carry a CATEGORICAL "backups are NOT
# the part that failed". This arm exits before the NO_COVERAGE one, so a run
# whose sweep really did fail ended on a line denying the fault its own output
# had just measured — and its SWEEP_NO_COVERAGE arm never ran. Re-run the
# aws-missing case with a FAILED sweep and require the contradiction gone.
export STUB_SWEEP_BODY='{"status":"error","graph_totals":{"attempted":1,"backed_up":0}}'
set +e
FOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
FRC=$?
set -e
assert_eq "$FRC" 1 "118. a failed sweep is still RED with the CLI missing"
assert_not_contains "$FOUT" "backups are not the part that failed" \
  "118. … and the terminal line does NOT deny the sweep fault the run just measured"
assert_contains "$FOUT" "SECOND fault" \
  "118. … it names the coverage fault the missing CLI left unfiled"
# #12264: the line above is the RIGHT claim for `{"status":"error"}` — the app
# tried and failed, so a coverage fault is a second fault. It is the WRONG claim
# for a body that is not a JSON object at all (a proxy's HTML 502, a truncated
# payload): nothing was reported, so the coverage fault the driver's catch-all
# recorded IS that unparseable body, not a second fault beside it. Both shapes
# land on the status string `error`, so the split has to be on the body's TYPE.
# Without this pin, folding the two back together is a one-line edit that stays
# green — the F2b defect #12225 closed, one shape out.
export STUB_SWEEP_BODY='<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>'
set +e
NJOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
NJRC=$?
set -e
assert_eq "$NJRC" 1 "118. a non-JSON sweep body is still RED with the CLI missing"
assert_contains "$NJOUT" "returned NO report (status=error)" \
  "118. … and it is reported as no report READ, not as a report that failed"
assert_not_contains "$NJOUT" "SECOND fault" \
  "118. … never as a SECOND fault — the coverage fault IS the unparseable body"
# Review round 2 (P2-7): the negative assertion above passes VACUOUSLY if the arm
# is never reached at all (a driver that crashes prints neither phrase). Pin the
# arm's own positive clause too, so the block fails on an unreached summary.
assert_contains "$NJOUT" "and a coverage fault was recorded — its SWEEP_NO_COVERAGE incident could not be filed" \
  "118. … and the arm that spoke is the no-report one (not a silent early exit)"
reset_case
# #12264: `{}` is the third shape that derives `error` — an object with no readable
# status. The app reported nothing, so neither the second-fault claim nor a
# categorical incident is available to this run.
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{}'
set +e
OBJOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
OBJRC=$?
set -e
assert_eq "$OBJRC" 1 "118. an object with no status string is RED with the CLI missing"
assert_not_contains "$OBJOUT" "SECOND fault" \
  "118. … and is not called a SECOND fault — the app reported no status at all"
assert_contains "$OBJOUT" "the sweep call returned NO report (status=error)" \
  "118. … and the no-report arm actually spoke (not a silent early exit)"
# Review C6: `degraded` is backed_up-with-per-graph-errors — the sweep-status case
# takes `backed_up|degraded ;;` and leaves NO_COVERAGE=0 (suite 31a/46 pin that), so
# a coverage fault was neither detected nor attempted. The first C5 fix invented
# one anyway; this arm must NOT claim an incident that does not exist.
export STUB_SWEEP_BODY='{"status":"degraded","graph_totals":{"attempted":2,"backed_up":1,"error":1}}'
set +e
DOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
DRC=$?
set -e
assert_eq "$DRC" 1 "118. a degraded sweep is still RED with the CLI missing"
assert_not_contains "$DOUT" "SWEEP_NO_COVERAGE incident could not be filed" \
  "118. … and no coverage incident is invented for a status that never files one"
assert_contains "$DOUT" "coverage is not the part that failed" \
  "118. … degraded is reported as backed-up coverage, per its own classification"
assert_contains "$OUT" "RED: the aws CLI is missing" \
  "118. the terminal line names the cause, not just 'a broken pipeline'"
# The unfiled notice must report the run's OWN detection, not assert the condition
# (review P2): SWEEP_OFF_STALE's "pool unverifiable" arm fires BECAUSE the pool could
# not be measured — its own body says freshness "cannot be established" — so a
# universal "The condition is real" asserted a stale pool that was never listed.
assert_contains "$OUT" "what this run measured" \
  "118. the unfiled notice reports this run's own detection"
assert_not_contains "$OUT" "The condition is real" \
  "118. … instead of asserting a condition the 'pool unverifiable' arm never measured"
# The heartbeat is the driver's audit record of its own r2_ok, and this run never
# probed R2 (review P2): `false` would publish a reachability verdict the runner
# could not take. Only a missing-CLI run produces null, so no other case can
# satisfy this.
assert_contains "$(cat "$LOG.heartbeat" 2>/dev/null)" '"r2_ok":null' \
  "118. the driver heartbeat records r2_ok as UNMEASURED (null), not a measurement it never took"

# Review P2-1 (round 3): the missing-CLI arm exits FIRST, so the PURGE_FAILED and
# RECONCILE_FAILED arms below it never run — and `cli_scope` accounted for
# SWEEP_NO_COVERAGE only. A run whose purge leg failed therefore ended on a line
# asserting a complete account of itself while silence covered an erasure-UNVERIFIED
# fault, whose own incident could not be filed either (no CLI ⇒ no dedup object).
# Nothing pinned that, so the fix could be dropped silently — pin it.
export STUB_SWEEP_BODY='{"status":"backed_up","graph_totals":{"attempted":1,"backed_up":1}}'
export STUB_PURGE_CODE=500
set +e
ULOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
ULRC=$?
set -e
assert_eq "$ULRC" 1 "118. a FAILED purge is still RED when the CLI is missing"
assert_contains "$ULOUT" "purge ride-along ALSO failed" \
  "118. … and the terminal line names the purge fault whose own arm this exit pre-empts"
assert_contains "$ULOUT" "erasure is UNVERIFIED" \
  "118. … stating the consequence, not just the leg name"
unset STUB_PURGE_CODE
# Round 3 (review F2): the RECONCILE clause needed its own pin — deleting it left the
# suite fully GREEN (659/0), which is the very "fix could be dropped silently" defect
# this block's own comment names. The purge and reconcile clauses are separate `if`s,
# so one assertion cannot cover both.
export STUB_RECONCILE_CODE=500
set +e
RLOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
set -e
assert_contains "$RLOUT" "reconcile ride-along ALSO failed" \
  "118. the terminal line names a FAILED reconcile too (its own arm is pre-empted as well)"
assert_not_contains "$RLOUT" "purge ride-along ALSO failed" \
  "118. … and does not invent the purge fault, which did not happen this run"
unset STUB_RECONCILE_CODE
# Round 3 (review F1): `already_running` with a FRESH completion stamp leaves
# NO_COVERAGE=0, so it fell through to the generic "the sweep leg ran too" arm while the
# same run logged "sweep skipped (status=already_running)" — two lines of one run at
# odds, the C5 defect one arm further in. Pin the correct wording AND the absence of
# the contradictory one.
export STUB_STATUS_BODY="$(status_body true null '"storage broken"' true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
set +e
SKOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
set -e
assert_contains "$SKOUT" "the sweep call returned NO report (status=already_running)" \
  "118. a skipped sweep is reported as NO report read, not as a leg that ran"
# Review round 5 (F1c): the clause AFTER the prefix is what said a false thing —
# "no sweep leg completed" is contradicted by the same run's "last real sweep 5m
# ago" line. Pin the corrected claim, not just the prefix.
assert_contains "$SKOUT" "so this run read no sweep result" \
  "118. … naming what the run lacked (a report), not a completion the log contradicts"
assert_not_contains "$SKOUT" "the sweep leg ran too (status=already_running)" \
  "118. … and the terminal line no longer contradicts the run's own 'sweep skipped' line"
# Round 4 (review F1a/F1b): the round-3 arm only covered the NO_COVERAGE=0 path, so
# `transport_error` (NO_COVERAGE=1 unconditionally, :2008) and `driver_timeout` still
# reached wording that claimed "the sweep leg ran" while the same run logged "sweep
# skipped". Both now key on the driver's own SWEEP_REPORT_READ classification. Neither
# was reachable from the suite before — no aws-free run set STUB_SWEEP_RC.
export STUB_SWEEP_RC=56
export STUB_STATUS_BODY="$(status_body true null '"storage broken"' true 1 "$TS_RECENT")"
set +e
TEOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
set -e
assert_contains "$TEOUT" "the sweep call returned NO report (status=transport_error)" \
  "118. transport_error: a transport fault is reported as NO report, even with a coverage fault also recorded"
# Review round 5 (F2a): "recorded off that unmeasured state" misattributed the
# evidence — the stale-stamp sub-shapes record a coverage fault off a MEASURED age,
# which is a real DR fault independent of the missing CLI. Pin the attribution-free
# wording so it cannot silently come back.
assert_contains "$TEOUT" "and a coverage fault was recorded — its SWEEP_NO_COVERAGE incident" \
  "118. … without attributing the coverage fault to the missing CLI"
assert_not_contains "$TEOUT" "recorded off that unmeasured state" \
  "118. … and never claims the measured fault was an artefact of the missing binary"
assert_not_contains "$TEOUT" "the sweep leg ran but also reported a coverage fault (status=transport_error)" \
  "118. … and it no longer claims the leg ran in the same run that logged 'sweep skipped'"
export STUB_SWEEP_RC=28
set +e
DTOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
set -e
assert_contains "$DTOUT" "the sweep call returned NO report (status=driver_timeout)" \
  "118. driver_timeout: the driver's own ceiling is reported as NO report read, not as a leg that ran"
assert_not_contains "$DTOUT" "the sweep leg ran too (status=driver_timeout)" \
  "118. … which is the same contradiction the already_running case pinned"
# Round 6 (F1d): the trailing clause was the SAME refuted claim one clause later —
# these shapes print a measured completion age and then denied coverage was measured.
assert_contains "$DTOUT" "no coverage fault was recorded this run" \
  "118. … and states what was not done, rather than denying the age it just measured"
assert_not_contains "$DTOUT" "coverage is unmeasured" \
  "118. … never claiming unmeasured coverage when the run measured a completion age"
unset STUB_SWEEP_RC
# Round 6 (F2b): "a SECOND fault" was false for the zero-coverage statuses — their
# coverage fault exists only because R2_LIST_OK was pinned to 0 by the missing CLI, so
# it is the missing CLI's own consequence. Pin the corrected attribution.
export STUB_SWEEP_BODY='{"status":"no_teams","graph_totals":{"attempted":1,"backed_up":0}}'
export STUB_STATUS_BODY="$(status_body true null '"storage broken"' true 1 "$TS_RECENT")"
set +e
NTOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
set -e
assert_contains "$NTOUT" "not a second fault" \
  "118. no_teams: the coverage fault is attributed to the missing CLI, not called a second fault"
assert_not_contains "$NTOUT" "— a SECOND fault" \
  "118. … and the "second fault" wording is not reached for a zero-coverage status"
unset STUB_SWEEP_RC

# ── 119. #12135: the declaration side is honest about both runner families ─
# ensure-aws-cli.sh is the half that PREVENTS case 118 in production, so its
# no-op branch is the one that has to be exact: GitHub-hosted runners already
# have the CLI and must pay nothing (no network, no download). The pin is
# asserted because this runs inside an hourly DR cron — an unverified download
# would put third-party bytes on the path that decides whether backups and DR
# alerts work.
ENSURE="$SCRIPT_DIR/ensure-aws-cli.sh"
mkdir -p "$FIX/awsok"
cat > "$FIX/awsok/aws" <<'AWSOK_EOF'
#!/usr/bin/env bash
echo "aws-cli/2.31.27 Python/3.11.9 Linux/exe/x86_64"
AWSOK_EOF
chmod +x "$FIX/awsok/aws"
set +e
# NOTE: invoked DIRECTLY (it carries a shebang + exec bit), never `bash <path>`:
# the worktree guard reads a `bash <script>` invocation as unverifiable script
# indirection and blocks it (`run_driver` above carries the same note).
EOUT="$(PATH="$FIX/awsok:$BASE_PATH" GITHUB_PATH="" "$ENSURE" 2>&1)"
ERC=$?
set -e
assert_eq "$ERC" 0 "119. a runner that already has the CLI is a no-op (exit 0)"
assert_contains "$EOUT" "already installed" "119. … and says so instead of reinstalling"
assert_not_contains "$EOUT" "downloading" \
  "119. … with no download, so GitHub-hosted runners pay nothing"
assert_match "$(grep -E '^PIN_VERSION=' "$ENSURE")" '="[0-9]+\.[0-9]+\.[0-9]+"' \
  "119. the CLI version is pinned to an exact release"
for v in PIN_SHA256_X86_64 PIN_SHA256_AARCH64; do
  assert_match "$(grep -E "^$v=" "$ENSURE")" '="[0-9a-f]{64}"' "119. $v is a 64-hex digest"
done
assert_file_match "$ENSURE" 'sha256sum --check --status' \
  "119. the installer source carries a digest check"
# The download is bounded per attempt (review P2): `--retry 3 --max-time 300`
# allowed ~20 min against ≈12 min of job headroom, so a HANGING mirror could get
# the driver killed mid-sweep by the job ceiling. Both halves are pinned — this
# per-attempt bound and the workflow's whole-leg `timeout` below.
assert_file_match "$ENSURE" '--max-time 120' \
  "119. each download attempt is time-bounded well inside the job's headroom"
# The workflow half needs its own pin (review P2): `continue-on-error` is what
# keeps a failed install from skipping the hour's sweep, and nothing else in the
# suite reads it — deleting the flag, or the step, used to leave the suite green.
WF="$SCRIPT_DIR/../workflows/registry-backup-cron.yml"
assert_file_match "$WF" '^        continue-on-error: true$' \
  "119. the install step cannot fail the job and skip the hour's sweep"
assert_file_match "$WF" 'run: timeout [0-9]+ bash \.github/scripts/ensure-aws-cli\.sh' \
  "119. the workflow runs the installer UNDER A TIME BOUND (a hanging download must not eat the job ceiling — review P2)"
# The digest check must FAIL CLOSED on a tampered/incomplete archive, and it must
# fail BEFORE anything lands on PATH (review P2: a source grep cannot tell that
# ordering, and one stray commented line satisfies it). Drive the real code path
# with a `curl` that serves junk — no network, no 62 MB download.
#
# ⛔ The tree the installer discards is named from `uname -m`, so every seeded
# path below must be derived the same way (review C4: hardcoding x86_64 made an
# arm64 host report a false red on the discard assertion while its "installs
# NOTHING" sibling passed vacuously — the host-dependence C1 removed from case
# 118, reintroduced one case later). The version comes from the script too, so a
# deliberate pin bump does not silently un-name these trees.
TPIN="$(sed -n 's/^PIN_VERSION="\([^"]*\)".*/\1/p' "$ENSURE" | head -1)"
case "$(uname -m)" in
  x86_64|amd64)  TARCH=x86_64 ;;
  aarch64|arm64) TARCH=aarch64 ;;
  *)             TARCH="" ;;
esac
if [ -z "$TPIN" ]; then bad "119. could not read PIN_VERSION from the installer"; fi
if [ -z "$TARCH" ]; then
  # The installer refuses an unpinned arch outright, so there is no install path
  # to exercise — say so instead of asserting against a tree nobody builds.
  ok "119. install-path assertions skipped — host arch $(uname -m) has no pinned AWS CLI build"
else
TREE="aws-cli-${TPIN}-${TARCH}"
mkdir -p "$FIX/tamper"
cat > "$FIX/tamper/curl" <<'TAMPER_EOF'
#!/usr/bin/env bash
# Stands in for a download: write junk to the -o/--output target and succeed, so
# the only thing standing between a tampered archive and an installed CLI is the
# digest. Both spellings are handled — the installer uses `--output`, and a stub
# that matched only `-o` wrote to an EMPTY path, which made the script die at the
# curl step and would have passed the "nothing installed" assertion for the
# wrong reason.
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o|--output) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
if [ -z "$out" ]; then echo "tamper-curl: no --output given" >&2; exit 2; fi
printf 'not-a-real-awscli-archive' > "$out"
TAMPER_EOF
chmod +x "$FIX/tamper/curl"
set +e
TOUT="$(PATH="$FIX/tamper:$FIX/noaws" GITHUB_PATH="" RUNNER_TOOL_CACHE="$FIX/toolcache" \
  "$ENSURE" 2>&1)"
TRC=$?
set -e
assert_eq "$TRC" 1 "119. a tampered archive exits non-zero (fail closed)"
assert_contains "$TOUT" "sha256 MISMATCH" "119. … naming the digest failure"
assert_eq "$([ -e "$FIX/toolcache/${TREE}/bin/aws" ] && echo present || echo absent)" "absent" \
  "119. … and installs NOTHING (no aws on PATH from a rejected archive)"
# A BROKEN cached tree must not be trusted either (review P1: a cancelled install
# leaves $root/v2/<version> with no working bin/aws, and the installer then skips
# the re-install, wedging the host forever). The probe must run the binary, not
# just stat it — so a cache holding a broken `aws` must fall through to the
# download (and here, to the digest failure).
mkdir -p "$FIX/toolcache-broken/${TREE}/bin"
cat > "$FIX/toolcache-broken/${TREE}/bin/aws" <<'BROKEN_EOF'
#!/usr/bin/env bash
exit 1
BROKEN_EOF
chmod +x "$FIX/toolcache-broken/${TREE}/bin/aws"
set +e
BOUT="$(PATH="$FIX/tamper:$FIX/noaws" GITHUB_PATH="" RUNNER_TOOL_CACHE="$FIX/toolcache-broken" \
  "$ENSURE" 2>&1)"
BRC=$?
set -e
assert_eq "$BRC" 1 "119. a BROKEN cached tree is not reused (the probe runs the binary, so it falls through to the download)"
assert_contains "$BOUT" "downloading" \
  "119. … so a stat-only probe cannot call a broken cache good"
# ⛔ The RE-INSTALL path carries the P1 fix (cycle 2): a cancelled install leaves
# `$root/v2/<version>` with no working `bin/aws`, the installer then prints
# "Found same AWS CLI version … Skipping install" and exits 0, and the post-check
# fails — forever, since the step is continue-on-error. The discard that prevents
# it must therefore be PINNED, not just present. A pre-seeded partial tree + a
# tampered download is enough: the discard runs BEFORE the download, so the tree
# must be GONE even though the run fails at the digest.
mkdir -p "$FIX/toolcache-partial/${TREE}/v2/${TPIN}"
printf 'partial install' > "$FIX/toolcache-partial/${TREE}/v2/${TPIN}/marker"
set +e
POUT="$(PATH="$FIX/tamper:$FIX/noaws" GITHUB_PATH="" RUNNER_TOOL_CACHE="$FIX/toolcache-partial" \
  "$ENSURE" 2>&1)"
PRC=$?
set -e
assert_eq "$PRC" 1 "119. a partial install tree still aborts on a bad archive"
assert_eq "$([ -e "$FIX/toolcache-partial/${TREE}/v2/${TPIN}/marker" ] && echo present || echo gone)" \
  "gone" "119. … and the unusable tree is DISCARDED first (without it the installer skips and wedges the host forever)"
# A source-order pin as well: the discard must precede the installer invocation,
# because moving it later re-creates the wedge while the assertion above (which
# only sees the pre-download state) would still pass.
DISCARD_LINE="$(grep -n 'rm -rf "\$root"' "$ENSURE" | head -1 | cut -d: -f1 || true)"
INSTALL_LINE="$(grep -n 'aws/install" --bin-dir' "$ENSURE" | head -1 | cut -d: -f1 || true)"
if [ -n "$DISCARD_LINE" ] && [ -n "$INSTALL_LINE" ] && [ "$DISCARD_LINE" -lt "$INSTALL_LINE" ]; then
  ok "119. the discard precedes the installer call"
else
  bad "119. the discard is missing or comes after the installer (discard=${DISCARD_LINE:-none}, install=${INSTALL_LINE:-none})"
fi
fi  # TARCH guard

# ── 120. an EXECUTABLE-BUT-FAILING client is MISSING, not present (#12135) ─
# Both probes check that `aws` RUNS, not merely that it exists — the driver says
# so in its own words ("a shim that exists and cannot EXECUTE fails the same way
# one step later, so probe the binary itself") and the installer says the same
# thing ("… fails identically one call later, so probe the binary").
# No case reached it: every missing-CLI scenario put no `aws` on
# PATH at all, so only the `command -v` half was exercised, and deleting the
# `aws --version` clause left the whole suite green in both files (measured).
# The regression that survives a green suite is not cosmetic:
#   * the DRIVER kept AWS_CLI_MISSING=0 with a broken `aws` on PATH (the shape a
#     partial install leaves behind) and fell through to `elif ! aws s3api
#     head-bucket`, so it ANNOUNCED "R2 preflight failed — filing R2_DOWN" from a
#     client that never answered — then refused at the dedup write with
#     "conditional write rejected", the wrong-fault message #12135 removes. (The
#     incident itself never reaches GitHub, because the same broken binary writes
#     the dedup object; the operator-visible harm is the false announcement plus a
#     Cloudflare-shaped error.) That is the "a missing client is not a missing
#     bucket" claim the skip arm exists to prevent;
#   * the INSTALLER reported the broken shim as "already installed" and never
#     installed the CLI again, wedging that host behind continue-on-error.
mkdir -p "$FIX/awsbroken"
printf '#!/usr/bin/env bash\nexit 1\n' > "$FIX/awsbroken/aws"
chmod +x "$FIX/awsbroken/aws"
reset_case
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","graph_totals":{"attempted":1,"backed_up":1}}'
set +e
BROUT="$(PATH="$FIX/awsbroken:$FIX/noaws" "$DRIVER" 2>&1)"
BRORC=$?
set -e
assert_eq "$BRORC" 1 "120. an executable-but-failing aws counts as MISSING (RED)"
assert_contains "$BROUT" "the aws CLI is NOT installed" \
  "120. … named as missing, not patched over as if it worked"
assert_contains "$BROUT" "R2 preflight SKIPPED" \
  "120. … so R2 is not probed through a client that cannot run"
assert_not_contains "$BROUT" "filing R2_DOWN" \
  "120. … and no R2_DOWN is ANNOUNCED as filed from a client that never answered"
# The installer's step-1 probe needs the same second half, or a failing shim
# satisfies the dependency and the host never installs the CLI again.
# ⛔ Inside the same TARCH guard case 119 uses (review P2): on an arch with no
# pinned AWS CLI build the installer exits at step 2, BEFORE any download, so
# "downloading" can never print there and an unguarded assertion would false-red a
# diff-independent host — the exact host-dependence case 119's guard exists to stop.
if [ -z "$TARCH" ]; then
  ok "120. installer leg skipped — host arch $(uname -m) has no pinned AWS CLI build"
else
  set +e
  BEOUT="$(PATH="$FIX/awsbroken:$FIX/tamper:$FIX/noaws" GITHUB_PATH="" RUNNER_TOOL_CACHE="$FIX/toolcache-brokency" \
    "$ENSURE" 2>&1)"
  BERC=$?
  set -e
  assert_eq "$BERC" 1 "120. the installer does not accept a failing aws as installed"
  assert_not_contains "$BEOUT" "already installed" \
    "120. … it never claims a broken client satisfies the dependency"
  assert_contains "$BEOUT" "downloading" \
    "120. … and installs the pinned build instead"
fi
# ── 121. #12135: the INSTALL path itself (review round 5) ─────────────────────
# Case 119 pins the NO-OP branch (the one GitHub-hosted runners take, and the fleet's
# self-hosted pool — the hosts this whole change exists for — never does) and three
# branches that ABORT at the digest. NOTHING executed `unzip`, `aws/install`, the
# post-check or the `GITHUB_PATH` append, so replacing the install invocation with a
# no-op — or dropping the GITHUB_PATH append, without which the driver never sees the
# binary — left the suite fully GREEN. That is the "the fix could be dropped silently"
# shape this PR already filed once against itself (round-3 F2).
#
# A synthetic archive whose `aws/install` writes the binary into `--bin-dir`, plus a
# `curl` stub that serves it, makes the REAL code path run offline and fast. The pins
# are rewritten in a COPY; the shipped digests are never touched.
if [ -z "$TARCH" ]; then
  ok "121. install-path assertions skipped — host arch $(uname -m) has no pinned AWS CLI build"
else
  mkdir -p "$FIX/inst/build/aws" "$FIX/inst/serve"
  cat > "$FIX/inst/build/aws/install" <<'SYNTH_INSTALLER_EOF'
#!/usr/bin/env bash
# Stands in for the real AWS installer: honours the two flags ensure-aws-cli.sh
# passes and writes an executable into --bin-dir, which is what the post-check runs.
bindir=""; installdir=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bin-dir) shift; bindir="$1" ;;
    --install-dir) shift; installdir="$1" ;;
  esac
  shift
done
mkdir -p "$bindir" "$installdir"
printf '#!/usr/bin/env bash\necho "aws-cli/2.31.27 Python/3.11.9 Linux/exe/%s"\n' "$b" > "$bindir/aws"
chmod +x "$bindir/aws"
printf '%s\n' "$bindir" > "$SYNTH_MARKER"
SYNTH_INSTALLER_EOF
  # #12263: the tools THIS case adds are `zip` (it builds the fixture archive) and
  # `unzip` (the SUT's own installer requires curl/unzip/sha256sum). Unguarded, a
  # host without either aborts the harness under `set -euo pipefail` — with no
  # summary line at all — or reds 9 assertions that are about the host, not the
  # driver. Guard both, exactly like the TARCH arm above: a named skip keeps the
  # suite's verdict.
  if ! command -v zip >/dev/null 2>&1 || ! command -v unzip >/dev/null 2>&1; then
    ok "121. synthetic-archive assertions skipped — zip/unzip is not installed on this host (they build and unpack the fixture archive)"
  else
  chmod +x "$FIX/inst/build/aws/install"
  ( cd "$FIX/inst/build" && zip -qr "$FIX/inst/serve/archive.zip" aws )
  SYNTH_SHA="$(sha256sum "$FIX/inst/serve/archive.zip" | awk '{print $1}')"
  # The served zip is renamed to whatever the installer asks for; the stub writes it
  # to the requested --output so the digest check sees exactly our bytes.
  cat > "$FIX/inst/serve/curl" <<'SYNTH_CURL_EOF'
#!/usr/bin/env bash
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o|--output) out="$2"; shift 2 ;;
    --output=*) out="${1#--output=}"; shift ;;
    *) shift ;;
  esac
done
[ -n "$out" ] || { echo "synth-curl: no --output" >&2; exit 2; }
cp "$SYNTH_ARCHIVE" "$out"
SYNTH_CURL_EOF
  chmod +x "$FIX/inst/serve/curl"
  cp "$ENSURE" "$FIX/inst/ensure.sh"
  chmod +x "$FIX/inst/ensure.sh"
  # Rewrite BOTH pins (arch-independent: whichever arch this host is, its pin must
  # match the archive our stub serves).
  for v in PIN_SHA256_X86_64 PIN_SHA256_AARCH64; do
    sed -i.bak "s|^$v=.*|$v=\"$SYNTH_SHA\"|" "$FIX/inst/ensure.sh"
  done
  rm -f "$FIX/inst/ensure.sh.bak"
  GP="$FIX/inst/github_path"; : > "$GP"
  set +e
  # Invoked DIRECTLY (shebang + exec bit), never `bash <path>` — see the note at 119.
  IOUT="$(PATH="$FIX/inst/serve:$FIX/noaws" GITHUB_PATH="$GP" \
    RUNNER_TOOL_CACHE="$FIX/inst/toolcache" SYNTH_ARCHIVE="$FIX/inst/serve/archive.zip" \
    SYNTH_MARKER="$FIX/inst/installer-called" "$FIX/inst/ensure.sh" 2>&1)"
  IRC=$?
  set -e
  IROOT="$FIX/inst/toolcache/aws-cli-${TPIN}-${TARCH}"
  assert_eq "$IRC" 0 "121. the install path SUCCEEDS end to end on a valid archive (exit 0)"
  assert_contains "$IOUT" "sha256 verified" "121. … after the digest check passes"
  assert_eq "$([ -f "$FIX/inst/installer-called" ] && echo yes || echo no)" "yes" \
    "121. … the bundled aws/install script is actually invoked (not a no-op)"
  assert_eq "$([ -x "$IROOT/bin/aws" ] && echo yes || echo no)" "yes" \
    "121. … leaving an executable aws inside the tool-cache tree's bin/"
  assert_contains "$IOUT" "installed — aws-cli/2.31.27" \
    "121. … and the post-check RAN the installed binary and reported its version"
  assert_contains "$(cat "$GP")" "$IROOT/bin" \
    "121. … and its bin dir is appended to GITHUB_PATH, without which the driver never sees it"
  fi  # zip guard
fi  # synthetic-install guard

# ── 122. #12135: the REUSE branch's GITHUB_PATH append (review round 6) ──────
# Case 121 covers the INSTALL path's append, case 119 the no-op, tamper, broken-cache
# and discard paths. Untested until now: the reuse branch. That is the branch a
# self-hosted host takes on EVERY run after the first — a fresh job's PATH never
# contains $root/bin, so the `command -v aws` miss at :51 falls through and :67
# reuses — and its append at :69 is the ONLY thing that puts `aws` on the driver's
# PATH. Without it the driver reds hourly and never recovers, because the reuse probe
# always pre-empts the install branch that does append: the same permanent-wedge
# shape the discard pin exists to prevent.
if [ -z "$TARCH" ]; then
  ok "122. reuse-path assertions skipped — host arch $(uname -m) has no pinned AWS CLI build"
else
  RBIN="$FIX/inst/toolcache-reuse/aws-cli-${TPIN}-${TARCH}/bin"
  mkdir -p "$RBIN"
  cp "$FIX/awsok/aws" "$RBIN/aws"
  chmod +x "$RBIN/aws"
  RGP="$FIX/inst/gp-reuse"; : > "$RGP"
  set +e
  RROUT="$(PATH="$FIX/noaws" GITHUB_PATH="$RGP" RUNNER_TOOL_CACHE="$FIX/inst/toolcache-reuse" \
    "$ENSURE" 2>&1)"
  RRC=$?
  set -e
  assert_eq "$RRC" 0 "122. a working cached tree is REUSED (exit 0)"
  assert_contains "$RROUT" "reusing" "122. … and says so"
  assert_not_contains "$RROUT" "downloading" "122. … with no download"
  assert_contains "$(cat "$RGP")" "$RBIN" \
    "122. … and its bin dir reaches GITHUB_PATH, without which every later job reds"
fi  # reuse guard


# ── 123. #14981: an out-of-scope pool is MEASURED but not ASSERTED ──────────
# The sweep only archives orgs its eligibility gate selects (#655/#3658), so a
# `backups/<org>/` prefix that outlives those org's eligibility is never written
# again and ages for ever BY DESIGN. Counting it as a DR failure made the pool
# permanently unfresh: measured 2026-12-02, 77 pools declared stale against 28
# eligible orgs in the same run, so `POOL_MEASURED_FRESH` could never hold and
# `resolve_global POOL_STALE`'s recovery window could never fire — an enforcer
# that appeared to protect the pool and could not. Same class as #3658, one leg
# over (there: NEVER_BACKED_UP over the whole org census).
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST_A="$TS_RECENT"
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "123. an out-of-scope stale pool does NOT red the run"
assert_not_match "$(cat "$LOG")" '\[DR\] POOL_STALE' \
  "123. no POOL_STALE is filed for a pool the sweep does not serve"
assert_contains "$OUT" "team teamB: newest archive" \
  "123. the out-of-scope pool is still MEASURED (its age stays in the log)"
assert_contains "$OUT" "outside the sweep's eligible set (not DR-covered), not counted" \
  "123. … and the exclusion is named, not silent"
assert_contains "$OUT" "2 prefix(es) measured, 1 outside the sweep's eligible set" \
  "123. the population is stated beside the counts"
assert_contains "$OUT" "eligibility scope: CONFIRMED — 1 org(s) outside the sweep's eligible set" \
  "123. the scope probe reports what /status declared"

# ── 124. #14981: the pooled incident names ONLY the DR-covered tenants ──────
# The discriminating row: with one eligible and one out-of-scope stale pool, the
# pre-fix driver titled the incident "2 team default archive(s)" and named both.
# The count an operator triages must be the population that can be repaired.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "124. an ELIGIBLE stale pool still reds (the scope is not a blindfold)"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "124. the pooled title counts ONLY the DR-covered tenant"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*teamA — newest archive' \
  "124. the body names the DR-covered tenant"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*teamB — newest archive' \
  "124. … and does NOT name the out-of-scope one"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*Scoped to the DR-covered population: 1 more team prefix' \
  "124. the body discloses the excluded population and why"

# ── 125. #14981 fail-open: no eligibility labels ⇒ assert the WHOLE pool ────
# #3658 chose fail-open-toward-alerting for the watcher, and this leg inherits
# it: an unconfirmed eligibility read (an older app without the label, no
# `per_team` object, no read at all) must measure EVERYTHING. Silencing a real
# stale pool because the scope could not be read is the failure mode this pins
# against. NOTE a dead watcher is NOT in this list: /status keeps serving its
# last poll's labels, which is why the probe gates on `watcher.running` and
# `age_minutes` — case 129 pins that half.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(status_body false null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "125. with no eligibility labels the stale pool reds (fail-open)"
assert_contains "$OUT" "eligibility scope: CONFIRMED — 0 org(s) outside the sweep's eligible set" \
  "125. … and the leg reports there was nothing to exclude (not a broken read)"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "125. … so BOTH tenants are counted (pre-#14981 behaviour, byte for byte)"

# 125 (b). #14981: an ABSENT `per_team` is UNKNOWN, never a CONFIRMED zero.
# The probe's second arm exists so a /status payload without the object cannot
# fall through to the id extraction and report "CONFIRMED — 0 org(s) outside the
# sweep's eligible set": that is the "unknown reads as empty" shape the #3658
# fail-open direction exists to prevent, and it is precisely what an operator
# reads to decide the labels were verified. Round-4 mutation sweep: replacing
# that jq test with `true` left the whole suite green before this case existed.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "125b. a /status with no per_team still reds on a stale pool"
assert_contains "$OUT" "eligibility scope: UNKNOWN (no per_team object in /status)" \
  "125b. … the scope is reported UNKNOWN, never a CONFIRMED zero"
assert_not_contains "$OUT" "eligibility scope: CONFIRMED — 0 org(s)" \
  "125b. … so a never-read classification is never published as a verified one"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "125b. … and the whole pool is asserted (fail-open)"

# ── 126. #14981: an out-of-scope ARCHIVE-LESS prefix is not a stale pool ────
# `POOL_STALE=1` for an archive-less prefix exists so a DISABLED sweep cannot
# read a dump-less pool as fresh (#2796 R5) — that flag is what files
# SWEEP_OFF_STALE. For a pool the sweep never writes, "no fresh dump" is the
# expected state, so counting it turned a deliberate pause into a false
# stale incident. The enabled=false arm is where the flag is consumed, which is
# why this case runs there and not on a healthy enabled run.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamZ/'
export R2_DEFAULT_LIST_A="$TS_RECENT"
export R2_DEFAULT_LIST=""
export STUB_STATUS_BODY="$(printf '{"enabled":false,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamZ":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 0 "126. a deliberate pause with an out-of-scope archive-less prefix stays silent"
assert_not_match "$(cat "$LOG")" '\[DR\] SWEEP_OFF_STALE' \
  "126. … no SWEEP_OFF_STALE for a pool the sweep never serves"
assert_contains "$OUT" "prefix present but no default archive — outside the sweep's eligible set" \
  "126. … while still logging what it measured"

# ── 126b. #14981 round-2 review F1: the AGE arm of the same guard ───────────
# `POOL_STALE=1` under the scope guard has TWO causes: a prefix with NO default
# archive, and a prefix whose newest archive is older than
# BACKUP_DRIVER_DOWN_THRESHOLD_MIN. Case 126 pins only the first, so deleting
# the second's `&& [ "$org_scoped" = "1" ]` left every assertion in this file
# green (measured by the round-2 reviewer with exactly that mutant) while a
# paused run false-REDs for ever on an archive nobody will ever refresh. Same
# probe as 126, with the out-of-scope prefix holding an OLD archive instead of
# none — this is the deliberate-pause false red #14981 exists to remove.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST_A="$TS_RECENT"
export R2_DEFAULT_LIST="$TS_STALE"
# The bound is exported HERE rather than inherited: case 78n deliberately unsets it to
# pin the driver's default, so a later case that only IMPLIES 240 would stop crossing
# the bound if anyone re-exports a wider window above, and stay green while the guard
# it exists to protect is deleted (round-3 review finding 2). Self-contained, like 78n.
export BACKUP_DRIVER_DOWN_THRESHOLD_MIN=240
export STUB_STATUS_BODY="$(printf '{"enabled":false,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 0 "126b. a pause whose only >240m archive is OUT OF SCOPE stays silent"
assert_not_match "$(cat "$LOG")" '\[DR\] SWEEP_OFF_STALE' \
  "126b. … no SWEEP_OFF_STALE from an age the sweep will never refresh"
assert_contains "$OUT" "team teamB: newest archive" \
  "126b. … while the out-of-scope age is still measured and stays in the log"
assert_contains "$OUT" "outside the sweep's eligible set (not DR-covered), not counted" \
  "126b. … and named as excluded rather than asserted"

# ── 127. #14981: an out-of-scope UNPARSEABLE stamp is not asserted either ───
# An unparseable LastModified is the one pool-stale cause with no healthy
# reading (#10234), so it reds the pool even when no tenant is "stale". That
# rule is about the DR population; a corrupt stamp on a prefix the sweep will
# never touch stays in the log for an operator but does not red the check.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamZ/'
export R2_DEFAULT_LIST_A="$TS_RECENT"
export R2_DEFAULT_LIST_Z="not-a-timestamp"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamZ":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "127. an out-of-scope unparseable stamp does not red"
assert_not_match "$(cat "$LOG")" '\[DR\] POOL_STALE' \
  "127. … and files nothing"
assert_contains "$OUT" "unparseable archive timestamp" \
  "127. … while still naming the corrupt stamp in the log"
assert_contains "$OUT" "outside the sweep's eligible set (not DR-covered), not asserted" \
  "127. … and saying explicitly that it was not asserted"
assert_not_contains "$OUT" "— treating pool as stale" \
  "127. … without ALSO claiming the pool was treated as stale"


# ── 128. #14981 review P2: an app-supplied KEY cannot un-assert a real team ──
# `per_team` KEYS are app-controlled strings, and the set is newline-delimited.
# A key carrying a newline would fabricate two ids — one of which can be a REAL
# team — and silently stop the leg asserting that team's freshness. The driver
# already rejects non-team-shaped R2 prefixes; the same shape rule applies here.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","evil\\nteamA":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "128. a newline-bearing key does not hide a stale eligible team"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "128. … the pooled incident is still filed for it"

# ── 128b. #14981 round-4 review F2: the TRAILING-newline shape of the same key ─
# The filter's end anchor was `$`, and in jq `$` ALSO matches immediately before
# a final newline — so `teamA\n` passed it. jq -r then emitted the key, command
# substitution stripped the trailing newline, and `NOT_ELIGIBLE_IDS` became the
# real, eligible, stale team: measured (jq-1.7) before the `\A…\z` anchor, this
# fixture produced `pool: 0 … asserted stale` and NO incident, i.e. exactly the
# silent un-assertion case 128 exists to stop. The interior-newline fixture 128
# uses cannot see it, so this row is the only thing that can redden it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamA\\n":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "128b. a TRAILING-newline key cannot un-assert the real team either"
# #14981 round-10 review N2: this used to assert `CONFIRMED — 0 org(s)`, i.e. it
# pinned the hazard. The ONLY `not_eligible` key here was REFUSED by the shape
# filter, so "0 org(s) outside" is a VERIFIED claim about a classification the
# run just judged unreadable; the corrected arm refuses it and says how many
# keys it refused. What 128b still exists for is below: no fabricated id
# survives, so the real team stays asserted and its POOL_STALE is filed.
assert_contains "$OUT" "eligibility scope: UNKNOWN (every not_eligible key failed the id-shape filter (1 refused, 0 measured)" \
  "128b. … a refused key is never published as a confirmed zero"
assert_not_contains "$OUT" "eligibility scope: CONFIRMED" \
  "128b. … nothing is CONFIRMED when the only label was refused"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "128b. … and the stale eligible team is filed"

# ── 128d. #14981 round-10 review N2: a REFUSED key is surfaced, never dropped ─
# `select(test(...))` drops a refused key and jq still exits 0, so before this
# case a payload whose keys ALL failed the shape filter fell through to
# `CONFIRMED — 0 org(s) outside the sweep's eligible set (the whole pool is a DR
# target)` — measured on jq-1.7 with the fixture below, i.e. a VERIFIED claim
# about a classification the run never read, reached through the shape filter
# instead of through any of the flag arms. And with SOME keys refused the printed
# count was silently short of the payload and nothing said so. Each mutant the
# case pins, measured: reverting the extraction to the bare `select(test(...))`
# makes row 128d-1 red (the CONFIRMED-zero it publishes is asserted against),
# and dropping the `refused` note from the verdict line makes row 128d-2 red.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"team A":"not_eligible","team B":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "128d-1. an all-refused label set still reds on the stale pool"
assert_contains "$OUT" "eligibility scope: UNKNOWN (every not_eligible key failed the id-shape filter (2 refused, 0 measured)" \
  "128d-1. … and it reports UNKNOWN naming how many keys were refused"
assert_not_contains "$OUT" "CONFIRMED — 0 org(s)" \
  "128d-1. … never 'CONFIRMED — 0 org(s) … the whole pool is a DR target'"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "128d-1. … so the whole pool is asserted (fail-open)"
# The MIXED shape: one refused key, one usable one. The classification stands for
# the key that WAS read, and the refusal is published beside it so the count is
# never silently short.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","team B":"not_eligible","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "128d-2. a partially-refused label set still scopes what it CAN read"
assert_contains "$OUT" "eligibility scope: CONFIRMED — 1 org(s) outside the sweep's eligible set; measured, not asserted (not DR-covered); 1 not_eligible key(s) failed the id-shape filter (asserted as in-scope, not counted)" \
  "128d-2. … and the refused key is surfaced on the verdict line, not dropped"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "128d-2. … teamB is excluded and the refused team stays asserted"

# ── 128c. #14981 round-9 review P2: membership is EXACT and not first-only ──
# `org_in_scope` is a new primitive and every fixture in this block carried at
# most ONE `not_eligible` label, so two wrong implementations stayed green both
# ways (measured on a scratch copy, 822 passed 0 failed each time):
#   (a) consult only the FIRST excluded id (`${NOT_ELIGIBLE_IDS%%$'\n'*}`) —
#       re-creates the permanent false red for every id after the first, i.e.
#       this issue's own defect; and
#   (b) loosen membership to a substring (`*"$1"*`) — an IN-SCOPE org whose id
#       is a substring of an excluded one stops being asserted, which is a
#       SILENCING regression on the one leg built to survive an app fault.
# Production is the opposite shape: 77 prefixes against 28 eligible orgs.
# So: TWO excluded ids, the SECOND of them listed FIRST in the pool, plus a
# `teamA` / `teamA2` substring pair. Only `teamA` may be asserted.
reset_case
export R2_TEAMS=$'backups/teamZ/\tbackups/teamA2/\tbackups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA2":"not_eligible","teamZ":"not_eligible","teamA":"ok"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "128c. one in-scope stale team among two excluded ones is still a red"
assert_contains "$OUT" "eligibility scope: CONFIRMED — 2 org(s)" \
  "128c. … the COUNT names both excluded ids (it is derived from per_team, not from org_in_scope — the first-id-only mutant leaves THIS row green)"
assert_contains "$OUT" "pool: 3 prefix(es) measured, 2 outside the sweep's eligible set (not DR-covered, not asserted), 1 asserted stale" \
  "128c. … both excluded prefixes are counted and exactly ONE is asserted"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "128c. … and the incident is filed for the one DR-covered team (a substring match un-asserts teamA via teamA2; a first-only read asserts teamZ too)"

# ── 129. #14981 review P1: labels are trusted only while their PRODUCER is live ─
# /status serves `per_team` from the watcher's LAST poll with no liveness check,
# so a dead thread keeps republishing a frozen classification for ever. Trusting
# a frozen `not_eligible` would silently un-assert a paying org on the one leg
# meant to survive an app fault — so the scope must fail OPEN when the watcher
# is not demonstrably running and recent.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":false,"age_minutes":900}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "129. a dead watcher's frozen labels do not scope the leg"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "129. … and the reason names the liveness gate"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "129. … so BOTH tenants stay asserted (fail-open)"
# #14981 round-5 review F4: `SCOPED_OUT_COUNT` is 0 on every UNSCOPED run, so
# printing it on the summary line states a classification the run never read —
# the "unknown reads as zero" shape this block refuses for the pool counts. The
# scope verdict, not the counter, decides which note is printed.
assert_not_contains "$OUT" "0 outside the sweep's eligible set" \
  "129. … the summary never prints an unread scope as '0 outside'"
assert_contains "$OUT" "scope UNKNOWN, so every org in the pool is asserted (none excluded)" \
  "129. … it names the scope as UNKNOWN on the same line as the counts"
# #14981 round-10 review F3: the note used to add "(nothing out of scope)", a
# claim about the POPULATION — and the whole point of this arm is that the
# population was NOT measured. What is true is the gate's behaviour: nothing is
# excluded from the assertion.
assert_not_contains "$OUT" "nothing out of scope" \
  "129. … without asserting a population the run never measured"
# (b) a watcher that reports a real boolean but no measurable age is the same
# case: an unknown age is not a recent one.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":null}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "129. an UNMEASURABLE watcher age is not a recent one"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "129. … so the labels are not trusted on it either"

# 129 (c). A DEAD producer whose age still LOOKS recent — the exact window the
# `watcher.running` test exists for, and the only fixture that isolates it: (a)
# has running:false but age 900 (fails BOTH halves) and (b) has running:true but a
# null age (fails the age halves), so dropping just the `running == true` conjunct
# left every assertion green (measured, round-4 mutation sweep). It is load-bearing:
# `age_minutes` is the LAST POLL's age, so a thread that died 10 minutes ago reports
# running:false with age_minutes:10 — inside the 30m bound — and without this half
# its frozen `not_eligible` labels would be trusted for up to half an hour, silently
# un-asserting a paying org on the one leg built to survive an app fault.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":false,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "129. a dead watcher with a RECENT age is not trusted either"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "129. … the liveness gate names itself as the reason"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "129. … so BOTH tenants stay asserted (fail-open)"

# 129 (d). The band BETWEEN the two bounds (#14981 round-4 review F1). The scope
# gate originally reused DRIVER_DOWN_MIN (240m) for its liveness half while §2
# of the SAME run files WATCHER_DOWN past 30m — one /status ENDPOINT read twice
# (separate GETs on purpose: the shared thing is the BOUND, never a payload; see
# the driver's own §0a comment), two
# opposite verdicts for any age in (30, 240], and the labels of a watcher the
# run itself declares dead were trusted to un-assert paying orgs. Nothing in the
# suite sat in that band, so no mutant could tell the two bounds apart. Both
# halves are asserted here from ONE body: the supervision leg files WATCHER_DOWN
# (30m) AND the scope leg stays UNKNOWN, so the two legs cannot disagree again.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":120}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "129. a 120m-old classification is not a live one"
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "129. … the run's own supervision leg declares that watcher dead (30m bound)"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "129. … and the scope leg agrees with it instead of trusting the frozen labels"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "129. … so BOTH tenants stay asserted"

# 129 (c2). #14981 round-9 review P3: ONE bound must give ONE verdict at the
# BOUNDARY, not only at integers. The scope gate compared the RAW float while §2
# truncated it (`${WATCHER_AGE%.*}`), so §2's effective threshold was 31 against
# the gate's 30 and age 30.5 published two OPPOSITE verdicts from one endpoint
# read: UNKNOWN for the scope while §2 filed nothing. 129(e) pins 30/31 (both
# integers), so it cannot see the fractional band. Both legs now floor, so
# 30.5 is inside the bound for BOTH: the classification is trusted AND no
# WATCHER_DOWN is filed. A mutant restoring the raw compare in the scope gate
# reddens the first row; one that makes §2 fire early (a ceiling) reddens the
# second.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":30.5}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_contains "$OUT" "eligibility scope: CONFIRMED — 1 org(s)" \
  "129c2. a fractional age INSIDE the bound is trusted by the scope gate (integer minutes are the granule)"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] WATCHER_DOWN' \
  "129c2. … and §2 does not call the SAME payload dead — the two legs agree at the boundary"

# 129 (c3). #14981 round-11 review P3: a FUTURE-DATED heartbeat is not freshness.
# `hosted_api.py` derives `age_minutes` as `now - last_poll_at`, so clock skew
# between instances, a restored snapshot or a corrupted heartbeat yields a large
# NEGATIVE number — and `-4200000000 <= 30` is TRUE, so without a floor the scope
# gate would trust a dead watcher's frozen `not_eligible` labels indefinitely and
# §2 would file nothing. Both legs now treat an age below -5m (the 300 s skew grace
# the driver already applies to a future-dated `last_sweep_at`, in minutes) as
# untrustworthy/dead.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":-4200000000}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher age is negative" \
  "129c3. a heartbeat stamped in the FUTURE is not a live classification"
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "129c3. … and §2 calls the same stamp dead, so the two legs agree here too"

# 129 (c4). #14981 round-14 review F2: the legs must agree in the FRACTIONAL
# future-dated band too. `-4200000000` above is an INTEGER, so truncation and floor
# agree on it and the divergence was invisible. `${WATCHER_AGE%.*}` truncates
# toward zero, so `-5.5` became `-5`, `[ "-5" -lt -5 ]` was FALSE, and §2 filed
# NOTHING while the scope gate's `|floor` refused (`-6 < -5`): one stamp, two
# opposite verdicts, with the silence on the alerting leg. §2 now reads the same
# floored value, so this row is red under the pre-fix code on the §2 assertion.
# The `-5` arm is the other side of the grace, kept so the fix cannot be a blanket
# "any negative age reds": -5.0 floors to -5, which is INSIDE the 300 s skew grace.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":-5.5}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher age is negative" \
  "129c4. a -5.5m age is refused by the scope gate (floor(-5.5) = -6 < -5)"
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "129c4. … and §2 files WATCHER_DOWN for it (truncation used to keep §2 silent here)"
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":-5.0}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_not_contains "$OUT" "watcher age is negative" \
  "129c4. -5.0m is INSIDE the 300 s skew grace, so the scope gate still trusts it"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] WATCHER_DOWN' \
  "129c4. … and §2 does not call it dead (the fix is not a blanket negative-age red)"

# 129 (e). The VALUE of the shared bound, from both sides (#14981 round-6 review F1).
# 129(d) pins that the two legs read ONE variable; case 132 pins that a malformed
# value is coerced. Neither constrains the NUMBER: every other watcher fixture in
# this file uses `age_minutes:1`, so `:-30` -> `:-90` left the suite green while
# tripling the window in which a frozen `not_eligible` may un-assert a paying org —
# the very 8x overstatement round 4 filed as a P2. 30/31 is that boundary, probed
# from both sides so a WIDENING and a NARROWING mutant each redden:
#   `:-90` reddens the 31m rows;  `:-29` reddens the 30m rows AND the 30.5m row
#   129c2 added. Direction only — do NOT quote counts here: they were stated as
#   "measured at <head>" in two earlier rounds and were wrong in both (a round-11
#   review measured that no committed head on this branch ever produced them: the
#   suite is 828 at 298c86c6, 836 at f8f6d8d0, 846 at 63a8dc43). Re-run the mutants
#   and restate, or cite the direction.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":30}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "129e. an age AT the bound is still inside it"
assert_not_match "$(cat "$LOG")" '\[DR\] WATCHER_DOWN' \
  "129e. … so 30m is not a dead watcher"
assert_contains "$OUT" "eligibility scope: CONFIRMED — 1 org(s)" \
  "129e. … and the classification is trusted at exactly the bound"
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":31}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "129e. … and one minute past it the watcher is dead"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "129e. … so the classification stops being trusted there too"

# ── 130. #14981 review P3: the scope disclosure SURVIVES a partial listing ──
# Two sequential assignments to one note would drop the scope disclosure on
# exactly the runs where the asserted count is most easily misread as the
# measurement. Both notes must appear.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_FLAT_FAIL=1
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "130. a partial listing with a scoped-out pool stays RED"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*Scoped to the DR-covered population: 1 more team prefix' \
  "130. … the scope disclosure is still in the body"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*pool listing did NOT complete' \
  "130. … beside the partial-measurement warning (append, never overwrite)"
# Round-2 review F3: the `pool: PARTIAL` summary branch's whole point is that a
# partial listing never reports the full-measurement shape, and nothing pinned
# it — mutating the summary log back to `pool: ${R2_TEAM_COUNT} prefix(es) measured …`
# left the suite green. The line has been cited as :1547, :1560 and :1563 across
# rounds, every one of them stale by the next edit (this branch has moved it four
# times): re-locate it by the quoted text, never by the number. This run IS a
# partial listing (STUB_FLAT_FAIL=1).
assert_contains "$OUT" "pool: PARTIAL (R2_LIST_OK=0)" \
  "130. … and the summary itself names the partial measurement (never the full shape)"
assert_not_contains "$OUT" "pool: 2 prefix(es) measured," \
  "130. … so a partial listing is never printed as a full measurement"

# ── 130b. #14981 review F9: a CONFIRMED scope is not overridden by a 0-prefix run ──
# `SCOPE_TRUSTED=1` and `R2_TEAM_COUNT=0` hold TOGETHER: the scope probe reads
# `/status`, the census reads R2. So the top-level listing failing (STUB_LIST_FAIL)
# while the classification is trusted reaches the 0-reached PARTIAL branch with
# `POOL_SCOPE_NOTE` already saying "1 outside the sweep's eligible set (not
# DR-covered, not asserted)". The old note REPLACED that with "every org the pool
# would have named is asserted" — a sentence the line above it refutes, one line
# under a disclosure it dropped. Deleting the whole `R2_TEAM_COUNT = 0` branch
# left the suite green, so nothing could see it.
reset_case
export STUB_LIST_FAIL=1
# R2_TEAMS is irrelevant (the top-level listing never answers) — the census is 0
# by construction, which is the shape under test.
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_contains "$OUT" "eligibility scope: CONFIRMED — 1 org(s)" \
  "130b. the scope IS trusted on this run (the premise of the case)"
assert_contains "$OUT" "pool: PARTIAL (R2_LIST_OK=0) — 0 prefix(es) reached" \
  "130b. … and the census never ran, so the PARTIAL branch is the one under test"
assert_contains "$OUT" "prefix population UNKNOWN (0 reached)" \
  "130b. the unmeasured census is named, not read as an empty pool"
assert_contains "$OUT" "1 org(s) are outside the sweep's eligible set and are NOT asserted by this run" \
  "130b. … and the scope disclosure SURVIVES (it used to be replaced)"
assert_not_contains "$OUT" "0 outside the sweep's eligible set" \
  "130b. … without turning the loop-counted counter into a measurement"
assert_not_contains "$OUT" "every org the pool would have named is asserted" \
  "130b. … and the note never claims an assertion the line above refutes"

# The untrusted twin: same 0-reached census, but the scope is UNKNOWN, so the note
# must not pretend a confirmed disclosure it never read.
reset_case
export STUB_LIST_FAIL=1
export STUB_STATUS_BODY='{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"unknown":true,"last_sweep":{"last_sweep_at":"2026-08-09T23:30:00Z","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}'
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_contains "$OUT" "eligibility scope: UNKNOWN" \
  "130c. the scope is UNKNOWN on this run (the premise of the case)"
assert_contains "$OUT" "the scope is UNKNOWN, so nothing is excluded from the assertion" \
  "130c. … so the note states the UNKNOWN scope instead of a confirmed count"
assert_not_contains "$OUT" "are outside the sweep's eligible set and are NOT asserted" \
  "130c. … and it invents no confirmed disclosure for an unread classification"

# ── 131. #14981 review P3: the summary never reports an UNMEASURED pool ─────
# Every counter stays 0 when the preflight fails and the listing legs are
# skipped, so a bare "0 prefixes measured, 0 asserted stale" line would be the
# "unknown reads as empty" shape R2_LIST_OK exists to prevent.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_R2_DOWN=1
export STUB_STATUS_BODY="$(status_body true null null)"
run_driver
assert_contains "$OUT" "pool: NOT MEASURED (R2_OK=0) — freshness UNKNOWN, which is not an empty pool" \
  "131. an unprobed pool is named as UNKNOWN, never counted"
assert_not_contains "$OUT" "pool: 0 prefix(es) measured" \
  "131. … and no zero-count summary is printed for it"

# ── 132. #14981 review P2: a non-numeric watcher bound must not disarm §2 ───
# `WATCHER_STALE_MIN` feeds two DIFFERENT tests: a jq comparison in the scope gate
# (a bad value makes jq exit 2 ⇒ UNKNOWN ⇒ over-alert, harmless) and a `[ -gt ]` in
# the §2 `WATCHER_DOWN` age arm, where a bad value simply ERRORS behind `2>/dev/null`
# and the arm NEVER FIRES — silently disarming the supervision leg while the job
# stays green. The asymmetry is the whole defect: the same bad input is safe on one
# leg and mute on the other. The value is coerced ONCE (to the 30m default, the
# tighter/alerting-side bound) and the coercion is logged rather than swallowed.
reset_case
export BACKUP_WATCHER_STALE_MIN=abc
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 3000)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "132. a non-numeric bound still lets the §2 age arm fire (it was silent before)"
assert_contains "$OUT" "BACKUP_WATCHER_STALE_MIN='abc' is not whole minutes" \
  "132. … and the coercion is SAID, not swallowed"
unset BACKUP_WATCHER_STALE_MIN

# ── 132b. #14981 round-10 review P2: an ALL-DIGIT bound is bounded by WIDTH too ─
# The digit test at :118 is necessary and not sufficient: a value wider than the
# shell's integer passes it, and then the two legs diverge in the SILENCING
# direction — `[ "3000" -gt "999…" ]` errors (rc=2 ⇒ FALSE ⇒ no WATCHER_DOWN)
# while jq compares fine and trusts a 3000-minute-old snapshot as live, un-asserting
# a paying org. Deleting the width/range guard left the suite green (836 passed, 0
# failed) before this case, so nothing pinned the one thing standing between that
# value and the divergence.
reset_case
export BACKUP_WATCHER_STALE_MIN=9999999999999999999999
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":3000}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_contains "$OUT" "is above the 0-1440 minute range" \
  "132b. a wider-than-integer bound is refused by the WIDTH arm, and the refusal is logged"
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "132b. … so §2's age arm still fires (the raw `[ -gt ]` would error silently)"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "132b. … and the scope gate does not trust a 3000m-old classification"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "132b. … so BOTH tenants stay asserted (without the guard the out-of-scope one is un-asserted)"
unset BACKUP_WATCHER_STALE_MIN

# 132c. The UPPER range arm, and the low end that is deliberately ACCEPTED.
reset_case
export BACKUP_WATCHER_STALE_MIN=1441
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 5000)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_contains "$OUT" "is above the 0-1440 minute range" \
  "132c. an out-of-range numeric bound is refused and logged, not silently used"
# …and the SUBSTITUTED value is 30, not the rejected one. A 45m age is the only
# test that separates those two: with the substitution it is over the bound (so it
# reds and is untrusted), and if the range arm only LOGGED while honouring 1441 it
# would be trusted. A guard that substituted 60 instead of 30 reddens here too.
reset_case
export BACKUP_WATCHER_STALE_MIN=1441
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 45)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "132c. … and the bound really became 30 (a 45m age reds; honouring 1441 or substituting 60 would not)"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "132c. … on both legs"
unset BACKUP_WATCHER_STALE_MIN
# `0` is the TIGHTEST legal bound, so substituting 30 for it would LOOSEN both legs
# (at 0, a 5m age is stale and the scope is UNKNOWN; at the substituted 30, neither
# holds) — the one direction this gate exists to refuse. It must be HONOURED.
reset_case
export BACKUP_WATCHER_STALE_MIN=0
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 5)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_not_contains "$OUT" "is above the 0-1440 minute range" \
  "132c. a bound of 0 is accepted, not replaced (replacing it would loosen both legs)"
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "132c. … and at bound 0 a 5m-old heartbeat IS stale"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher not demonstrably live" \
  "132c. … and its classification is not trusted either — the tightest bound is honoured on both legs"
unset BACKUP_WATCHER_STALE_MIN
# …and the PADDED spelling of the same bound is the same bound. The width test
# counts characters, so `00000` tripped it and was replaced by 30 — turning an
# operator's `0` into the 30-minute window, the loosening direction this gate must
# never take (round-11 review measured it).
reset_case
export BACKUP_WATCHER_STALE_MIN=00000
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 5)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_not_contains "$OUT" "is above the 0-1440 minute range" \
  "132c. a ZERO-PADDED bound is stripped to its significant digits, not rejected by width"
assert_filed "$(cat "$LOG")" WATCHER_DOWN \
  "132c. … so `00000` still means 0, and a 5m-old heartbeat is still stale"
unset BACKUP_WATCHER_STALE_MIN


# ── 133. #14984: a DEGRADED eligibility read does not scope ─────────────────
# `_eligible_set` catches ANY exception, sets `eligible_degraded`, and returns
# the LAST-KNOWN-GOOD set (backup_watcher.py:603-613, the `except Exception` ->
# `resolved = None` -> `cached = self._known_eligible` path). The poll still
# completes and writes the heartbeat, so `running` and `age_minutes` are perfectly
# healthy: every liveness arm above passes while `per_team` is a cached
# classification, and an org that became eligible inside that window reads
# `not_eligible` and is silently un-asserted. The producer put the flag on its
# heartbeat long ago (:967) and in `_last_status` (:927) but never in /status's
# `watcher` block, so the driver could not require it — published now
# (hosted_api.py) and required here. Absent is not degraded: a producer that
# predates the publish must keep scoping exactly as before, or the gate would
# silently revert to whole-pool assertion for a reason no log line states.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
# teamA is FRESH on purpose (round-6 review P3): with a stale teamA the run was
# RC=1 whether or not the clause fired, so this row could not move with the guard
# it names. Now teamB's staleness is the ONLY thing that reds the run, and only
# when the degraded flag keeps teamB IN scope:
export R2_DEFAULT_LIST_A="$TS_RECENT"
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"stale","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"eligible_degraded":true}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "133. a DEGRADED eligibility read does not scope the leg"
assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher.eligible_degraded is true or not exactly false" \
  "133. … and the reason names the flag it refused"
assert_contains "$OUT" "a degraded/cached set, or a malformed flag" \
  "133. … and both causes it covers, so the operator is not sent to the wrong system"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "133. … so the out-of-scope tenant is still asserted (fail-open)"
# The mirror row, so the clause cannot be satisfied by ignoring the field: a
# CONFIRMED (`false`) read scopes exactly as it did before this clause existed.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST_A="$TS_RECENT"
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"eligible_degraded":false}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "133. a CONFIRMED eligibility read still scopes the leg"
assert_contains "$OUT" "eligibility scope: CONFIRMED — 1 org(s) outside the sweep's eligible set" \
  "133. … so the clause is not a blanket disable"

# ── 133b. #14981 round-7 review P3: a MALFORMED flag must not scope the leg ─
# The clause form `(.watcher.eligible_degraded != true)` treated any non-`true`
# value as CONFIRMED, so a string `"true"` or a number `1` SCOPED the leg — the
# silencing direction — while the correct form refuses both. Nothing pinned that
# difference: reverting to `!= true` left every assertion green, so the hardening
# was unobservable and could be undone silently. Both shapes are exercised here,
# and each must behave exactly like the boolean `true` arm above (fail open: the
# out-of-scope tenant is still asserted).
for bad_flag in '"true"' '1'; do
  reset_case
  export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
  export R2_DEFAULT_LIST_A="$TS_RECENT"
  export R2_DEFAULT_LIST="$TS_STALE"
  export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"ok","teamB":"not_eligible"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"eligible_degraded":%s}}' "$TS_RECENT" "$bad_flag")"
  export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
  run_driver
  assert_eq "$RC" 1 "133b. a MALFORMED eligible_degraded ($bad_flag) does not scope the leg"
  assert_contains "$OUT" "eligibility scope: UNKNOWN (watcher.eligible_degraded is true or not exactly false" \
    "133b. … it is refused as untrusted, not read as CONFIRMED ($bad_flag)"
  # #14981 round-10 review F6: this arm is reachable from a MALFORMED flag, where
  # no degraded read happened at all. The old sentence said the read "was
  # DEGRADED (a cached set, not this poll's census)" in BOTH cases, i.e. it sent
  # the operator to the watcher's eligibility provider for an app-side encoding
  # fault. The message must name the flag shape as well as the degraded read.
  assert_contains "$OUT" "a malformed flag" \
    "133b. … and the reason says the flag may be malformed, not only that the read was degraded ($bad_flag)"
  assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
    "133b. … so the out-of-scope tenant stays asserted (fail-open, $bad_flag)"
done

# ── 133c. #14981 round-10 review P3: `unknown:true` is not a classification ──
# The producer publishes `{"unknown": true, "r2_ok": false}` when a poll produced
# no classification at all, and it can still show a HEALTHY heartbeat: `last_poll_at`
# is an R2 object shared across instances, so a restarted app reads a recent stamp
# (backup_watcher.py sets `_last_status` with `unknown:True` and returns). Every
# liveness clause passes, `per_team` defaults to `{}`, and without this arm the gate
# publishes "CONFIRMED — 0 org(s) outside the sweep's eligible set" — a VERIFIED
# claim about a classification the run never read. No fixture carried an `unknown`
# key, so neutering the clause left the suite green (836 passed, 0 failed).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"unknown":true,"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_contains "$OUT" "eligibility scope: UNKNOWN (the watcher published no classification this poll" \
  "133c. unknown:true is reported as UNKNOWN, not as a confirmed empty exclusion set"
assert_not_contains "$OUT" "CONFIRMED — 0 org(s)" \
  "133c. … so the run never publishes a verified claim about a classification it did not read"

# ── 133d. #14981 round-10 review N4: EVERY non-false `unknown` shape refuses ──
# The clause was `(.unknown // false) != true`, i.e. the PRE-hardening form this
# file already replaced one arm below. `//` substitutes only on null/false, so
# `1`, `"true"`, `"yes"` and `0` all compare `!= true` as TRUE — jq compares
# TYPES, not truthiness — and every one of them was read as a CONFIRMED
# classification. Measured on jq-1.7: all four published
# `CONFIRMED — 0 org(s) outside the sweep's eligible set`, the same verified
# claim 133c exists to prevent, one token away from the sibling form. Both flag
# clauses now use ONE form, so a malformed flag cannot be hardened on one leg and
# trusted on the other.
for bad_unknown in '1' '0' '"true"' '"yes"'; do
  reset_case
  export R2_TEAMS=$'backups/teamA/'
  export R2_DEFAULT_LIST="$TS_RECENT"
  export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"unknown":%s,"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$bad_unknown" "$TS_RECENT")"
  export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
  run_driver
  assert_contains "$OUT" "eligibility scope: UNKNOWN (the watcher published no classification this poll" \
    "133d. a MALFORMED unknown ($bad_unknown) is not a classification"
  assert_not_contains "$OUT" "CONFIRMED — 0 org(s)" \
    "133d. … so it never publishes a confirmed zero for it ($bad_unknown)"
done
# The mirror row, so the clause cannot be satisfied by ignoring the field
# altogether: an ABSENT `unknown` is a producer that predates the publish and is
# still trusted, exactly as this clause's own comment claims.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_contains "$OUT" "eligibility scope: CONFIRMED — 0 org(s)" \
  "133d. an ABSENT unknown is still trusted (a producer that predates the publish)"

# ── 134. #15104 (Decision 1B): a DEPARTED org's prefix is disclosed, not
# asserted stale. An R2 prefix whose org has NO row in a CERTIFIED control-plane
# census is never written again (the sweep only archives orgs it enumerates), so
# asserting its age filed an alarm that could never resolve — measured
# 2026-12-04: 63 of 94 prefixes, 82% of the 77 asserted-stale set, which made
# POOL_MEASURED_FRESH unreachable and the recovery window INERT. It is NOT the
# #14981 class (an eligibility gate) and saying so would send a triager to the
# tier filter for an org that was DELETED.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST_A="$TS_STALE"
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed","teamB":"ok"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$RC" 0 "134. a departed org's stale prefix does NOT red the run"
assert_not_match "$(cat "$LOG")" '\[DR\] POOL_STALE' \
  "134. … and files no POOL_STALE for a pool nobody can ever rewrite"
assert_contains "$OUT" "team teamA: newest archive" \
  "134. … the departed prefix is still MEASURED (its age stays in the log)"
assert_contains "$OUT" "its organization no longer exists (departed org — no control-plane row), not counted" \
  "134. … and the exclusion names the REAL cause, not the eligibility gate"
assert_contains "$OUT" "departed orgs: CONFIRMED — 1 org(s) with NO row in the control-plane census" \
  "134. … and the population is DISCLOSED on its own line"
assert_contains "$OUT" "1 with no control-plane row (departed org, not asserted)" \
  "134. … and counted separately on the verdict line"
assert_contains "$OUT" "2 prefix(es) measured" "134. … every prefix is still measured"
assert_contains "$OUT" "asserted stale (> 90m)" \
  "134. … with the asserted-stale count still printed beside it"

# ── 135. #15104: the class is not a blindfold — an IN-CENSUS stale org still
# reds, and the pooled title counts ONLY it. This is the discriminating row: a
# fix that merely stopped asserting everything would pass 134 and fail here.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed","teamB":"stale"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "135. an IN-CENSUS stale org still reds the run"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "135. … the pooled title counts ONLY the live org"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*teamB — newest archive' \
  "135. … the body names the live org"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*teamA — newest archive' \
  "135. … and NOT the departed one"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*1 team prefix\(es\) belong to org\(s\) with NO row in the control-plane census' \
  "135. … while the body still DISCLOSES the departed population and its cause"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*are NOT erased' \
  "135. … and keeps the 1(A) erasure obligation visibly owed, not silently dropped"

# ── 135b. #15104 review 4: the CARRIED provenance MUST reach the incident body,
# not just the log line. `DEPARTED_OUT_COUNT` is incremented from carried labels
# too, so a body that unconditionally says "NO row in the control-plane census"
# publishes a CONFIRMED-sounding claim about a classification this run never
# read. Non-vacuity (measured by mutation): deleting the carried branch in
# registry-cron.sh leaves the suite green without this case — the disclosure can
# be removed silently, which is exactly what this row exists to prevent.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed","teamB":"stale"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"departed_carried":true}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "135b. a CARRIED departed population still reds on the live org"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*CARRIED population: this run.s census read could NOT certify these orgs' \
  "135b. … and the filed body carries its PROVENANCE, not a confirmed claim"
assert_not_match "$(cat "$LOG")" 'GH POST .*/issues .*census \(`per_team: departed`, #15104\)\. The sweep only' \
  "135b. … so the unqualified settled wording is not used for a carried population"

# ── 135c. The same provenance rule on the SWEEP_OFF arm, whose population clause
# asserted "have no control-plane row" from a count that also includes carried
# labels. Rows 3b/135 cover the certified wording; this one is reachable only
# with `enabled:false` AND a departed population, which no earlier case built.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":false,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed","teamB":"stale"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"departed_carried":true}}' "$TS_RECENT")"
run_driver
assert_eq "$RC" 1 "135c. off + a stale in-scope pool still reds"
assert_filed "$(cat "$LOG")" SWEEP_OFF_STALE "135c. … and files SWEEP_OFF_STALE"
assert_match "$(cat "$LOG")" 'are CARRIED as having no control-plane row \(this run.s census could not certify them\)' \
  "135c. … with the carried population labelled as CARRIED, not measured"

# ── 136. #15104 fail-open: NO `departed` label ⇒ the WHOLE pool is asserted,
# exactly as before. The rule is CREATES-vs-CARRIES (stated in full in the
# script header and in compute_status): a departure is only ever CREATED by a
# certified census, so an app that publishes no label creates nothing here and
# every prefix keeps its asserted label. A census-BLIND read can still CARRY a
# departure certified earlier — that is case 140's subject, not this one — and
# this case exists for the shape where the producer simply reports no such batch
# at all. A truncated census silencing the pool is the one outcome #15104
# forbids.
reset_case
export R2_TEAMS=$'backups/teamA/\tbackups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "136. no departed label ⇒ the stale pool still reds (fail-open)"
assert_not_contains "$OUT" "departed orgs: CONFIRMED" \
  "136. … and no departed population is published that was never measured"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 2 team' \
  "136. … so BOTH tenants are asserted"

# ── 137. #15104: an ALL-REFUSED departed population is UNKNOWN, never a measured
# zero — symmetric with the not_eligible arm. A payload whose only departed key
# is malformed cannot report "0 org(s) have no control-plane row": that is a
# VERIFIED claim about a classification this run did not read (the #14981
# round-10 shape, one population over). The prefix is therefore asserted.
reset_case
export R2_TEAMS=$'backups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamB\\n":"departed"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "137. an all-refused departed population asserts the prefix"
assert_contains "$OUT" "eligibility scope: UNKNOWN (every departed key failed the id-shape filter" \
  "137. … the scope is UNKNOWN, not a measured zero"
assert_not_contains "$OUT" "departed orgs: CONFIRMED" \
  "137. … and no departed population is published off a refused read"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "137. … so the prefix IS asserted (fail-open)"

# ── 138. #15104: a DROPPED verdict excludes NOTHING. The all-refused arm makes
# the scope UNKNOWN (SCOPE_TRUSTED=0) while the departed population was already
# extracted from the same payload. THE LIVE PROTECTION IS THE LOOP GATE — the
# exclusion is consulted only under `[ "$SCOPE_TRUSTED" = "1" ]` — and it is the
# ONLY one: the arm deliberately does not clear `DEPARTED_IDS` as well (review
# cycle 4 measured that two guards, each inert in isolation, made a case that
# reddened only for their conjunction). This case therefore PINS THE GATE: remove
# `[ "$SCOPE_TRUSTED" = "1" ]` and the stale prefix is silently excluded, the run
# exits 0 and both assertions below fail. Verified by mutation.
reset_case
# ⛔ The R2 prefix MUST be the departed org (teamB), or the regression cannot be
# observed: with an asserted prefix in the pool the run reds either way and the
# case proves nothing. This shape — every not_eligible key refused, one departed
# key measured — is the exact payload the P0 was reachable with.
export R2_TEAMS=$'backups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA\\n":"not_eligible","teamB":"departed"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_eq "$RC" 1 "138. a dropped scope verdict still asserts a stale prefix"
assert_contains "$OUT" "eligibility scope: UNKNOWN (every not_eligible key failed the id-shape filter" \
  "138. … the verdict is UNKNOWN, as the refusal says"
assert_not_contains "$OUT" "departed orgs: CONFIRMED" \
  "138. … and no departed population is published off an untrusted read"
assert_match "$(cat "$LOG")" 'GH POST .*/issues .*\[DR\] POOL_STALE — 1 team' \
  "138. … so the prefix IS asserted (the fail-open claim is true)"

# ── 139. #15104 review P2: a refused `departed` key is DISCLOSED, not silently
# dropped. With one departed key refused and one measured, the disclosure count
# must not read as the whole population (the #14981 round-10 defect, one
# population over) — and the refused prefix is asserted.
reset_case
# teamB is departed AND in the pool (so it is excluded); `teamC\n` is a second
# departed key the shape filter must refuse and disclose.
export R2_TEAMS=$'backups/teamB/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamB":"departed","teamC\\n":"departed"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":0}'
run_driver
assert_contains "$OUT" "1 departed key(s) failed the id-shape filter (asserted as in-scope, not counted)" \
  "139. … a refused departed key is disclosed on the scope line"
assert_contains "$OUT" "1 with no control-plane row (departed org, not asserted)" \
  "139. … while the measured departed prefix is excluded"
assert_eq "$RC" 0 "139. … so the run is not reddened by the departed pool"

# ── 140. #15104: a CARRIED departed population is disclosed as CARRIED, not as
# CONFIRMED. The class can be carried through a census read that could not certify
# it, so the count may be stale by hours; the app publishes that provenance
# (`/status` → `watcher.departed_carried`, the same seam as `eligible_degraded`)
# and the driver must not upgrade it into a verified claim.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"departed_carried":true}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_contains "$OUT" "departed orgs: CARRIED — 1 org(s)" \
  "140. a carried population is published as CARRIED"
assert_not_contains "$OUT" "departed orgs: CONFIRMED" \
  "140. … and never as CONFIRMED"
assert_eq "$RC" 0 "140. … while the exclusion itself still applies"

# ── 140b. #15104: an ABSENT provenance field reads as NOT carried (an app that
# predates the publish), and a MALFORMED one reads as CARRIED — a malformed flag
# can only make the disclosure more cautious.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_STALE"
export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1}}' "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_contains "$OUT" "departed orgs: CONFIRMED — 1 org(s)" \
  "140b. an absent provenance field reads as certified (pre-#15104 producer)"
for bad_carried in '1' '"true"' '"yes"'; do
  reset_case
  export R2_TEAMS=$'backups/teamA/'
  export R2_DEFAULT_LIST="$TS_STALE"
  export STUB_STATUS_BODY="$(printf '{"enabled":true,"config_error":null,"storage_error":null,"per_team":{"teamA":"departed"},"last_sweep":{"last_sweep_at":"%s","last_team_count":1},"watcher":{"running":true,"age_minutes":1,"departed_carried":%s}}' "$TS_RECENT" "$bad_carried")"
  export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
  run_driver
  assert_contains "$OUT" "departed orgs: CARRIED — 1 org(s)" \
    "140b. a malformed provenance flag ($bad_carried) is treated as CARRIED"
done

# ── 141. #3412: a DEFERRED filing inside the app's window files ALERTER_DOWN ──
# The app publishes `.alert_deferred` when `_become_filer` defers (its GitHub
# search failed, #3029). Before #3412 that event existed only as an ERROR log
# line, so the whole app-side alert path could be deaf while every heartbeat
# stayed healthy — the reason #3033 left ALERTER_DOWN writer-less.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
# The Telegram leg needs a token to fire at all (`telegram` is a no-op otherwise),
# and it is the HUMAN channel for this kind once the driver files it.
export TELEGRAM_BOT_TOKEN=stub-token TELEGRAM_CHAT_ID=stub-chat
export STUB_STATUS_BODY="$(alert_deferred_status_body true 120 1800)"
run_driver
assert_eq "$RC" 1 "141. a deaf alert path reds the run"
assert_filed "$(cat "$LOG")" "ALERTER_DOWN" \
  "141. a deferral inside the window files ALERTER_DOWN"
assert_contains "$OUT" "alert path DEFERRED a filing 120s ago (window 1800s" \
  "141. the log names the age and the app's window"
# ⛔ The filed BODY must carry REAL newlines. A double-quoted bash string does not
# expand `\n`, so `"…\n\n**What this means…"` sent jq the two literal characters
# `\` `n` and the issue rendered as ONE line with visible backslash-n — the triage
# doc an operator reads mid-outage. The stub logs the JSON payload, where the two
# cases are distinguishable: a literal backslash arrives JSON-escaped as `\\n`,
# a real newline as `\n`. Assert the DOUBLED form is absent (#15957 review).
assert_not_match "$(cat "$LOG")" '\\\\n' \
  "141. the filed body carries REAL newlines, not literal backslash-n"
# #15957 review P2: the triage paragraph must key on the NUMERIC status, because
# `last_error` publishes one type for 401/403/429/transport alike. Default
# fixture status is 403, and the 403 sentence must be the one that is filed.
assert_contains "$(cat "$LOG")" 'HTTP 403 FORBIDDEN' \
  "141. the filed triage keys on last_error_status, not the type name"
assert_contains "$(cat "$LOG")" 'GithubApiError' \
  "141. … and still names the exception TYPE beside it"
# #15957 review P3: the leg that ACTUALLY pages a human for a driver-filed kind.
# The app-side store test cannot cover it (the app never opens ALERTER_DOWN), so
# without this the kind's only production notification path had no guard at all.
assert_match "$(cat "$LOG")" 'TELEGRAM .*DR alert: ALERTER_DOWN' \
  "141. the human leg (Telegram) fires for a driver-filed ALERTER_DOWN"

# ── 142. #3412: a deferral OLDER than the window resolves it — on the SECOND ──
# The recovery evidence is the app's OWN measurement: no deferred filing within
# its published window. It rides the #3146 hysteresis, so the close needs
# DR_RECOVERY_STREAK consecutive healthy readings.
# ⛔ `STUB_GET_BODY` seeds the incident's own sentinel, and that is what makes the
# window ENFORCEABLE: `alert_streak_set` writes nothing to an object with no
# `issue_number`, and `resolve_global` then falls through its documented
# "count could NOT be persisted" arm and closes on ONE reading. Without the seed
# this case passed for a reason unrelated to the property it claims — it stayed
# green under a deleted hysteresis (#15957 review).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true 7200 1800)"
run_driver
assert_eq "$RC" 0 "142. a stale deferral stays green"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*ALERTER_DOWN" \
  "142. a deferral older than the window files nothing"
assert_contains "$OUT" "ALERTER_DOWN healthy reading 1/2" \
  "142. the FIRST healthy reading does not clear the incident"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "142. one healthy reading never resolves (no close)"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"healthy_streak":1' \
  "142. the recovery count is persisted on the incident object"

# …the SECOND consecutive healthy reading DOES clear it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true 7200 1800)"
run_driver
assert_eq "$RC" 0 "142. the second consecutive healthy run stays green"
assert_contains "$(cat "$LOG")" \
  "GH PATCH https://api.github.com/repos/daniel-ospina/tortoise/issues/321" \
  "142. a stale deferral self-heals the open incident once the window is reached"

# ── 142b. #3412: an OCTAL-leading window knob must not RESOLVE a live deferral ─
# `$((08 * 60))` is a hard error, and under this driver's `set -euo pipefail` it
# ABORTS the run before the sweep; `030` silently becomes 24 minutes. The first
# is fail-closed, the second fail-OPEN on the one arm whose job is to page — so
# the zeros are stripped either way (#15957 review: this comment previously
# claimed "08" left the string in place and let a 120s deferral resolve, which
# bash does not do).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export ALERT_DEFERRED_WINDOW_MIN=08
# The app publishes NO usable window, so the driver's own knob is the fallback.
export STUB_STATUS_BODY="$(alert_deferred_status_body true 120 null)"
run_driver
# The seeded incident means `file_alert` ADOPTS it rather than POSTing a second
# one, so the proof that the FILE arm (not resolve) was taken is the arm's own
# log line — plus the absence of the close asserted below.
assert_contains "$OUT" "— filing ALERTER_DOWN (job red)" \
  "142b. a leading-zero knob still takes the FILE arm for a 120s-old deferral"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "142b. a leading-zero knob never closes the incident"
assert_contains "$OUT" "window 480s" \
  "142b. \"08\" is read as 8 MINUTES (480s), never as a hard error that aborts the run"

# ── 143. #3412: an ABSENT block / unmeasured age changes NOTHING ──────────────
# `unknown` is not `fresh`. An older app during a rolling deploy carries no
# block, and a freshly deployed process carries `age_s: null` (the counters are
# per-process): filing on either would manufacture an outage, and resolving on
# either would erase a real one. This is also the control for the whole rest of
# the suite — no other case's status body carries the block, so no other case
# gained a GitHub call from this arm.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
# Seed the incident AND a streak one short of the window, so a resolve reached
# from here would close 321 on THIS poll — that PATCH is the discriminating
# evidence. ⛔ Never assert a `GH … ALERTER_DOWN` pattern here: a resolve logs
# `GH POST …/issues/N/comments {"body":"Resolved — …"}` then `GH PATCH …/issues/N`,
# and NEITHER names the kind, so the pattern cannot fail on the arm this case
# claims to guard (measured — the same defect 143b documents, left one case
# above it) (#15957 review).
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(status_body true null null)"
run_driver
assert_eq "$RC" 0 "143. an absent alert_deferred block stays healthy"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "143. an absent block must not RESOLVE an open incident"
# ⛔ NOT `assert_not_match "GH POST .*/issues {"`: with the incident seeded above a
# firing arm ADOPTS 321 and never reaches the create POST, so that assertion could
# not fail on the arm it claimed to guard (#15957 review — the same vacuity the
# comment above documents for 143b). The create-POST absence is already implied
# by the file arm's own log line, which `assert_contains "NOT MEASURED"` below
# catches in the positive direction.
assert_contains "$OUT" "alert path NOT MEASURED (age_s=absent" \
  "143. an absent block is logged as ABSENT (distinct from a present-but-null age)"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_STATUS_BODY="$(alert_deferred_status_body true null 1800)"
run_driver
assert_eq "$RC" 0 "143b. a null age (no deferral since boot) stays healthy"
# ⛔ Assert the CLOSE, never a `GH … ALERTER_DOWN` pattern. A resolve logs
# `GH POST …/issues/N/comments {"body":"Resolved — no deferred filing …"}` and then
# `GH PATCH …/issues/N`, and NEITHER line names the kind — so the original
# `GH (POST|PATCH) .*/issues(/[0-9]+)? .*ALERTER_DOWN` regex could not fail on the
# one arm it claimed to guard (measured: it does not match a real resolve log),
# leaving "a null age must not resolve" unguarded. What makes a resolve VISIBLE
# from here is the absence of a dedup object: this case does NOT seed
# `STUB_GET_BODY` (unlike 142/143/145b/146/147/148/150/151), so `alert_streak_set`
# skips it, returns 1, and `resolve_global` falls through its documented
# "recovery window could NOT be persisted" arm and CLOSES ON ONE READING — hence
# the PATCH is the discriminating evidence (#15957 review: the earlier comment
# credited a `healthy_streak` seed this case does not export).
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "143b. a null age must not resolve an open incident"
assert_contains "$OUT" "alert path NOT MEASURED (age_s=null" \
  "143b. a null age is logged as NOT MEASURED, never as fresh"

# ── 145. #3412: an UNUSABLE window must not read as "never degraded" ────────
# The app owns the window (published beside the counters so the two cannot
# drift), but a `window_s` of `null`/0 would mean "a deferral is never recent
# enough" — a FAIL-OPEN reading of a channel that just told us it is deaf. The
# driver falls back to its own bound (`ALERT_DEFERRED_WINDOW_MIN`, 30 min) and
# says so in the incident body. A garbage `age_s` is UNMEASURABLE instead: it
# must do neither (a non-numeric operand must never be read as `<= window`).
for bad_window in null 0; do
  reset_case
  export R2_TEAMS=$'backups/teamA/'
  export R2_DEFAULT_LIST="$TS_RECENT"
  export STUB_SWEEP_BODY='{"status":"backed_up"}'
  export STUB_STATUS_BODY="$(alert_deferred_status_body true 120 "$bad_window")"
  run_driver
  assert_eq "$RC" 1 "145. an unusable window_s=$bad_window still files (fail toward alerting)"
  assert_filed "$(cat "$LOG")" "ALERTER_DOWN" \
    "145. window_s=$bad_window falls back to the driver's own bound"
  assert_contains "$(cat "$LOG")" "which is not a usable window" \
    "145. window_s=$bad_window is disclosed in the filed body, not silently replaced"
done

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
# Same seeding as 143b: an open incident one healthy reading short of the close,
# so "no file, no resolve" is decided by a PATCH that WOULD otherwise happen.
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true '"abc"' 1800)"
run_driver
assert_eq "$RC" 0 "145b. a non-numeric age_s stays green"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "145b. a non-numeric age_s must not resolve an open incident"
assert_contains "$OUT" "alert path NOT MEASURED (age_s=unknown" \
  "145b. a non-numeric age_s is logged as UNMEASURABLE (unknown), never as absent or fresh"

# ── 146. #3412: a deferral the driver only SEES one run late still FILES ──────
# The sweep files its own incidents AFTER this arm has read `/status`
# (`POST /backups/sweep` is a later step of the same run), so a sweep-produced
# deferral is first observed a full run interval later, at an age of roughly
# `interval - sweep offset`. The workflow measures the server-side sweep at
# ~19-34 min, which puts that age at ~26-41 min: it straddles the app's 30 min
# window and, on a fast sweep, EXCEEDS it. Read against the window ALONE the arm
# took the RESOLVE branch — which no-ops when nothing is open — so an
# ALERTER_DOWN for a sweep-only kind could never be FILED at all. The bound is
# therefore window + one observation cycle; a bound may delay a CLEAR, never the
# alert (#15957 review P1).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
# One healthy reading short of the close, so a WRONG resolve is a visible PATCH.
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true 2400 1800)"
run_driver
assert_eq "$RC" 1 "146. a deferral seen one run late still reds the run"
assert_contains "$OUT" "— filing ALERTER_DOWN (job red)" \
  "146. a 40-minute-old deferral against a 30-minute window still FILES"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "146. … and it never resolves on that shape"

# ── 147. #3412: recovery needs a WHOLE observation cycle, then it does clear ──
# The other half of 146: the bound must not become a one-way latch. Past window
# + one full cycle nothing has been deferred for a complete observation, which is
# this signal's only recovery measurement.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true 6000 1800)"
run_driver
assert_eq "$RC" 0 "147. a deferral older than window + one cycle stays green"
assert_contains "$(cat "$LOG")" \
  "GH PATCH https://api.github.com/repos/daniel-ospina/tortoise/issues/321" \
  "147. … and it DOES resolve — the bound is not a one-way latch"

# ── 148. #3412: the app's OWN window is load-bearing, not decorative ─────────
# Every other case publishes 1800s, which is also the driver's fallback, so an
# arm that IGNORED `/status.window_s` and always used its own 30m default stayed
# green (measured by the reviewer: forcing the extraction to `null` left the
# whole suite green). Here the app says still-degraded for 9999s while the
# fallback would have said recovered, so the two readings DIVERGE — and the
# divergence is the fail-open direction (a driver ignoring the app would CLOSE a
# channel the app still calls deaf).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true 7200 9999)"
run_driver
assert_eq "$RC" 1 "148. the app's own (large) window still reds the run"
assert_contains "$OUT" "— filing ALERTER_DOWN (job red)" \
  "148. window_s=9999 FILES a 7200s-old deferral (the driver's own 1800s default would have resolved it)"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "148. … and it does not close the incident the app still calls degraded"
assert_contains "$OUT" "window 9999s" \
  "148. the app's window is the one the arm read, not a second copy of it"

# ── 150. #3412: a process that BOOTED while the incident was open must CLEAR it ──
# The counters are per-PROCESS (one uvicorn, no `--workers`) and the app redeploys
# on every push that touches `tortoise/**`, so a deploy landing while ALERTER_DOWN
# is open wipes them: `age_s` becomes null and there is no age to age out. Without
# this arm the incident is stranded OPEN for ever (alert rot — the runbook's own
# rule), and the NEXT genuine deafness is merely ADOPTED by `file_alert`, whose
# adopt path sends no Telegram — so the human channel would be silent for that
# episode. UPTIME is the discriminator the app publishes for exactly this.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true null 1800 0 7200)"
run_driver
assert_eq "$RC" 0 "150. a long-lived process with no deferral stays green"
assert_contains "$(cat "$LOG")" \
  "GH PATCH https://api.github.com/repos/daniel-ospina/tortoise/issues/321" \
  "150. a healthy process (0 deferrals, uptime past the bound) DOES clear a stranded ALERTER_DOWN"

# ── 151. …but a JUST-BOOTED process must clear nothing ──────────────────────
# The other half: `age_s: null` on a process that has only been up for two
# minutes is "no deferral YET", not "recovered" — clearing on it is the fresh-
# deploy erasure this whole arm exists to prevent.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true null 1800 0 120)"
run_driver
assert_eq "$RC" 0 "151. a freshly booted process stays green"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "151. a young process must NOT clear the incident on a null age"
assert_contains "$OUT" "alert path NOT MEASURED" \
  "151. … and the run says so instead of silently doing nothing"

# ── 153. …and a DRIFTED rendering of `count: 0` must still clear ─────────────
# `count` was the one numeric field compared as a raw STRING (`= "0"`), so a
# `/status` rendering it `0.0` never matched and the uptime escape hatch — the
# only clear available on a null-age shape — went permanently inert, which is the
# alert-rot direction case 150 exists to close. Latent rather than live today
# (the producer emits `0`), which is why it is pinned as a rendering.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true null 1800 0.0 7200)"
run_driver
assert_eq "$RC" 0 "153. a drifted count rendering stays green"
assert_contains "$(cat "$LOG")" \
  "GH PATCH https://api.github.com/repos/daniel-ospina/tortoise/issues/321" \
  "153. count=\"0.0\" is still read as ZERO deferrals, so the uptime clear fires"

# ── 149. #3412: the observation cycle tracks the SCHEDULE, not a feeling ─────
# `ALERT_DEFERRED_OBSERVATION_S` is one run interval, and the run interval is the
# workflow's cron. If either moves alone the bound silently tightens back toward
# the 146 shape, so the pair is pinned together.
assert_file_match "$DRIVER" 'ALERT_DEFERRED_OBSERVATION_S=3600' \
  "149. the observation cycle is one hour"
assert_file_match "$SCRIPT_DIR/../workflows/registry-backup-cron.yml" "cron: '17 \* \* \* \*'" \
  "149. … and the schedule it tracks is hourly (moving the cron reds this pin, not the bound)"

# ── 154. #3412: an UNMEASURABLE age must never enter the uptime fallback ────
# The uptime arm exists for `age_s: null` — the app's own "no deferral since
# boot". An `unknown` age (a PRESENT value this driver cannot parse: schema drift,
# a rewritten block, a proxy's error body shaped as JSON) is a DIFFERENT state, and
# admitting it closes a live incident on a shape that just proved the channel is
# not reporting normally — and deletes its dedup sentinel, so the alert then flips
# ✅/🚨 every run. The analytics arm above states the same rule: a
# present-but-unmeasurable measurement is not an absent one. Measured before the
# gate: `age_s:"abc"`, `count:0`, `uptime:7200` closed the incident.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
export STUB_STATUS_BODY="$(alert_deferred_status_body true '"abc"' 1800 0 7200)"
run_driver
assert_eq "$RC" 0 "154. an unmeasurable age with a long uptime stays green"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "154. an UNKNOWN age must not resolve — even with count 0 and uptime past the bound"
assert_contains "$OUT" "alert path NOT MEASURED" \
  "154. … and the run reports it as not measured"

# ── 155. #3412: a block MISSING `age_s` is `unknown`, not the app's `null` ────
# `.alert_deferred.age_s` is `null` BOTH when the key is explicitly null and when
# it is ABSENT, so without `has("age_s")` a block whose key was dropped or renamed
# (`age_seconds`) classified as the app's own "no deferral since boot" — the exact
# `null` shape — and then CLOSED a live incident on a block that proves it is not
# the app's (#15957 review). A missing key is unmeasurable, and unmeasurable
# resolves nothing.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_SWEEP_BODY='{"status":"backed_up"}'
export STUB_GH_LIST_BODY="[{\"number\":321,\"title\":\"[DR] ALERTER_DOWN — the app's alert path deferred filing\"}]"
export STUB_GET_BODY='{"kind":"ALERTER_DOWN","issue_number":321,"healthy_streak":1}'
# The app-shaped block with the `age_s` key REMOVED (every other field present).
export STUB_STATUS_BODY="$(alert_deferred_status_body true null 1800 0 7200 | jq -c 'del(.alert_deferred.age_s)')"
run_driver
assert_eq "$RC" 0 "155. a block with no age_s key stays green"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/321" \
  "155. a MISSING age_s is unmeasurable — it must not close a live incident"
assert_contains "$OUT" "age_s=unknown" \
  "155. … and the log names it unknown, not a healthy-looking null"

# ── 152. #3412: the triage text keys on the STATUS CODE, not the type name ───
# `github_issue._request` wraps EVERY GitHub failure into `GithubApiError`, so
# `last_error` publishes the SAME string for an expired PAT (401), a search quota
# (403/429) and a transport fault (0). The filed body used to tell the operator to
# choose between a quota and an auth branch — a choice that field cannot support,
# steering an expired token toward "wait it out under a filing storm"
# (#15957 review P2). Each status must select its OWN sentence, and no other.
for pair in \
  '401|HTTP 401 UNAUTHORIZED|HTTP 429' \
  '429|HTTP 429|HTTP 401 UNAUTHORIZED' \
  '0|transport failure (no HTTP status)|HTTP 403 FORBIDDEN' \
  '"403"|no numeric status|HTTP 401 UNAUTHORIZED'; do
  st="${pair%%|*}"; rest="${pair#*|}"
  want="${rest%%|*}"; unwanted="${rest#*|}"
  reset_case
  export R2_TEAMS=$'backups/teamA/'
  export R2_DEFAULT_LIST="$TS_RECENT"
  export STUB_SWEEP_BODY='{"status":"backed_up"}'
  # count=1 + uptime=120: the FILE arm fires, so the filed body is in $LOG.
  export STUB_STATUS_BODY="$(alert_deferred_status_body true 120 1800 1 120 "$st")"
  run_driver
  assert_eq "$RC" 1 "152. last_error_status=$st reds the run"
  assert_contains "$(cat "$LOG")" "$want" \
    "152. last_error_status=$st selects its own triage sentence"
  assert_not_contains "$(cat "$LOG")" "$unwanted" \
    "152. … and never the sentence belonging to another status"
  assert_contains "$(cat "$LOG")" 'GithubApiError' \
    "152. … with the exception TYPE still named beside it"
done

# ── 144. #3412 x #3820 D5a: the alert path fires with the sweep OFF ──────────
# A deliberately paused sweep must not be able to hide a dead alert channel: a
# paused deployment still wants to page when something else breaks.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(alert_deferred_status_body false 60 1800)"
run_driver
assert_eq "$RC" 1 "144. a deaf alert path reds a deliberately-paused sweep"
assert_filed "$(cat "$LOG")" "ALERTER_DOWN" \
  "144. the alert-path check is NOT gated on BACKUP_SWEEP_ENABLED (D5a)"


# ── 156. #11154: ONE transient skip stays green, counts durably, files nothing ─
# #10234's ruling is preserved: a sweep `driver_timeout` with a fresh completion
# stamp is GREEN. The skip is still recorded in the durable R2 counter so a
# persistent streak can escalate later.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 0 "156. a single transient skip stays GREEN (#10234 invariant)"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "156. a single skip files no incident"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues .*RIDE_ALONG_UNVERIFIED" "156. no RIDE_ALONG_UNVERIFIED issue"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/" "156. a skip never resolves anything"
assert_contains "$OUT" "sweep skipped (status=driver_timeout)" "156. the skip is still logged"
assert_match "$OUT" "consecutive skipped runs: 1" "156. the skip counter is incremented and logged"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":1' \
  "156. the durable R2 counter records consecutive_skips=1"
assert_not_contains "$(cat "$LOG")" "RIDE_ALONG_UNVERIFIED" \
  "156. below threshold nothing names RIDE_ALONG_UNVERIFIED in a filing"

# ── 157. #11154: persistent skips file a dedup'd incident at the threshold ──
# The sweep itself is GREEN on every run (fresh completion stamp), yet the
# ride-alongs never execute. Below threshold stays green; at the threshold the
# incident files/dedups naming the exact skip count and the last confirmed run.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":4,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T04:00:00Z","last_skip_status":"driver_timeout","last_confirmed_at":"2026-12-19T23:00:00Z","last_confirmed_purge_at":"2026-12-19T23:00:00Z","last_confirmed_reconcile_at":"2026-12-19T23:00:00Z"}'
run_driver
assert_eq "$RC" 0 "157. 5 consecutive skipped runs is still below the default 6 threshold"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":5' "157. the counter advances to 5"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "157. below threshold files nothing"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":5,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T04:00:00Z","last_skip_status":"driver_timeout","last_confirmed_at":"2026-12-19T23:00:00Z","last_confirmed_purge_at":"2026-12-19T23:00:00Z","last_confirmed_reconcile_at":"2026-12-19T23:00:00Z"}'
run_driver
assert_eq "$RC" 1 "157. the 6th consecutive skip files the incident and reds the run"
assert_filed "$(cat "$LOG")" RIDE_ALONG_UNVERIFIED "157. a persistent green-sweep skip files RIDE_ALONG_UNVERIFIED"
assert_contains "$(cat "$LOG")" "skipped for 6 consecutive hourly run(s)" "157. the incident body names the exact skip count (6)"
assert_contains "$(cat "$LOG")" "erasure/revocation ride-alongs skipped" "157. the reason phrase is published"
assert_contains "$(cat "$LOG")" "Last confirmed both-legs success: 2026-12-19T23:00:00Z" "157. the last confirmed run is published"
assert_contains "$(cat "$LOG")" "A green sweep run is NOT evidence that erasure or revocation ran" "157. the body says a green sweep is not execution evidence"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "157. the sweep arm itself stayed green (no SWEEP_NO_COVERAGE filed)"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":6' "157. the durable counter records 6"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/" "157. filing never auto-resolves the incident"

# A credential shape smuggled into a state field must not be published raw in
# the public incident body.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":5,"first_skipped_at":"TOKEN=supersecretvalue","last_skipped_at":"2026-12-20T04:00:00Z","last_skip_status":"driver_timeout","last_confirmed_at":"TOKEN=supersecretvalue","last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
run_driver
assert_eq "$RC" 1 "157. the threshold incident files on a corrupt-shaped state"
assert_filed "$(cat "$LOG")" RIDE_ALONG_UNVERIFIED "157. the incident still files"
assert_not_contains "$(grep 'GH POST .*/issues' "$LOG")" "supersecretvalue" "157. a credential shape in a state field is never published raw"
assert_contains "$(grep 'GH POST .*/issues' "$LOG")" "<redacted>" "157. the published state field is redacted"

# The threshold is configurable (and bound in the workflow for its only caller).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":1,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T01:00:00Z","last_skip_status":"driver_timeout","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
export RIDE_ALONG_MAX_SKIP_RUNS=2
run_driver
assert_eq "$RC" 1 "157. RIDE_ALONG_MAX_SKIP_RUNS=2 escalates on the 2nd skip"
assert_filed "$(cat "$LOG")" RIDE_ALONG_UNVERIFIED "157. the configured threshold is honoured"
assert_contains "$(cat "$LOG")" "skipped for 2 consecutive hourly run(s)" "157. the incident names the configured count"
assert_file_match "$SCRIPT_DIR/../workflows/registry-backup-cron.yml" 'RIDE_ALONG_MAX_SKIP_RUNS: \$\{\{ vars\.RIDE_ALONG_MAX_SKIP_RUNS \}\}' \
  "157. the threshold knob is bound in the workflow env (reachable from its only caller)"

# ── 158. #11154: a confirmed both-leg success resets the counter + resolves ──
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":6,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T06:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
run_driver
assert_eq "$RC" 0 "158. a confirmed both-leg success stays green"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "158. both legs succeeding resolves the open RIDE_ALONG_UNVERIFIED incident"
assert_match "$(cat "$LOG")" "AWS delete-object key=ops/alerts/RIDE_ALONG_UNVERIFIED/_.json" "158. delete-to-resolve drops its dedup sentinel"
assert_match "$(cat "$LOG")" 'AWS put-object key=ops/ride-along-state.json' "158. the state object is rewritten on confirmed success"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":0' "158. the skip counter resets to 0 on confirmed success"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"last_confirmed_at":"20[0-9][0-9]-' "158. the last confirmed success timestamp is persisted"
assert_match "$OUT" "ride-along confirmed — both legs executed and succeeded" "158. the confirmation is logged"

# ── 159. #11154: a skip or a PARTIAL leg failure never resolves the incident ──
# A skip gathers no leg evidence; a run where only one leg succeeds is NOT
# erasure+revocation evidence (#4612 semantics). Neither may close
# RIDE_ALONG_UNVERIFIED. A partial run did NOT skip the legs, though, so it
# breaks the consecutive-SKIP streak (counter reset to 0).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":1,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T01:00:00Z","last_skip_status":"already_running","last_confirmed_at":"2026-12-19T23:00:00Z","last_confirmed_purge_at":"2026-12-19T23:00:00Z","last_confirmed_reconcile_at":"2026-12-19T23:00:00Z"}'
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
run_driver
assert_eq "$RC" 0 "159. a held-lock skip stays green below threshold"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "159. a skip must not resolve RIDE_ALONG_UNVERIFIED"
assert_not_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":0' "159. a skip must not reset the counter to 0"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":2' "159. a skip increments the counter instead"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_CODE=500
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":6,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T06:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
run_driver
assert_eq "$RC" 1 "159. a partial leg failure is still RED (RECONCILE_FAILED)"
assert_filed "$(cat "$LOG")" RECONCILE_FAILED "159. the failing leg files its own incident"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "159. a partial failure must NOT resolve RIDE_ALONG_UNVERIFIED"
assert_match "$(cat "$LOG")" 'AWS put-object key=ops/ride-along-state.json' "159. the non-skip run rewrites the skip state"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":0' "159. the non-skip run breaks the consecutive-skip streak (counter reset)"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"last_confirmed_at":null' "159. a partial failure does not claim a confirmed both-leg success"
assert_contains "$OUT" "the skip streak is broken (counter reset); RIDE_ALONG_UNVERIFIED left unchanged" "159. the partial run says why the incident stays open"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_PURGE_BODY='{"status":"already_running","purged":[]}'
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":6,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T06:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
run_driver
assert_eq "$RC" 0 "159. purge queued behind a held lock is not a failure"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "159. purge already_running is NOT erasure evidence — RIDE_ALONG_UNVERIFIED stays open"
assert_match "$(cat "$LOG")" 'AWS put-object key=ops/ride-along-state.json' "159. the non-skip run rewrites the skip state"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":0' "159. a non-skip run breaks the consecutive-skip streak (counter reset)"

# ── 160. #11154: unreadable/corrupt/unwritable state fails HONESTLY ─────────
# Never silently treat a read error as skips == 0: the run is RED, no fabricated
# counter is written, and no threshold incident is invented from an unknown count.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE_READ_FAIL=1
run_driver
assert_eq "$RC" 1 "160. an unreadable skip state makes the skip run RED"
assert_contains "$OUT" "ride-along skip state UNREADABLE" "160. the unreadable state is named loudly"
assert_contains "$OUT" "NOT counted as zero" "160. it is explicitly not treated as zero skips"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/ride-along-state.json" "160. an unreadable state is never overwritten with a fabricated counter"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "160. no incident is invented from an unknown count"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/" "160. no incident is resolved on an unreadable state"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE='not valid json'
run_driver
assert_eq "$RC" 1 "160. a CORRUPT skip state also makes the skip run RED"
assert_contains "$OUT" "UNREADABLE/CORRUPT" "160. corruption is named as corruption"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/ride-along-state.json" "160. corrupt state is not reset to 0"

# A finite-but-absurd counter (1e24) is CORRUPT, not a number to compare: jq's
# floor check accepts a float and bash `[ -ge ]` would error and fail OPEN.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":1e24}'
run_driver
assert_eq "$RC" 1 "160. an out-of-range skip counter is CORRUPT and reds the run"
assert_contains "$OUT" "UNREADABLE/CORRUPT" "160. the out-of-range counter is named corrupt, not compared"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/ride-along-state.json" "160. an out-of-range counter is not rewritten"

# Two concatenated JSON objects are also corrupt: jq without slurp would accept
# the first and emit both, letting a success rewrite a multi-object state file.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE=$'{"version":1,"consecutive_skips":2}\n{"version":1,"consecutive_skips":3}'
run_driver
assert_eq "$RC" 1 "160. two concatenated state objects are CORRUPT and red the run"
assert_contains "$OUT" "UNREADABLE/CORRUPT" "160. the multi-value state is named corrupt"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/ride-along-state.json" "160. a multi-value state is not rewritten"

# A confirmed both-leg success whose state write FAILS still resolves on this
# run's own leg evidence, but must not claim a counter reset that did not persist.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":6,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T06:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
export STUB_RIDE_ALONG_STATE_PUT_FAIL=1
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
run_driver
assert_eq "$RC" 1 "160. a success whose state write fails reds the run"
assert_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "160. the success still resolves on its own leg evidence"
assert_not_contains "$(cat "$LOG")" "skip counter reset" "160. a failed state write must not claim the counter was reset"
assert_not_contains "$(cat "$LOG")" "the skip counter was reset at" "160. the resolve comment must not claim a reset that did not persist"
assert_contains "$OUT" "the counter was NOT reset" "160. the log says the counter was not reset"

# Same honesty on a partial leg failure: the non-skip run could not persist its
# streak reset, so it must not claim the counter was reset either.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RECONCILE_CODE=500
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":6,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T06:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
export STUB_RIDE_ALONG_STATE_PUT_FAIL=1
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
run_driver
assert_eq "$RC" 1 "160. a partial failure whose streak reset write fails reds the run"
assert_contains "$OUT" "the state could NOT be persisted (counter NOT reset)" "160. the partial branch says the counter was NOT reset"
assert_not_contains "$OUT" "the skip streak is broken (counter reset)" "160. the partial branch must not claim a reset that did not persist"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "160. RIDE_ALONG_UNVERIFIED still stays open"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
export STUB_RIDE_ALONG_STATE_PUT_FAIL=1
run_driver
assert_eq "$RC" 1 "160. an unwritable skip state makes the run RED"
assert_contains "$OUT" "could NOT be written" "160. the state write failure is named loudly"
assert_contains "$OUT" "InternalError" "160. the write failure carries the AWS cause, not just a generic message"
assert_not_match "$(cat "$LOG")" "GH POST .*/issues \{" "160. a write failure below threshold invents no incident"

reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
set +e
NOAWSSKIPOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
NOAWSSKIPRC=$?
set -e
assert_eq "$NOAWSSKIPRC" 1 "160. a skip with the aws CLI missing stays RED (no fabricated state)"
assert_contains "$NOAWSSKIPOUT" "skip state UNKNOWN: the aws CLI is missing" "160. the missing CLI leaves the skip state honestly UNKNOWN"
assert_not_contains "$NOAWSSKIPOUT" "consecutive skipped runs: 1" "160. it never invents a counter it could not persist"
assert_not_match "$(cat "$LOG")" "AWS put-object key=ops/ride-along-state.json" "160. no state write is attempted without the CLI"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "160. it never resolves RIDE_ALONG_UNVERIFIED without R2 evidence"

# A CLI-less run whose two HTTP legs both succeed must NOT claim to resolve:
# the CLI-missing arm defers the close to a CLI-present run (#12135).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null)"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export GH_ISSUE_RIDE_ALONG_UNVERIFIED=91
set +e
NOAWSSUCCESSOUT="$(PATH="$FIX/noaws" "$DRIVER" 2>&1)"
NOAWSSUCCESSRC=$?
set -e
assert_eq "$NOAWSSUCCESSRC" 1 "160. a CLI-less both-leg success stays RED"
assert_contains "$NOAWSSUCCESSOUT" "skip counter NOT reset and RIDE_ALONG_UNVERIFIED left unchanged" "160. the CLI-missing arm defers the close instead of resolving"
assert_not_match "$(cat "$LOG")" "GH PATCH .*/issues/91" "160. it never resolves RIDE_ALONG_UNVERIFIED with the aws CLI missing"

# ── 161. #17259: a transient no-report sweep is retried within the budget ───
# A deploy restart cancels the in-flight POST and answers empty/plain-500.
# The retry must complete the sweep, run the ride-alongs, and file NOTHING.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_STALE")"
export STUB_SWEEP_FAIL_FIRST=1
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":1,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T01:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
run_driver
assert_eq "$RC" 0 "161. a transient sweep failure recovered by retry is GREEN"
assert_contains "$OUT" "sweep attempt 1/4 returned no readable report" "161. the retry is auditable"
assert_contains "$OUT" "sweep status: backed_up" "161. the successful retry report is read"
assert_not_contains "$(cat "$LOG")" "SWEEP_NO_COVERAGE" "161. no SWEEP_NO_COVERAGE incident is fabricated"
assert_contains "$OUT" "purge ride-along OK" "161. the retried sweep reaches the purge ride-along"
assert_contains "$OUT" "reconcile ride-along OK" "161. the retried sweep reaches the reconcile ride-along"
assert_contains "$OUT" "ride-along confirmed" "161. the skip state is readable/writable on success"
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 2 "161. exactly two sweep attempts were made"

# ── 162. #17259: a persistent no-report still fails CLOSED after retries ────
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='Internal Server Error'
run_driver
assert_eq "$RC" 1 "162. a persistent 500 still reds the run"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "162. a persistent no-report still files SWEEP_NO_COVERAGE"
assert_contains "$OUT" "sweep attempt 3/4 returned no readable report" "162. retries are bounded"
assert_contains "$OUT" "sweep returned no readable report" "162. the final verdict names the unreadable report"
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 4 "162. the attempt ceiling is respected"

# ── 163. #17259: get-object metadata on stdout is not read as state body ────
# The stub mirrors the real CLI (body to outfile, metadata JSON on stdout);
# a valid state must read cleanly and increment, never report CORRUPT.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"already_running"}'
export STUB_RIDE_ALONG_STATE='{"version":1,"consecutive_skips":1,"first_skipped_at":"2026-12-20T00:00:00Z","last_skipped_at":"2026-12-20T01:00:00Z","last_skip_status":"already_running","last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
run_driver
assert_eq "$RC" 0 "163. a valid skip-state reads cleanly despite CLI stdout metadata"
assert_not_contains "$OUT" "UNREADABLE/CORRUPT" "163. the state is not misreported as corrupt"
assert_contains "$OUT" "consecutive skipped runs: 2" "163. the counter increments from the read state"
assert_match "$(cat "$LOG")" 'AWS put-object body=.*"consecutive_skips":2' "163. the incremented counter is persisted"

# ── 164. #17259 review: retry does not hide/convert fail-closed shapes ─────
# rc=28 (our own ceiling) is terminal: never retried.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=28
run_driver
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 1 "164. rc=28 is never retried"
assert_not_contains "$OUT" "retrying in" "164. no retry was attempted for rc=28"
assert_contains "$OUT" "sweep status: driver_timeout" "164. rc=28 keeps its driver_timeout shape"

# A readable app report is terminal (even status=error): never retried.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"error"}'
run_driver
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 1 "164. a readable error report is never retried"
assert_not_contains "$OUT" "retrying in" "164. no retry was attempted for a readable report"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "164. a readable error still files SWEEP_NO_COVERAGE"

# A readable report delivered with a NON-ZERO transport rc is still terminal:
# the sweep already ran and reported, so a retry must not re-run it.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=56
export STUB_SWEEP_RC_BODY='{"status":"backed_up","teams_backed_up":1}'
run_driver
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 1 "164. a readable report on a non-zero transport rc is never retried"
assert_not_contains "$OUT" "retrying in" "164. no second sweep is issued after a readable report"

# A truncated report with the same transport failure still permits retries.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_RC=56
export STUB_SWEEP_RC_BODY='{"status":"backed_up"'
run_driver
assert_contains "$OUT" "retrying in" "164. a truncated report on a non-zero transport rc is retried"
if [ "$(wc -l < "${LOG}.sweep_calls")" -le 1 ]; then
  assert_eq 1 ">1" "164. a truncated report triggers multiple sweep calls"
fi

# A retry that ends in rc=28 preserves the earlier transport failure rather
# than letting driver_timeout soften the classification.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_FAIL_FIRST=1
export STUB_SWEEP_FAIL_FIRST_RC=56
export STUB_SWEEP_RC=28
run_driver
assert_eq "$RC" 1 "164. transport failure then retry-timeout stays RED"
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 2 "164. one retry ran before the budget timeout"
assert_contains "$OUT" "preserving the earlier no-readable-report failure" "164. the earlier failure is preserved"
assert_contains "$OUT" "sweep status: transport_error" "164. the final shape is the earlier transport_error, not driver_timeout"
assert_not_contains "$OUT" "sweep status: driver_timeout" "164. retry timeout does not downgrade the shape"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "164. the preserved failure still files SWEEP_NO_COVERAGE"

# Malformed/overflowing retry knobs fall back safely (no bash test overflow).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='Internal Server Error'
export SWEEP_MAX_ATTEMPTS=99999999999999999999
export SWEEP_RETRY_DELAY_S=99999999999999999999
export SWEEP_RETRY_MIN_REMAINING_S=bogus
run_driver
assert_eq "$RC" 1 "164. malformed retry knobs still fail closed"
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 4 "164. an overflowing attempts knob falls back to 4"
assert_contains "$OUT" "retrying in 15s" "164. an overflowing delay knob falls back to 15s"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "164. malformed retry knobs still file SWEEP_NO_COVERAGE"
unset SWEEP_MAX_ATTEMPTS SWEEP_RETRY_DELAY_S SWEEP_RETRY_MIN_REMAINING_S

# A transport failure followed by soft empty responses must not downgrade to
# empty_response (which can be green on a fresh completion stamp).
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_FAIL_FIRST=1
export STUB_SWEEP_FAIL_FIRST_RC=56
export STUB_SWEEP_BODY='   '
run_driver
assert_eq "$RC" 1 "164. transport then empty responses stays RED"
assert_eq "$(wc -l < "${LOG}.sweep_calls" | tr -d ' ')" 4 "164. all retry attempts ran"
assert_contains "$OUT" "preserving the earlier no-readable-report failure" "164. the more severe earlier failure is preserved"
assert_contains "$OUT" "sweep status: transport_error" "164. transport_error is not masked by empty_response"
assert_not_contains "$OUT" "sweep status: empty_response" "164. soft shape does not replace transport_error"
assert_filed "$(cat "$LOG")" SWEEP_NO_COVERAGE "164. the preserved transport failure files SWEEP_NO_COVERAGE"

# Leading-zero budget values are normalized before arithmetic (bash octal trap).
# 0900 is not valid octal, so an unstripped value aborts the driver.
reset_case
export R2_TEAMS=$'backups/teamA/'
export R2_DEFAULT_LIST="$TS_RECENT"
export STUB_STATUS_BODY="$(status_body true null null true 1 "$TS_RECENT")"
export STUB_SWEEP_BODY='{"status":"backed_up","teams_backed_up":1}'
export SWEEP_TIMEOUT_S=0900
run_driver
assert_eq "$RC" 0 "165. a leading-zero SWEEP_TIMEOUT_S still runs cleanly"
assert_contains "$OUT" "sweep status: backed_up" "165. leading-zero budget reaches a normal sweep report"
assert_not_contains "$OUT" "value too great for base" "165. no octal arithmetic error"
unset SWEEP_TIMEOUT_S

echo ""
echo "registry-cron.test.sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
