---
title: "Registry/Knowledge-Graph Backup DR — Runbook (#596)"
type: operations
domain: platform
doc_status: live
created: 2026-08-08
issue: 596
ownedBy: epistemic-team
subjects:
  team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: tortoise-hosted-platform
---

# Registry/Knowledge-Graph Backup DR — Runbook (#596)

> **Retention/deletion windows:** the single source of truth is `docs/retention-and-deletion.md`. Do not restate a window here — link that document.

> "registry" naming is retained from the registry-era design — the content is
> **per-team knowledge graphs** (control-plane metadata migrates to Supabase
> under #669). Since #2313 the sweep covers EVERY active graph of a team
> (the default + custom graphs), each with its own archives, state, retention
> and staleness incidents.

## #2304 trash lifecycle & purge (delete = quarantine → grace → erasure)

Since #2304, deleting a CUSTOM graph (DELETE /v1/graphs/{id}) is a QUARANTINE,
not a removal: the row is tombstoned (status='deleted' + deleted_at stamped on
BOTH lanes) and the graph enters the team's Trash for a **7-day recovery
window** (owner-restorable via POST /v1/graphs/trash/{id}/restore — owner/admin
session only; keys stay revoked). The default graph can never be deleted.

**Purge** (physical erasure) runs on demand via the internal endpoint:

    curl -m 300 -X POST $API/v1/internal/backups/purge \
      -H "Authorization: Bearer $INTERNAL_KEY" \
      -H "Content-Type: application/json"
    # -m 300: /v1/internal/ is exempt from the app's 10 s transport wait bound
    # (#4939), so THIS timeout is the only bound on the request. Always pass one.
    # The JSON Content-Type is NOT what makes the body parse (the handler parses
    # whatever is there) but send it anyway — a body sent without it is exactly
    # how the mirror check below silently read the wrong bucket once.
    # optional {"grace_days": N} (1..365) for drills; default 7

Per expired tombstone (deleted_at <= now - 7d; legacy tombstones with no
deleted_at count as past-grace) the purge: (1) re-verifies the row is STILL an
unpurged tombstone (a restored graph is never erased — race guard); (2) drops
the data-plane namespace (GRAPH.DELETE via select_graph(ns).delete(); an absent
graph is success — idempotent); (3) deletes the graph's backup artifacts —
nested pool `backups/{org_id}/{gid}/`, per-graph ops state
`ops/teams/{team}/graphs/{gid}/`, and legacy FLAT archives resolved through the
#2370 classification index; (4) stamps the row `purged_at` (row KEPT — audit
tombstone; the trash list stops listing it; restore returns 410).

The namespace ownership guard: only `org_{org_id}_{graph_id}` namespaces are
dropped — a namespace that no longer maps to the tombstoned id (re-occupied by
a live graph) is RETAINED and the row is stamped `purged_residual:true` for
operator review. Artifact-deletion errors never fail the namespace drop; they
are logged for operator follow-up (the row is stamped regardless).

**Restore/purge serialization:** the restore endpoint takes the per-team sweep
lock (`_sweep_team_lock`, timed 20s via to_thread — never blocks the event
loop) around its probe+flip; the purge/sweep hold the same lock per team, so a
restore racing a purge cannot interleave. A lock timeout returns 503.

**Cadence:** the purge rides the hourly driver (registry-cron.sh step 5,
wired by #2317) so past-window trash is erased within a day of expiry — the
runbook's erase claim is honored by the scheduler, not by operator memory. A
purge body of status ``errors`` (per-tombstone failures — row kept as the
retry anchor), a non-2xx response, or the driver's own `-m 300` ceiling being
hit fails the driver run loudly (red job) **and files a dedup'd `PURGE_FAILED`
incident** (#4612) — never a silent skip, and no longer log-only.

## RPO / RTO contract (#2317)

**Cadence is HOURLY, not daily.** The product/pricing flag is named
``hourly_backups`` (renamed from the registry-era ``daily_backups`` in
#2317 — it understated the delivered cadence; it is pre-launch, "planned"/
false on every tier today). The driver cron (`registry-backup-cron.yml`,
`17 * * * *`) + per-graph sweep → **RPO ≤ 1 h typical / ≤ 2 h worst-case**
(#596 §3.4/§3.8 machinery). Retention buckets named ``daily``/``weekly``
(``keep_daily``/``keep_weekly``) are RETENTION horizons, not cadence.

**Achieved freshness is MEASURED, not assumed** (best-practice gap 6d):

- per-team/per-graph tri-state archive-age vs `BACKUP_STALE_THRESHOLD_MIN` —
  watcher poll → `GET /v1/internal/backups/status` → `per_team` (+ heartbeat);
  on a CONFIRMED reading the label is only an age claim when an age was
  measured: a prefix with no `manifest.json` yet (a dump in flight) reads
  `never` for a stateless org (#9937) and `backup_set_missing` for an org that
  has team state (#9938 — the per-graph twin's class, #2374); a degraded cache
  miss keeps the legacy label and opens no incident on either surface;
  the per-team census is gated by the SAME eligibility predicate the sweep
  uses (`enumerate_eligible_orgs`: `tier != 'free' AND backup_enabled`), so an
  org outside it reads `not_eligible`, not `never` — `never` means a backup
  was OWED and is missing (#3658). A prefix whose org has **no row at all** in a
  CERTIFIED census reads `departed` (#15104, Decision 1B) — the org was
  DELETED, not filtered out, so the class is its own label and its own count:
  `not_eligible` would send a triager to the tier filter for an org whose row is
  gone. It is COUNTED and DISCLOSED and never asserted stale (see *What the
  direct leg does not assert because the org is gone* below), and it needs TWO
  consecutive certified absences plus a certified census, so a single short
  census read can never resolve a live org's alarm (fail open — the same rule
  `ALERT_RECOVERY_STREAKS` enforces on the consumer side). On the watcher census, a non-eligible org
  opens no DR incident, and since #14981 the driver's direct-R2 leg does not
  assert one either: it still LISTS every `backups/*/` prefix and measures its age
  (an out-of-scope prefix's age is logged only when it is stale, unparseable or
  archive-less — see "When the labels are trusted" below), but asserts freshness
  only for the DR-covered population (see "What the direct
  leg asserts freshness over" below) — so a non-eligible org's archive simply
  ages on its own, by design. The consequence that DOES need stating is the
  inverse: an org the watcher mislabels `not_eligible` now has no alarm on any
  surface at all (the residual this issue still owns, below). This holds while eligibility is
  CONFIRMED: an unconfirmed eligibility read falls back to the last confirmed
  set and reports `eligible_degraded` on the watcher heartbeat; a first-contact
  failure fails OPEN (all orgs treated as targets), so a non-eligible org can
  read `never` until the read recovers. An eligibility read is CREDIBLE only
  if it names at least one org the watcher actually watches: an empty result,
  or a set naming no known org (a padded, foreign, or character-iterated id),
  counts as UNCONFIRMED — none of them can be told apart from a read that
  answered with nothing, and treating any as confirmed would put every census
  org in `not_eligible` and resolve the whole DR surface. The cost is the
  mirror case — an all-free deployment, or a census read that misses the
  eligible orgs, keeps the gate off (re-alerting the non-eligible tail), which
  is the safe direction. (Residuals: a persistent eligibility-only read
  failure can likewise withhold a newly-eligible org's alarm; and see #4315
  below.) A SEPARATE
  residual is shared with the sweep itself: `enumerate_eligible_orgs` is a
  PostgREST row LIST with no pagination, so a silently SHORT read can classify
  an org that HAS archives as `not_eligible` and close its live incidents (#4315
  — self-healing only once a COMPLETE read lands, which for a deterministic
  `max_rows` truncation may never happen on its own; see the residual below. The
  blip suppresses a real alarm and pushes a false resolution). It is NOT covered
  by the census's
  `per_team = census ∪ r2_orgs` invariant, because eligibility is checked before
  the archive read.
- per-run sweep roll-up (totals/failures/streaks) — `/status` → `last_sweep`. `graph_totals`
  counts FAILED UNITS in `errors`: a per-graph failure and an ORG-level failure (a graph list
  that never resolved, a busy per-org lock, a raised per-org sweep) each contribute one, and
  `org_error_count` (+ `orgs_enumerated`, how many orgs were looked at) appears only when at least one org-level
  failure contributed (#14996 — before it, org-level failures were dropped and the roll-up could
  carry `errors: 0` beside `graph_failures: []` while 68 of the 112 orgs that run enumerated had failed (its own `last_team_count`; the concurrent census read 116));
- driver direct-R2 DEFAULT-graph age leg (app-down case) — files ONE pooled
  `POOL_STALE` naming every measured-stale tenant with its age in minutes
  (`STALE` proper stays watcher-owned and per-org — #4994). Its accounting is
  scoped to the **DR-covered** population — see *What the direct leg asserts
  freshness over* below (#14981);
- restore-drill records (measured restore time vs RTO) — `/status` →
  `last_drill`.

**What the direct leg asserts freshness over (#14981).** The sweep only ever
archives orgs its eligibility gate selects (`enumerate_eligible_orgs`:
`tier != 'free' AND backup_enabled` — #655), and the watcher publishes that
gate as the `per_team` label `not_eligible` (#3658). The direct leg therefore
**measures** every `backups/<org>/` prefix but **asserts freshness only for the
DR-covered ones**: a prefix that outlives an org's eligibility is never written
again, so its archive ages for ever by design, and counting it as a DR failure
made the pool permanently unfresh. The measured shape (2026-12-02, run
`46874172914`): **77** team prefixes declared stale against **28** eligible
orgs in the same run, so **at least 49 of them were outside the eligible set**
(at most 28 of any 77 can be eligible when the census is 28). A prefix outside
that set is never written again, so it ages for ever — which is why the
whole-pool predicate `POOL_MEASURED_FRESH` (a zero stale count over the WHOLE
pool) could never hold and `resolve_global`'s recovery window was **inert**: an
enforcer that appeared to protect the pool and could not fire. That conclusion
rests on the census floor alone.

A SECOND reading does not corroborate it, and it is recorded here because an
earlier version of this paragraph quoted it wrongly. Intersecting the driver's 77
ids with the open per-tenant `[DR] STALE` issues — which the watcher files only
for orgs it reads as ELIGIBLE — accounts for **73 of the 77** at this measurement
(`gh run view 46874172914 --log` for the ids;
`gh issue list --state open --search '"[DR] STALE" in:title' --limit 300` for the
issues; 4 driver ids carry no open issue, and 4 open issues name ids the driver
did not list). So the census floor says at most 28 of these can be eligible,
while 73 carry an alarm the watcher raises only for eligible orgs. The
reconciliation is eligibility DRIFT — an org's alert is resolved only after
`ALERT_RECOVERY_STREAKS` polls that read it `not_eligible` (§`STALE` below), so a
large cohort can hold an open `STALE` filed before a change. The 31 previously
stated here is NOT reproduced by this measurement, and the explanation an earlier
version gave for it is FALSE: it said the 31 came from a TRUNCATED `gh issue
list` (its default page), but that page is 30 rows — `gh issue list --help`
reports `--limit int … (default 30)`, and the default page measured 30 open
issues against 77 at `--limit 300` — so a default-page intersection with these 77
ids cannot reach 31. A default-page read DOES under-count, which is the
short-listing class #5388 names; it is just not what produced 31. Treat the 31 as
unsourced and quote the measured 73-of-77 above instead.

Neither figure measures the CURRENT labels, and neither should be read as if it
did. The direct measurement is the one the driver now takes on every run:
`SCOPED_OUT_COUNT` ("pool: N prefix(es) measured, M outside the sweep's eligible
set") reads the `not_eligible` labels live. Until a run's log shows that count
the population split is UNMEASURED — and that count is also what says how much of
the 77 this change actually removes from the assertion. Out-of-scope prefixes are still measured, and logged when stale, unparseable
or archive-less, and the
pooled body states how many were excluded and why, so the count is never
silently short of the R2 prefix count.

**What the direct leg does not assert because the org is gone (#15104).** A
third population is neither DR-covered nor merely ineligible: an
`backups/<org>/` prefix whose org has **no row in the control-plane census at
all**. Measured 2026-12-04 (`registry-backup-cron` 47446147153): **63 of 94**
prefixes were of this class, and they were **82% of the 77 the leg was asserting
stale** — so `POOL_MEASURED_FRESH` could never hold and this incident's recovery
window was inert for exactly the same reason as #14981's, one population over.
Nothing will ever write such a prefix again (the sweep only archives orgs it
enumerates), so its archive age is not a DR failure. The watcher publishes the
class as `per_team: departed`, and the direct leg:

- **measures** the prefix like any other (a *stale* one's age is logged so an
  operator has it; a *fresh* one is counted on the verdict line and appears
  nowhere else — the same rule as an out-of-scope prefix) and **names the real
  cause** when it excludes it —
  `its organization no longer exists (departed org — no control-plane row)` —
  never the eligibility sentence;
- **counts it separately**: `pool: N prefix(es) measured, M outside the sweep's
  eligible set, D with no control-plane row (departed org, not asserted)`, plus
  its own `departed orgs: CONFIRMED — …` line, and it contributes to neither
  `STALE_TEAM_COUNT` nor `POOL_STALE`;
- **discloses it in the pooled incident body**, in a sentence of its own;
- **fails open, always — and here is the exact rule**, because it is an
  ASYMMETRY and an earlier version of this paragraph stated it wrongly. A
  departure is only ever **CREATED** by a CERTIFIED census (#14984) that has shown
  the absence on **two consecutive polls**, that is non-empty, that overlaps the
  pool, and whose R2 read succeeded (`r2_ok` — a degraded R2 poll cannot certify a
  POPULATION: it is not reading the pool at all. It can still CARRY an
  already-certified cohort, see below). An
  unconfirmed, degraded, empty or foreign read — or a truncation the certification
  DETECTS, which raises — therefore creates nothing, so every prefix this poll can
  SEE keeps its asserted label. (The UNDETECTABLE short read is the `truncated`
  residual spelled out in the POOL_STALE row below: it exists only on the two
  tiers #14984 documents, and it must recur on two consecutive polls before it can
  create the class.) A degraded
  read does **CARRY** a
  departure that was already certified (the watcher holds that memory in
  `_last_departed`, and re-supplies it to the classifier on a degraded R2 poll,
  where the substitution would otherwise drop an R2-only id from the walk), so
  the exclusion can outlive the read that established it: an unreadable census is
  not evidence that REVOKES a control-plane fact, and re-deriving ages across a
  blip would file a per-tenant STALE for the whole cohort and close it again on
  the next certified poll. `CARRIED` therefore covers BOTH degraded shapes — an
  unconfirmed census and an R2 read that failed — and in both the prefix stays
  excluded and the log line says `CARRIED`, not `CONFIRMED`. ⚠️ The window that buys, stated so nobody has to infer it: an org that
  RETURNS to the census during a long outage keeps `departed` (and is therefore
  not asserted) only until a **certified census NAMES it** — a poll does NOT have
  to be fully credible to revoke the carry: a certified census that names the org
  revokes it even on a degraded R2 poll (`not (census_certified and org in
  orgs_set)`). That revocation is DURABLE, not poll-local: the watcher
  SUBTRACTS the org from its carried memory (`_last_departed`) on any certified
  census that names it, so an unreadable poll after the naming cannot re-depart
  it. A returning org therefore re-asserts on the first poll that reads AND
  certifies the census and STAYS asserted; the next census blip cannot take it
  back. (An earlier cut bound this to the single-poll `prior_census` register
  instead, and it was measured ONE POLL too weak: one later answered census that
  merely OMITS the org overwrites that register, and the blip after it re-departed
  a live org on less evidence than the poll before it.) Bounded by
  the outage, and visible
  because the class is counted on the verdict line and named on its own log line.

⚠️ **Residual that fail-open buys** (named so it is not re-discovered as a bug),
stated as measured rather than only as the direction it points: because a
departure claim needs a census that OVERLAPS the pool, a pool in which *every*
prefix belongs to a departed org — live orgs exist but own no prefix — certifies
no departure at all. On a **cold** process that is the fail-open shape: nothing is
declared and the pool reads permanently stale, the original
`POOL_MEASURED_FRESH`-unreachable state at 100% departure instead of 82%. On a
**warm** process that certified the cohort earlier, the carry path keeps it
`departed`, and that is deliberate — a non-comparable read is not evidence that
revokes a control-plane fact, and re-deriving ages across one is exactly the
per-blip churn the memory exists to prevent. The consequence to plan around: an
all-departed pool **can** read measured-fresh on a warm process. The alarm for a
fleet disappearing is not this one — `ENUM_DELTA` (see the dependency note below)
remains the mass-deletion signal, so retiring or weakening it while this class is
in place would leave a bulk org deletion detected by nothing on this surface.

⚠️ **This is a disclosure layer, NOT a substitute for erasure.** The archives
are still there and are still not deleted — a departed org's pool is never
listed or erased by the org-purge path (the #4190 residual recorded in
`docs/retention-and-deletion.md`, team-account row). Erasing it is #15104
Decision 1(A): destructive, owner-gated, and **still owed**. The class exists so
the alarm can be meaningful in the meantime, not so the obligation can be
dropped.

⚠️ **Dependency: `ENUM_DELTA` remains the mass-deletion alarm.** Classifying a
departed prefix as non-asserted removes it from this leg's red, so the signal
that a FLEET of orgs disappeared in one run must come from somewhere — it does:
the sweep's `ENUM_DELTA` (census collapse against the monotone
`census_peak`, #8040/#15074). Retiring or weakening that guard while this class
is in place would leave a bulk org deletion detected by nothing on the driver
surface.

**When the labels are trusted.** Fail-open, in the direction #3658 chose: no
labels ⇒ no scoping ⇒ the WHOLE pool is asserted, exactly as before #14981.
That covers `/status` unreadable, `simulate_app_down`, and **four refusal
clauses**, in this order:

1. **no `per_team` object** — the payload cannot carry labels at all;
2. **`unknown` is not ABSENT/`null`/`false`** — the producer publishes
   `{"unknown": true}` when the last poll produced NO classification at all,
   and it can still show a healthy heartbeat, so every liveness clause below
   passes while `per_team` is empty. THREE states reach this clause, and all
   three are `unknown` rather than `false`: a poll that produced no
   classification (`{"unknown": true, "r2_ok": false}`), a poll that RAISED
   (`{"poll_error": …}` — the wrapper in `backup_watcher.poll` adds the flag so
   a crashed cycle is not read as an empty census), and a watcher whose first
   poll has not happened yet (an empty `_last_status`; `/status` reports `true`
   for it, because an absent classification is not a confirmed one). Without
   this clause the leg would publish
   `CONFIRMED — 0 org(s) outside the sweep's eligible set`: a VERIFIED claim
   about a classification the run never read;
3. **a watcher that is not demonstrably live and recent** — `/status` serves
   `per_team` from the watcher's LAST poll (no liveness check), so a dead thread
   would otherwise keep republishing a frozen classification for ever, and a frozen
   `not_eligible` would silently un-assert a paying org on the one leg built to
   survive an app fault. The gate is `watcher.running == true` **and** a numeric
   `watcher.age_minutes` at or under the driver's own watcher-staleness bound
   (`BACKUP_WATCHER_STALE_MIN`, a repository **Variable** — Settings → Secrets and
   variables → Actions → Variables, not a Secret, because a Secret resolves to the
   empty string that the driver's `:-30` default swallows; a non-numeric value, or a
   numeric one above 1440, falls back to 30 with a logged warning, while `0` is
   accepted as the tightest legal bound and NOT replaced — including its
   zero-padded spelling: leading zeros are stripped before the width test, because
   the width test counts characters and would otherwise turn an operator's `00000`
   into the 30-minute window, the one direction this gate must never take. Nothing
   is ever coerced upward — the shipped bound is 30, the SAME one §2 uses
   to file `WATCHER_DOWN`, so the two legs read ONE DEFINITION of the bound and
   cannot produce two opposite verdicts for the same watcher; they take separate
   `/status` reads on purpose, so it is the BOUND that is shared, not the payload;
   240 is not used here: that window answers "has a sweep landed", not "is this
   classification live"). A NEGATIVE age is refused too: `age_minutes` is derived
   as `now - last_poll_at`, so a heartbeat stamped in the FUTURE (clock skew between
   instances, a restored snapshot, a corrupted heartbeat object) yields a large
   negative number, and `-4200000000 <= 30` is true — a dead watcher's frozen
   labels would be trusted for ever. Both legs refuse an age below -5 minutes, the
   same 300 s skew grace the driver applies to a future-dated `last_sweep_at`, in
   minutes;
4. **`watcher.eligible_degraded` is not ABSENT/`null` or exactly
   `false`** — any other value, including the string `"true"`, the number `1`
   and `0`, is refused as UNKNOWN, so the whole pool is asserted (fail open): a
   DEGRADED eligibility poll classifies from the producer's last-known-good set
   rather than this poll's census, while `running` and `age_minutes` stay healthy,
   so liveness alone cannot see it. An ABSENT field is a producer that predates
   the publish (`/status` carries it now) and is trusted exactly as before, so a
   rolling deploy cannot silently revert to whole-pool assertion.

The two flag clauses use ONE form — only ABSENT/`null`/exactly `false` is a
CONFIRMED value, and every other shape (`1`, `0`, `"true"`, `"yes"`) is
UNKNOWN — so a malformed flag cannot be read as a classification on one leg
while the other refuses it. The SAME form is applied to `watcher.departed_carried`
(#15104): it does not gate the exclusion (a carried departure is still a
control-plane fact), it gates the SENTENCE — the driver prints
`departed orgs: CONFIRMED` only when the flag is absent/null/exactly `false`, and
`departed orgs: CARRIED …it may be stale — re-measure before acting` for any other
value, including a malformed one. That is the `eligible_degraded` precedent
applied to the disclosure rather than the population: a count that may be hours
old is never published as a verified claim. A label KEY that fails the id-shape filter is not a
classification either: its prefix stays asserted, the refused-key count is
published on the verdict line, and a payload whose keys ALL fail is reported
UNKNOWN rather than as a confirmed empty exclusion set.

The label KEYS are app-supplied, so they are
shape-filtered to the team-id shape (`\A…\z` — `$` also matches before a final
newline) before use, because a key carrying a newline would otherwise fabricate
two ids, one of which could be a real team. **The gate's OWN failure modes only
ever over-alert**; what can still silence a genuinely stale eligible org is the
classification it is handed, not this gate — see the residual below.

**Was a known residual — mechanisms (i) and (ii) are both CLOSED, tracked in #14984.** An eligibility
read that is silently WRONG marks an eligible org `not_eligible`, by either of
two mechanisms: (i) a SHORT read — a PostgREST page truncated at the
deployment's `max_rows` (#5388); or (ii) a DEGRADED read — `_eligible_set`
catches ANY exception, sets `eligible_degraded` and falls back to the
last-known-good set (`backup_watcher.py:603-613`, the `except Exception` →
`resolved = None` → `cached = self._known_eligible` path), and the poll still
completes and writes its heartbeat, so a liveness gate alone passes and an org that
became eligible after that cached set is labelled `not_eligible` with nothing
looking stale.

Mechanism (ii) is **CLOSED here**, and it needed no producer redesign: the flag
already existed on `_last_status` (`backup_watcher.py`'s
`status["eligible_degraded"] = self._eligible_degraded`) and in the R2 heartbeat
(`"eligible_degraded": self._eligible_degraded` in the uploaded payload) and was
simply never published. The fix was two lines plus a gate: `/status`'s `watcher`
block carries `eligible_degraded` (`hosted_api.py`, from `_last_status`, the SAME
object `per_team` comes from) and this gate requires it, so a cached set fails
OPEN. That is option 2 of #14984.

⛔ Both of those are cited by NAME, not by line. This sentence used to carry two
bare line continuations for those two sites; an edit above the targets shifted
both by +8, so each named a neighbouring comment instead — the rot class the
section above records, reproducing on the artifact it was fixed on one commit
earlier. The two sites are assignment statements, so they can be named instead
of numbered, and then nothing can move them.

Mechanism (i) is **CLOSED in #14984**, and it needed no producer redesign
either: the read now has to be able to say it does not know. Both DR
enumerators (`backup_sweep.enumerate_orgs` — the WATCHER's census, and the
sweep's plus the collapse guard's by default (see the per-counter bullet below)
— and `backup_sweep.enumerate_eligible_orgs`
— this gate's own feed) read `organizations` through
`backup_sweep._certified_org_rows`, which is `query_all` when the seam has it
(a keyset walk with an EMPTY page as the only end-of-walk signal: it both
CERTIFIES and PAGINATES PAST the cap, so a fleet larger than one page is read
in full rather than refused), else `query_with_total` with `count_exact=True`
(one page plus the server's own count, #5388), else the plain page. A walk that
cannot certify, or a page whose length DISAGREES with a stated total (short ⇒ a
lower bound; long ⇒ the count contradicts the page), **raises** instead of
being published as a census. That raise needs no new handler: the watcher's
`_eligible_set` already treats any eligibility failure as `eligible_degraded` +
last-known-good, and with no last-known-good set the gate opens — fail open
toward ALERTING, never a silent `not_eligible` for a live org. `run_backup_sweep`
reports the same raise as `enum_failed` (loud, not self-healed as a healthy
run), so a truncated census cannot back up a subset and cannot be seeded into
the `ENUM_DELTA` high-water mark either.

**Residual of mechanism (i) — a store that states NO total, and the mid-walk
membership window.** An unstated total (no `Content-Range`, a `*` total) is
UNKNOWN, not REFUTED, so it does not raise; likewise a source that exposes only
a plain page (a test double, a host predating the seam) keeps the pre-#14984
behaviour. Refusing on an absent count would turn a stripped header into a
sweep that backs up nothing on every hour — an availability cliff bought for no
evidence — so the direction is left where it is. Read the two legs separately,
because their coverage is NOT the same:

- **The whole-org census (`enumerate_orgs`)** always feeds `per_team` (the watcher's
  census). `last_team_count` — and therefore `ENUM_DELTA`'s input — follows
  whichever census the SWEEP is configured to enumerate: the whole-org one by
  default, the ELIGIBLE one when `BACKUP_TEAM_SWEEP_ENABLED=1`. The driver's pool
  leg asserts the whole pool, so a whole-org omission stops refreshing and
  `POOL_STALE` sees it; a loss of half or more of the enumerated population (as
  that run defined it) files `ENUM_DELTA`.
- **The ELIGIBLE census gets NO `POOL_STALE`.** An org it omits is labelled
  `not_eligible`, and since #14981 `not_eligible` teams are scoped OUT of the
  pool leg's counted population (`NOT_ELIGIBLE_IDS` / `org_in_scope` in
  `.github/scripts/registry-cron.sh`), so a short eligible page neither files
  nor re-emits that kind — it can even RESOLVE an open one by shrinking the
  counted pool. Over a PARTIAL omission the only alarm on this leg is
  `ENUM_DELTA`, and only when `census_peak_source` says the peak came from the
  eligible census; a ZERO-row read has its own alarms (`NO_ELIGIBLE_TEAMS`, and
  `SWEEP_NO_COVERAGE` in `.github/scripts/registry-cron.sh`) but they only
  distinguish "0 eligible" from a healthy fleet, never "the page was short".
  That is why the certified read matters most here and why the residual is not
  described as "alarm-visible".
- **The mid-walk membership window** (the walk's own residual, documented at
  `backup_sweep._certified_org_rows`): the keyset moves past rows already served,
  so it cannot certify a population changing under it, and `tier` /
  `backup_enabled` are mutable. An org whose membership flips behind the cursor
  mid-walk is missed by that ONE walk. A sweep re-reads every run and the watcher
  every poll, so the next reading corrects it — except that `_eligible_set`
  re-serves its last CONFIRMED set while eligibility reads keep failing, so an
  omission landing in a confirmed read survives that degraded streak;
  `eligible_degraded` is what discloses that. Closing the window itself needs a
  snapshot the store cannot give.

A walk that fails to certify is retried ONCE before it raises, because a
population that merely changed mid-walk fails the same test a non-terminating
walk does — and turning a transient edit into a `enum_failed` hour would black
out every org's backup, the same cliff in another shape. ⛔ There is no single
operator check that reveals this residual, because `last_sweep.last_team_count`
is legitimately below the org count whenever the eligible sweep is enabled (any
free org) and whenever the store states no total. Triage it by CORRELATION
instead: a `last_team_count` that DROPS while the org population did not move,
with no `NO_ELIGIBLE_TEAMS`/`ENUM_DELTA` and a `census_peak_source` that did not
change, is this residual until proven otherwise.

Before #14981 the driver's whole-pool assertion was the accidental backstop for
this class; that backstop is what the false red cost, and the widening is
recorded in #14984 (its earlier form, #4315, was closed into issue 5062).

**RTO (per-team restore, per tier):**

| Tier | Restore-op RTO | App-bootable |
|---|---|---|
| free / solo / anon | n/a (no backup entitlement — `hourly_backups` false) | n/a |
| pro / team (`hourly_backups` when flipped live) | **≤ 15 min** measured drill-accept → verified scratch restore (`drill_ok`) | **≤ 1 h** from app-bootable state after a full-platform restore |

The ≤15-min/≤1h target CARRIES the retired registry-era commitment (#669) to
per-team restores. Every drill (manual or scheduled) records `duration_s` /
`rto_s` / `within_rto` to `ops/drills/last.json`; the scheduled drill opens a
RESTORE_DRILL_FAILED incident on failure OR when the measured time breaches
≤15 min (restore speed is a target, not an accident).

## #2319 Backup immutability (R2 bucket-lock) + regional-durability decision

Owner-recorded threat-model decision (issue #2319 — follow-up to the
2026-09-06 DR best-practices audit gaps 5 + 7). Decisions (a)/(b) below are
the recorded stance; the code/config surface implementing them ships with the
issue.

### (a) Regional-durability stance — single-region ACCEPTED (phase 1), mirror mechanism SHIPPED

**Recorded:** single-region R2 + single-region FalkorDB Cloud is **accepted for
the current phase** (pre-beta, chronic 0-team state), **with the second-store
mirror mechanism implemented and env-guarded now** — adopting dual-region is
provisioning a store + one env flag, no code change.

Rationale: the audit verdict is that backups are already offsite (separate
blast radius from the DB). R2 has **no native cross-region replication** and
its S3 layer reports region `auto`, so regional separation requires a separate
store (a second Cloudflare account / region-locked bucket, or another
S3-compatible region) plus our own copy job. At 0 eligible teams the expected
loss from a correlated region failure is nil, so paying recurring dual-store
storage + an always-on job now is premature — but the enabling mechanism is
cheap, so it ships behind `BACKUP_MIRROR_ENABLED` (below).

**Flip criteria** (re-check at each paid-team milestone / customer P0): ≥1
paying team with real data, any customer storing regulated or high-value
content, or any published SLA/RPO that assumes regional redundancy. Flip = §(c)
provisioning + §Verify step 4.

### (b) Bucket-lock immutability — ADOPTED (prefixes `backups/` 1d + `record-backups/` 3d, code bound 1..6)

**Adopted (live 2026-12-27, #2319 / #9746):** two prefix-scoped R2 bucket-lock
rules (NEVER the whole bucket — the sweep rewrites `ops/*` state/heartbeat
objects in place, and `quarantine/*` stays unlocked): `backups/` at Age
**1 day** (`86400s`, $0 extra storage — matches the existing 24h hourly window;
code config stays bounded 1..6 with code default `3`, production
`BACKUP_LOCK_DAYS=1`) and `record-backups/` at Age **3 days** (`259200s`, $0
extra storage — inside the 14-artifact record retention; `prune_record_backups`
is lock-tolerant and keeps manifests until their dump deletes).

Why the window:

- **Protection:** the lock blocks delete/overwrite within the window. The
  recovery-critical graph archives (hourly, RPO ≤2h) are ≤24h old — the 1-day
  `backups/` rule matches that window (and adds $0 storage, since the hourly
  sweep already retains 24h). Record artifacts sit under `record-backups/` with
  a 3-day rule. Dumps never overwrite (unique keys), so only deletion is the
  live threat.
- **Purge-erasure honesty (#2304):** a deleted custom graph's backup artifacts
  must be physically erasable when the purge runs (≥7-day trash grace after
  the graph DELETE; the newest artifact is ≤~1h old at delete). At purge time
  artifacts are ≥7 days old, so any lock ≤6 days has expired — the **1..6-day
  bound is enforced in config** (a ≥7-day lock would stamp purged rows while
  locked artifacts persist — dishonest erasure). The shipped windows (1 day
  graph, 3 days record) each leave ≥4 days of margin.
- **Prune compatibility:** the graph prune (keep_hourly=24) deletes day-bucket
  losers from ~25h old, just past the 1-day `backups/` lock; the record prune
  keeps the newest 14 artifacts. `prune_record_backups` is **lock-tolerant**: a
  locked delete is skipped + logged (no traceback) and retried after the
  window, so the pool never wedges and manifests are never orphaned (the
  manifest stays until its dump deletes). Transient over-retention converges
  back once locked objects age out. Full-history immutability (lock ≥ the
  4-week horizon) is **rejected** — it would break the erasure obligation.

Mechanics that matter (Cloudflare docs, 2026):

- R2 bucket locks are **NOT S3 Object Lock**. They are prefix-scoped rules
  (`{id, enabled, prefix, condition}` with Age `maxAgeSeconds` / `Indefinite` /
  a date), managed via the dashboard, Wrangler (`r2 bucket lock add|list`), or
  the REST API — **never via the S3 seam**. R2's S3 compatibility layer does
  not implement `GetBucketVersioning` / `GetObjectLockConfiguration` / object-
  lock `CreateBucket`, and `x-amz-bypass-governance-retention` is unsupported
  (no bypass exists). Rules apply to new AND existing objects; strictest rule
  wins; removing a rule does NOT unlock objects still inside their window.
- Deleting a locked object over the S3 seam fails 403 `AccessDenied` (R2 code
  10069 `ObjectLockedByBucketPolicy`) — the prune/purge paths must tolerate it
  (they do; see below).

### Repo config contract + drift bounds

| Knob | Documented value | Enforced |
|---|---|---|
| `BACKUP_LOCK_ENABLED` | `true` ONLY after the lock rules are provisioned | `backup_config.py` (parsed when sweep enabled) |
| `BACKUP_LOCK_DAYS` | `1` in production (`fly.toml`); allowed **1..6** — must stay < the 7-day #2304 grace; code default `3` | `backup_config.py` ConfigError out of range; drift test `test_backup_config.py` |
| rule prefixes | `backups/` (1d, checked via `_LOCK_PREFIX`) and `record-backups/` (3d, live rule — verified by the runbook rule-list/REST steps) | code + docs |
| `CF_API_TOKEN` | optional; R2-scoped (Account → Cloudflare R2 → Edit) | live verification only when present; else `unverifiable` |
| `BACKUP_MIRROR_ENABLED` | `true` only with the four creds below | ConfigError when true + missing creds |
| `R2_MIRROR_ACCOUNT_ID/_ACCESS_KEY_ID/_SECRET_ACCESS_KEY/_BUCKET` | second store's own account/region + bucket | required-when-enabled |
| `R2_MIRROR_ENDPOINT` | optional override; default `https://{account_id}.r2.cloudflarestorage.com` | parsed |

### (c) Code-side additions

1. **Prune lock tolerance** (`hosted_backup.prune_backups` →
   `_delete_backup_objects`): per-object delete failures (incl. locked) are
   skipped + logged, never a pool abort; only actually-deleted ids are
   returned. Tests: `test_prune_tolerates_locked_objects_and_keeps_pruning`.
2. **Lock health check** — `POST /v1/internal/backups/verify-lock` (internal
   key; optional body `{account_id, bucket}` to check a different store, e.g.
   the mirror) reads the Cloudflare REST lock rules and compares the strictest
   retention covering `backups/` against `BACKUP_LOCK_DAYS`. It does NOT check
   `record-backups/` — verify that rule via the runbook's rule-list/REST steps.
   `GET
   /v1/internal/backups/status` carries a `lock` block with the same result
   when `BACKUP_LOCK_ENABLED` is set. Statuses: `verified` | `drift` |
   `absent` | `unverifiable`. Unreachable / no token → `unverifiable` with a
   runbook pointer — a lock READ failure never fails backups (and there is NO
   boot-time check: protecting the #545 boot blast radius).
3. **Second-region mirror** (env-guarded): when the sweep (the hourly cron's
   core action) accepts an archive — every guard passed — it is copied to the
   mirror store and **read-back sha256-verified** against its manifest
   (`hosted_backup.mirror_backup`, wired in `backup_sweep._backup_graph`).
   A mirror failure is **loud** (per-graph error + /status `last_sweep`
   graph_failures streak) — never a silent durability gap; the primary backup
   is already durable and is never failed by a mirror hiccup (the next run
   re-mirrors a fresh archive). Mirror covers newly-created per-graph archives;
   a one-time backfill seeds history into a fresh mirror (§Verify step 4).

### Provisioning (console / Wrangler / REST — there is NO S3 path)

Console (simplest): R2 → `tortoise-backups` → **Settings** → **Bucket lock
rules** → Add two prefix-scoped rules: `backups/` retention **1 day**
(production `BACKUP_LOCK_DAYS=1`; or your chosen bounded value) and
`record-backups/` retention **3 days**, save. Apply both rules to the mirror
bucket.

Wrangler (CLI):

    npx wrangler r2 bucket lock add tortoise-backups --prefix backups/ --retention-days 1
    npx wrangler r2 bucket lock add tortoise-backups --prefix record-backups/ --retention-days 3
    # flags per `npx wrangler r2 bucket lock add --help`; verify by listing:
    npx wrangler r2 bucket lock list tortoise-backups

REST (exact — the PUT body shape from the Cloudflare docs):

    curl -X PUT "https://api.cloudflare.com/client/v4/accounts/<R2_ACCOUNT_ID>/r2/buckets/tortoise-backups/lock" \
      -H "Authorization: Bearer <CF_API_TOKEN>" -H "Content-Type: application/json" \
      -d '{"rules":[{"id":"backups-lock-1d","enabled":true,"prefix":"backups/","condition":{"type":"Age","maxAgeSeconds":86400}},{"id":"record-backups-lock-3d","enabled":true,"prefix":"record-backups/","condition":{"type":"Age","maxAgeSeconds":259200}}]}'

(1 day = 86400 s, 3 days = 259200 s. `ops/*` and `quarantine/*` stay unlocked.
The API token needs Account → Cloudflare R2 → Edit; jurisdiction-restricted
buckets require the `cf-r2-jurisdiction` header.)

### Verify (operator runbook)

1. Config contract present: `curl -m 20 $API/v1/internal/backups/status` (internal
   key) → `lock` block shows `enabled:true`; without `CF_API_TOKEN` it shows
   `status:unverifiable` — verify with (2)/(3) instead.
2. Live drift check: `curl -m 60 -sS -X POST -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" \
   $API/v1/internal/backups/verify-lock` → expect `"status":"verified"`
   (`drift`/`absent` = the `backups/` rule is missing or shorter than
   `BACKUP_LOCK_DAYS`). This endpoint checks `backups/` only — it does NOT check
   `record-backups/`.
3. Rule-list check (no app/token needed): `npx wrangler r2 bucket lock list
   tortoise-backups` — confirm BOTH the `backups/` rule (1 day = 86400s) and
   the `record-backups/` rule (3 days = 259200s); this is the verification path
   for `record-backups/`, which no app endpoint checks.
4. Mirror adoption: provision the second store (own account/region), set
   `R2_MIRROR_*` + `BACKUP_MIRROR_ENABLED=true` on Fly (`fly secrets set`),
   then one-time backfill of existing history:
   `aws s3 sync s3://<primary>/backups s3://<mirror>/backups \
   --endpoint-url <mirror-endpoint> --region auto` (s3 sync is append-only by
   default — it never propagates primary deletions; the sweep keeps the mirror
   fresh afterwards). Verify a mirrored archive read-back hash matches its
   manifest.
5. Block-in-window drill: with a test object under `backups/` (and optionally
   `record-backups/`), `aws s3api delete-object --bucket $R2_BUCKET --key
   <test-key>` fails while locked; confirm the sweep prune logs "bucket-locked …
   skipping" for in-window objects and still prunes the rest, and that an
   in-window object is pruned normally once the window passes.
6. Mirror check: `curl -m 60 -sS -X POST -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" \
   -H "Content-Type: application/json" \
   $API/v1/internal/backups/verify-lock -d '{"account_id":"<R2_MIRROR_ACCOUNT_ID>","bucket":"<R2_MIRROR_BUCKET>"}'`
   (same rule must protect the mirror). **Check the response's `bucket` field is
   the MIRROR, not the primary** — a body that does not reach the handler falls
   back to the primary bucket and still returns 200, which reads as a pass.

> ⚠️ Every `/v1/internal/` curl in this runbook carries an explicit `-m`. The
> app's 10 s transport wait bound does **not** cover this prefix (#4939), so the
> client's own `--max-time` is the only bound — a command without one hangs with
> nothing printed instead of refusing legibly.
>
> **The ride-along's budget arithmetic (#4612).** The hourly driver's own `-m`
> ceilings are 20 (status) / **`SWEEP_TIMEOUT_S`, default 1500** (sweep) / **300** (purge) / 120 (reconcile) /
> 20 (heartbeat), and the app's purge→`run_graph_purge` path takes a per-org
> `_sweep_org_lock` with `_ORG_LOCK_TIMEOUT_S = 300` — i.e. **a single contended
> org can consume the purge leg's entire 300 s budget and end in a
> `driver_timeout`**, which is why that shape means "may still be running
> server-side (or queued behind a restore)", not "did nothing". Worst case a run
> holds the job for roughly 1500 + 300 + 120 s of leg ceilings plus overhead
> (≈33 min) — and ≈1800 + 300 + 120 + 20 + 20 s ≈ 37 min at the knob's own 1800 s
> maximum — against the workflow's `timeout-minutes: 45` job ceiling (#10234 r20:
> the arithmetic at the ceiling is stated too, because the knob is the value ops
> actually sets), so the legs can exhaust the driver's budget without the *job*
> being killed mid-file.
> A leg timeout is therefore a **reported** condition, never a silent one: it files
> `PURGE_FAILED`/`RECONCILE_FAILED` with the curl exit and the derived shape.
> ⚠️ **Except the sweep's own timeout, which now skips both ride-alongs on a GREEN run**
> (#10234): when the sweep POST gets no report, purge and reconcile are skipped because the
> sweep may still hold the server-side per-org locks — and the run is no longer red (that red
> was the defect this section documents), while a `transport_error` run **stays red**. **So on all three
> (`driver_timeout`, `empty_response`, `transport_error`), an
> absent `PURGE_FAILED` is NOT evidence that erasure or revocation ran.** Look for `sweep skipped (status=` in the run log (emitted for every skip status, including `transport_error` and `already_running`) to tell such a run
> apart from one where the ride-alongs actually executed. Persistent skips are no longer
> silent: the driver's durable counter (`ops/ride-along-state.json`) files
> `RIDE_ALONG_UNVERIFIED` at `RIDE_ALONG_MAX_SKIP_RUNS` consecutive skips (#11154) and
> auto-resolves it on the first run where both legs actually succeed (with the `aws` CLI
> missing the close is deferred to a CLI-present run, #12135).
>
> **Transient sweep failures are retried inside the same budget (#17259).** An app deploy
> restarts the single Fly machine while the 10–15 min POST is in flight, cancelling it into
> a plain 500 / empty body (`empty_response`) or a transport break. The driver retries the
> idempotent POST (up to 4 attempts, 15 s apart) only while the SAME `SWEEP_TIMEOUT_S` total
> budget remains (at least 20% of it left for a retry); it never retries `rc=28` (the
> client's own ceiling) or a readable app report. A recovered retry lets the ride-alongs run
> and files nothing; a persistent failure still classifies and files `SWEEP_NO_COVERAGE`
> exactly as below, so the fail-closed contract is unchanged.
>
> ⚠️ **The sweep ceiling was 600 s and that was the bug (#10234).** The
> server-side sweep measures ≈19–34 min, so a 600 s client killed a healthy
> sweep on every hourly run and then reported the abandonment as a coverage
> outage — 127 recurrences while `/status` showed a completed sweep 12–43 min
> old (`graph_totals attempted:84 backed_up:4 errors:0`). The ceiling is now
> bound as the repo variable `SWEEP_TIMEOUT_S` (unset ⇒ 1500 s; **accepted range
> 60–1800 s**, refused outside it — `curl -m 0` means no ceiling at all, and a
> value above the job budget gets the driver killed mid-leg) and the job
> ceiling moved 30 → 45 min. **Raising it does NOT remove `driver_timeout`** —
> 1500 s still sits below the sweep's upper bound, which is fine, because the
> verdict no longer rests on the timeout: a timeout is judged against the age of
> the last **completed** sweep (⚠️ the stamp records that sweep's **start**, written only
> when the roll-up ends, so the age is an **upper bound** of the completion age —
> overstated by the sweep's own ≈19–34 min; it can only red earlier, never green later,
> which is the safe direction), and reds only when that age exceeds
> `BACKUP_DRIVER_DOWN_THRESHOLD_MIN` (240 m), when there is no completion stamp at
> all and the pool is not measured empty, or when the stamp is future-dated
> by more than a 300 s clock-skew grace (corruption, which reds regardless of the
> pool). **A fresh stamp is not on its own enough for green:** `last_sweep_at` is
> written before the outcome is computed, so the arm also requires the direct-R2
> leg to be clean — but only for the ONE cause with no healthy reading: an
> **unparseable archive timestamp** (pool age UNMEASURABLE) reds the run. A team
> prefix with no default archive does **NOT** red: this leg is DEFAULT-only by
> design (#2375), that shape is exactly what a team whose default graph is
> legitimately empty looks like while a custom graph archives, and the
> `no_teams`/`no_work` arm already resolves `SWEEP_NO_COVERAGE` on it. Either
> way the `SWEEP_NO_COVERAGE` claim this section is about is not resurrected.
> Note the practical detection delay for a genuine
> sweep outage is ≈90 min, not 240 — the direct-R2 `POOL_STALE` leg fires first.
> (Raising these bounds is a separate decision — moving the purge off the
> synchronous request path to 202-and-poll is the better long-term shape and was
> explicitly deferred on #4967; #4612 did **not** touch any bound.)

### Residuals (recorded with this decision)

- A guard-rejected archive (P0 / empty / data-loss) whose immediate delete is
  blocked by the lock lingers ≤ the lock window (restore refuses it — the
  guards are fail-closed — and an incident is filed; bounded and visible).
- Purge drills with `grace_days` below the lock window leave artifacts until
  the window expires (logged residual; production purge at the 7-day grace is
  unaffected — artifacts are ≥7d old).
- Mirror covers new per-graph archives; `ops/*` and legacy flat objects are
  not mirrored (reconstructible / drained); the one-time sync seeds them.

## Architecture

- **Driver:** `.github/workflows/registry-backup-cron.yml` (hourly, GH Actions) → internal-key endpoints. Independent failure domain — an OOM crash-loop (#545) must not blind the pipeline.
- **The driver's R2 dependency is the `aws` CLI (#12135).** Every R2 operation it performs — the create-once dedup object, the direct freshness listings, `head`/`get`/`put`/`delete` — shells out to `aws s3api`. It is **declared** by the workflow's `Ensure the AWS CLI` step (`.github/scripts/ensure-aws-cli.sh`): a no-op when a working `aws` is already on PATH, otherwise a pinned, sha256-verified AWS CLI v2 for the runner's architecture, cached in `$RUNNER_TOOL_CACHE` per host. **Do not rely on the runner image to provide it.** GitHub-hosted `ubuntu-latest` ships it; this fleet's self-hosted pool advertises the `ubuntu-latest` label *without* it, so `runs-on: ubuntu-latest` can land on a host that has none (measured: run 43208529968 on `pi-runner-cmux-x64-5`, `aws: command not found` — every incident filing that hour was refused and the job went red 20 minutes later inside a *dedup* error that said "conditional write rejected"). The driver now verifies the binary itself and refuses the R2 legs with one message naming the CLI; **it still runs the sweep**, because this job is the only hourly backup trigger. ⚠️ `aws` is **not** the driver's only external dependency: it also shells out to `jq` (55 call sites) and `curl` (43) and verifies neither — a missing `jq` currently surfaces as a false `R2_UNLISTABLE` storage fault, tracked in #12208.
- **Watcher (driver-disabled leg):** in-process read-only staleness daemon (spawned in `_lifespan`) that files GitHub issues + pushes Telegram ITSELF — covered by construction when the workflow is disabled.
- **Direct R2 leg (app-down leg):** the driver computes the DEFAULT graph's freshness from R2 prefixes (aws CLI) — nested `backups/{org_id}/default/` + legacy flat (`backups/{org_id}/2…`, the pre-#2313 default dumps; a legacy-flat classification index #2370 excludes C5-era custom flats when present) — independent of `/status`. A fresh CUSTOM graph can never mask a stale default (#2375).
- **Alert sink (dual-channel):** GitHub issue (agent) + Telegram push (human), R2 create-once per-incident dedup (`ops/alerts/{KIND}/{subject}.json` — `_` when the incident is subject-less, delete-to-resolve), GH-search fallback, pending-push retries.
- **A dedup no-op still RECORDS the observation on the issue (#3907, #12243).** Both writers do it, each with its own marker: the driver posts `🔁 Recurrence #N` (`.github/scripts/registry-cron.sh` → `gh_record_occurrence`, marker `<!-- dr-occurrence -->`, N counted from the issue's OWN marked comments) and the Python `AlertStore` posts `🔁 Observed again` on every DEDUP return (`tortoise/alert_store.py` → `_record_occurrence`, marker `<!-- dr-occurrence store -->`). The two markers deliberately differ in exact form and share the `dr-occurrence` prefix: the driver publishes a NUMBER derived by counting its own comments, so a second writer under the identical marker would inflate a figure it states as fact — while one `contains("dr-occurrence")` filter still finds every recurrence record whichever writer posted it. The store's record is **additive only** (it never closes, deletes, re-files, or changes the lifecycle) and is **bounded to one ATTEMPT per incident per UTC day** — the day is claimed *before* the post, because the sweep calls the store once per incident per poll and a channel that fails permanently (a locked issue, a 404, a token without `issues: write`, a secondary rate limit) must not re-post every poll. A post therefore happens only when the claim actually landed: **a failed channel costs that incident's record for that UTC day (the claim landed and bounds the attempts), a sentinel write that cannot land costs only that observation (nothing is posted while it fails, and the first poll after it recovers records), and neither can ever produce a burst.** The bound is **best-effort in both directions**: the day is a field on the R2 sentinel, which the driver also rewrites with an unconditional GET→PUT, so a lost update can add ONE extra record (over-report), and two live writer processes can each post once a day. `last_occurrence_record` is a RATE BOUND — never a published count, because the sentinel is shared and the other writer rewrites it. Why it exists: 21 open `[DR] DATA_LOSS_CANDIDATE` issues sat 23–29 days with **zero** comments, so an incident re-observed hourly was indistinguishable from one that fired once and went quiet (#12136 triage).

## R2 layout

- `backups/{org_id}/{graph}/{ts}_{rnd}/dump.enc` + `manifest.json` + `ledger.json` — per-GRAPH archives (#2313; the default graph uses the literal `default` segment; custom graphs their control-plane id). `ledger.json` (#5062) is the per-object ledger — `{key, bytes, sha256, written_at}` for the dump and manifest plus the store's own node/edge counts; the write path reads it back off the destination before the archive is accepted (coverage is the destination's answer, never the writer's counters). Retention per graph: 24 hourly + 7 daily + 4 weekly (`keep_hourly`) ≈ **35 objects/pool** — keep ALL dumps younger than 24 h, then the NEWEST per UTC day within the 7-day horizon, then the newest per ISO week (4). #2373: day-bucket anchors — the pre-#2373 implementation kept one anchor per UTC HOUR-bucket (~172 objects/pool over the horizon); #2319's lock-window math uses the ~35 figure. Pre-#2313 team-level flat objects (`backups/{org_id}/{ts}_{rnd}/…`) are the DEFAULT graph's legacy archives — read-bucketed as default, drained by the sweep's per-team legacy prune.
- **Graph archive format (#17519):** `dump.enc` uses TB2 chunked AES-GCM. Its plaintext is the marker `tortoise-graph-gzip-v1\0` (ending in a NUL byte) followed by gzipped logical JSON. See `_stage_graph`, `_GRAPH_GZIP`, and `_STREAM_MAGIC` in `tortoise/hosted_backup.py`.
- `ops/teams/{team}/state.json` — legacy transition-guard counts (mirror of the default graph's per-graph state; pre-#2313 consumers). Carries the #661 baseline: `node_count`, `label_counts`, `completed_repairs` (#8660 — the count window's reference) and `label_counts_provenance` (#12136 — the census QUERY and its predicate, the skip labels/meta keys it was evaluated with, and a digest of all four, so a FUTURE definition change in ANY of those inputs is distinguishable from a loss).
- `quarantine/{org_id}/{graph_id}/{ts}_{rnd}/dump.enc` + `manifest.json` + `ledger.json` — **pin-and-quarantine** pool for non-empty `DATA_LOSS_CANDIDATE` snapshots: preserved for recovery/forensics but outside the restore/listing prefixes and bounded by the hourly/daily retention windows (its own prefix-scoped prune; no weekly anchors). The prior healthy archive is pinned in `pins.json` so retention cannot delete the last-known-good snapshot.
- `ops/teams/{team}/graphs/{graph_id}/pins.json` — per-graph retention pins (`pinned_ids` + `pins`: `{backup_id: {reason, pinned_at}}`); any `backup_id` listed here is never deleted by `prune_backups`.
- `ops/teams/{team}/graphs/{graph_id}/state.json` — per-graph transition-guard counts (#2313); same fields as above. On a default-graph promotion, the matching alias graph's baseline is adopted and the old default archive pinned; on a non-empty confirmed rename/replacement (`team_* -> org_*`, or registry-confirmed inactive prior graph) the pointer change pins the old archive and starts a fresh baseline — an empty replacement still fires `DATA_LOSS_CANDIDATE` and an unconfirmed registry lookup fails closed. A manual `POST /v1/internal/backups/re-baseline` refreshes `graph_name`/`graph_id` to the resolved graph.
- `ops/state.json` — team count (enumeration-delta guard), `census_peak` + `census_peak_source` (the **monotone** enumeration high-water mark the #8040 collapse guard compares against, and the population DEFINITION that produced it (`<dialect>:<enumerator-predicate>`, e.g. `registry:enumerate_orgs[…]`) — it rises on every larger run, and is re-seeded only by an operator ACCEPTANCE (`TORTOISE_SUPPRESS_ENUM_DELTA=1` for one run) or a population-definition change; ⚠️ an **unparsable** object is the third case and it is a LOSS, not a re-baseline (`census_baseline_unparsable`; a field that parses as JSON but NOT as a number — `{"census_peak": "112abc"}` — is a fourth, and reports its own `census_baseline_unusable` with a warning, because the coercion would otherwise re-seed the mark silently — and blindness is decided by the BASIS, so that flag fires only when `last_team_count` cannot rebuild the floor either; a bad peak beside a usable count still compares against the previous run's count and is warned about, not blind): the read collapses to `{}`, the run logs a warning and reports `census_baseline_unparsable`, and the watermark is re-seeded from that run's population — restore the object if the peak matters. ⛔ Restoring it is what keeps an ALREADY-OPEN `ENUM_DELTA` open: the re-seed makes that run's collapsed count the new reference, `census_baseline_unparsable` suppresses resolution for that run ONLY, and the `DR_RECOVERY_STREAK` window then clears the incident two runs later at the collapsed size — so a corrupt roll-up during a real collapse ends in a silent close, not a red; ⚠️ a storage **fault** on that read — any failure other than a missing object, e.g. an R2 503 — is deliberately NOT one of these cases: it raises, the run answers `503 Sweep failed`, and **nothing is written**, so the peak is preserved rather than lowered. It must never be folded into "absent", because a run that read `{}` writes today's population as the new peak and disarms the guard silently) + sweep timestamps.
- `ops/drills/last.json` — #2317 drill record (pass/fail + measured restore time vs RTO; overwritten per drill; `/status` → `last_drill`).
- `ops/ride-along-state.json` — #11154 durable driver state for the purge/reconcile ride-alongs: `consecutive_skips` plus the streak's first/last skip and the last confirmed per-leg/both-leg success timestamps. The driver rewrites it read→write (no conditional flag); reads download the object to a temp file so the CLI's response-metadata stdout is never concatenated onto the JSON body (#17259); an unreadable, corrupt, or unwritable object reds the run and is never treated as 0.
- Alerts are keyed per (kind, subject): team incidents use the team id; CUSTOM-graph incidents use `"{team}:{graph}"` (#2313) — the same subject re-baseline resolves and the watcher opens.
- `ops/watcher-heartbeat.json`, `ops/driver-heartbeat.json` — mutual supervision.
- `ops/alerts/`, `ops/pending-push/`, `ops/simulate/`, `ops/suppression.json`.

## Driver state taxonomy — disabled ≠ healthy (#2796)

The driver (`.github/scripts/registry-cron.sh`) classifies `/status` plus its
app-independent direct-R2 leg into **five** states. Only a *deliberately* off
sweep is silent; the other four file a deduped `dr:backup` incident **and**
make the hourly job RED, so a broken pipeline cannot stay green for weeks (the
31-day #2790 outage hid behind 40 consecutive `success` runs).

| State | Detection | Driver behavior |
|---|---|---|
| deliberate-off | `enabled:false`, no `config_error`/`storage_error`, pool **measured** fresh | silent `exit 0` — a real operator pause must not page |
| off-because-broken | `enabled:false` + non-null `config_error` | files **SWEEP_CONFIG_ERROR**, job RED |
| off-because-storage-down | `enabled:false` + non-null `storage_error` | files **R2_UNLISTABLE** (#3147: the app ANSWERED and reports broken storage — the listing/measurement tier, not unreachability), job RED |
| off-while-pool-stale | `enabled:false`, no config/storage error, and the pool is not **measured fresh**: a `backups/{org_id}/default/` archive older than `BACKUP_DRIVER_DOWN_THRESHOLD_MIN` (240), a team prefix with **no default archive at all**, or a listing that failed. Both pool conditions are evaluated over the **DR-covered** population (`per_team` ≠ `not_eligible`, #14981): an out-of-scope prefix is measured, and logged only when stale, unparseable or archive-less, never counted, and a prefix whose org has no control-plane row (`per_team: departed`, #15104) is treated the same way — so a pause over a pool of departed orgs is silent by design **as long as the census still overlaps the pool**. A pool with NO overlap (every prefix departed) is the named residual in the #15104 section, and ⚠️ it is **not** uniformly red: on a COLD process (no labels published) no departure is declared and the pool reads stale, so that red is real; on a WARM process that certified the cohort earlier the carry keeps it `departed`, so the pause can read measured-fresh and this classification is NOT reached — a non-comparable read does not revoke a control-plane fact, and `ENUM_DELTA` remains the mass-deletion alarm for that case | files **SWEEP_OFF_STALE**, job RED (the pooled **POOL_STALE** incident still files when a tenant measured stale; the per-tenant `STALE` residual is the watcher's). ⚠️ A silent all-departed pause is NOT proof the pool was healthy: check `watcher.departed_carried` on `/status` and confirm `ENUM_DELTA` is intact before trusting the green |
| enabled-but-backing-up-nothing | `enabled:true` and the sweep backed up 0 teams (`no_teams` / `no_eligible_teams` / `no_work` / `enum_failed` / `error`) while the R2 pool holds ≥1 team prefix, **or while the pool cannot be measured**, **or** the sweep reported a lock that cannot be verified as recent | files **SWEEP_NO_COVERAGE**, job RED |

**Filing ⇒ the job is RED.** The taxonomy above is the classifier; the job
status is simpler and deliberately blunter — `file_alert` sets a run-level
`LOUD` flag and every terminal exit goes through it, so *any* incident filed
this run (APP_DOWN, WATCHER_DOWN, a pooled **POOL_STALE** from the direct-R2 leg,
an **R2_DOWN** — the reachability tier — or an **R2_UNLISTABLE** — the listing
and measurement tier — a stuck-lock SWEEP_NO_COVERAGE, or a
PURGE_FAILED/RECONCILE_FAILED ride-along) exits 1. (The converse does not hold
**only** where filing is impossible by construction: the two pre-flight guards —
a missing `GITHUB_TOKEN`, or a missing `INTERNAL_API_URL`/`FASTAPI_INTERNAL_KEY`
— exit 1 with no incident, because with no token/key there is no filing path at
all. The ride-along state-failure arms (#11154: an unreadable, corrupt or
unwritable `ops/ride-along-state.json`, or a missing `aws` CLI leaving the skip
count UNKNOWN) ALSO exit 1 with no incident *of their own* — a state failure
never invents an incident and never treats the count as 0 — but they do not
suppress an incident the run's own evidence justifies: a skip whose in-memory
count has reached `RIDE_ALONG_MAX_SKIP_RUNS` still files/dedups
`RIDE_ALONG_UNVERIFIED`; an unreadable or unwritable state still lets a
confirmed both-leg success resolve the incident on that run's own leg evidence
(leaving the counter unwritten); the missing-`aws`-CLI arm resolves nothing and
defers the close to a CLI-present run (#12135). **#4612 corrected this paragraph:** it previously listed "a failed
purge/reconcile ride-along" as a further hard failure that "exits 1 without
filing", which read as though silence were a property of the ride-along. It was
not — it was an untracked failure class. The ride-along legs now file like every
other detected condition, which is what the SRE alert contract requires (a real
condition in an unattended job must map to a response class; dedup — not silence
— is the answer to noise). A detected condition that *can* be filed is never
allowed to be silent.) RED therefore means "broken or unverifiable", which is the
point. This is the actual fix for #2796: the 31-day #2790 outage hid behind
40 consecutive `success` runs *after* the driver had already filed `STALE`.

**Unknown ≠ empty (the dominant rule).** A failed `list-objects-v2` — the
top-level listing, any per-team listing — or a failed `get-object` of the
legacy-flat classification index leaves the pool *unmeasured*: the driver then
never reads it as fresh, never files a false `STALE` from a failed read, and
never lets it silence the 0-team envelope. A listing that fails while
`head-bucket` passes also files **R2_UNLISTABLE** (storage reachable,
pool unverifiable — #3147) so a "successful" sweep cannot keep the run green; the
watcher applies the same rule to its own read via a bucket-level head (#8422). A failed
read while the sweep is OFF is **not** a confirmed deliberate pause, so it
files SWEEP_OFF_STALE. An unclassifiable `/status` (no boolean `.enabled`, or a
non-JSON 200) fails **closed** as SWEEP_NO_COVERAGE. A held sweep lock is not
healthy on its own: a usable `last_sweep_at` older than the driver-down window,
or an *unverifiable* lock (no usable `last_sweep_at`) when the pool is not
**measured empty**, is SWEEP_NO_COVERAGE. The
`error`/`enum_failed`/unrecognized sweep statuses file SWEEP_NO_COVERAGE
**regardless of pool state** (only the enumerated-empty statuses
`no_teams`/`no_eligible_teams`/`no_work` use the 0-team envelope).

**Named residual — an unassessable watcher.** When `enabled:true` and `/status`
carries no `.watcher` block at all (usually an older app build), the driver
neither files nor clears `WATCHER_DOWN`; a healthy sweep then exits 0. This is
an accepted residual, not an oversight: the block's *absence* is not evidence
the daemon is dead, and the per-graph `STALE`/`NEVER_BACKED_UP` coverage it
provides is still partly covered by the direct-R2 leg for default graphs.
Making it loud is tracked separately if a schema-drift incident ever occurs.

**0-team false-positive envelope:** when the sweep finds 0 teams **and the R2
pool is measured empty**, the chronic pre-beta state is assumed and nothing is
filed. Both surfaces must be empty before silence is allowed; a mismatch (or an
unmeasured pool) is loud. Coverage is read from `graph_totals.backed_up`, not
`teams_backed_up` — the latter counts only DEFAULT-graph backups, so a team
whose default graph is legitimately empty while a custom graph archived is not
a coverage gap. Neither `graph_totals.errors` nor `teams_backed_up` is a rate
(#12136): `errors` counts failed units of BOTH scopes while `attempted` counts
resolved GRAPHS only, so `errors > attempted` is a legitimate shape — this
PR's incident measured `attempted 47` with 68 org-level failures, which the
fixed summation publishes as `errors: 68` (no persisted roll-up has ever
carried it: the pre-fix one read `errors: 0`). ⚠️ Neither published field is a
ratio denominator: `attempted` counts resolved graphs and `errors` counts
graph+org units, so the unit denominator is `attempted + org_error_count`;
`orgs_enumerated` counts every enumerated org (resolved ones included) and equals
`last_team_count`. ⚠️ No AUTOMATED consumer reads these counts yet (#12136): the
driver's self-heal still resolves a coverage incident on `status` alone
(`.github/scripts/registry-cron.sh`), so an org-heavy run that backed one graph
up still logs "closed open incidents for a healthy run" — measured on the very
run this section cites (68 of 112 orgs failed, that line at 19:32:54).
`graph_totals` makes the failure MEASURABLE; it does not yet make it ALARM.
Only `backed_up` answers "did this run cover the pool". The
sweep's own `status` stays a GRAPH-level verdict: an org-level failure is
counted in `graph_totals`/`graph_failures[]` (a capped 20-entry sample, org
entries last) and does NOT turn `status` into `degraded`, so
`status: backed_up` beside `errors > 0` is intended — judge the run by
`graph_totals`.

**Storage errors are not the kill-switch.** A non-null `storage_error` files
**R2_UNLISTABLE** whether or not the sweep is enabled (the enabled path used to
drop it) — #3147: the app ANSWERED and reports broken storage, so this is the
listing/measurement tier, never the reachability tier. It blocks the
`R2_UNLISTABLE` self-heal for that run — a sweep that
"completes" while `/status` reports broken app storage has not recovered it.

**Self-heal is evidence-tiered (#2411 + #2796):** `APP_DOWN` and the resolved
`SWEEP_CONFIG_ERROR`/`SWEEP_OFF_STALE` clear when `/status` + the sweep complete
(the app answered). `R2_UNLISTABLE` (#3147, the LISTING tier — driver-owned)
clears **only** when the driver's whole-pool measurement is clean: the
`head-bucket` preflight succeeded, `storage_error` is clear **and** the pool was
measured this run — a sweep that "completes" with R2 down must not close the
incident it just filed (that would re-file and re-close forever). It can
therefore also clear from the disabled path once storage is proven back.
`R2_DOWN` (#3147, the REACHABILITY tier — **watcher-owned**) clears only on the
watcher's own evidence: its R2 probe reaches the substrate again — a completed
read, or (since #8422) a bucket-level HEAD that answers even while the listing
still fails. The driver files it when its preflight fails but **cannot** clear it
(`resolve_global` refuses a watcher-owned kind), which is what makes the split
safe in both directions.
`WATCHER_DOWN` clears on **watcher evidence** (a `.watcher` block with a real
boolean `running` read this run) — a missing/malformed block neither files nor
clears it, because unknown is not evidence the daemon is alive.
`POOL_STALE` (#4994) clears on the direct-R2 leg's OWN evidence — a measured-fresh
reading over the whole DR-covered pool (#14981) — and then only for the second consecutive such reading
(the declared recovery window, once `BACKUP_POOL_RESOLVE_STREAK`; #3146
generalized it). The count rides on the incident's own R2 object as
`healthy_streak`; a stale run, or one whose listings did not answer, resets it.
Nothing else can clear it: it is driver-owned, so a watcher or app resolve is
refused.

**Recovery windows (hysteresis, #3146):** a clear is an explicit condition —
**N consecutive healthy observations**, not "the alert condition stopped looking
true" — so a fault that flaps around its threshold (a reachability probe, an
archive age at the boundary, a heartbeat at its window) produces ONE incident per
flap-suppression window instead of one open/close pair per cycle. The declared
per-kind value lives in `tortoise/incident_kinds.py` (`KindSpec.resolve_streak`)
and is mirrored by `recovery_streak_for()` in `.github/scripts/registry-cron.sh`;
the threshold-driven DR plane defaults to **2** and every other kind keeps **1**
(a human-triggered re-baseline, or an app-owned trigger that already carries its
own threshold, must not need a second action). The count is carried on the
incident's OWN sentinel as `healthy_streak`, so it is created with the incident
and dies with it at delete-to-resolve; an unhealthy observation resets it to 0.
Both writers honour the same config: `ALERT_RECOVERY_STREAKS="KIND=n,KIND2=m"`
per kind, overridden by `ALERT_RECOVERY_STREAK=N` for ALL kinds (the "clear now"
emergency lever — set it to 1 to restore the single-poll behaviour), over the
declared value; the driver also keeps `BACKUP_POOL_RESOLVE_STREAK` as the
POOL_STALE-only alias. A non-integer or negative value is ignored with a warning
(the declared window stands; a negative is a typo, not the `1` "clear now"
spelling), and `<1` is read as 1 (a window of 0 would mean "never resolve");
surrounding whitespace is trimmed on both sides.

**Where to set them.** The driver runs from the `registry-backup-cron` job, whose
`env:` enumerates every variable it receives — Actions passes nothing else. Set
these three as repository **variables** (Settings → Secrets and variables →
Actions → **Variables**, not Secrets); an unset variable expands to the empty
string, which the driver treats as "no override". The app-side writer reads the
same names from its own environment (Fly secrets).
`SWEEP_NO_COVERAGE` clears **only** on a run that actually backed up
(`backed_up`/`degraded`), and that judgment is made from
`graph_totals.backed_up`, not `teams_backed_up`.

**Dedup lifecycle:** incidents are create-once in R2
(`ops/alerts/{kind}/{subject}.json`, `_` when the incident is subject-less) with
a GitHub-search fallback. **One incident = one create-once point (#2844):** the
driver and the server-side `AlertStore` both write the canonical `_.json` for a
subject-less incident, so the conditional write actually linearizes — two
spellings meant two winners and two issues for one condition. The driver's
pre-#2844 spelling `global.json` is retained as a **legacy alias**: every read
path consults it and every resolve deletes every spelling, so objects already in
R2 are adopted and cleaned up rather than stranded holding a closed issue's
number. Adoption is qualified by issue state on **both** sides (#3127): the
`driver` checks `gh_issue_open` and re-files when the recorded issue is closed
or 404, and the `AlertStore` reads the issue's own state via
`github_issue.issue_is_open_checked` — a sentinel naming a CLOSED or DELETED
(404/410) issue is dropped and
the incident re-filed. Positive evidence of closure is required: a failed state
read, or no state reader wired, counts as OPEN. Refusing to adopt on a blip is
the duplicate-issue defect #2844 exists to fix; adopting a stale sentinel is the
silent-outage defect #3127 exists to fix — prefer the failure that pages. A state
read is used rather than a search result because GH *search* is rate limited
(~30/min) and matches titles heuristically, so "absent from the results" is not
proof of closure. Subject-scoped incidents have exactly one key and are never
crossed with another subject (#2375). **A subject literally named `global` or
`_` is a real subject, not the platform incident (#3402):** its key would be a
platform spelling, so `AlertStore` WRITES it to `ops/alerts/{kind}/{name}#subject.json`
and still READS the platform spelling — that is where a pre-#3402 sentinel for
the same real subject lives. The two incidents are told apart by the sentinel
BODY (`team_id`/`org_id`; the platform object carries it empty, and a pre-#2844
object has no body subject at all), and each side skips the other on read AND
delete — so clearing the real subject never closes or deletes the platform
incident. A manual close of such an incident targets the `#subject` key. The
driver mirrors both halves: `alert_key`/`alert_keys_all` derive the same key set
for a reserved name (case 67 pins the cross-language agreement), it stamps
`team_id` with the subject each object is written FOR (empty for the platform,
which is every call site today), and its ADOPT, CREATE-ONCE, DELETE and
recovery-count paths all skip an object whose body belongs to another incident —
an alias is never adopted, overwritten, deleted or counted for an incident it
does not belong to. A DELETE is skipped for exactly two reasons, and both are about
ATTRIBUTION rather than about the key: the body NAMES another incident (deleting
it strands that incident's open issue, which then re-files as a duplicate), or
the body could not be READ at all (ownership unknown — never take what you could
not attribute). `r2_get_state` tells ABSENT, EMPTY and UNREADABLE apart: an
absent key is nothing to delete and is skipped silently, because a false
"could-not-read" on every resolve would make the real warning worthless, while
an EMPTY or unparseable object names nobody — it is not another incident's dedup
point (a sentinel that dedups anything carries `kind` + `issue_number`) — so
delete-to-resolve removes it and the next occurrence files cleanly instead of
adopting a corrupt object. The
body table is pinned in BOTH languages (case 67b, `test_the_body_predicate_is_one_table`)
because they disagreed on one input — an empty `team_id` beside a set `org_id`,
where Python's falsy `or` falls through and jq's `//` does not — and an EMPTY
body claims nothing on either side, so a failed read can never be read as
ownership (the callers separate absence from a failed read with
`r2_get_state`, the shell twin of `_read_json` raising). The ISSUE-adoption
leg is subject-checked too: a subject-less incident does not adopt a title whose
` — ` segment is a reserved spelling, because `[DR] {kind} — global` is a REAL
subject's title and adopting it would close that subject's issue
(`incident_title_matches`, mirrored in the driver's `gh_find_open`). When every
spelling of an incident is occupied by someone else's object, neither writer
adopts one: the store RAISES and the driver files nothing and reds the run
(`LOUD=1`) — a missing incident is worth more than a silent false "tracked".
Their reach differs and that is worth knowing: the driver's red is visible on the
run, while the app reports the refusal through the sweep response's
`alerts_failed` and a log line, and nothing consumes that field yet (#15981 —
this is the pre-existing shape for every filing failure, not new here). Nothing
in the driver files a subject-scoped
incident today (every `file_alert` call site passes `""`), so those keys exist
for the contract, not for a live write path.
Resolution is delete-to-resolve — the
object is dropped so a recurring condition pages again instead of being
swallowed. The 412 create-race branch reads the recorded R2 object and its issue
state: an open issue is a no-op, a closed **or deleted (404)** issue re-files,
and a transient/rate-limited response is treated as open so a blip never
duplicates.

**Resolution authority is evidence-gated (#3127):** only the writer whose probes
cover a kind's recovery condition may declare it recovered — `KIND_OWNERS` in
`tortoise/alert_store.py`, mirrored by `kind_owner()` in `registry-cron.sh` and
pinned across the language boundary by `test_kind_owner_contract_with_driver`.
Anything else is refused and logged with the sentinel left intact. This exists
because one shared object let the weaker probe win: the watcher's reachability
check could not distinguish "R2 unreachable" from
"the bucket cannot be listed" (the driver's `R2_LIST_OK=0` class), so its
all-clear would close the driver's `R2_DOWN` — a false recovery, and the driver
would then re-file on its next run: one duplicate issue + Telegram pair per
hour. #3147 modelled the two as two kinds with two owners
(see §"The two R2 tiers (#3147)" in this document), so each writer clears the
tier its own
probes cover. Each sentinel records the `writer` that filed it for diagnosis only — it
is not an authority token, and a legacy object with no `writer` field resolves
by the same `KIND_OWNERS` rule. See
`docs/adr/ADR-011-resolution-authority-for-dr-alerts.md`.

**Publication redaction:** `config_error`/`storage_error`, the raw sweep body,
the purge failure body and `last_sweep` (whose `graph_failures[]` entries are
GRAPH- or ORG-scoped — ⛔ and the discriminator is one-sided: an ORG entry
carries `scope: "org"` and no `graph_id`, while a GRAPH entry carries
`graph_id` + `streak` and **no `scope` key at all**, so filter on
`f.get("scope") == "org"` and never on `== "graph"` — that test matches
nothing and an empty list reads as "no graph failures", the opposite of the
truth. An org entry (#14996) has no graph because it never reached one
— and whose `error` carries raw exception text, with `error_kind` naming
the CAUSE CLASS when one was recognised — `transport` for a connection/parser
teardown or a transport-class failure, absent otherwise, so **read it before
triaging the graph's data**: `transport` means the box or the connection was the
problem, and the same graph may back up cleanly on the next run — #6977) are
published into a **public** GitHub issue +
Telegram **and** the public Actions log. `redact()` normalises to one line and
scrubs credential *shapes*: URI/DSN userinfo (with or without a scheme, matched
to the last `@` of the token, so an empty username `docker://:pw@host` — this
repo's own DSN — and a password containing `/` or `@` are both covered),
`Basic`/`Bearer`/`token`/`ApiKey` headers, known credential **prefixes**
(`ghp_`, `github_pat_`, `glpat-`, `xox…`, `AKIA`, `sk-`, at ANY length so a
short or line-split PAT cannot survive), `*_KEY=`/`"token":"…"` assignments
(suffix-anchored, so `patch:`/`compatible:`/`author:` are not false positives),
quoted token values, ≥20-char token-like runs and filesystem paths — while
**preserving lowercase JSON keys, timestamps and graph ids**, so the published
`last_sweep` roll-up stays readable. Over-redaction is the deliberate
fail-safe direction for a **public** body: a value that merely *looks*
token-like is redacted too — a 26-char hex `org_id` (matched by the generic
≥20-char token rule), a ≥6-char single-quoted identifier (the historical
`(got 'AbCdEfGh')` rule), or a word that merely ends in a credential suffix
(`hockey:`) — so triage keys on the preserved `graph_id` rather
than the redacted `org_id` where one exists. An ORG-scoped entry (#14996) has no
`graph_id` to key on, and its `org_id` can be redacted out of the public body
entirely — so the published incident may not name the org at all, and the
identity is not recoverable from the harness-side body: `results`
is NOT in the persisted roll-up, and the only published copy of the sweep
*response* is a 300-character redacted truncation, far short of it. Triage starts
from what the body does say — `graph_totals.org_error_count` (failed orgs) and
`errors` (failed UNITS, graph + org — subtract `org_error_count` for the graph half);
the `scope: "org"` entries visible in that truncated prefix are a LOWER BOUND
(at most one or two fit in 300 characters, and the `last_sweep` block in the
same body is the PREVIOUS run's), never a count — `org_error_count` is the count. The
identity is read on the APP side: from the sweep response's `results`, or the app
log for the one shape that logs (a raised per-org sweep; the busy-lock and
resolution-failure arms log nothing). The INTERNAL route is `/status` →
`last_sweep.graph_failures[].org_id` — that roll-up is pre-publication, so
`redact()` never touched it — but it is the same capped 20-entry sample, with org
entries sorted last: with 20+ graph causes it names no org at all, so read
`org_error_count` for the count and this list only for the causes that fit. Never
from the published `org_id`. `redact_truncate()` redacts *before*
truncating so a secret is never cut into a sub-threshold fragment. Known
residuals (regex-inherent, both bounded): a secret with no recognisable prefix
split by raw whitespace into fragments each under 20 characters, and a value
containing an embedded quote inside a JSON payload (the escaped `\"` defeats
quote pairing). The primary control for both is the source — the three
key-parsing sites emit a sha256 fingerprint, never the raw value.

**Publication redaction — the APP side (#3293):** the incidents the app files
itself (every `AlertStore` incident: `RESTORE_DRILL_FAILED` from the scheduled
drill, the abuse/billing/analytics operator kinds) reach the same **public**
issue body, so `tortoise/security.redact_for_publication()` runs on the app's
half of that body **at the boundary** — `alert_store._title` / `_body` /
`_telegram_text`, the last point before publication, so no caller can publish
unredacted text. It is NOT the same table as the driver's `redact()`: it
composes `redact_secrets` (anchored vendor shapes), the error-message patterns
(URI userinfo, filesystem paths) and credential-bearing **query parameters**
(`?X-Amz-Signature=…` — a signed storage URL echoed by a failed upload), which
`redact_secrets` alone does not cover. It deliberately omits the driver's
key-NAME-anchored (`backup_key=…`) and bare ≥20-char catch-all rules, because a
DR incident body LEANS on `backup_key` (the RTO-breach alert names the artifact
to restore) and those two would redact exactly the field triage needs. Rule
detail: `tortoise/security.py` §"Publication redaction".

**Credential requirement:** the driver **fails closed** if `GITHUB_TOKEN`
is unset — Actions does not export it into step envs, so
`.github/workflows/registry-backup-cron.yml` passes `${{ secrets.GITHUB_TOKEN }}`
explicitly (`permissions: issues: write`). Without it every incident POST/close
would 401 while the job could still look green.

**Regression harness:** `bash .github/scripts/registry-cron.test.sh` (CI: the
`Backup driver state taxonomy (#2796)` step of the `repo-harnesses` job in
`.github/workflows/ci.yml`, formerly the `backup-driver-scripts` job, gated on the `registry-cron*` + cron/ci workflow surface). It stubs `aws`/`curl`/`date` and
asserts all five states, the unmeasurable-pool rule, the 0-team envelope, the
stuck/unverifiable lock, unclassifiable-status and missing-token failsafes,
redaction (DSN/header/prefix/quoted/newline-split shapes and the
`compatible:`/`patch:`/`author:` false-positive guards, `last_sweep`, the purge
body **and the create-POST that publishes it**), self-heal tiers (incl.
`SWEEP_NO_COVERAGE`), the ride-along's auto-filed `PURGE_FAILED`/`RECONCILE_FAILED`
(filed on failure, both filed when both fail, resolved only on the leg's OWN
success evidence, never on a skip, the truthful `driver_timeout` shape, and the
wait-bound `504` named as an over-budget answer rather than an outage — #4612),
the single declared ride-along curl-outcome vocabulary (`leg_shape`; the sweep
leg keeps #5028's own `rc -eq 28` test),
the dual-key delete, the multi-team tab-separated pool, the enabled+stale and
enabled+unmeasurable cases, the empty-prefix measured-empty case (#3659), and
dedup open/closed/404/blip/backfill. (The driver carries the exec bit so the
harness invokes it directly — a `$(bash script)` command substitution trips the
agent worktree guard, #1484.)

### The two R2 tiers (#3147)

R2_DOWN used to cover two failure modes with two different evidence requirements,
so one kind was cleared by writers that had only one of them — and ADR-011 had to
refuse the watcher the right to close `R2_DOWN` at all. That refusal was a guard
around a modelling error rather than a model; #3147 models it. **One kind now
corresponds to exactly one recovery condition and one evidence tier.**

| Tier | Kind | Filed by | Recovery evidence (the ONLY thing that clears it) | Owner |
|---|---|---|---|---|
| unreachable | `R2_DOWN` (frozen key **retained**, meaning narrowed) | the driver's `head-bucket` preflight **and** the watcher's R2 read (the watcher files it only when its own read fails **and** its bucket-level HEAD answers nothing, #8422) | the substrate **ANSWERS** — a probe reaches it | **watcher** (was driver) |
| unlistable | `R2_UNLISTABLE` (**new**) | the driver's listing leg (`R2_LIST_OK=0`), the app's `storage_error` (read from `/status` by the driver), **and** the watcher when its own read fails while a bucket-level HEAD **answers** (#8422) | the driver's **whole-pool measurement**: `head-bucket` OK + `storage_error` clear + `R2_LIST_OK=1` | **driver** |

**Why R2_DOWN keeps its key instead of being renamed `R2_UNREACHABLE`.**
`tortoise/incident_kinds.py` freezes kind strings: the kind IS the R2 dedup key
(`ops/alerts/{KIND}/{subject}.json`) AND the `[DR] {KIND}` adoption token, so a
rename is a data migration (the module docstring carries the playbook), not a
refactor. Keeping `R2_DOWN` means no live dedup object or open issue is orphaned
and the R2-unreachable adoption path keeps working, while its *meaning* narrows to
the reachability tier. `R2_UNLISTABLE` is a NEW key — there was no open
`[DR] R2_DOWN` incident to hand-adopt when the split landed, so playbook step 2
had nothing to do.

**Ownership holds in BOTH directions** (indicator 4). The driver may not clear
`R2_DOWN`: `kind_owner()`/`KIND_OWNERS` make it watcher-owned, so the driver's
`resolve_global` refuses it and leaves the sentinel intact (pinned by
`registry-cron.test.sh` case 66 and by `tests/test_alert_store.py`). The watcher
may FILE `R2_UNLISTABLE` (filing has never been owner-gated) but may not CLEAR
it: its bucket-level HEAD measures reachability, not the pool's measurement
(pinned by `tests/test_alert_store.py`, and the watcher's leg does not even
attempt the resolve — `tests/test_backup_watcher.py`). No provenance exception
was added — the `writer` field on a sentinel is diagnostic only.

**Suppression is per-kind, so the two tiers suppress independently.**
`ops/suppression.json` is keyed `{"KIND": {"until": "ISO"}}`, and the issue
titles differ (`[DR] R2_DOWN …` vs `[DR] R2_UNLISTABLE …`), so pausing one tier
does not pause the other and the GH-search adoption path cannot cross-adopt them
(`github_issue.incident_title_matches` is `[DR] {kind}`-prefix anchored).

**RESOLVED (#8422) — the watcher's filing is tier-exact.** The residual this
section used to carry: the watcher's probe was `storage.list("backups/")` →
`list-objects-v2`, whose FAILURE cannot tell "R2 does not answer" from "R2
answers but this key cannot list", so a watcher-side permission fault was filed
at the reachability tier (`R2_DOWN`) while the driver's `R2_UNLISTABLE` — if its
listing leg also failed — was the accurate one. The watcher now asks a
BUCKET-LEVEL HEAD (`BackupStorage.head_bucket()`, implemented by `R2Storage` as
the S3 `head_bucket` call — the same bucket-scoped probe the driver's preflight
uses, because R2's S3 API does not reliably support account-level `list_buckets`
from an object-scoped key): a head that ANSWERS is positive evidence the
substrate is reachable, so the failed read is filed as **`R2_UNLISTABLE`**; only a
head that also fails leaves **`R2_DOWN`**. The probe runs only on a failed poll (a
completed read is its own reachability evidence), and its absence — an older or
custom store — keeps the reachability tier, so a failure is never relabelled
without evidence.

**The boundary this probe cannot cross, stated so it is not mistaken for a gap:**
a store that REFUSES the bucket-level head for a permission reason is
indistinguishable from one that does not answer. That ambiguity IS the
reachability tier's definition ("no probe reaches the substrate"), so a refused
head stays `R2_DOWN`. Nothing in the incident BODY distinguishes the two cases
yet — recording the probe outcome in the incident's `detail` is the remaining
indicator of **#8472** (the duplicate tracker for this residual), deliberately not
absorbed here. Two consequences worth knowing at triage:
(1) `R2_DOWN` and `R2_UNLISTABLE` can be open together on one poll — the head
answered and the listing did not, which is exactly the two-tier model working;
(2) `R2_DOWN` CLEARS on that same positive head even while the listing still
fails, because its recovery condition (a probe reaches R2) is then satisfied —
the stranded-open alternative would leave a recovered tier paging for as long as
the listing grant stays broken. Anti-flap/hysteresis for the tier BOTH surfaces
can file is **#3146**, and one interlock there is worth knowing: a watcher
listing failure RESETS the incident's `healthy_streak` (the store's DEDUP path),
so a driver whose own whole-pool measurement is clean cannot clear
`R2_UNLISTABLE` while another surface still cannot measure the pool. That is
deliberate — an incident must not close while a configured writer still observes
the condition — so a key that lost `ListObjects` for ONE surface keeps the tier
open until that surface recovers, rather than flapping open/closed per writer
cadence.

**Not done here (deliberately).** ADR-011 is a dated, human-gated decision record
and is not edited by this change; this runbook section is the operational home.
The `R2_DOWN` key is retained, never renamed (see the migration playbook in
`tortoise/incident_kinds.py`).

## Control plane / dialect (#2823)

Every backup + DR operator (sweep, purge, re-baseline, drill, scheduled drill, acl-reconcile, the watcher) resolves its TEAM LIST through **one dialect-aware seam** (`hosted_api._control_plane_source()`): the `SupabaseControlPlane` when `TORTOISE_CONTROL_PLANE=supabase`/Supabase creds are set, else the FalkorDB `registry_control_plane` graph. The dialect is recorded as `source` on every sweep result and in `ops/state.json`; the operator-facing read is `/status` → `last_sweep.source` (`last_run_source` carries the most recent run's dialect when a no-op run preserved an earlier real sweep's outcome fields; the raw run JSON rides the driver's `SWEEP_NO_COVERAGE` alert body).

**A 0-team sweep on the wrong dialect used to be indistinguishable from an empty deployment** — it enumerated the graph the #669 flip deleted and reported a benign `no_teams` for 31 days (#2823). The seam now REFUSES a registry-dialect source in the Supabase lane (`enum_failed`, loud — `tortoise/backup_sweep.py:212`), and the driver files `SWEEP_NO_COVERAGE` for an enabled-but-0-backup sweep whose 0 is not corroborated by a **measured-empty** R2 pool — the pool holds ≥1 team prefix, or could not be listed at all. Lane vars: `TORTOISE_CONTROL_PLANE` / `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` (`.env.example` §Control plane).

## Cohort spend cap ↔ provider credit balance (#3873)

The beta's spend is bounded per-team and, in the running system, **unbounded in
aggregate**: the only cohort-aggregate bound is the provider credit balance — a
cliff that fails on **availability for every user at once**. `#3780` merged a real
cohort dollar cap, but a cap only bounds aggregate spend **if the cap sits below
the available balance**, and nothing in the repo can observe the balance.

**The relation, stated once and enforced by process:**

> **`TORTOISE_COHORT_COST_CAP_USD` must be set to a value STRICTLY BELOW the
> provider's CURRENT credit balance, and that balance must be re-read after
> EVERY top-up AND at EVERY billing-period rollover.**

**The cap is PER-PERIOD; the balance is NOT.** The cap's measured spend is
scoped to a window: `cohort_cost.enforce_cohort_cost_cap` resolves
`period = metering._current_period(org_id)` (the subscription's own billing
period, or the calendar month in UTC) and compares
`get_cohort_spend_usd(ids, period)` against the cap
(`tortoise/cohort_cost.py:453-460`; the refusal message reads "for this billing
period"). So the measured spend **resets to zero at each rollover while the
provider balance only ever falls** — and the rollover is an event nothing
announces. Worked example: arm cap=25 with balance=30; period 1 spends 24, so
the balance is now ~6; period 2 re-arms at a fresh 0 and the next 25 of spend is
available to the cap while the balance it is supposed to sit under is **already
below it**. The cliff then fires first, with **no top-up having occurred** —
exactly the failure the paragraph below warns about. Re-reading only "after
EVERY top-up" misses this, because the top-up is the *rarest* event and the
rollover is the frequent one.

**Why it is written down rather than assumed.** A cap set above the balance lets
the cliff hit first — every lane starts refusing at once and the cap never fires,
so the configured ceiling reads as protection while the actual bound is the
provider's balance. No code path in this repo can see that balance (the metering
alerts are **write-ops against a plan allowance**, never provider dollars), so the
relationship cannot be checked from inside the system and must live here as an
operator step. Re-reading after a top-up matters in both directions: a top-up that
raises the balance does not disarm the cap, and a **spend-down** moves the balance
toward the cap with no event to announce it.

**Default posture (state it truthfully): the cap is OFF by default.**
`cohort_cost.resolve_cohort_cost_cap` returns `None` when
`TORTOISE_COHORT_COST_CAP_USD` is absent, and it is absent by default — it is
**not** set in `deploy-hosted.yml` or `fly.toml`, only (commented out) in
`.env.example`. So on an unarmed deployment the cohort-aggregate bound *is* the
provider balance, and this relation is vacuous until the cap is armed.

**Reading the balance — the exact endpoints** (a provider's own API; which one
applies depends on which route the deployment resolves):

| Provider route | Endpoint | Field | Credential |
|---|---|---|---|
| OpenRouter key limit (the deploy-default route) | `GET https://openrouter.ai/api/v1/key` | `limit_remaining` | the **existing inference key** — no new secret |
| OpenRouter account credits | `GET https://openrouter.ai/api/v1/credits` | `total_credits`, `total_usage` | requires a **Management API key** (a separate credential, not provisioned) |
| DeepSeek direct | `GET https://api.deepseek.com/user/balance` | `is_available`, `balance_infos[].total_balance`, `balance_infos[].currency` (**CNY** *or* **USD**) | the existing `DEEPSEEK_API_KEY` |

On the OpenRouter key read, `limit_remaining` is only meaningful when a
**key-level limit** is set; a key with no limit falls back to account credits, so
treat it as a lower bound, not the account balance. Note the DeepSeek shape:
`total_balance` is a member of `balance_infos[]`, **not** a top-level field, and
`currency` is `CNY` *or* `USD` depending on the account — so read the currency
the response actually reports rather than assuming CNY. The two providers expose
two APIs and two currencies — a cap in USD must be compared to the balance in
the **same** currency.

**No number is set here.** The page threshold, whether a trip is advisory or also
refuses, and whether a Management API key may be provisioned are owner decisions,
not runbook values — this section records the *relation* only. The post-hoc
counterpart is the `PROVIDER_BILLING_EXHAUSTED` incident (triage row below): it
records the cliff after the provider's own refusal, and it is deliberately not a
warning ahead of it.

### The automated balance monitor (#16025, #17389) — the WARNING ahead of the cliff

Since #16025 the balance is read on a schedule rather than only by a human, and
the operator is paged **before** the cliff. After #16265 migrated hosted
production off direct DeepSeek to Western ZDR providers (with automatic top-up)
and removed `DEEPSEEK_API_KEY` from Fly and GitHub secrets, #17389 retired the
scheduled `deepseek` job from `.github/workflows/provider-balance-watch.yml` so
the workflow now polls `openrouter` only. The `--provider deepseek` mode remains
in the module for direct-DeepSeek deployments and is NOT scheduled — the bullets
below describe that module path, not a live GitHub Actions job:

- **Venue:** the workflow lives at `.github/workflows/provider-balance-watch.yml`
  (cron `7,37 * * * *`, `workflow_dispatch` with a `dry_run` input; its scheduled
  job now polls `openrouter` only). For the module path, run
  `python3 -m tortoise.provider_balance --provider deepseek` yourself. Out-of-band
  on purpose — a monitor inside the Fly process is blind to a crash-loop, an OOM,
  or a machine that is not serving at all, which is exactly the outage class this
  exists for.
- **Reading:** `GET https://api.deepseek.com/user/balance` with an
  operator-supplied `DEEPSEEK_API_KEY` (hosted deploy no longer syncs this secret
  — #16265), selecting the row whose `currency`
  matches `DEEPSEEK_BALANCE_CURRENCY` (default `USD`). A missing row raises rather
  than coercing — a CNY balance is never read as dollars. `is_available: false`
  is authoritative: it fires the critical tier whatever the rows say.
- **Tiers (defaults, not policy):** `DEEPSEEK_THRESHOLD_WARN_USD` = 100,
  `DEEPSEEK_THRESHOLD_URGENT_USD` = 50, `DEEPSEEK_THRESHOLD_CRITICAL_USD` = 0
  (critical also covers `is_available: false`). They must stay strictly descending;
  a bad value refuses to run (exit 2) instead of comparing against a number nobody
  chose. For manual runs set them as environment variables (the retired
  workflow read them as repository variables).
- **Channels — BOTH:** Telegram (`TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`) and
  Resend email (`RESEND_API_KEY`/`BILLING_NOTIFY_TO`/`RESEND_FROM_EMAIL`). The
  owner decided this on 2026-12-12: given that a hosted credits outage is a
  full-customer outage, one channel is not enough. Each channel is attempted
  independently — a dead Telegram leg never suppresses the email, and vice versa —
  and the run exits non-zero when a configured channel fails.
- **Dedup and re-arm:** when run via `--provider deepseek`, the state lives in
  the PRIVATE R2 object `ops/provider-balance/deepseek.json` (outside the
  `backups/` lock prefix, so nothing else writes there). Each tier latches
  independently and never re-pages
  while the balance stays inside it; it re-arms once the balance is back above
  `threshold + DEEPSEEK_REARM_HYSTERESIS_USD` (default 5; the critical tier needs
  to be strictly above the cushion). A brand-new monitor pages the DEEPEST
  breached tier immediately rather than waiting for a crossing it never saw, and a
  jump ($150 → $40) pages only the tier that matters.
- **Dry run / drilling:** run
  `python3 -m tortoise.provider_balance --provider deepseek --dry-run` (or set
  `PROVIDER_BALANCE_DRY_RUN=true`). It polls, reads state, evaluates the tiers and
  prints ONE line of metadata-only JSON — and sends nothing and writes nothing.
  Exact balances and recipients never appear in the log: this repository is
  public, so never paste them into a log.
- **Blind is loud:** an unreadable balance increments a persisted failure count
  and pages after 3 consecutive failures (immediately on 401/403, since no retry
  fixes a revoked key) with a 6 h cooldown, auto-clearing on recovery; an R2
  outage never reads as "no state yet" (that would re-page every tier each poll)
  — it pages a CRITICAL balance on both channels (the EMAIL is deduped to one per
  UTC day by Resend's 24 h idempotency cache; the TELEGRAM page repeats each poll,
  because the memory that would dedupe it IS the store that is down), emails the
  lower tiers only, and exits non-zero.

The manual relation above does **not** go away: the monitor reads the provider's
balance, so it re-reads it for you after a top-up. What it cannot do is change
`TORTOISE_COHORT_COST_CAP_USD` — the STRICTLY BELOW relationship is still an
operator step at every top-up and every billing-period rollover.

### The OpenRouter backup key allowance (#16060, #17389)

OpenRouter is the automatic backup when the primary hosted provider refuses on
billing exhaustion (#16050, #16265), so a healthy primary does not mean the
safety net is funded. `.github/workflows/provider-balance-watch.yml` polls the
EXISTING inference key's own metadata and pages the same two channels when its
remaining allowance crosses the owner-decided line (the retired `deepseek` job
was removed in #17389).

- **Reading:** `GET https://openrouter.ai/api/v1/key` → `data.limit_remaining`
  (USD), with `OPENROUTER_API_KEY`; `data.limit` and `data.limit_reset` describe
  the key's cap and window. This is the **key allowance**, not the account's
  prepaid balance — an empty key limit does not mean an empty account, and the
  alerts say "remaining key allowance" for exactly that reason. The endpoint
  reports USD only, so `OPENROUTER_BALANCE_CURRENCY` accepts `USD` and REFUSES
  anything else (exit 2) rather than relabelling a dollar figure.
- **Out of scope, deliberately:** account-wide credits
  (`GET /api/v1/credits`, which needs a Management API key — a NEW credential), and
  any change to the spend cap or to the `PROVIDER_BILLING_EXHAUSTED` runtime
  incident. #16060 monitors the key we already have.
- **Tiers:** `OPENROUTER_THRESHOLD_WARN_USD` = 100,
  `OPENROUTER_THRESHOLD_URGENT_USD` = 50, `OPENROUTER_THRESHOLD_CRITICAL_USD` = 0,
  `OPENROUTER_REARM_HYSTERESIS_USD` = 5. Provider-scoped repository variables, so
  tuning the backup's line cannot move the DeepSeek tiers (no longer bound in
  the scheduled workflow after #17389).
- **Unlimited keys — and the PREREQUISITE this monitor depends on:** `limit` and
  `limit_remaining` are BOTH null on a key with no per-key cap. That is healthy
  and reported as `"unlimited": true`; it never pages a low-allowance tier. But it
  also means the allowance arm can never page at all, so a green `openrouter` job
  is only meaningful for a key that CARRIES a finite limit: one
  `workflow_dispatch` with `dry_run: true` prints `"unlimited": true|false` for
  the hosted key, and the remedy for `true` is a per-key limit on OpenRouter (no
  new credential). Every unlimited poll also logs a WARNING saying the allowance
  is unwatched, so the green line is not the only trace. A finite `limit` with a
  null `limit_remaining` is NOT read as unlimited — it is an inconsistent body and
  fails loudly, because a missing cap must not silently disarm the monitor. The
  mirror is refused for the same reason: a finite `limit_remaining` with no `limit`
  has no knowable recovery point, so it is a loud failure rather than a guess.
- **Window reset — recovery:** a key-level limit resets on the key's OWN
  `limit_reset` window; the monitor never reads the cadence, it is level-triggered
  on the number. The ratchet re-arms when the allowance is back at or above
  `threshold + hysteresis` for `warn`/`urgent`, and strictly ABOVE it for
  `critical` (a $5 cushion is not "recovered" at exactly $5) — or AT the key's own
  cap when that cap sits at or inside the cushion (a $104 cap against $100 + $5 can never reach $105, and a
  key capped at exactly $100 can never exceed its own line: waiting for the
  cushion would make the warning a once-ever page). This is per tier: `warn` and
  `urgent` breach strictly below their line, so reaching a cap equal to the line
  is a full recovery; `critical` breaches at or below its line, so a key whose
  cap is 0 stays latched (it is permanently exhausted) rather than paging every
  poll. The first poll of the new window clears the latches, and the next descent
  pages again under a NEW delivery identifier.
- **State:** `ops/provider-balance/openrouter.json` (private). The retired
  `deepseek` job used its own `deepseek.json` object, so the two never shared a
  tier latch.
- **Dedup, channels and blindness** behave as documented in the module section
  above; the workflow's `dry_run` input disarms the `openrouter` poll.
- **A configuration refusal reaches NO channel.** A bad threshold or a non-USD
  `OPENROUTER_BALANCE_CURRENCY` exits 2 after one metadata-only JSON line: no
  monitor is built, so neither Telegram nor email is attempted. That red run IS
  the signal (the same is true of the DeepSeek knobs) — fix the variable rather
  than waiting for a page.

## Alert taxonomy + triage

| Kind | Meaning | Triage |
|---|---|---|
| STALE | a graph's newest archive is older than `BACKUP_STALE_THRESHOLD_MIN` (90) — subject `team` (default) or `team:graph` (custom). `stale` is reached two ways, and only the measured one is an age: (i) a measured age over the threshold for an org whose team state is PRESENT — on a CONFIRMED poll, or on a DEGRADED poll that still has a cached reading, where the published age is an UPPER BOUND and STALE **is** filed (#3658); a stateless org with a measured age **that is still in the census** reads `stamp_missing` (its filing is METADATA_LOST), not this class — one that has LEFT the census keeps its age-derived class instead: `stale` there does file STALE, while `ok` (an age at or under the threshold) resolves and files nothing; (ii) a DEGRADED cache miss (no cached reading at all) keeps the legacy `stale` label but opens nothing for it — on either the ORG or the per-graph surface (#9937) — the platform-scoped kinds are that poll's incidents. ⚠️ Also NOT a STALE reading, named here so a triager does not go looking for an age: an org whose R2 prefix exists but carries no `manifest.json` yet (the sweep uploads `dump.enc` first and `manifest.json` after it, #5062) and has **no** team state reads `never` (#9937) — otherwise one unchanged condition flipped `never`↔`stale` and re-filed an issue per sweep window; with team state the class is **`backup_set_missing`** — state is written only after a successful dump, so `never` would be false and `stale` was an age claim about an archive nobody measured an age for (#2374); since #9938 the org reads `backup_set_missing` and the kind filed for it is `BACKUP_SET_MISSING`, never STALE. The `team:graph` arm applies the SAME gate and carries the same measured payload with `subject` = `team:graph` and graph-scoped `closes_when` (the measured `ok` arm and the universe-shrink subject-gone arm), so a degraded cache-miss graph opens nothing. Org-level filings carry `subject`, `newest_default_archive`, `age_min` (rounded UP, so it can never floor below the threshold it is over), a rendered `age_human`, `stale_threshold_min` and a `closes_when` line that names every arm which can close it; an `ops/simulate` drill adds `simulated`, `simulated_age` and `simulated_age_min` and leaves `newest_default_archive` as the REAL archive (a drill must never publish a key that does not exist); on a **degraded** poll the payload says the listing did not answer and sets `age_is_upper_bound`, because a newer archive may have landed unobserved — so the published age may **OVERSTATE** the staleness (an upper bound on the true newest's age, never a lower one); **no UNMEASURED filing carries a payload any more** — a degraded cache miss opens nothing at all on either surface (#9937), and since #9938 the CONFIRMED "state present, no manifest" absence is not filed as STALE either: it is `BACKUP_SET_MISSING`, which carries the in-flight diagnosis, see that row | Check sweep logs; run the sweep; R2 connectivity. **Auto-resolves** (watcher, per org) on any of: a default archive MEASURED no older than the threshold (the `ok` arm); a class change to `NEVER_BACKED_UP`/`BACKUP_SET_MISSING` (that arm closes this one **and opens the matching kind** — #3294 org exclusivity), or to `METADATA_LOST` **only when the same poll MEASURED a fresh archive** (#9938: `stamp_missing` overrides the age, so a stale-and-stateless org keeps its STALE until a fresh archive is measured — a class change alone is not a freshness reading); a class change to `not_eligible` (the org left the DR surface: this closes and **nothing** is opened) **or to `departed`** (the org's control-plane row is gone while its prefix survives, #15104 — closes and opens **nothing**, and like `not_eligible` it needs no confirmed archive read); or the org leaving the census and its archive listing entirely (universe-shrink). **Every one of those is held for the recovery window** (`ALERT_RECOVERY_STREAKS="STALE=2"`; `DR_RECOVERY_STREAK` in `incident_kinds.py` is the code default, not a lever — setting it in env changes nothing), and at the declared window (default 2) a single poll never clears it — `ALERT_RECOVERY_STREAK=1` is the "clear now" lever and then one poll does |
| POOL_STALE | #4994: the DRIVER's app-independent direct-R2 leg measured at least one team's default archive older than `BACKUP_STALE_THRESHOLD_MIN` (90m) **or** a team's newest-archive timestamp could not be parsed (pool age unmeasurable; contributes no age of its own). **Subject-less** (`_`): ONE incident names every stale tenant in its body, instead of one `[DR] STALE` per tenant. That N→1 cardinality is the fix — the driver filed one issue per tenant from inside its freshness loop (measured 2026-09-19: 51 issues/day, 11 landing within 40 minutes, one per tenant) for a single systemic fault. The kind is deliberately **not** `STALE`: the per-tenant residual stays **watcher-owned**, because the watcher resolves `STALE` per ORG in-process while the driver has no per-org probe — a per-tenant incident filed here would never close (`resolve_global` refuses a non-driver kind) and its sentinel would then swallow the next real recurrence. The body carries each measured tenant with its age in minutes, and says so explicitly when the pool listing did NOT complete (`R2_LIST_OK=0`), so a partial measurement never reads as the whole pool. **Scoped to the DR-covered population (#14981):** a team prefix whose `/status` `per_team` label is `not_eligible` is measured, and logged when stale, unparseable or archive-less, but not counted — the sweep never writes it, so its age is not a DR failure. The body states how many were excluded; with no `not_eligible` AND no `departed` label the leg asserts the whole pool (fail-open toward alerting). **And scoped out for a DIFFERENT reason (#15104, Decision 1B):** a prefix whose org has no row in a CERTIFIED census (`per_team: departed`) is measured, counted in the pool total, disclosed in its own sentence, and asserted by NEITHER counter — it is never written again, so its age is not a DR failure. The class needs two consecutive certified absences on a census that is non-empty, overlaps the pool and whose R2 read succeeded, so a read that FAILS certification — unconfirmed, degraded, empty, foreign, or a truncation the certification DETECTS (the page raises) — CREATES no departure, and every prefix this poll can see keeps its asserted label (fail open); a departure **already** certified is CARRIED through such a read — it is a control-plane fact, and an unreadable read cannot revoke it — and it is still excluded; the log line then says `CARRIED`, not `CONFIRMED`. ⛔ The carry is NOT unconditional: a CERTIFIED census that NAMES the org revokes it, even on a degraded R2 poll, so a returning org re-asserts on the first poll that reads and certifies the census. ⚠️ `truncated` needs care because it is TWO cases and only one is fail-open: (a) a truncation the certification **DETECTS** — a page the store itself counts as short — RAISES, so the census is unconfirmed and creates nothing (the shipped census, `enumerate_orgs` → `_certified_org_rows` → `query_all`, paginates past `max_rows` and refuses a short walk, so it cannot even reach this case); (b) an **UNDETECTABLE** short read, which exists only on the two tiers #14984 documents as residuals (a store stating no total; a pre-#5388 host with neither seam) — that one certifies, and it must recur on TWO CONSECUTIVE polls before it creates the class, i.e. before it can stop a prefix being asserted. ⚠️ That classification does NOT erase the archives: #15104 Decision 1(A) (destructive, owner-gated) is still owed, and `ENUM_DELTA` remains the mass-deletion alarm this leg's red no longer provides for a departed fleet. **Also (#10234): a team's newest-archive timestamp could not be parsed — the pool AGE is then UNMEASURABLE, which contributes no counted tenant and no age of its own (in a mixed pool the incident still names and ages the stale ones, and both causes appear in its title and body).** | Confirm backups are running (`/status` → `last_sweep`) and check R2 connectivity + the access key's `ListObjects` permission. **Auto-resolves** (driver-side `resolve_global`) on a **DR-covered-population** measured-fresh reading — every listing answered, no team **in the DR-covered set** stale or archive-less (an out-of-scope stale prefix is measured but neither blocks the clear nor earns the recovery window) — held for the declared recovery window (`BACKUP_POOL_RESOLVE_STREAK`, default **2**; #3146 generalized the per-kind window). A SINGLE fresh reading never clears it (the pool reading can flap at the freshness boundary, so the clear is a recovery threshold, not a reading), and an **unmeasurable** pool neither clears it nor earns credit toward the threshold. Per-tenant `STALE` issues are closed by the **watcher**, per org. Both can be open at once **by design**: the pooled incident is the driver's app-independent record of the pool, the per-tenant `STALE` is the watcher's per-org trackable one. A legacy per-tenant `[DR] STALE` opened by the driver before this change is NOT adopted by the pooled kind (different kind, different title) and simply stays until the watcher's per-org recovery closes it. For the unparseable cause, the remedy is the corrupt/unexpected `LastModified` value, not a stale-archive investigation. |
| NEVER_BACKED_UP | an ELIGIBLE active graph exists with no archive yet (custom-graph incidents carry `team:graph`); orgs the sweep does not target (`tier=='free'` or `backup_enabled=false`) are `not_eligible` and open nothing when eligibility is CONFIRMED (an unconfirmed read fails open and is flagged `eligible_degraded`) — #3658 | Confirm graph is new/empty; if old, investigate |
| METADATA_LOST | archives exist but the graph's per-graph state object missing | Re-run sweep (state re-created) |
| BACKUP_SET_MISSING | #2374/#9938: **state exists but no default archive does** — two disjoint arms, one kind: (i) **state, no R2 prefix at all** (a state-only org: it is NOT outside `per_team` — while it stays in the census it reads `never` there, which is the double-file tracked in #14769 — the arms are disjoint because arm (ii) needs the org in `r2_orgs` and arm (i) needs it absent); (ii) **state + a live R2 prefix + no `manifest.json`** — `per_team` carries the class `backup_set_missing` for it since #9938, which replaced the old `stale` (an age claim about an archive nobody measured an age for) and now files the kind that NAMES the condition. Arm (ii)'s payload carries `subject`, `newest_default_archive: null` and a `measurement` that puts the **in-flight backup** first (`create_backup` uploads `dump.enc` before `manifest.json`, #5062, so a routine dump is manifest-less for its duration — do NOT read this as loss before re-checking), then the bulk-delete/prune and unparseable-timestamp causes, and states that R2 connectivity is not the suspect; arm (i) keeps the plain artifact it always filed (no payload, so the title shape is unchanged). Both arms OPEN only on a CONFIRMED archive read (an absent prefix inferred from a degraded poll is not a measurement) | Investigate R2; restore from a retained archive if possible. **Auto-resolves** (watcher, per org, held for the recovery window like every DR kind) when the archive SET comes back — a default-graph manifest MEASURED under the org's prefix (the class becomes `ok`/`stale`/`stamp_missing`) — or when the org's class becomes `not_eligible` (it left the DR surface: closes and opens **nothing**; on a DEGRADED poll this and `departed` are the closers, both being control-plane facts rather than R2 measurements) **or becomes `departed`** (#15104) — or when the team STATE disappears (an arm-(ii) org, or an arm-(i) org still in the census, is then classed `never` and NEVER_BACKED_UP is what is filed, not arm (i), which requires state PRESENT; an arm-(i) org ALREADY outside the census has no `per_team` key at all, so nothing is filed and the cross-poll diff resolves the incident — but that diff is an IN-PROCESS register, so it closes only a subject THIS process saw on a previous confirmed poll: after a watcher restart the subject is tracked nowhere and the incident needs a manual close (§"How incidents CLOSE"). ⛔ **NOT a closer, despite the `per_team` census:** an org leaving the CENSUS while it remains **eligible** and its state lingers — `compute_status` re-lists every ELIGIBLE state-only org from `state_orgs` regardless of census membership, and arm (ii) becomes arm (i) once its prefix goes — so such an incident stays open and needs a manual close (pinned by `test_watcher_census_shrink_does_not_falsely_resolve_backup_set_missing`). Leaving the **eligible** set is the exception that DOES close it, by one of two mechanisms, and WHICH one depends on where the org went: a subject the CENSUS still names but the eligible set does not reads `not_eligible` and is resolved by that arm; a subject with NO control-plane row whose R2 prefix survives reads **`departed`** (#15104) and is resolved by the new `departed` arm — an R2-only id under a CERTIFIED census no longer falls into `not_eligible` (that label would send a triager to the tier filter for a deleted org). Both ARE `per_team` keys — `compute_status` walks the UNION of the census and the R2 listing — which is why such a subject is deliberately excluded from the cross-poll diff — while a subject absent from BOTH surfaces (arm (i): state present, no prefix, gone from the census) has no `per_team` key at all and is the one the cross-poll diff resolves (pinned by `test_a_state_only_org_that_leaves_the_ELIGIBLE_set_closes_its_backup_set_missing`) — and only while the eligibility gate is **ON**: with the gate OFF the state-only loop re-lists that org into this kind's census, so the diff cannot see it and the incident needs a manual close |
| DRIVER_DOWN | driver heartbeat stale (> 4h) — workflow disabled/dead | Re-enable the workflow; GH 60-day auto-disable |
| R2_DOWN | #3147: R2 is **UNREACHABLE** — no probe reaches the substrate. The driver files it when its own `head-bucket` preflight fails. Filed by BOTH surfaces: the driver's preflight AND the watcher's R2 read — the watcher files it only when its own read **and** a bucket-level HEAD both fail, so a listing permission fault at the watcher is filed at the listing tier instead (#8422; see §"The two R2 tiers (#3147)") | Check R2 reachability (network/endpoint/billing) and the R2 credentials. **Auto-resolves** on the WATCHER's own evidence: its next R2 probe reaches the substrate. The driver deliberately CANNOT clear it (`resolve_global` refuses a watcher-owned kind) — its passing preflight is not the watcher's evidence |
| R2_UNLISTABLE | #3147: R2 **answers** (a probe reaches it) but the pool cannot be **listed** — the driver's `R2_LIST_OK=0` class (typically the access key lacks `ListObjects`), or a non-null `/status.storage_error`; **and** the watcher when its own read fails while a bucket-level HEAD **answers** (#8422). The unlistable half of the old single `R2_DOWN` key | Check the R2 access key's `ListObjects` permission (`head-bucket` succeeds while `list-objects-v2` fails), the bucket policy, and — for a `storage_error` filing — the app-side storage. **Auto-resolves** on the DRIVER's whole-pool measurement: preflight OK + `storage_error` clear + `R2_LIST_OK=1`. The watcher deliberately cannot clear it (its probe measures reachability, not the pool) |
| ALERTER_DOWN | #3412: the app's own alert path is **deaf** — a filing was DEFERRED inside the app's published window. There are TWO deferral arms — the search and the refused CREATE — and NEITHER `last_error` nor its status identifies which one fired: both raise the same `GithubApiError`, so read the app's ERROR line for the failing call. `AlertStore._become_filer` refuses to file when its GitHub **search** fails (#3029 fail-closed — a failed search is not "no incident") **and** when the CREATE is refused (search fine, every write 403s — `search` / `issues: write` / `Contents: write` are separately granted, #10930), so every app-side incident is silent until it recovers. Read `/status.alert_deferred`: `count`/`last_at`/`kinds` are since process start, `age_s` is the measurement, `window_s` the app's own "still degraded" window (3 × the RUNNING `BACKUP_WATCHER_POLL_SECONDS`, default 30 min; `alert_store.ALERT_DEFERRED_WINDOW_S` is the fallback when the config cannot be read), `uptime_s` is how long the reporting process has been up, `last_error` is the EXCEPTION TYPE name (never its text) and `last_error_status` is the HTTP status as an **INT** | **This is the alert channel, not the pipeline**: the watcher and driver heartbeats stay healthy while the app cannot file anything, so a backup failure will not page. Triage by `last_error_status`, NOT by `last_error` — the type name CANNOT do this job, because `github_issue._request` wraps every HTTP and transport failure into the one `GithubApiError` (measured: 401, 403, 429, 500 and a transport fault all publish it). `401` → `DR_ISSUES_PAT` expired or was revoked: re-mint it (this also stops closing). `403` → ambiguous BY GITHUB'S DESIGN: the search API's ~30 req/min budget exhausting under an incident burst (a filing storm is already in progress — look for the REAL incident the app is failing to report) OR a token that lost one of its separately-granted scopes (`search`, `issues: write`, `Contents: write`); check for the burst before re-minting. `429` → the quota. `0` → transport: the API was never reached, so check egress/DNS, not the credential. `last_error_status` absent/null → this fault is not an HTTP one (or the app predates the field): read `last_error` and the app's ERROR line. Nothing is lost — the deferral retries every poll — but nothing is REPORTED either. **Auto-resolves** two ways: on `age_s` beyond the window plus one observation cycle, **or** on a process that has been up longer than that bound having deferred NOTHING (`count: 0`) — the second exists because the counters are per-PROCESS and a deploy that lands while this incident is open would otherwise strand it OPEN for ever; a just-started or crash-looping process (small `uptime_s`) leaves it UNTOUCHED rather than clearing it. If neither ever fires, close it by hand: a stranded open incident makes the NEXT deafness merely adopted, and the adopt path sends no Telegram |
| APP_DOWN | app unreachable from the driver | Fly health; cold-start OOM (#545) |
| WATCHER_DOWN | watcher heartbeat stale (daemon dead) | Check app logs; restart |
| SWEEP_CONFIG_ERROR | `enabled:false` **with** a non-null `config_error` — the sweep flag says "run" but `load_config()` raised (e.g. missing `REGISTRY_STREAM_KEY`). The pre-#2796 driver exited 0 here. Error text is redacted before filing | Fix the Fly secret/config (`§REGISTRY_STREAM_KEY`); the next healthy run self-heals |
| SWEEP_OFF_STALE | `enabled:false`, no config/storage error, and the pool is not **measured fresh**: a `backups/{org_id}/default/` archive older than `BACKUP_DRIVER_DOWN_THRESHOLD_MIN` (240m), a team prefix with no default archive at all, or a failed listing. Both pool conditions are evaluated over the **DR-covered** population (`per_team` ≠ `not_eligible`, #14981): an out-of-scope prefix is measured, and logged only when stale, unparseable or archive-less, never counted, and a prefix whose org has no control-plane row (`per_team: departed`, #15104) is treated the same way — so a pause over a pool of departed orgs is silent by design **as long as the census still overlaps the pool**. A pool with NO overlap (every prefix departed) is the named residual in the #15104 section, and ⚠️ it is **not** uniformly red: on a COLD process (no labels published) no departure is declared and the pool reads stale, so that red is real; on a WARM process that certified the cohort earlier the carry keeps it `departed`, so the pause can read measured-fresh and this kind is NOT emitted. That is the documented direction — a non-comparable read does not revoke a control-plane fact — and it is why `ENUM_DELTA` remains the mass-deletion alarm | Re-enable backups or declare a bounded pause; investigate why the flag is off. If a listing failed, check the R2 access key's `ListObjects` permission. ⚠️ Do not read a silent all-departed pause as proof the pool was healthy: check `watcher.departed_carried` on `/status` and confirm `ENUM_DELTA` is intact before trusting the green |
| SWEEP_NO_COVERAGE | `enabled:true` but the sweep backed up 0 teams (the #2823 empty-enumeration class: `no_teams`/`no_work`/`no_eligible_teams`/`enum_failed`/`error`), **or** the R2 pool could not be measured, **or** `/status` was unclassifiable, **or** a held sweep lock outlived `BACKUP_DRIVER_DOWN_THRESHOLD_MIN` (or cannot be verified — unless the pool is measured empty, where an absent stamp stays silent, the same envelope as below); a held lock whose `last_sweep_at` is future-dated by more than the 300 s clock-skew grace files it too (corruption on that arm, independent of the pool), **or** the sweep call failed in transport (`transport_error` — a non-0/non-28 curl exit: the request broke, not the budget), **or** the driver got no report (`driver_timeout` rc 28 / `empty_response`) **and** the last COMPLETED sweep is older than `BACKUP_DRIVER_DOWN_THRESHOLD_MIN` or there is no usable `last_sweep_at` at all (**unless** the R2 pool is measured empty — the chronic pre-beta envelope, where an absent stamp stays silent; #10234 — a bare budget timeout is NOT this kind, and a future-dated stamp is corruption that reds regardless of the pool), **or** the sweep's answer carried no readable status — a non-object body (`null`/`[]`/scalar/HTML), `{}`, or `.status` absent/null/blank/non-string — where the incident states the coverage is UNMEASURED rather than zero (#12264) | Inspect `last_sweep` on `/status`; the sweep enumerates 0 teams → #2823 / #2340 control-plane resolution. **Auto-resolves** on the next run whose pool is measured fresh and whose sweep backed up ≥1 team. A `driver_timeout`/`empty_response` alone never resolves or files it — only completion evidence moves it |
| PURGE_FAILED | the hourly trash-purge ride-along did not complete (#4612): the purge leg did not answer **200 `status:ok`/`already_running`** — a non-2xx code, the driver's own `-m 300` ceiling being hit (`driver_timeout`), a response read without a body (`empty_response`), a request that never reached a response (`transport_error`), or a 200 carrying `status:errors` (per-org/per-graph purge failures). Subject-less. The incident body carries the HTTP code, curl's own exit, the derived shape, and the **redacted** response body | Expired trash is not being erased, or erasure is UNVERIFIED for this run, so tombstones can age past the recovery window. Triage the filed detail; a `driver_timeout` shape or a **504** means the purge may still be RUNNING server-side. A **504** — the failure the reporter observed on 2026-09-22 (#4412; the app-side cause was removed the next day by #4939's `/v1/internal/` exemption, so a 504 now most likely comes from the edge proxy) — is an over-budget answer from a control plane that IS answering, not a general outage, so it is retryable rather than a deadline on erasure. **Auto-resolves** on the next run whose purge answers 200 `status:ok`. `already_running` deliberately does NOT resolve it — it means the leg queued behind a held lock and proves nothing about erasure (#3127) |
| RECONCILE_FAILED | the hourly reconcile ride-along did not complete (#4612): the leg did not complete a 2xx exchange — a non-2xx code, the driver's own `-m 120` ceiling being hit (`driver_timeout`), a response read without a body (`empty_response`), or a request that never reached a response (`transport_error`). Subject-less; body carries the HTTP code, curl's exit, the shape, and the redacted response | Stuck-pending re-provisioning and expired-bootstrap-key revocation are not running. Triage the filed detail; a **504** is a gateway timeout — an over-budget answer, not a general outage. **Auto-resolves** only on a COMPLETED 2xx exchange (curl exit 0 with a body): a 2xx received before a `-m` timeout is still recorded with curl exit 28, and resolving on the code alone would close a live incident on a transport failure |
| RIDE_ALONG_UNVERIFIED | #11154: the purge (erasure) and reconcile (revocation) ride-alongs have been **SKIPPED** for consecutive hourly runs — the sweep reported one of the four skip statuses (`already_running`, `driver_timeout`, `empty_response`, `transport_error`) every run, so neither leg executed. Subject-less; the driver keeps a durable counter at `ops/ride-along-state.json` and files this kind once the streak reaches `RIDE_ALONG_MAX_SKIP_RUNS` (default 6, repo variable, bounded 1–168 with a warning fallback to 6). The filed body names the exact skip count, the streak's first/latest skip, the last confirmed both-legs success run, and the reason (`erasure/revocation ride-alongs skipped`). A single transient skip stays GREEN (#10234); an unreadable/unwritable state object is RED and never treated as zero | Erasure and revocation have silently stopped while the sweep itself still completes (a green sweep run is NOT evidence either ride-along ran). Inspect the sweep duration/`SWEEP_TIMEOUT_S` and the sweep's server-side locks (`already_running`), then confirm both legs execute. **Auto-resolves** only on a run where BOTH legs actually execute and succeed (purge HTTP 200 `status:ok` AND a completed reconcile 2xx), which also resets the skip counter to 0 when the state object is readable and writable; on an unreadable/unwritable state it resolves on that run's own leg evidence without rewriting the counter (and the run is RED for the state failure); a skip or a partial leg failure never clears it |
| NO_ELIGIBLE_TEAMS | team sweep enabled but the control plane enumerated **0 eligible (Builder) teams** (#655) | Almost always a control-plane/dialect problem, not an empty deployment — check `last_sweep.source` and the enumeration source (#2823/#2340). **Auto-resolves** when a conclusive sweep enumerates ≥1 team |
| ENUM_DELTA | the team enumeration **collapsed**: it went `>0 → 0` between runs (#669), or it lost **half or more of its high-water mark** (#8040 — measured against a MONOTONE high-water mark, so this fires on attrition to that level as well as on a one-run loss — the boundary is INCLUSIVE on the collapse side: exactly half fires, and this is deliberately the opposite side from the overall `>50%`/`>0 → 0` node-loss arm) — a wiped enumeration source, a truncated control-plane read (⚠️ since #14984 a page shorter than the store's own stated count is refused as `enum_failed` rather than enumerated, so what still reaches this kind is one of the three documented residuals, NOT noise: a store that states no total, a source with neither certification seam (a rollback to a pre-#5388 host — its `max_rows`-truncated page IS enumerated), or a mid-walk membership omission, which yields a SMALL CERTIFIED count — plus, of course, a store that genuinely holds fewer rows) — see the eligibility residual above for all three, or orgs removed in bulk; i.e. the #2823 silent-degradation class. Only judged at a peak of **`_ENUM_COLLAPSE_MIN_PEAK` (10) or more** orgs: below that one org's tier change is a >50% "collapse" and the per-org `POOL_STALE`/`STALE` coverage is the signal instead. The partial form is measured against `census_peak` in `ops/state.json`, a MONOTONE high-water mark, because `last_team_count` is rewritten every run: an edge test against it would fire once and reset itself. Measured shape (the case it exists for): 112 teams at 2026-11-29T20:22Z → 25 at 21:22Z, with **no incident filed** and 87 orgs' graphs silently absent from backup coverage for days (#8040) | **Investigate before trusting any green run**: the same small number that makes the sweep look idle is the incident. Check the control-plane read (row cap / dialect / `enumerate_eligible_orgs` filter) and whether orgs were deleted on purpose. **To accept a deliberately smaller population**, set `TORTOISE_SUPPRESS_ENUM_DELTA=1` for ONE sweep run: that run files nothing and **re-baselines `census_peak` to the smaller size** — for the zero form too (a 0-org run is the #669 flip window's normal shape, and its state write otherwise PRESERVES the old watermark) — so the guard does not re-fire once the flag is unset. ⛔ Do not leave it set — while set, a real wipe is suppressed and the `>0 → 0` arm is blinded too (it is the #669 flip-window lever). **Auto-resolves** after **two consecutive** conclusive runs whose enumeration is **more than half** the high-water mark — the same `DR_RECOVERY_STREAK` window every other threshold-driven DR kind uses, because this reading hovers at its boundary (112 peak, a run at 50 fires, a run at 57 emits nothing: one reading must not clear an incident with 55 of 112 orgs still gone). The **zero form resolves by the same rule**, not by "enumerates ≥1 team": a zero-form incident at peak 112 followed by a run at 30 orgs still fires and re-emits. The collapse form re-emits on every run with a NON-EMPTY population still at or below half until then, by design; an enumeration that stays at **0** is owned by the `>0 → 0` arm, which is still EDGE-triggered on `last_team_count`, so an incident manually closed during a sustained total wipe does not re-fire (at 0 orgs the run is not conclusive, so it cannot resolve one either). ⚠️ A **population-definition change is not a collapse**: `census_peak` is stamped with the **population definition** that produced it (`census_peak_source`: the control-plane DIALECT plus the enumerator AND its predicate, e.g. `registry:enumerate_eligible_orgs[tier!=free AND backup_enabled]` — a dialect flip that enumerates a subset is the same hazard as a filter toggle, the #2823 class — selected by `BACKUP_TEAM_SWEEP_ENABLED`), and a run whose definition differs **re-seeds** the watermark instead of comparing across the two — enabling the Builder filter on an all-orgs fleet would otherwise read as a 75% collapse on the first run after the toggle. ⚠️ **Third residual (fails toward ALERTING, never silence):** on a state file with **no** stamp — every pre-#8040 deployment, i.e. the deploy day, and an unstamped rollback — the peak can come from `last_team_count`, which an EARLIER run wrote under whatever definition it used, and the current run stamps it with its own. A definition change in that same window pages one **false** collapse whose `previous` is a foreign-definition count; it does **not** re-seed itself away: that run persists `max(peak, current)` — still the FOREIGN peak — stamped with its own definition, so the next run sees a matching stamp, skips the re-seed and fires again, i.e. the false collapse is **level-triggered against the foreign peak and re-emits on every run** until the population is more than half of it or an operator accepts the smaller one with `TORTOISE_SUPPRESS_ENUM_DELTA=1`. It never HIDES a real collapse (the direction is toward alerting). ⚠️ **Residual:** the stamp is a literal beside the predicate, so editing the FILTER without editing the literal leaves the old stamp in place and the change reads as a collapse (the per-label twin digests instead; here the predicate is two clauses on one line, which a reader can compare directly). ⚠️ **Second residual:** a **pre-#8040 writer** (a rollback, or a mixed fleet during the rollout) drops `census_peak` with no warning and the guard falls back to `last_team_count` — the edge semantics this change replaces — for as long as an old binary writes the object. ⚠️ The collapse form's `previous` is the **high-water mark**, NOT the previous run's count (the zero form's `previous` IS the previous run's count — same key, one kind), so the detail also carries `last_run_count` and a `basis` line naming which baseline `previous` is; read `basis` before quoting a one-run loss |
| GRAPH_NAME_RESOLUTION_FAIL | every enumerated team failed graph-name resolution (`resolution` results) — the control plane died between enumeration and the per-team phase (#669) | Check the control-plane read (`/status` → `last_sweep.source`, `graph_failures`). **Auto-resolves** on the next conclusive run in which at least one team's graph resolved |
| LIVENESS_NO_WORK | driver ran but did nothing (sweep skipped + reconcile empty) | **NOT EMITTED — superseded, not wired.** The enabled-but-0-teams case is SWEEP_NO_COVERAGE (#2796); this kind was never emitted by any surface. See "Kinds with no writer" below (tracked by #3033) |
| SIZE_GUARD_ABORT | Graph staging ran short of temporary disk space or exceeded the configured uncompressed JSON budget. No archive was published. | Check the incident reason and free space on the temporary filesystem. Allow room for the SQLite edge index, gzip file and encrypted copy, plus 64 MiB of headroom. `BACKUP_SIZE_GUARD_MAX_BYTES=0` uses disk capacity alone. A positive value also limits JSON bytes. Retry and verify a healthy archive. Closes via **re-baseline** (or a manual close) |
| DATA_LOSS_CANDIDATE | a **node-count drop against the org's prior persisted count**, on EITHER of two triggers — the detail says which. (a) The empty-content transition guard: overall `>50%`, or `>0 → 0` (steady-0 is a signal, not an incident). (b) The #661 **per-label drift guard**, which fires on a label whose previous count is **below `REGISTRY_LABEL_FLOOR` (default 10) on ANY drop**, and at or above that floor on a drop `>= REGISTRY_LABEL_DRIFT_PCT` (default 40%). ⚠️ **The two triggers disagree on magnitude, and they do not even carry the same fields — so identify the trigger from the detail before reading any number.** Only the label trigger (b) carries `overall_drop_pct` **and** `label_breaches`; the overall triggers (a) carry `drop_pct` and **no `label_breaches` key at all**. When the detail **has** `label_breaches`, read **that**, never a small `overall_drop_pct` alone: a 6.2% headline carrying a `floor=10 (any drop)` breach **IS this kind** — dismissing it on the `>50%` headline reads a real small-label wipe as a non-incident, which is how #4132–#4135 sat open, untriaged, from 2026-09-19 to the row's correction on 2026-10-14. On fire a non-empty just-uploaded archive is **pin-and-quarantined** (moved/verified into `quarantine/{backup_id}/…`, removed from `backups/`, and its `backup_id` reported in the incident detail and sweep result as `quarantined_backup_id`) while the prior healthy baseline archive is pinned in `ops/teams/{team}/graphs/{graph_id}/pins.json`; an empty (`node_count == 0`) archive is still deleted, and `state.json` is not written, so this incident is the only trace  ✅ **An audited onboarding repair is ATTRIBUTED, not fired** (#8660): a drop on the `OnboardingStep` label that the graph's **completed #3912 repairs** account for — an `OnboardingState` node with `decide_completed_removed_at` set **AND** its `decide-completed` step node **gone** (a write-ahead stamp whose node is still present removed nothing and does not count), for **at most one pruned node per repair that COMPLETED since the baseline** — is reported as **explained** instead: **no incident is filed**, the just-uploaded archive is **kept**, and the baseline **advances** (recording `completed_repairs`, the count window's reference), so the repair cannot re-fire on the next sweep. This is an ATTRIBUTION, **not** a label skip-list: a drop **larger** than the repairs that landed since the baseline still fires, and a mixed fire names the attributed part under `label_breaches_explained`, and — since #12136 — the pre-#8595 bookkeeping entries it carried past under `label_breaches_structural` (additive attribution in both fields; the FIRING set is always `label_breaches`). ⛔ **The window is a COUNT delta, NOT a timestamp:** a stamp is write-ahead of the delete, so stamping at T2, crashing, and pruning at T4 (no re-stamp) after a T3 baseline would defeat a T2-newer-than-T3 window and re-fire forever — the #8660 failure. `completed_repairs` closes the window as soon as a sweep records it, so an already-repaired org gets **no** free pass for a later loss (one node per sweep fires). On a baseline written **before** that field existed the window falls back to the repair's own stamp time against the baseline's `updated_at` (a repair that completed before the baseline is not counted; an unusable `updated_at` closes the window), and the field is recorded on an **accepted** run whose count is KNOWN — read successfully, or carried forward from the prior baseline when the read failed (never a fabricated `0`). ⚠️ A **fire does not advance the baseline**, and an accepted run with NO prior count whose read failed leaves the field unrecorded, so a legacy baseline can keep using the stamp fallback past an acceptance; it closes on the first accepted run that records a count — and that fallback shares the timestamp window's blind spot: a repair whose stamp PREDATES the baseline and whose prune lands later is not counted, so that drop fires (re-baseline to record the count and close it). ⚠️ **Documented residual:** within the ONE sweep that absorbs a repair's drop the baseline is a per-label census, not node identities, so a coincident loss of a **different** `OnboardingStep` node is not separately visible; closing that needs per-step identities in the baseline. | **Manual close only** — verify the drop is real churn (supersede / consolidation / retention) or genuine loss, then **re-baseline** `POST /v1/internal/backups/re-baseline {org_id}` (+ optional `graph_id`, default `"default"`) for a false positive, or **restore** for a real one. ⚠️ **Repetition proves nothing about churn vs. loss:** a fire does not advance the persisted baseline (no `state.json` write), so an unresolved drop re-fires with the same numbers every run until the baseline moves (a **re-baseline**) or the counts recover. Take the churn-vs-loss verdict from the data — supersede / consolidation / retention, or the restore-time diff — and treat a re-fire **after** a re-baseline as a fresh drop, not a stale incident. ✅ **The label-wide bookkeeping labels are MIGRATED, not fired** (#12136): a breach whose label is in `_EXPORT_SKIP_LABELS` (`EpMeta` / `GraphEventMeta` / `TeamMeta`) is **structural** — the counting predicate excludes any node carrying it, so the census can never contain one and `n → 0` for it is an artefact of a pre-#8595 baseline. ⚠️ **That proof has a premise an operator must know** (#12136 review round 5): the predicate proves the label is not counted **now**; concluding the baseline **predates #8595** also requires `_EXPORT_SKIP_LABELS` to have been unchanged since — true of every baseline that exists today (`{GraphEventMeta, TeamMeta}` from #302, `EpMeta` from #1625, all long before #8595), but **not guaranteed forever**: a *future* addition to the skip set is invisible to an **unstamped** baseline (no `label_counts_provenance` ⇒ no definition change is detectable), so a real drop on the newly-skipped label would be **migrated** (archive kept, baseline advanced) instead of fired. A **stamped** baseline is protected by `label_drift_provenance_changed`; an unstamped one is not, and the unstamped population **includes, and is not limited to,** the currently-firing graphs (`empty_skipped` and `status: error` runs also return before the state write, and an unswept graph keeps its baseline) — so **when adding a label to `_EXPORT_SKIP_LABELS`, re-baseline every graph whose baseline predates this field**, not only the firing ones, rather than relying on the migration. When **every** breached label is structural there is nothing left to accuse, so no incident is filed — the archive is **kept** and the baseline **advances** (the drop is reported under `label_drift_structural_migrated`), which ends the hourly delete-and-re-fire for those graphs. ⚠️ The migration is deliberately **NOT** extended to the MIXED label `Meta`: a legacy `Meta: 1` may have been real content (a `calibration_milestone` marker, or a `Meta` with no key — both CONTENT), and the keyed markers the old counter also inflated are unprovable retroactively, so migrating it would advance the baseline past a real loss. ⚠️ **Post-deploy transition — the remaining instances still RECUR until a re-baseline:** a legacy baseline can carry a keyed `Meta` marker (or a mixed-label edge of the same class), so the next sweep reads it as `n → 0` and fires this kind for a label below the floor (pin-and-quarantining that run's archive). ⚠️ **This is NOT a single fire.** Because a fire does not advance the persisted baseline — the sweep returns before the `state.json` write — the same breach re-fires with the same numbers on **every** subsequent sweep, each time pin-and-quarantining that run's fresh archive, until an operator **re-baseline**s. Disposition: verify the drop is churn, then re-baseline; the repetition stops only then. Every accepted baseline now carries `label_counts_provenance` (the census query + its predicate + skip sets + a digest), so a **future** change to the definition is visible instead of reading as an unprovable loss — and a baseline stamped with a *different* definition is **not** accused **by the PER-LABEL trigger**: that sweep keeps the archive, reports `label_drift_provenance_changed`, and re-establishes the baseline under the current definition (one sweep only; a real drop measured against the new baseline fires normally). ⚠️ **The overall `>50%` / `>0 → 0` triggers consult the stamp for DIAGNOSIS only** (#14951): they keep firing across a definition change (that guard is the last line of defence for a total wipe, so there is no reprieve and no auto-accepted baseline — a coincident real wipe cannot be laundered into the baseline), and when the baseline is stamped with a different definition the incident detail (and the sweep response) carries `definition_changed: {baseline, now}`, so an operator can tell a definition-change drop from a real loss without consulting the app log. A matching digest or an unstamped baseline carries no such key. |
| P0_GUARD_FAIL | a dump's manifest did not name the graph it was taken from — objects deleted. ⚠️ **the producer is currently unreachable (#3423): its check compares the manifest against the value it passed in**, so treat an open incident as operator-raised, not sweep-raised | Investigate the sweep. **Auto-resolves** on the next conclusive sweep in which that graph's dump passes the guard (the kind had no resolver before #3030, so it stayed open forever) |
| RESTORE_DRILL_FAILED | the #2317 scheduled monthly drill failed or breached the ≤15-min RTO (subject `global`; detail carries team/archive/duration) | Investigate the drill record (`ops/drills/last.json`); re-drill after fixing the restore path; auto-resolves on the next successful/no-candidates scheduled run |
| ANALYTICS_SINK_DEGRADED | #3820: the `analytics_events` write sink degraded. Subject-less (platform-level). Detail carries counts + a reason code only — `outcome` (`fallback` = the event is on the local JSONL; `dropped` = it reached no sink at all), `reason` (`fallback_dir_unavailable`/`fallback_append_failed`/`supabase_env_incomplete`), and `fallback`/`dropped`/`supabase`/`unconfigured` counts. Filed on the first `dropped`, or once the degraded streak reaches 3 consecutive writes; resolved by the next 2xx write (after a restart the FIRST 2xx write of the new process resolves the pre-restart incident — the resolve is probed once per process, not gated on the process-local latch). **Not gated on `BACKUP_SWEEP_ENABLED`** (D5a) — it files on a backups-disabled deployment too, and needs only the alert credentials (`DR_ISSUES_PAT` + `GH_REPO` + the R2 dedup seam); with no PAT the counter + WARNING are the residual. **D5b's absence half is IMPLEMENTED (#3944)** — a sink that silently STOPS emitting now files this same kind. The app writes a fixed-cadence CANARY through the real sink path (reserved event `_sink_canary` / org `__sink_canary__`, so canary rows stay out of every per-org analytics read) and publishes a last-**delivered** timestamp plus its own `Period+Grace` threshold (`silent_threshold_s` = 3x the canary period, default 900s) on `GET /v1/internal/backups/status` under `.analytics`. The hourly DR driver reads it and files when the integer second-count of `age_s` exceeds `silent_threshold_s` (the comparison truncates the fraction), or when `age_s` is **ABSENT** (no delivery since boot) and `uptime_s` exceeds the threshold. A **PRESENT but unmeasurable** `age_s` — a shape the app cannot emit, so only a non-compliant `/status` produces it — changes NOTHING: a present age proves a delivery happened, so it is neither stale (no false file) nor measurable (no false resolve) (the PROBE timer is in-process; the ALARM is external, because a check that dies with the process it monitors cannot report that process's death). The heartbeat is a **last-success**, never a last-attempt, stamp, and it travels `/status` — not the sink — so the sink cannot silence its own alarm. The two legs share this kind and the one R2 dedup object (`ops/alerts/ANALYTICS_SINK_DEGRADED/_.json`), so absence and degradation cannot double-file. The driver self-heals on a fresh heartbeat, which is the backstop the app's in-process resolve flag cannot be (it can be CLEAN while an incident is open); the resolve requires a **measured** `age_s`, so a cold start and an unmeasurable/malformed block leave an open incident UNTOUCHED — absence of evidence never closes one, and a crash-looping deploy that never reaches its first write cannot re-resolve it every hour. `unknown`/unmeasurable is NEVER stale: an absent or malformed block (an older app during a rolling deploy) and a deployment with no sink intended (selfhost/dev: neither `SUPABASE_URL` nor a service key) leave the kind untouched. The uptime fallback is reserved for an **absent** age; a present-but-unmeasurable one is not admitted into it, because a delivery demonstrably happened (a negative `age_s` from a pre-clamp revision used to fall through and FILE a false incident on a healthy sink). | Treat as a **sink outage, not a DR outage**: check the Fly secrets `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` and the Supabase project status / RLS on `analytics_events`. After the #3820 review, a `fallback` with reason `supabase_env_incomplete` means exactly ONE of the pair is set — #3677's own shape (a URL with the key resolving to `""`); check for a renamed key. `fallback` events are recoverable from `~/.tortoise/analytics_fallback.jsonl` (an ephemeral Fly rootfs — copy it off the machine before the next deploy/replacement). `dropped` events are gone. Cross-check `tortoise_analytics_events_total{outcome=…}` on `/metrics` **where a scrape exists** — in today's production nothing scrapes it, so the incident is the signal (#3820). **For the #3944 absence leg, read `.analytics` in `/status` first:** `canary_attempts: 0` with `uptime_s` past the threshold means the CANARY never ran (a lost heartbeat task, or a loop that never started) — the instrument is dead, not the sink; a **non-zero** `canary_attempts` with a growing `age_s` means the canary RAN and nothing landed — a saturated/refused telemetry-pool offload (the counter is incremented *before* the emit, so a refused offload lands here, not under zero attempts), a real sink outage, or a half-configured env. If the crash is `configured:false, intended:true`, exactly one credential is set. **Known residual:** a dead canary while real user traffic still delivers keeps the heartbeat fresh and files nothing — deliberate, because gating on `canary_attempts` would flap (the app's next delivered write would immediately resolve it and the driver would re-file hourly); the instrument's own liveness is the class tracked by #4573 (a disabled/never-run *receiver* also silences this alarm, and #4573 remains open for that). |
| UNMETERED_INCREMENT | #3981: a metering increment was **dropped** so it never reached the ledger, and the request was SERVED (no calendar-month fallback; refusing a paying org is what the ruling forbids). Two causes, distinguishable by `error_type`: (a) **the org's metering window was unresolvable** — the original #3981 shape, which ALSO means the pre-spend admission gate had no input and the cohort cap was not evaluated; (b) **#4488/#4489: the `embed` or `retrieval` lane had a non-empty tally and no resolvable org** — the encode (or retrieval) work really happened and there was no row to attribute it to, with NO window involved, so do not go looking for a broken anchor. Subject is the org id, or `_` when the lane has no org context (the MCP/stdio lanes collapse such drops onto ONE subject and one throttle key, by design). Detail is a fixed, message-free vocabulary — `lane` (which swallow site: `write_op`/`object_write_op`/`subject_write_op`/`capture_ledger`/`mcp_write_op`/`ask_ledger`/`embed`/`retrieval`) and `error_type` — because the incident body is durable. **Not gated on `BACKUP_SWEEP_ENABLED`** (D5a); with no `DR_ISSUES_PAT` the ERROR log is the residual. Fires from every unmetered-drop handler, including the three import-guard fallbacks used when `tortoise.metering` itself is unavailable | Read `error_type` FIRST. Cause (a): investigate **why the org's window is unresolvable** — the anchor is half-known, unparseable, naive, inverted, or unreadable (`metering._current_period`); that window is also the pre-spend admission gate's only input, so it means the cohort cap was not evaluated for this org either. Cause (b): the encode (or retrieval) ran without an org on the boundary — a `lane=embed`/`lane=retrieval` incident is an attribution gap to find and bind, not an anchor problem. **The incident says a drop happened; it cannot say how long** (it is create-once and deduped per (kind, org), so a changing count in its body would freeze stale). **Since #4779 the drop is also RECORDED durably** on `metering_unmetered_increments`, keyed `(org_id, lane, drop_class)` — read it to answer how many and since when: `SELECT * FROM public.metering_unmetered_for_org('<org>')` (or `metering.get_unmetered_increments(org_id)`). `increments` = how many were lost, `first_observed_at` = since when, and `last_observed_at` **stops advancing once the org is repaired** — that is how you tell an ongoing fault from a fixed one (the count itself is NEVER reset; it is the evidence). ⚠️ **There is no durable row for the `_` subject.** The record is FK-keyed to `organizations` (a row with no org could never be read alongside anything), so an **org-less** drop — the MCP/stdio lanes above, **and every cause-(b) `embed`/`retrieval` drop of #4488/#4489** — is alert-only: the read returns `[]` for it. `[]` therefore means "this org has no represented drops", never "no org-less drops happened". ⚠️ **Nor is there a row for a drop reported by the three import-guard fallbacks.** When `tortoise.metering` itself cannot be imported, `hosted_api` / `mcp_server` / `ask_lane` call `alert_unmetered_increment` **directly** (`hosted_api._alert_unmetered`, `mcp_server._alert_unmetered`, `ask_lane`) — and the module that WRITES the record is the very one that failed, so no row exists however the subject looks up, org or `_`. For those drops the incident is the only trace. ⚠️ That count is a COUNT, not spend: the pre-spend cap keeps reading only `ask_cost_usd + capture_cost_usd`, so a repaired org still shows its historical drop count while the cap recovers normally. The increment is **not** recoverable from this incident — the ledger reads short for that window. The row class is `window_unresolvable` for BOTH causes (the alert path writes only that class, so a cause-(b) `embed`/`retrieval` drop — which has no window — is still recorded under it); the sibling class `increment_write_unconfirmed` (the increment WRITE **raised** with the window known — a different fix: retry/repair the control plane, not the anchor) is represented on the same surface but does **not** file this incident — it is a WARNING at the writer plus its ledger row. Read the class name literally: a raise does **not** prove the increment was not written (#925's lost-response case — the write may have landed), so its `increments` is an **upper bound** on the loss, not a measured figure. The increment is **not** recoverable from this incident either way — the ledger reads short for that window. **Manual close:** close the GitHub issue **first**, then delete `ops/alerts/UNMETERED_INCREMENT/{org_or_underscore}.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve). Deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue; a surviving object arming the window blocks Telegram (it pushes only on FILED) |
| COHORT_CAP_UNENFORCEABLE | #3981: the pre-spend cohort cap was **not evaluated** because the requesting org's metering window is unresolvable — the org is served un-capped for this window (the accepted trade: a late cap beats refusing a paying org). Distinct kind from `COHORT_COST_CAP` (a cap that FIRED), deliberately not a superstring of it, because the R2-unreachable adoption path resolves by GitHub search on the org suffix. Subject is the org id; detail is `{error_type}` only. **Not gated on `BACKUP_SWEEP_ENABLED`** (D5a) | Confirm the org's anchor is genuinely unusable (same root cause as an `UNMETERED_INCREMENT` for the org — the two fire together when the anchor is broken). Decide whether the org must be capped anyway (fix the anchor, or a manual spend review) — nothing in `tortoise/` resolves this kind, so it is **manual close only**: close the GitHub issue **first**, then delete `ops/alerts/COHORT_CAP_UNENFORCEABLE/{org}.json` |
| EXTRACTION_METER_READ_FAULT | Processing paused because the extraction ledger was unreadable or a capture increment was unconfirmed in this window. `served=false` applies to extraction. Raw sessions can still be stored. | Check the billing window, ledger and drop counter. After confirming a reliable reading, close the GitHub issue first, then delete the matching deduplication object. The subject is a digest. |
| ALLOWANCE_CAP_UNENFORCEABLE | #13102: an **ARMED allowance dimension had no USABLE READING**, so its cap was **not enforced** and the write was **SERVED**. Subject is the org id; detail is a message-free vocabulary — `dimension` (`graph_storage`) and `reason` (`read_error` / `period_error` / `unreported` / `stale` / `missing_figure` / `meter_error` / `non_reading` / `unknown_reason`). The gauge's only production writer is the backup sweep (`BACKUP_SWEEP_ENABLED`, off by default) and its row is keyed by the billing WINDOW, so a tenant is rowless at every boundary and this fires for a population the sweep has not reached. Firing here is the POINT: `#3981` (PROCEED AND ALERT) forbids refusing a paying org over our own bookkeeping state, so the cap is unarmed and the alert is the durable signal. **Not gated on `BACKUP_SWEEP_ENABLED`.** | Read `reason` FIRST, because it names whose fault it is: `read_error` / `period_error` / `meter_error` / `non_reading` = the store or the window failed (fix the plumbing, then check the sweep's own run); `unreported` = a row exists with no `graph_storage_measured_at` (the writer deposited an unageable figure); `stale` = the last reading is past the 24 h bound, i.e. the sweep has stopped for this tenant; `missing_figure` = the row carries an age but a null/NaN/non-numeric figure (a writer deposited a figure that is not a number); `unknown_reason` = the reader grew a state the gate does not know (fail-closed elsewhere, but this dimension is unarmed on it — read `metering.get_graph_storage_reading`). While the incident is open the cap does **not** bind for that org (under-enforcement, `#9559` is the fix: wire the meter so a reading always exists). **Manual close:** close the GitHub issue **first**, then delete `ops/alerts/ALLOWANCE_CAP_UNENFORCEABLE/{org}.json` — that order matches `AlertStore.resolve_incident`; deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue. |
| COHORT_COST_CAP | the pre-spend cohort cap **FIRED** for a capture — the request this lane serves is refused (402), and the refusal itself is the protection; the incident is the durable record. Subject is the org id, and dedup means a repeatedly-tripping cohort opens ONE incident. Formerly gated on the backup sweep (D5a); it now files on a sweep-disabled deployment too, needing only `DR_ISSUES_PAT` + `GH_REPO` + the R2 dedup seam | Confirm the cohort spend figure and that the requesting org is the one overspending (`metering_cohort_spend`), then either lift the cap (`TORTOISE_COHORT_COST_CAP_USD`) or let it ride down. **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/COHORT_COST_CAP/{org}.json`. Nothing in `tortoise/` calls `resolve_incident` for this kind, so an incident left open with its object deleted re-arms as a new issue on the next trip |
| ABUSE_DECISION_FAULT | #4872: a store call on the abuse **enforcement DECISION path** raised, so the evaluation could not complete — the lane is `window_sum`, `clean_window_episode_end`, `latest_flag_at`, or `rule_event_between`. **PLATFORM-SCOPED (subject `_`)**: the cause is a shared substrate fault (PostgREST schema-cache miss `PGRST202`, ACL `42501`, transport), so ONE incident covers every org. Detail is a bounded, message-free vocabulary — `lane`, `error_type`, `rule` (`point_create`/`key_create`), `subject_org` (**the FIRST org to fault — evidence, NOT scope**: the body is written create-once, so later orgs are not recorded), and `fallback` (what the swallow DID: `return_none`/`reflag`/`continuity_true`). TWO lanes push **TOWARD** the escalation — `continuity_true`, and the `clean_window_episode_end` leg (a failed guard read or clear write leaves the flag episode ARMED, so the stale anchor survives and a later over-threshold evaluation still escalates to the review alert); `window_sum`/`reflag` fall away from it. ⚠️ **#5425: the terminal action is an operator REVIEW ALERT, never a suspension** — no lane suspends anyone. The same create-once rule as `subject_org` applies to `lane`/`fallback`: they name the FIRST faulting lane of the incident's life (an R1 `flag_org` failure can own the body while a later lane's failure in the same request is throttled), so the UNTHROTTLED ERROR records are the complete per-lane evidence. The ERROR record carries the resolved `kind` and the `exc_info` stack (the stack at most once per lane per 60s — a shared-substrate outage must not amplify logs); the PostgREST message is the diagnosis. **Not gated on `BACKUP_SWEEP_ENABLED`** (the un-gated `operator_alert` seam, D5a); with no `DR_ISSUES_PAT` the ERROR log is the residual | Identify the failing store call from `lane` and the substrate cause from `error_type`; `subject_org` names only the first org whose evaluation failed. This is OBSERVABILITY: it does not suspend anyone and does not repair the fault. Confirm the substrate fault (PostgREST logs / `pg_get_function_arguments` / a direct `service_role` call), then decide whether the affected orgs' missed enforcement must be applied by hand. The sibling `abuse_suspended`/`abuse_review_needed` filings (`notify.py`) resolve through the same un-gated `_incident_alert_store` seam (#4778), so they too are visible on a sweep-disabled deployment. **Manual close:** close the GitHub issue **first**, then delete `ops/alerts/ABUSE_DECISION_FAULT/_.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve; deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue) |
| ABUSE_ENFORCEMENT_FAULT | #4872: the abuse **enforcement ACTION** could not be applied — after #5425 the only lane is `flag_org` (a stage-1 flag row was not written, while the caller still returns `flag` and still notifies "flagged"). The `suspend_org` lane is **GONE**: the automatic stage-2 suspension was deleted by the owner ruling on #5425, so no lane can emit it and `return_breach` is unreachable. Kept a DIFFERENT kind from `ABUSE_DECISION_FAULT` because the incident body is written create-once: a transient evaluation-read blip must never mask a failed enforcement write. **PLATFORM-SCOPED (subject `_`)** for the same shared-substrate reason. Detail: `lane`, `error_type`, `rule`, `subject_org` (first org to fault, evidence not scope), `fallback` (only `return_flag` remains). `lane`/`fallback` obey the same create-once rule as `subject_org`: they name the FIRST faulting lane for the incident's life, so read the UNTHROTTLED ERROR records for the full per-lane picture. The ERROR record names the resolved `kind` and carries the `exc_info` stack (bounded to one per lane per 60s). **Not gated on `BACKUP_SWEEP_ENABLED`** (D5a); with no `DR_ISSUES_PAT` the ERROR log is the residual | `lane=flag_org` is the #4872 instance: the flag row did not land, so the staging clock never started even though the caller was told `flag`. Failure to WRITE the flag means the episode silently does not begin — the org is not surfaced for review and no alert escalates. Determine WHY from `error_type` + the ERROR record's `exc_info` (the PostgREST message), or by a direct `service_role` call / `pg_get_function_arguments('public.abuse_flag')` / `NOTIFY pgrst, 'reload schema'` then retry. ⛔ **#5425: nothing suspends any more** — an org already flagged past the staging window with continuity satisfied raises `abuse_review_needed` on its next `point_create` evaluation and stays served (no 403/-32006). Re-flag it by hand if the missing row was the only thing keeping it unreviewed. **Manual close:** close the GitHub issue **first**, then delete `ops/alerts/ABUSE_ENFORCEMENT_FAULT/_.json` (close, then delete-to-resolve) |
| abuse_review_needed | #5425: an org is **persistently** over its abuse threshold — the escalation that replaced the deleted automatic suspension. Raised by `AbuseEngine._evaluate` when a stage-1 flag has persisted a full window with continuity evidence, and filed through `notify_abuse` (the engine's own kind, deliberately NOT `abuse_suspended`, so "we chose not to enforce automatically" can never be read as "an operator suspended this"). A **dashboard row** (`abuse_events.event_type=review_needed`) is written best-effort alongside it, and it is that row, not the notification, that makes the escalation durable. Subject is the org id and the rule (`{org_id}:{rule}`, #14407 — the incident body is create-once, so a subject shared between R1 and R2 would let the first rule to fire own the record for the second's whole lifecycle; the #2313 `{org}:{graph}` precedent). The engine takes **NO enforcement action**: the account keeps serving under its tier quota and the per-key request rate. ✅ **Not gated on `BACKUP_SWEEP_ENABLED`** (#4778, D5a) — `notify.notify_abuse` resolves its channel through the un-gated `incident_alert_store()` seam, so an incident object IS created on a sweep-disabled deployment. Before #4778 this filing ran the raw `_backup_config_safe()` chain, which answers `None` with `BACKUP_SWEEP_ENABLED` unset (the default), so **no incident object was created at all** — that was the #4778 defect, and it is FIXED here. The residual is now only the channel's CONSTRUCTION: no `DR_ISSUES_PAT` (no filer), or an unbuildable object store (`R2_*` missing/typoed) — then the Telegram alert is the residual and the dashboard row below is the durable trace. With the channel configured, the GitHub issue is the assignable record, so read it rather than relying on the abuse list alone. ⚠️ That row write is **best-effort** (`_notify` is a declared `DECISION_FAULT_LANES` exclusion, so its failure is debug-only): if it fails **and** no chat channel is configured, the stage-2 marker is lost — the stage-1 `flag` rows in the same list are the backstop, so never treat this row as guaranteed. With no `DR_ISSUES_PAT` the Telegram alert is the residual | Decide, with the volume in hand, whether to raise the ceiling or reach out — the owner ruling on #5425 is "rate-limits, and if they want more they need to speak with us", so the action is a **conversation**, never a suspension. This incident existing but unread means a customer is being watched and has not been spoken to. **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/abuse_review_needed/{org_id}:{rule}.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve). #14407: the engine now does this for you at EPISODE END (`AbuseEngine._end_alert_episode` → `notify.resolve_abuse_episode`, on the clean windows after the episode persisted its `flag_clear` — the close needs `DR_RECOVERY_STREAK` (2) CONSECUTIVE clean observations, so the first clean window is observation 1 and the engine's pending retry (~1h later) is observation 2; a rule hovering at its threshold therefore keeps ONE incident instead of an open/close pair per crossing (#3146)), so a manual close is the FALLBACK for an org that stopped sending traffic before any clean evaluation could end the episode. The notification itself is deduped per EPISODE, not per detection: one 🚨 when the episode opens, at most one reminder per 24h **while the delivery window holds** — the episode-end release re-arms it (wherever that release's gate permits), and so do the kind-agnostic per-outcome releases (a lifted suppression, a filing whose issue-number read-back failed, a failed send), so a flapping rule can page once per crossing — the `ABUSE_FLAG_RAISED` row below carries the full scope, one ✅ when it resolves, and the issue's own comment trail is the recurrence record. TWO paths still need the manual close, and both are deliberate: (a) a **pre-#14407 incident**, whose sentinel sits under the rule-less `ops/alerts/abuse_review_needed/{org_id}.json` spelling and is MIGRATED onto the rule-scoped key by the next detection — an org that recovers without sending another detection keeps that issue OPEN until it is closed by hand (delete the `{org_id}.json` object, not the scoped one); (b) an **operator un-suspend** (`abuse_unsuspend`), which clears the flag without a clean evaluation, so the engine never observes that episode ending and the next clean window reads no flag at all — close the issue by hand. A close that FAILS is retried by the next clean window (`_pending_episode_resolves`), so a transient GitHub/R2 blip does not strand the incident |
| abuse_suspended | #5425: an **operator-initiated** suspension was recorded. The engine no longer suspends automatically (that is what #5425 deleted — see `abuse_review_needed` above), so this kind has NO automatic writer left: it fires only from `notify.notify_abuse("abuse_suspended", …)`, i.e. from an out-of-band operator action or a routine that deliberately uses the old shape (`tests/test_notify.py` pins that it still reaches the ops sink under its OWN kind). Subject is the org id and the rule (`{org_id}:{rule}`, #14407). ⛔ The kind string is a **grandfathered** lowercase spelling — it is an R2 dedup key (`ops/alerts/abuse_suspended/{org_id}:{rule}.json` when the operator action carried a rule, `ops/alerts/abuse_suspended/{org_id}.json` when it did not — `notify._abuse_subject`), so it is NOT renamed to match the SCREAMING_CASE siblings; see "One declaration site" below for the rename policy. Filed through the un-gated `_incident_alert_store` seam (#4778, D5a), so it is visible on a sweep-disabled deployment; with no `DR_ISSUES_PAT` (or an unbuildable object store) the Telegram leg is the residual | Confirm the suspension was intended and that the `suspended_at` read is what the customer sees (the durable flag, not this notification). **Manual close only:** close the GitHub issue **first**, then delete the subject's sentinel — `ops/alerts/abuse_suspended/{org_id}:{rule}.json` when the operator action carried a rule, `ops/alerts/abuse_suspended/{org_id}.json` when it did not (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve); deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue. ⚠️ This kind is deliberately EXCLUDED from the episode-end resolver (`_EPISODE_INCIDENT_KINDS`), so an EPISODE END never re-arms its delivery window: a second operator suspension of the same subject inside 24h is NORMALLY folded — recorded only as a recurrence comment on the open issue — but the kind-agnostic per-outcome releases (a lifted suppression, a filing whose issue-number read-back failed, a FAILED SEND) re-arm it, and so does the ledger's own cap eviction — it drops the soonest-to-expire LIVE keys once the population passes `_MAX_DELIVERY_KEYS` — and then it IS sent (measured: two chat messages inside one window), and a new issue is filed only when the first one is resolved — the delivery window governs the CHAT message, not the filing (a live issue's sentinel answers `DEDUP`, so an expired window files nothing) |
| ABUSE_FLAG_RAISED | #14407: an abuse rule **FLAGGED** the org — the stage-1 rate flag (`abuse_events.event_type=flag`). ⛔ NOT a customer "state change": #14687 moved `EVENT_FLAG` to the CUSTOMER ACTIVITY register because the rate is re-derived and nothing punitive follows it (`abuse.py::ALERT_REGISTER_OF`). ⚠️ That is not a claim that the write is inert: the `flag_org` write IS the stage-1 action `ABUSE_ENFORCEMENT_FAULT` above tracks (its failure keeps the staging clock from starting), and the flag still sets the `flagged_at` marker. The operator side keeps the filed, assignable work item. Filed by `notify.notify_abuse("abuse_flag", …)` through the un-gated `_incident_alert_store` seam (#4778), starting with this change: before it the stage-1 flag was notification-ONLY, which is why the owner could receive an abuse message that no issue, runbook or tracker search could attribute (measured while filing #14407: **0** abuse-titled issues in either tracker, while the alerts kept arriving — the only rule violations on record were #9944). Subject is `{org_id}:{rule}`; the detail carries the rule and the count. **ONE push when the episode OPENS, then at most one reminder per 24h while the delivery window HOLDS** — the window is the LEDGER's, not the episode's: it is re-armed by the EPISODE-END release whenever that release's gate is open — a close that FAILS, or one backing off in a cooldown, leaves `skipped_window` false (unless ANOTHER episode kind answers `SKIPPED_WINDOW` in the SAME CALL: the flag is per CALL, not per kind), so the gate then does not hold and the release runs — and kind-agnostically by a lifted suppression, a filing whose issue-number read-back failed or a FAILED SEND, so a flapping rule can page once per crossing, which is why the emitted reminder says *while the delivery window holds* and never a flat *while the episode stays open*. The scopes and the measured numbers are in the flapping clause below. The opening message is emitted by the store's create-once path with the issue number in it — the STORE's template (`AlertStore._telegram_text`: `🚨 DR alert: ABUSE_FLAG_RAISED (subject) — <context> — issue #N`), because opening is that path's decision and every incident kind shares it. ⚠️ TWO *alert* labels, deliberately (#14407 review cycle 6), plus the close: the opening push wears the DR vocabulary, the 24h REMINDER — the incident arm no store path emits — keeps the abuse-specific `🚨 Tortoise Security: <kind>` header, and the episode END adds a THIRD string, the store's `✅ DR resolved: ABUSE_FLAG_RAISED (subject) — issue #N` close, which contains neither alert label. All three are attributable, but they do NOT share one token: the two store templates spell the INCIDENT kind (`ABUSE_FLAG_RAISED`), while the reminder and the unattributed/digest family spell the EVENT kind (`abuse_flag`) — so a search for a LABEL, or for either spelling alone, misses some of them. Grep case-insensitively for `abuse_flag`, which every one of them carries, or grep both spellings. And the issue number is named only when the incident CARRIES one — the reminder has THREE strings, not two: `issue #N` when the sentinel has a number; `an open incident with no issue number on record` when it has none (a deferred-filing placeholder, or a post-close tombstone); and `whose issue number could not be read just now` only when the read-back ITSELF raised. All three are still attributable — each declares the absence rather than staying silent — and `notify._notify_abuse_incident` keeps `number_known` apart from `issue_number` for exactly that reason. The old per-DETECTION sender is gone; its TEXT survives on the reminder, the unattributed and the digest paths (pinned in `tests/test_14407_alert_delivery.py`); repeat detections inside an open episode file nothing new (the issue's daily (🔁) comment trail is the recurrence record), and the engine closes the incident at EPISODE END (`AbuseEngine._end_alert_episode` → `notify.resolve_abuse_episode`), which re-arms delivery so a NEW episode pages at once. ⚠️ The close needs `DR_RECOVERY_STREAK` (2) CONSECUTIVE clean observations (#3146): the first clean window only counts observation 1, the engine's pending retry (~1h later) counts observation 2, and a re-flag in between resets the count — so a rule hovering at its threshold keeps ONE incident and ONE delivery window instead of an issue open/close pair and a 🚨/✅ pair per crossing. Delivery is NOT re-armed while the window is unsatisfied (the episode has not ended), so the reminder bound stays 24h **where a store's `SKIPPED_WINDOW` gate can hold the release**; in the NO-CHANNEL shape there is no store, the ledger is re-armed on every confirmed episode end, and the bound is per episode (see the flapping clause below) — the 24h ceiling applies there to a CONTINUOUSLY breaching org — and to an episode end the engine cannot observe (an out-of-band `abuse_unsuspend` or manual `flag_clear`), where the still-armed window FOLDS the new episode, exactly as the out-of-band residual below states. An episode cleared **out of band** (the `abuse_unsuspend` SQL function, or a manual `flag_clear`) is not observed by the engine, so its reminder window stays armed and a new episode inside it is folded — the reminder at the window's end still fires and names the open issue, and the `abuse_review_needed` row above names the manual close. ⚠️ With NO incident channel that last clause inverts: there is no issue to name, so the folded episode's reminder fires as `Not attributable: no incident was filed — <reason>` (`_deliver_unattributed`), and there is no incident for a manual close to resolve. Before this change a persistent breach re-paged EVERY engine window — for R1 that is 24 messages/day, which is the shape that made the owner report "out of control": #10576 records ONE org over its point_create threshold for 21 days behind ONE open issue, with the reminders carrying no issue reference at all. Resolving the detection threshold is **never** the fix for the volume: the alert is the signal that enforcement is working (#4872), so the rate is bounded here by the episode and by the delivery ledger, not by loosening a rule. With no `DR_ISSUES_PAT` (or an unbuildable object store) the message is STILL delivered — bounded to one per 24h per subject **and re-armed by a confirmed episode end**, so a continuously breaching org stays at that ceiling while a rule that FLAPS pages once per episode — for an alternating rule that is one message per crossing, i.e. the PRE-#14407 rate (measured: 12 messages in 36 h over 24 alternating evaluations), because this shape's gains are ATTRIBUTION and the continuous-breach rate, not flapping volume, and no claim on this path may describe a flapping rule as bounded to one per 24h — and says `Not attributable: no incident was filed — <reason>`, so a missing tracker can neither mute the class nor make an unattributable message look attributable. | **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/ABUSE_FLAG_RAISED/{org_id}:{rule}.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve); needed only when the org stopped sending traffic before a clean evaluation could end the episode |
| BILLING_NOTIFY_REFUSED | #4456: a Stripe billing notification was **dropped** — the #3498 offload seam REFUSED the submission (since #5324 the notify's OWN dedicated `billing` pool refused it — the bounded `CONTROL_PLANE_BILLING_BACKLOG` (64) was full because both `CONTROL_PLANE_BILLING_WORKERS` (2) slots were wedged on the 15 s Resend/Telegram legs — so the callable never ran; before #5324 the refusal came from the shared `telemetry` pool). The `WebhookEvent` idempotency marker commits **before** the notification, so Stripe's retry sees `is_first=False` and the notification is lost **permanently**: the org is never told its plan changed. Subject is **PLATFORM-SCOPED** (`""`, stored as `_`) by the #4456 plan — one Resend account serves every team AND the single shared `billing` notify lane makes the refusal cross-tenant, so a per-org key would file N issues for one outage; the affected org travels in the detail, a fixed, message-free vocabulary — `op` (`billing_notify`), `event_type` (the Stripe event type), `org_id`. **Not gated on `BACKUP_SWEEP_ENABLED`** (D5a); with no `DR_ISSUES_PAT` (or an unbuildable object store) the site's rate-limited **ERROR** line is the residual | The dropped notification is **not recoverable from this incident**. Confirm the org's current tier, then re-fire it manually (`notify_billing_event(kind, {org_id, tier}, …)`); and investigate why the seam refused — the `tortoise-billing-notify` lane (`CONTROL_PLANE_BILLING_WORKER_NAME`) refused itself: both `CONTROL_PLANE_BILLING_WORKERS` (2) slots wedged on the 15 s Resend/Telegram legs with `CONTROL_PLANE_BILLING_BACKLOG` (64) queued. The shared `telemetry` pool (`CONTROL_PLANE_TELEMETRY_WORKERS`) no longer drives this refusal. **Manual close:** close the GitHub issue **first**, then delete `ops/alerts/BILLING_NOTIFY_REFUSED/_.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve). Deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue |
| BILLING_SEND_FAILED | #3631: a billing notification's **email leg failed** — the Resend send was refused or raised (`notify.notify_billing_event` → `_file_incident_once_a_day`). Distinct from `BILLING_NOTIFY_REFUSED`: that kind is the offload seam refusing to SUBMIT the notify (the event is already claimed, so the notification is lost permanently), while this one is the send itself failing after the submission was accepted. Subject is platform-scoped (`""`, stored as `_`) — ONE Resend account serves every team, so a per-org key would file N issues for ONE outage; the affected org travels in the detail (`org_id`, `event_type`, `reason`). ⚠️ It is filed **at most once per `(kind, org)` per UTC day per process** (the budget-skip branch is informational and the Resend budget stays spent for the rest of the day), so the incident is not a per-send record. With no `DR_ISSUES_PAT` the caller's own WARNING is the residual | Treat as a **transactional-email outage, not a billing outage**: the Stripe state change itself landed. Check `RESEND_API_KEY` / the shared send budget (`email_notify` slot accounting, #3631) and the Resend account status, then re-send the notification by hand if the customer must be told. **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/BILLING_SEND_FAILED/_.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve); deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue. Added as a triage row by #4780 — the kind was emitted with no runbook row, so an operator held an incident with no documented recovery |
| INVITE_SEND_FAILED | #3631: a transactional **invite** email could not be delivered — the invite send leg exhausted its retries (`email_notify.send_invite_email` → `file_incident`). The invite is the ONLY automated token-delivery path (the dashboard discards the token), so a provider failure means the invitee never receives a way in; before this kind existed that was visible only in a log line. Subject is platform-scoped (`""`, stored as `_`) for the same reason as the billing leg — the Resend account is shared across teams, so keying by team would file one issue per affected team for a SINGLE outage. Detail carries `invitation_id` and the redacted error. With no `DR_ISSUES_PAT` the WARNING line is the residual | Confirm the Resend account/budget (see `BILLING_SEND_FAILED` above) and then **re-invite** the affected invitation id — the token in the failed send is not recoverable from this incident, and the dashboard does not hold it. **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/INVITE_SEND_FAILED/_.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve); deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue. Added as a triage row by #4780 — the kind was emitted with no runbook row |
| RECORD_WRITES_LOST | #15094 item 3: an armed record write was counted **`lost`** — no journal line exists (the host is cut over since #14002), so nothing can replay it. Filed from the SINGLE counter writer (`monitoring.record_record_write_failure`) on the first `lost` write through the un-gated `operator_alert` seam (D5a), since a `/health` counter is per-process and resets on restart — the alarm is the event, not a fold over the cumulative counter. Subject-less (platform-scoped, stored as `_`): the record store is shared, so one incident covers the deployment and a burst cannot fan out per tenant. Detail is a bounded, message-free vocabulary — `reason` (the refusal token, e.g. `write_failed`) and `cause` (`ClassName[/SQLSTATE]`, e.g. `AdminShutdown/57P01`) only; never a tenant, graph, row value or exception text. Throttled by `operator_alert`'s window and deduped across process restarts by the R2 create-once sentinel, so a restarted process adopts the open incident instead of re-filing or hiding it. With no `DR_ISSUES_PAT` (or an unbuildable object store) the site's WARNING line (which carries the exception text and record identity, not the bounded detail) and `/health.record_write_failures_durability.lost` are the residual. | Confirm the failure class from `cause` and the record's own `/health.degraded_durability` / `record_write_failures_durability.lost` counters, then fix the cause: a driver/SQLSTATE here is the record store refusing writes (`write_failed`), while `plan_refused`/`malformed_dsn`/`no_tenant` name a producer or arming fix. Rows counted `lost` are gone — re-emit them from the producer once the cause is fixed; a replay heals only `lagging`. **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/RECORD_WRITES_LOST/_.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve). Nothing in `tortoise/` auto-resolves it: `lost` is a cumulative per-process counter, and a healthy sibling process's writes do not prove the shared record recovered. |
| PROVIDER_BILLING_EXHAUSTED | #3873: a serving model lane's provider refused on its **OWN budget/limit** — HTTP 402, or an OpenRouter 403 carrying a key-limit body signature (`model_adapters.is_billing_exhausted`). This is the POST-HOC record of the beta's aggregate spend bound (the provider credit balance) being reached. **Filed from BOTH wrappers since #16025:** `RotatingModel` (which needs >= 3 configured providers) AND `RoutingModel` — the latter is what hosted production actually runs (2 keys), so before #16025 the record was unreachable on the one deployment it was written for (0 incidents ever filed). `RoutingModel` files it from `_call`, once per failing call site, and since #16050 it fails over on the FULL billing class (bare 402 AND key-limit 403) — ⛔ **OVERRIDES #1987/#1509/#4960** (owner ruling 2026-12-12): OpenRouter is the automatic backup when DeepSeek answers HTTP 402, because raising a dead primary while a funded backup sits configured is an outage. **It carries NO threshold** — the trigger is the provider's own refusal, an observed event, never a policy line, and the trip is **advisory only** (it never refuses a request; the refusal already happened). Subject is the **serving leg's provider slug** (`deepseek-direct`/`openrouter`/`venice`), not the platform sentinel and not an org: the alert names the leg that ACTUALLY refused (a hop can reach a leg that was not the configured primary), and per-leg dedup keeps a second lane's exhaustion visible instead of swallowing it under the first's open incident. Detail is a fixed, message-free vocabulary — `provider`, `error_type`, `status`, `has_alternative` (`true` = the call continued on ANOTHER lane — the rotation path, or `RoutingModel`'s billing failover (402 or key-limit 403); `false` = the refusal was raised, i.e. the cliff for that call. ⚠️ `true` does **not** mean the call ultimately succeeded — every other lane can still refuse, which is the all-lanes-down shape). Filed through the un-gated `operator_alert` seam (D5a) — **and, since #16025, over a SECOND independent leg: a priority Resend email to `BILLING_NOTIFY_TO`** (one per leg per UTC day, subject `[tortoise] provider billing exhausted (<leg>)`, message-free body). That leg fires even when `DR_ISSUES_PAT` is absent and `alert_store()` returns `None` — the self-hosted default — because the channel an operator reads outside the product must not depend on the product's incident plumbing. It takes its Resend budget slot through `email_notify.reserve_priority_send_slot`, which bypasses the 100/day invite caps (a bulk invite must not suppress an outage page) but still obeys a `RESEND_SEND_BUDGET_DAILY=0` / `..._MONTHLY=0` kill switch | Confirm the provider's balance and top up — see **Cohort spend cap ↔ provider credit balance** above; the monitor described there should already have paged you at the warning tier. This incident records that the cliff ARRIVED; it is not a warning ahead of it, and nothing here sets the cap. **Manual close only:** close the GitHub issue **first**, then delete `ops/alerts/PROVIDER_BILLING_EXHAUSTED/{provider}.json` (that order matches `AlertStore.resolve_incident` — close, then delete-to-resolve); deleting the object first leaves the issue open and re-arms a recurrence as a SECOND issue. The email leg's own latch is in-process and needs no cleanup: it is keyed `(leg, UTC day)` |

### One declaration site, and why a kind string is never renamed (#4780)

The vocabulary above is **declared once**, in `tortoise/incident_kinds.py`
(one `KIND_*` constant + one `KindSpec` entry per kind). This table is pinned to
it in **both directions** by `tests/test_incident_kinds.py`: a row with no
declaration and a declaration with no row both fail the suite. The same test
scans the emitters and refuses a bare kind literal outside the registry, so
"three edit sites per kind, kept in step by hand" (a constant, a row, a tuple in
a test) is no longer the shape of a new kind.

**Resolution authority** (`KIND_OWNERS`, mirrored by the driver's `kind_owner()`)
is a field of each declaration (`KindSpec.owner`), not a second hand-maintained
map.

> **OVERRIDES:** the usual practice of renaming a constant to match a naming
> convention when the value is a storage key. A kind string IS the durable R2
> dedup key (`ops/alerts/{KIND}/{subject}.json`, create-once / delete-to-resolve)
> and the `[DR] {KIND}` token the R2-unreachable adoption search matches on, so
> the convention loses to the key: the two lowercase spellings
> (`abuse_review_needed`, `abuse_suspended`) are **grandfathered**, and a
> SCREAMING_CASE kind added from #4780 onward is the only thing the registry will
> accept. Renaming a kind is a **data migration**, not a refactor, and the
> playbook is in the `tortoise/incident_kinds.py` module docstring — skipping it
> (a) orphans the dedup object, so the stale object keeps arming the long attempt
> window while Telegram (which pushes only on FILED) never fires again, and
> (b) makes a recurrence file a **second** issue, because the adoption search
> matches the old title.

### Diagnostic blocks on `/status` — read-only, NOT incident kinds

Blocks on `GET /v1/internal/backups/status` exist so that in-process counters
have a reader in production. **None of them is an incident kind** and the
driver's classifier must not start treating one as a kind in its own right: a
non-zero count is a signal to look, not a condition with a resolution path, so
there is nothing for `file_alert`/`resolve_global` to own.

⚠️ One block is the INPUT to a kind rather than a diagnostic: `.alert_deferred`
is what `ALERTER_DOWN` is decided from (the kind owns the file/resolve path; the
block owns only the measurement). It is listed here because it rides the same
endpoint and follows the same read-only rules for an operator — the difference
is that the driver is entitled to act on it.

- **`.analytics`** — the #3944 heartbeat (documented in the
  `ANALYTICS_SINK_DEGRADED` row above). Its `.outcomes` sub-map is the #3820
  per-outcome analytics-write counter (`supabase`/`fallback`/`unconfigured`/
  `dropped`), read without a scrape.
- **`.telemetry`** — the **#4095** production reader for #3821's
  allowlist-drop counter. #3821 made an allowlist-dropped telemetry key
  *never forwarded, always counted, warned once per site, raised only in strict
  mode*, but the counter (`hosted_api._TELEMETRY_DROP_COUNTS`) was
  process-local and read **only by `tests/test_telemetry_registration.py`** —
  so the "always counts" guarantee was observable in tests and nowhere else,
  which is #3677's loss class one layer up. The block is:

  | Field | Meaning |
  |---|---|
  | `total` | number of DROPS since process start |
  | `sites` | that total split by drop site (`<where>\|<subject>`, both code literals) |
  | `markers` | distinct bounded key-fingerprints RETAINED |
  | `marker_cap` | the cap they fold into (`hosted_api._TELEMETRY_DROP_MAX_MARKERS`); `markers > marker_cap` means at least one folded into the shared overflow entry, i.e. the count is a floor |

      curl -s -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" \
        -m 20 $API/v1/internal/backups/status | jq .telemetry

  ⛔ **The block never carries the dropped key NAMES.** They are
  caller-supplied (the PATCH front door derives them from a request body), so
  the block is a count channel only — the same bound
  `_analytics_incident_detail` holds. The **`WARNING` line is where the names
  are legible**, once per `(site, fingerprint)` per process; read the app log
  for the key names and this block for whether/how much is dropping.

  The same drops are also published through a second counter,
  `monitoring.metrics()["telemetry_drops"]` (backed by
  `monitoring.TELEMETRY_DROP_COUNT` — a distinct object from the
  `hosted_api._TELEMETRY_DROP_COUNTS` above, but counting the same events; the
  monitoring leg is best-effort, so a metrics failure can only undercount it).
  That is the surface the hosted app actually serves, since it has no `/metrics`
  route (the MCP `tortoise_read_tool(name="graph_overview", ...)` tool and `monitoring.serve_health` both
  render it; `tortoise_telemetry_drops_total` is the Prometheus series wherever
  a scrape exists).

  **Residual (accepted, stated):** every leg of this counter is per-process —
  it resets on deploy/restart, and there is no durable (AlertStore/R2) record.
  #4095 closed the *reader* gap (the count is observable in production while
  the process lives, which is the half that was missing); durability across
  restarts was deliberately NOT taken, because a drop is a diagnostic to act
  on, not a condition that has to outlive the machine that observed it.

- **`.alert_deferred`** — the **#3412** app-side alert-path health, and the
  signal that finally gives `ALERTER_DOWN` a writer (#3033). Recorded on the TWO
  branches of `AlertStore._become_filer` that defer: when the GitHub **search**
  fails (#3029 fail-closed — a failed search is not "no incident"), and when the
  CREATE is refused after a successful search (the write-only credential class:
  `search` / `issues: write` / `Contents: write` are separately granted, #10930).
  Before #3412, only an ERROR log line said either had happened, so a persistent
  channel failure left the whole app-side alert path deaf while every heartbeat
  stayed healthy.
  The block is:

  | Field | Meaning |
  |---|---|
  | `count` | deferrals recorded since process start |
  | `last_at` | ISO stamp of the most recent deferral (`null` = none since boot) |
  | `age_s` | seconds since `last_at` — **the measurement the driver decides on**; `null` when there has been no deferral, which is NOT a recovery |
  | `kinds` | deferral count per incident kind, bounded (`+other` folds the overflow) |
  | `last_error` | the EXCEPTION TYPE name only (`GithubApiError`) — never its text, which can carry the request URL or a credential fragment. ⛔ It is NOT a discriminator: every GitHub HTTP and transport failure raises that same type, so read `last_error_status` |
  | `last_error_status` | the HTTP status as an **INT** (`401`/`403`/`429`, `0` for a transport failure, `null` when the fault was not HTTP) — **this** is what the triage keys on, and it is an int precisely so the "never publish the text" rule still holds |
  | `absent` / `null` / `unknown` `age_s` | the driver distinguishes them in its LOG (`absent` block, `null` = no deferral since boot, `unknown` = an age it cannot measure — a present value it cannot parse, OR a missing `age_s` key). NONE of the three ever FILES. For the RESOLVE direction, `absent` and `unknown` change nothing, and `null` changes nothing **unless** the app also reports `count: 0` with a `uptime_s` past the bound — the two shapes that make a `null` age a recovery (see the `uptime_s` row) |
  | `window_s` | the app's own "still degraded" window — `3 × BACKUP_WATCHER_POLL_SECONDS`, derived at the one place the cadence lives (default 600 s → 30 min), with `alert_store.ALERT_DEFERRED_WINDOW_S` as the fallback when the config cannot be read — published so the driver cannot drift from it |
  | `uptime_s` | how long THIS process has been up — what tells the driver "no deferral YET" (a fresh deploy, change nothing) from "nothing has needed filing for a whole observation cycle" (healthy, clear the incident). Needed because the counters are per-process and a deploy lands on every push touching `tortoise/**` |

      curl -s -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" \
        -m 20 $API/v1/internal/backups/status | jq .alert_deferred

  The driver runs this check on EVERY run, **before** the `enabled` gate (the
  #3820 D5a rule): a deliberately paused sweep must not hide a dead alert
  channel. It files `ALERTER_DOWN` when `age_s` is within the bound and resolves
  beyond it. An absent block, or a `null`/non-numeric `age_s`, never FILES —
  the app publishes a last-DEFERRAL stamp, so "no deferrals" is indistinguishable
  from "no filing attempted", and a fresh deploy (which resets the counters) must
  not manufacture an incident. For the RESOLVE direction they are inert **except**
  in the one shape where a `null` age IS the recovery: `count: 0` with a
  `uptime_s` past the bound (see the field table) — without it, a deploy landing
  while the incident is open would strand it OPEN for ever.

  The **bound is `window_s` plus one observation cycle** (the driver's own run
  interval, `ALERT_DEFERRED_OBSERVATION_S` = 3600 s for the hourly schedule),
  not `window_s` alone. `age_s` measures when the app last **recorded** a
  deferral, not when the driver last **observed** one — and the sweep's own
  incidents are filed *after* this check reads `/status`, so a sweep-produced
  deferral is first seen a full run later, at an age of roughly (interval minus
  the sweep's position in the run) ≈ 26–41 min. Against the 30-minute window
  alone that age sometimes EXCEEDS the window, and the arm would then take the
  resolve branch — which no-ops when nothing is open — so an `ALERTER_DOWN` for
  a sweep-only kind could never be filed at all. Recovery therefore requires no
  deferral across one whole observation cycle; a bound may delay a **clear**,
  never the alert (the #3146 rule).

  An **unusable** `window_s` (`null`, `0`, or non-numeric) is NOT "unchanged":
  the driver substitutes its own bound `ALERT_DEFERRED_WINDOW_MIN` (a repository
  **Variable**, default **30** minutes — a period of three watcher polls), then
  files or resolves on the measured age and names the substitution in the filed
  body. A window of 0 must not read as "never degraded". The knob is validated
  before it is trusted: non-digits fall back to 30, leading zeros are stripped
  (a shell `$(( 08 * 60 ))` is an OCTAL error that would otherwise compare as
  8 *seconds* and RESOLVE a live incident), and a value wider than six digits is
  treated as unusable rather than fed to a comparison.

  **Residual (accepted, stated):** the same per-process scope as `.telemetry`,
  and it is deliberate here too — the object store is one of the dependencies
  whose failure this signal must not depend on, and a per-poll write would put a
  write path inside the channel being measured. Multi-process would miss a deaf
  peer; the hosted app is one machine (`fly.toml` `min_machines_running = 1`
  over a single-attach volume), and a rolling deploy reports `age_s: null`.
  That is the null-age case above, and it clears nothing until THAT process has
  been up past the bound (`window_s` plus one observation cycle) having deferred
  nothing, so a deploy does not resolve a live incident on its own.

**Why the `WARNING` is drained (issue #4095 scope Q7 — measured, not assumed).**
The warning is emitted on `logging.getLogger("tortoise.hosted_api")` (the
module's own `_logger`). Nothing in the serving path configures logging: no
`dictConfig`/`basicConfig` in `hosted_api`/`monitoring`/`mcp_server`, no
`--log-config` in `Dockerfile.hosted`'s uvicorn command, no logging env in
`fly.toml`. uvicorn therefore applies its default config
(`disable_existing_loggers: False`), which configures only `uvicorn*` loggers
and leaves the root logger with **no handlers** — so the record propagates to
root and Python's last-resort handler (`logging.lastResort`, level `WARNING`)
writes it to **stderr**, which is what Fly's machine log collector ships. The
WARN is drained, and the *logger name is not the discriminator*: nothing
configures `tortoise.api` either, and `tortoise.hosted_api` is the module's
**primary** logger (dominant over the inline `tortoise.api` calls), so no
rename is warranted. Consequence worth knowing, and tracked as **#8253**: with no
handler configured, `INFO`/`DEBUG` records from this module never reach stderr
at all (`lastResort` handles `WARNING` and above) — a `WARNING` is the reliable
channel; do not move an operator-facing signal to `.info()` until that issue is
fixed.

### How incidents CLOSE

Every kind must have a resolution path, or it is alert rot — an alert that can
never close destroys the signal value of every other alert on the same label.
Three paths exist:

1. **Producer-side clear** (`AlertStore.resolve_incident` → close the issue, push
the resolved Telegram, delete the dedup object). The watcher drives this for the
absence kinds (`STALE`, `NEVER_BACKED_UP`, `METADATA_LOST`, `BACKUP_SET_MISSING`,
`DRIVER_DOWN`) **and for `R2_DOWN`** (#3147: its own R2 read is the reachability
evidence); the driver drives it for `R2_UNLISTABLE` (the whole-pool measurement is
its evidence) and for the rest of its substrate kinds; the sweep endpoint drives
it for **its own guards**
(`P0_GUARD_FAIL`, `NO_ELIGIBLE_TEAMS`, `ENUM_DELTA`,
`GRAPH_NAME_RESOLUTION_FAIL`) — before #3030 those four had no resolver on any
surface and stayed open forever (the live case was #2821).

   ⚠️ **Clearing requires POSITIVE EVIDENCE, never the mere absence of an
   emission** (review P0 on the first #3030 cut — it closed live alerts):
   * a **global** guard clears only on a run that actually **looked** — at least
     one team result carrying a graph map. A 0-team or a resolution-failed run is
     exactly what `ENUM_DELTA`/`GRAPH_NAME_RESOLUTION_FAIL` report; clearing there
     would silence the #2823 silent-degradation class — and the `>0 → 0` FORM is
     edge-triggered, so it could never re-fire (the same run's ops-state write resets the
     transition it keys on). The #8040 collapse form is LEVEL-triggered against the persisted
     `census_peak` high-water mark, so it re-emits every run until the population recovers or
     an operator accepts the smaller one — a conclusive run that does not emit it is therefore
     genuine recovery evidence, not an artefact of a transition already recorded. ⛔ **Unless the
     run's own result says it did not JUDGE the census**: `census_baseline_unparsable` (corrupt
     object), `census_baseline_unusable` (a present-but-unreadable `census_peak`
     with no usable `last_team_count` to rebuild the floor) or
     `census_definition_reseeded` (the mark came from another population definition) make the
     resolver skip `ENUM_DELTA` while still clearing the global guards that run DID judge — with
     the 2-run window, one blind hour plus one healthy run would otherwise close a live
     half-or-more-gone alarm. A run with only an unusable `last_team_count` is **not** blind (the
     peak still governs), and neither is one with only an unusable `census_peak` beside a usable
     count — the floor rebuilds the baseline from the previous run's count, so neither re-seeds
     anything.
     (A **lock-busy** run is excluded for the same reason — its team results carry
     `error` and no graph map.)
   * **`P0_GUARD_FAIL`** clears only for a graph whose dump demonstrably **ran and
     passed the guard** — the predicate is the result's `p0_checked` flag, not its
     status name. `aborted_size_guard` and a pre-dump `error` return *before* the
     guard and carry no flag, so their incident stays open; a **post-guard**
     mirror failure returns `error` *with* the flag, and that one is cleared.
   * a **blind** run (`enum_failed`/`error`/`already_running`) clears nothing; a
     **census-blind** one (`census_baseline_unparsable`, `census_baseline_unusable`,
     `census_definition_reseeded`) clears **everything EXCEPT `ENUM_DELTA`** — it did
     judge the other global guards, so those still resolve, but the census itself was
     not judged, and `ENUM_DELTA` is the one kind it must never clear; a
     **`degraded`** run *did* look, so it clears the global guards it did not
     re-emit while leaving the P0 incidents of its failed graphs open.
   * the endpoint resolves only incidents that are **actually open** (one R2 LIST
     per kind — never a read per graph, which at a few thousand graphs would add
     minutes under the sweep lock).
2. **Recovery-side clear** — the driver's self-heal legs (above). `PURGE_FAILED`
and `RECONCILE_FAILED` clear on the ride-along leg's **own** success evidence
(#4612): the purge leg only on a 200 `status:ok` (an `already_running` answer
means the leg queued behind a held lock and is **not** evidence of erasure), the
reconcile leg only on a **completed** 2xx exchange (curl exit 0 with a body — a
2xx whose transfer then hit the `-m` ceiling is still a transport failure). A
**SKIPPED** ride-along (sweep `already_running`, or a timed-out/empty/transport-failed sweep — `driver_timeout`, `empty_response`, `transport_error`)
clears neither — no evidence was gathered, and the driver logs that it is leaving
them unchanged. Such skips are counted durably at `ops/ride-along-state.json`;
once the streak reaches `RIDE_ALONG_MAX_SKIP_RUNS` (default 6, repo variable) the
driver files `RIDE_ALONG_UNVERIFIED`, which clears only when both legs actually
execute and succeed (also resetting the counter) — a single skip stays green
(#11154, preserving #10234). `POOL_STALE` (#4994) clears on a measured-fresh reading over the
whole DR-covered pool (#14981), held for `BACKUP_POOL_RESOLVE_STREAK` consecutive
runs (default 2, now
the generic per-kind recovery window — #3146): the
recovery count is carried as a `healthy_streak` field on the incident's **own** R2
dedup object, so it is created with the incident and deleted with it by
close-then-delete-to-resolve, and any run that is stale or unmeasurable **resets
it to 0** — a pool that is only fresh on alternate runs never reaches the
threshold. Delete-to-resolve is what makes a recurring fault page again: the
cleared object cannot swallow the next occurrence (the `OVERRIDES` ruling
recorded on #5047 — we re-file instead of reopening one record).
3. **Manual close only** — `DATA_LOSS_CANDIDATE` needs a human verdict (verify +
re-baseline, or restore). Its trigger is **either** an overall `>50%` / `>0 → 0`
drop **or** the #661 per-label drift guard (any drop on a label below
`REGISTRY_LABEL_FLOOR`, default 10; `>= REGISTRY_LABEL_DRIFT_PCT`, default 40%,
at or above it) — so a detail carrying both `overall_drop_pct` and a
`label_breaches` entry is still this kind at a **low headline**: the four open
incidents read 6.2 / 12.5 / 12.5 / 7.1% overall, yet each carries a
`floor=10 (any drop)` breach — read the breach, not the headline percentage.
⚠️ `overall_drop_pct` is **`null`** (not `0`) when the baseline's `node_count`
was unreadable and had to be coerced: there is no prior total to divide by, and a
`0` there would read as "no drop" when the file is simply corrupt. The same
sweep sets **`previous: null`** and **`previous_unreadable: true`** on the
detail, for the same reason — a coerced `previous: 0` beside `now: 1` reads as
GROWTH FROM EMPTY inside a data-loss candidate. Read `previous_unreadable` as
"the prior total is UNKNOWN, re-baseline to establish one", never as a measured
drop. The `label_breaches` entry is still the finding. An audited onboarding repair is attributed **before** any of this (#8660): a `OnboardingStep` drop a completed #3912 repair accounts for is **explained** — no incident, the archive kept, the baseline advanced — so it never reaches this judgement.
(The overall trigger carries `drop_pct` and
no `label_breaches` key, so the field to read follows the trigger.)
✅ **The label-wide bookkeeping labels are migrated** (#12136): a breach on
`EpMeta` / `GraphEventMeta` / `TeamMeta` — labels the current counting predicate
excludes outright — is provably an artefact of a pre-#8595 baseline, so the
archive is kept and the baseline advances instead of firing
(`label_drift_structural_migrated`). Two log lines trace it, and they are not
interchangeable: a `NOT accused this sweep` line fires at DETECTION (before the
outcome is decided), and only a sweep that has PERSISTED the baseline logs
`archive kept, baseline advances` — all three such lines (structural migration,
definition-change re-baseline, explained repair) sit after the `state.json`
write, so a fire, a #2319 mirror failure or a failed write each log nothing
about advancing (the baseline is then untouched and the next sweep re-detects). On a MIXED breach (a
content label falls in the same sweep) the sweep **fires**: the fresh archive is
pin-and-quarantined, the baseline does not advance, and the only line is the detection one.
⚠️ **The remaining legacy instances still
RECUR:** a keyed `Meta` marker is a MIXED label (it may have been real content)
and is deliberately **not** migrated, so such a baseline reads `n → 0` beneath
the floor. This is **not a single fire**: the sweep returns before it writes
`state.json`, so the baseline never advances and the same breach re-fires every
sweep — pin-and-quarantining each run's fresh archive — until an operator re-baselines.
Disposition is the existing verify + re-baseline.
Every accepted baseline also carries `label_counts_provenance` (census query +
predicate + skip sets + digest), so a **future** definition change is
measurable: a baseline stamped with another definition is not accused **by this
per-label trigger** — that sweep keeps the archive, reports
`label_drift_provenance_changed`, and re-establishes the baseline once. The
overall `>50%` / `>0 → 0` triggers are deliberately NOT given the reprieve
(#14951): they are the total-wipe line and keep firing across a definition
change. They DO consult the stamp for diagnosis — a mismatched digest adds
`definition_changed: {baseline, now}` to the incident detail and the sweep
response, so the class is distinguishable from a real loss without the app
log — while the fire, the archive delete and the un-advanced baseline are
unchanged.
⚠️ **Two limits of that reprieve, both of which an operator must know:**

- It is granted only when a per-label **breach** exists — the check sits inside
  the breach branch — so a definition change that moves no label past its
  threshold re-stamps the baseline silently, reporting nothing. That is the
  intended outcome (there was nothing to accuse); the stamp is what makes the
  NEXT change detectable, and a subsequent sweep compares normally.
- A drop that lands **in the re-establishment sweep itself** is neither accused
  nor kept for later: the baseline is rewritten from the post-drop census, so
  the drop is baked into it. Cross-definition counts cannot separate such a drop
  from the definition change, and a fire returns before the state write, so
  firing there would re-fire and archive-delete forever. The **only** record is
  the `label_drift_provenance_changed.label_breaches` field of THAT sweep's
  response — `/status` does not carry per-graph results — so a definition change
  must be reviewed from the sweep response, not from the incident list. A
  narrowing (suppress only what the change itself explains, advance the baseline
  AND raise the rest) is tracked in #14956.
A baseline whose `state.json` is **not readable** — an unparsable object, a
non-dict `node_count`/`label_counts`, or a non-numeric / bool / negative /
`Infinity` **`node_count` or census entry** — is *coerced* rather than raised
on, because a raise makes that
graph return `status: error` on **every** sweep with no state write (a graph that
never backs up again). ⛔ **`completed_repairs` is the one baseline field this
defence does NOT reach** (pre-existing on `main`, deliberately **filed, not
absorbed**: #14970): it is still read with an unguarded `int()`, so a
non-numeric value there raises out of the sweep — the same `status: error` with
no state write, so the corrupt value is never overwritten — and a **negative**
one is not normalised, which *widens* the repair window (`max(0, now -
baseline)`) instead of closing it, so a real `OnboardingStep` drop can be
attributed to repairs that never happened. Until #14970 lands, treat
`completed_repairs` as an unvalidated operator-writable field, not a coerced
one. The coercion is **per field and per entry**:
`node_count` falls back to 0, and each unusable **census entry is dropped while
the usable ones are kept and still compared** — one corrupt label must not buy
silence for a real drop on every healthy label in that sweep (it did, on an
earlier revision of #12136). What remains is a **one-sweep blind spot on the
dropped entries only, not a repair**: a dropped label is not compared that sweep,
and an accepted sweep re-stamps the post-drop census, so that label's drop is
neither accused nor kept (the #14956 class).
⛔ **The unreadable or unparsable prior TOTAL is not a blind spot at all**
(review round 2): a present-but-unusable `node_count`, **or a `state.json` that
exists but does not parse**, is reported as `DATA_LOSS_CANDIDATE` with
`previous_unreadable: true`, `previous: null` and `drop_pct: null` whenever the
graph comes up **empty**, instead of being skipped as `steady-0`. `empty_skipped`
returns before the state write, so reading either shape as steady-0 would skip
the graph silently on **every** later sweep — a total wipe that files nothing,
forever, and is invisible to `graph_error_streaks` because `empty_skipped` is not
`error`. **Absent** is still silent (a new org with no baseline): only a value
that is PRESENT and unreadable — a bad field or a bad object — is a possible
loss. "Unreadable" is a property of the VALUE, not of the key: a census the
coercer certifies as complete and empty (`label_counts: {}`) records nothing,
so it reads as absent and stays silent, while `null` / `[]` / `0` / `""` /
`false` drop entries and therefore make the prior total genuinely unknown.
⚠️ The same applies to a DROPPED content entry inside an otherwise readable
census: `{"label_counts": {"Point": null}}` coerces to `{}` with `Point`
refused, which is recorded content, so it fires — while a refused BOOKKEEPING
label stays silent, and a NON-OBJECT census (`null`, `[]`, …) is refused as a
whole, names no label, and is therefore `steady-0` too (at a readable total of
0 there is no content to lose). A
**readable `node_count: 0` beside a census that names CONTENT labels** is
self-inconsistent (the count and the census are two independent round trips, so
a re-baseline racing an import can write it), so its total is unknown too and a
0-node sweep reports `previous_unreadable` — but a census holding **only**
bookkeeping entries — `EpMeta` / `GraphEventMeta` / `TeamMeta`, and `Meta` —
is the chronic-empty legacy shape this PR rescues and stays silent; that
exclusion is load-bearing. ⚠️ **`Meta` is a TRADE, not a proof:** a keyed FTS
marker and a CONTENT `Meta` wiped while the census was read are indistinguishable
beside `node_count: 0` (the count and the census are two round trips, count
first), so a content-`Meta` wipe in this shape is **masked by design**. The
sweep therefore logs a WARNING naming the shape (`POSSIBLY MASKED`) on the
`steady-0` path — the one path where nothing accuses — so grep for it and
re-baseline if the graph ever held a keyless `Meta`. ⚠️ **A corrupt
`state.json` is only overwritten by an ACCEPTED sweep, and EVERY fire arm
returns before the state write**: the 0-node arm (`empty_skipped` also returns
there), the overall `>50%` arm, and the #661 per-label fire. So the object
survives, and an incident from any arm repeats hourly, pin-and-quarantining each
run's fresh non-empty archive (empty ones are deleted), until an operator re-baselines. A sweep reaches the state write
only when it is non-empty, fires on nothing (a breach fully attributed to a
stamped onboarding repair is ACCEPTED and does write state), AND its #2319
mirror leg did not abandon the run — if any of those fails, re-baseline rather
than waiting for a self-heal that cannot happen.
The sweep logs a WARNING naming the
org/graph, both raw values **and the dropped labels**, so a coerced baseline is
visible in the app log rather than looking like a clean acceptance — grep it
(`baseline state for … is not readable`) when a graph's incidents and its state
disagree. It fires only when a value was
**present and could not be made usable**: an absent baseline (a new org, or one
whose every sweep has fired so far), a healthy `node_count: 0` (the re-baseline
of an empty graph) and a *numeric string* (`"42"`, which coerces without losing
the count) are all normal and stay SILENT — so a match means a corrupt
`state.json`, but no match does **not** mean the state is pristine.
⚠️ One shape is silent by design, and it is the opposite failure: an unusable
`label_counts_provenance` **stamp** is normalised to "legacy" with no log line,
because it costs the sweep its cross-definition reprieve, not its comparison —
the guards still compare, so the error it can produce is an OVER-accusation
after a real definition change (a breach that reads as loss and re-fires until a
re-baseline), never a missed one.
`SIZE_GUARD_ABORT` closes through
**re-baseline** (`POST /v1/internal/backups/re-baseline` resolves it together with
`DATA_LOSS_CANDIDATE`). Any kind added here must name the verification the
operator performs.

A closed incident's dedup object is **deleted**, so a **recurrence files a new
issue** — that is the contract (`delete-to-resolve`), and the driver adopts a
still-open issue only when the object's recorded issue is verifiably open. On the
app side, a failed **close** makes `resolve_incident` **raise**: nothing is
announced and nothing is deleted, and the failure is recorded on the dedup object
so the next attempt **backs off for 60 minutes** (`close_cooldown_min`). That bound
matters: the close posts its audit comment *before* the state PATCH, so an
unbounded retry would re-post the comment and spend GitHub's write budget every
poll for as long as the incident is stuck. Every leg that iterates (the watcher's
polls, the sweep's resolver) retries it — the watcher keeps a subject whose close
failed **pending** across polls, for teams and graphs alike, so a transient close
failure cannot orphan an incident. **Two app-side paths have no automatic retry**
— re-baseline and the monthly drill — so their responses carry
`incidents_unresolved` in **two** distinct cases. **(a) A close failed**: re-run
the action once GitHub recovers, or close the issue by hand. **(b) #4778 — no
alert CHANNEL existed** (no `DR_ISSUES_PAT`, or an unbuildable object store), so
the incident was never filed and **no close was even attempted**; the name means
"not resolved", not "close failed". The app's alert-channel seam
(`_incident_alert_store()`) returns `None` instead of raising in that posture, so
BOTH `DATA_LOSS_CANDIDATE` and `SIZE_GUARD_ABORT` are reported unresolved and the
app logs `no alert channel on re-baseline of …`. Re-running returns the identical
field forever, so read that log line first and **fix the channel credentials**
(`DR_ISSUES_PAT`, the `R2_*` pair); only the failed-close cause is retryable.
Nothing pages a human about a close failure — `ALERTER_DOWN` (#3412) does NOT
cover it: that kind fires on a deferred FILING — its search failing, or the
CREATE it needs being refused — while a CLOSE is a separate write against an
issue that already exists, and nothing records a refused PATCH. A credential that
lost `issues: write` outright trips ALERTER_DOWN through the create arm; one that
is refused only on close is silent here and stays in this log line. The cooldown
also means the retry is quiet,
so watch the logs/`incidents_unresolved`. The driver's `gh_close` mirrors the
ordering — a non-2xx PATCH keeps the dedup object and marks the run red, so the
next hourly run retries.

Two residuals are known and tracked, not silently absorbed:

* A graph **tombstoned/deleted after** its `P0_GUARD_FAIL` fired is no longer in
  the run's graph map, so the resolver never revisits it — close it manually (or
  via the trash/restore flow) until #3410 lands the open-set reconciliation.
* A dedup object whose recorded issue was closed **out of band** (by hand) is not
  re-verified on the app side, so that incident can stay silent until the object
  is cleared — tracked as #3411, not a documented guarantee. Both writers delete
  the object only after a confirmed close, but neither re-checks a recorded issue
  it did not close itself.
* `BACKUP_SET_MISSING` arm **(i)** (state-only: no R2 prefix) is resolvable only
  while the team is enumerable (it closes from the team surface) **and**, in the
  state-disappears / team-removed shape named below, only by a process that SAW the
  subject: that closer is the cross-poll diff
  (`_last_backup_set_missing`), an IN-PROCESS register. A team fully removed — no
  `ops/teams/{team}/state.json` — takes its incident off every walk, so a still-open
  one needs a manual close after a watcher restart (or when the state disappears
  before this process ever polled it); same class as #3410. A process that DID see it
  closes it once the recovery window is satisfied — with the default
  `ALERT_RECOVERY_STREAK=2` that is the second consecutive confirming poll, not the
  next one (a first healthy observation is `SKIPPED_WINDOW` and the subject is kept
  pending). While the state file lingers it stays open
  **without churn** (the shrink poll deliberately does not resolve it and then
  re-open it). Arm **(ii)** (#9938: state, plus a live
  prefix, plus no manifest) is a `per_team` key, so it closes on its own once the
  prefix's manifest is measured again — and it also closes when the STATE
  disappears: the class is then `never` (an org with a prefix and no state is a
  never-backed-up GAP and NEVER_BACKED_UP is what gets filed), **not** arm (i),
  which requires state PRESENT and owns nothing here.
* The app requires the audit **comment** to land before closing (a failed comment
  raises and blocks the close, retried next run); the driver treats a failed
  comment as best-effort and closes anyway. Deliberate asymmetry: the app is the
  alerting authority and keeps the full audit trail; the driver exists to make
  the outage visible and prefers a clean close.

### Kinds with no writer (`LIVENESS_NO_WORK`)

> **#3033 — the taxonomy above and the emitted taxonomy must match exactly.**
> This kind is documented and unit-tested as if it were a real alert
> surface, but **no code in either language emits it**, so an operator reading
> the triage table believes a condition will page when it will not.

**#3412 removed the other member of this list.** `ALERTER_DOWN` used to sit
here for the same reason — the #596 plan (§3.8) specified it as *"`/status`
reports `gh_ok:false`"*, but no `gh_ok` field and no app-side GitHub-health
tracking existed, so the driver had nothing to read. It now HAS a real app-side
signal (`.alert_deferred`, the deferred-filing counter BOTH deferral branches
write — the failed search (#3029) and the refused CREATE) and a driver writer, so it left this list on its own evidence
rather than by declaration. What remains:

| Kind | Why there is no writer | Disposition |
|---|---|---|
| `LIVENESS_NO_WORK` | Superseded by `SWEEP_NO_COVERAGE` (#2796) for the enabled-but-0-teams case; no surface ever emitted it | Kept only as a reserved name, declared `emitted=False` (#4780) and pinned by the same registry test — an emitter referencing it is a failure, not a fix |

It is listed in the table above (with a **NOT EMITTED** triage cell) so an
operator is never sent to rotate a credential for an alert that cannot fire. The
drift is caught mechanically in BOTH directions by
`tests/test_incident_kinds.py` (#4780, generalizing the #3033 check): `KindSpec.emitted`
must agree with a scan of the emitters, and the triage cell must carry the marker —
so a writer-less kind cannot read as live, and a kind that GAINS a writer cannot
keep claiming to be dead.

## Restore / drill

- **Drill endpoint:** `POST /v1/internal/backups/drill` `{org_id, backup_key}` — internal-key only; restores into `_drill_*` scratch (live-phase binds scratch; registry end-stamp skipped; ≥1h cooldown). Zero production writes — asserted server-side. The archive's key shape names its graph; the target resolves through the ACTIVE-graph seam — **drilling a deleted/quarantined graph's archive is refused (409)** (#2313 tombstone guard, #2304). #2317: every drill records pass/fail + measured restore time (`duration_s` / `rto_s` / `within_rto`) to `ops/drills/last.json` (surfaced on `/status` → `last_drill`) — restore time is measured against the committed ≤15-min RTO, not assumed.
- **Scheduled drill (#2317):** `POST /v1/internal/backups/drill-scheduled` (no body) — the monthly, unattended leg driven by `.github/workflows/registry-drill-cron.yml` (`23 4 1 * *`). The app auto-selects the OLDEST eligible NESTED archive across teams (`backup_sweep.list_drill_candidates` — 5-segment per-graph pools only; legacy flat 4-segment artifacts are operator-drill territory), skips candidates whose graph is no longer ACTIVE (tombstone guard), drills the first eligible one through the same core as the manual endpoint (cooldown + boot-GC backstop shared), and records the outcome. Failure or an RTO breach opens a deduplicated **RESTORE_DRILL_FAILED** incident (GH issue + Telegram via the app's own secrets — the workflow carries only the internal key, no R2/PAT creds); success and the `no_candidates` state resolve it. The wrapper `.github/scripts/registry-drill-scheduled.sh` makes the job green/red (429 cooldown and `no_candidates` are benign exits — the chronic 0-archive state is the existing `NEVER_BACKED_UP` / `SWEEP_NO_COVERAGE` alarm's job; `LIVENESS_NO_WORK` is a writer-less reserved name, see "Kinds with no writer"). Manual drills never file incidents (an operator is present).
- **ACL rebuild after full-platform restore:** a DR into a fresh FalkorDB server restores graph DATA from R2 — per-graph ACL server users do NOT live in the graph namespace. On a deployment that provisions the layer (self-hosted / docker), run `POST /v1/internal/backups/acl-reconcile` (internal key) to replay the idempotent `create_acl_user` upsert for every active custom graph of every eligible team (default graphs ride the team-scoped ACL; tombstoned graphs never touched). ⛔ **Where the layer is DECLARED off (the hosted lane, `TORTOISE_ACL_LAYER=off` — #8617/#10093) there is nothing to rebuild and this step does not rebuild it:** every graph returns `absent_by_design` before any server contact and the report says so. A green reconcile there means *recorded*, not *rebuilt* — isolation on that lane rests on the app-layer ownership check plus the per-graph namespace, and no per-graph ACL user exists to restore. On that lane every custom graph reports `absent_by_design` — that is the counter to read (and `absent_reasons` / `denied` are empty there by construction). On a lane that DOES provision the layer, read `absent_reasons` (`no_uri` / `no_graph_module` / `layer_down`; `unknown` or `probe_unreadable` there is a code defect) and `denied` to tell a real layer problem from the declared boundary.
- **Production restore (`drill:false`):** `POST /backups/restore` (session alias `/v1/backups/restore`, #4144) is LIVE — `backups_restore` in `tortoise/hosted_api.py`, calling `hosted_backup.restore_backup(drill=False)`. It REPLACES live data: a watched transaction moves the current graph to a unique rollback key and publishes the verified staging graph, followed by an index rebuild. Gates, in order: org session auth (`get_current_org_session`); tier entitlement (`_require_backup_tier`, derived from `product/pricing.json` `features.hourly_backups` — **not JSON `true` on any tier today (`false` on free/solo/anon, `"planned"` on pro/team), so the route answers 402 for all tiers**; a JSON `true` enables a tier with zero code change, #656); org-wide key only — a graph-bound key is refused (`_reject_graph_bound_org_surface`) and `graphs:write` is required (`_require_scope`); **`confirm=true` required** (else 400); a per-org restore lock (`_org_restore_lock`) serializes concurrent restores. The target resolves through the ACTIVE-graph seam (`backup_sweep.resolve_active_graph` — tombstone guard, #2304/#2313) and a custom-graph key is refused ("graph-bound restore required" — no graph-bound archive-restore endpoint exists today, so the refusal is terminal: this endpoint restores the org DEFAULT graph only). Failure modes to expect on a real restore: **409** (`RestoreVerificationError` — empty/incomplete archive over a live graph, or a count mismatch), **400** (bad, missing or cross-team key), **503** (backend or storage unavailable), 500 otherwise. #669 retired the **registry/control-plane** restore-and-rotate path only (Supabase PITR covers it) — the tenant-graph restore above is unaffected (#305 shipped it; #3880 corrected this line, which had wrongly claimed a 501).
- **Rollback across #17519:** A pre-#17519 binary cannot restore gzip graph archives. Its `restore_backup` passes the decrypted bytes directly to `json.loads`, which raises a `UnicodeDecodeError` (a `ValueError`) at the gzip magic byte. The production `backups_restore` handler returns HTTP 400. Restore a pre-#17519 archive on the rolled-back binary, or rerun the restore on a #17519-or-newer binary.
- **Rollout drill:** operator-invoked (documented commands in the drill workflow) or via the scheduled endpoint (`workflow_dispatch` against a seeded archive — the CI/schedule acceptance). Requires ≥1 team archive; in the chronic 0-teams state run against a seeded scratch graph or defer with a recorded reason (the drill record shows `no_candidates`). **Re-drill after any restore-path code change, R2 layout change, or key rotation.**
- **Mid-drill crash.** Boot cleanup only removes old `_drill_` names with a parseable trailing timestamp. It does not release production rollback graphs.

### Recovering a restore or import

Before rollout verify the [application permissions](../infra-runbook.md) and capacity for both versions. Keep all three keys in the same database and transaction domain. Exercise a concurrent edit, lost reply and restart on disposable data with the deployed engine and persistence settings. The swap read bound remains `TORTOISE_RESTORE_SWAP_TIMEOUT_S`. The retired `TORTOISE_RESTORE_SWAP_SETTLE_S` setting has no effect.

1. On a swap error, pause writers, imports and restores for the affected graph. Save the attempt's exact live, staging (`:_restore_`) and rollback (`:_pre_restore_`) names from the error or server logs. Wait for the original connection to finish. Use `EXISTS` or `GRAPH.LIST` before queries, since reading a missing graph can create it. Compare actual IDs, properties and edges with the authenticated archive and known previous data. Counts alone cannot prove a swap.
2. If staging remains and rollback is absent, check the original live data for competing writes. If staging is gone and rollback exists, verify the replacement under live and the old data under rollback. A first restore has no previous version. A missing success stamp does not establish failure. Reconcile indexes and metadata before reopening traffic. Never replay an ambiguous request automatically.
3. If live is absent with both versions present, preserve both and investigate the failed rename. To recover the previous version, watch all relevant keys on one connection, verify live is absent and rollback is the intended graph, then use `MULTI`, `RENAMENX rollback live`, `EXEC`. For rollback over an existing replacement, also watch and verify a fresh, absent holding name and queue `RENAMENX live holding` first in that same transaction. Check every result and re-read both versions. An aborted transaction, command error or unexpected key layout requires fresh inspection. Redis does not undo earlier successful commands on execution errors.
4. Each successful replacement retains the previous graph without expiry. Record its exact name from `rollback_graph` or the service log. Keep it until the operator verifies recovery, durable backup and tenant ownership. Organization purge includes the exact staging and rollback names associated with each owned graph. Release only the identified superseded graph after explicit authorization, with writers paused and a final identity check. Never delete by suffix or wildcard.

## Operator actions

- **Dead knob removed (#2317):** `BACKUP_SKIP_FRESH_MIN` / `BackupConfig.skip_fresh_min` (the registry-era "skip window") was parsed but never consumed and is DELETED — its original double-dispatch protection is now the sweep in-flight 202 guard + per-team locks + retention prune, and an all-skipped run would have surfaced a misleading "no_work" headline (#2372 truthfulness). Do not re-introduce it.
- **Suppression:** write `ops/suppression.json` `{"KIND": {"until": "ISO"}}` to pause a kind.
- **Re-baseline:** `POST /v1/internal/backups/re-baseline` `{org_id}` (+ optional `graph_id`, default `"default"`) after verifying a DATA_LOSS_CANDIDATE is a false positive. Custom-graph incidents resolve under `"{team}:{graph}"`; the default under the bare team. It rewrites `graph_name`/`graph_id` to the resolved active graph, so a manual re-baseline never leaves a stale promoted/renamed graph's old name in `state.json`.
- **Simulate (staging):** `POST /v1/internal/backups/simulate-stale|recover` (gated on `BACKUP_SIMULATE_ENABLED`) — proves detection→filing→dedup ≤ 2× poll cadence.
- **Secrets:** `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`/`DR_ISSUES_PAT`/`BACKUP_ALERT_ASSIGNEE` are Fly + GH secrets; the Telegram pair exists in both (daemon-side and driver-side legs). `BACKUP_SWEEP_ENABLED=true` is set by deploy-hosted.yml only when all required secrets are present (fail-closed).

### REGISTRY_STREAM_KEY — out-of-band Fly secret (#661)

**Purpose:** encrypts sweep backup archives (dump.enc) with a key that is
NEVER present in GitHub. This breaks the GH-trust-boundary dependency:
even a GH-capable collaborator cannot decrypt registry backup archives
because the key lives only on Fly, set by the operator out-of-band.

**Setup (operator, once):**

```bash
# Rotate/seed via the automation tool (recommended — generates + emits the
# exact commands; NO plaintext in this runbook):
uv run python tools/rotate-backup-keys.py --role registry_stream --emit-commands --fly-app tortoise-y4mjjq

# Manual equivalent (do NOT commit or share the value):
python -c "import base64,secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())"
fly secrets set REGISTRY_STREAM_KEY=<generated-key> --app tortoise-y4mjjq
```

**Deploy safety:** `deploy-hosted.yml` deliberately EXCLUDES
`REGISTRY_STREAM_KEY` (and the retained `REGISTRY_STREAM_KEY_PREVIOUS`,
#2318) from the secret-sync loop — there is no active negative check (the
workflow can't check Fly-side state), but the key is never read from
`secrets.*` in the YAML. A missing key causes the sweep endpoint
(`POST /v1/internal/backups/sweep`) to 503 fail-closed — the app boots and
serves normally, but no sweep backups are created until the key is set.

### Secret store + automated rotation (#2318)

Backup keys (`REGISTRY_STREAM_KEY` and `TORTOISE_BACKUP_KEY`) are managed
through a secret-store seam (`tortoise/secret_store.py`):

- **Providers:** `env` (default — Fly/GH env secrets, back-compat) and
  `file` (versioned 0600 store at `BACKUP_KEY_STORE_PATH` for
  selfhost/tests). Selection: `BACKUP_KEY_STORE=env|file`. The file layout
  (per-role version list, newest = active) maps 1:1 onto a cloud KMS.
- **Cloud KMS (AWS/GCP/Vault/Cloudflare) is the documented extension
  point** — no provider is implemented because this runtime has no KMS
  credentials. To add one: implement the `KeyStore` protocol against the
  cloud SDK and register it in `open_key_store()`;
  `BACKUP_KEY_STORE=kms` fails closed until then. The hosted deployment
  remains on Fly secrets (Fly's managed secret store) today.
- **Dual-key rotation:** a rotation mints a NEW active key while the old
  active key is RETAINED as the decrypt candidate (`*_PREVIOUS` env var or
  an older file version). During the overlap window BOTH old and new
  archives decrypt in-app — the app's restore path walks an
  active-first candidate chain per role (`_decrypt_candidate_keys` in
  `hosted_backup.py`), keeping the #661 cross-role seam (a sweep archive
  restores through the user-backup path and vice versa). Encrypt always
  uses the ACTIVE key.
- **No plaintext key material in code, git, or logs:** surfaces expose
  8-hex sha256 fingerprints only (same convention as the export header);
  test fixtures use synthetic keys; this runbook never contains a real
  value.

**Rotating `REGISTRY_STREAM_KEY` (operator, automated — dual-key window):**

```bash
# 1. Generate + stage (prints fingerprints; add --emit-commands for the
#    secret values; --verify-dump proves an OLD archive still decrypts
#    with the retained key):
uv run python tools/rotate-backup-keys.py --role registry_stream \
  --emit-commands --fly-app tortoise-y4mjjq
#    A single `fly secrets set` sets BOTH vars (new active + old retained):
#      fly secrets set REGISTRY_STREAM_KEY=<new> REGISTRY_STREAM_KEY_PREVIOUS=<old> --app tortoise-y4mjjq
# 2. Deploy to pick up the new secret value:
fly deploy --app tortoise-y4mjjq
# 3. VERIFY the rotation run: drill the OLDEST archive (must restore with
#    the RETAINED key — in-app, no manual decryption):
#      curl -m 900 -sS -X POST -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" \
#        -H "Content-Type: application/json" \
#        -d '{"org_id":"<team>","backup_key":"backups/<team>/.../dump.enc"}' \
#        https://api.premiselabs.co/v1/internal/backups/drill
# 4. AFTER the overlap window (old archives pruned/verified), purge the
#    retained key (second rotation does this automatically):
uv run python tools/rotate-backup-keys.py --role registry_stream \
  --purge --fly-app tortoise-y4mjjq
#    → fly secrets unset REGISTRY_STREAM_KEY_PREVIOUS --app tortoise-y4mjjq + deploy
```

> Pre-#2318 runbook note (corrected): old stream-key archives are NOT
> decryptable with `TORTOISE_BACKUP_KEY` after a rotation — each key is
> independent. Recovery requires the OLD key; with #2318 the old key is
> retained in-app (`REGISTRY_STREAM_KEY_PREVIOUS`) for the overlap window,
> so the drill path (above) replaces the old manual-decryption recovery.
> A second rotation drops the previous-previous key — verify old archives
> before rotating again.

**Rotating `TORTOISE_BACKUP_KEY`** (user-facing backups; GH-syncable): same
pattern with `--role backup`. `TORTOISE_BACKUP_KEY_PREVIOUS` is synced by
`deploy-hosted.yml` only when the GH secret is set (optional — a rotation
keeps the old value there until the overlap ends, then the operator clears
it from GitHub + Fly).

**Selfhost / file store:** `tools/rotate-backup-keys.py --role <role>
--store file --path <store>` rotates in place (atomic 0600 write, bounded
retention — active + one previous). `--purge` drops the retained version
post-overlap. Point the app at the store with `BACKUP_KEY_STORE=file` +
`BACKUP_KEY_STORE_PATH`.

**Verification (operator, post-setup):**

```bash
# Trigger a drill against the oldest archive to confirm the key works:
curl -m 900 -sS -X POST -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" \
  -H "Content-Type: application/json" \
  -d '{"org_id":"<team>","backup_key":"backups/<team>/.../dump.enc"}' \
  https://api.premiselabs.co/v1/internal/backups/drill
```

## Known residuals (accepted)

- **App down AND driver disabled simultaneously** — no alert (documented residual; reopen condition: first unattended app-down).
- **NEVER detection while the app is down** — daemon-only; a never-backed-up team during an outage is silent until recovery.
- **GH single-provider scheduling axis** — the driver terminates in GitHub; a GH incident delays backup triggers (the daemon still alerts).
- **R2 outage** — neither fabricates (UNKNOWN on fresh boot) nor silences (GH-search fallback + the driver's `R2_DOWN`/`R2_UNLISTABLE` filings) once a known-good baseline exists.
- **The probe outcome is not recorded in the incident `detail` (#8472)** — the watcher now files a listing failure at the right tier, but an incident body still does not say *which* probe produced the label, so a `R2_DOWN` arriving from the watcher is not self-explaining. The fault is filed and paged at the correct kind; only the evidence trail is thinner than the driver's. See §"The two R2 tiers (#3147)".

### Post-#2313 residuals (recorded 2026-09-06 audit — #2378)

- **Watcher heartbeat is per-team only** — `ops/watcher-heartbeat.json` carries the per-team tri-state; the watcher's per-graph states live in the daemon's in-process last-status (not persisted). Per-graph SWEEP outcomes (totals, failures, consecutive-error streaks) surface on `GET /v1/internal/backups/status` → `last_sweep` (#2372). A daemon restart loses the in-process per-graph watch until the next poll.
- **Legacy-flat mislabel under control-plane failure** — with the control plane down (or before a team's first legacy-flat classification index exists, ≤1 sweep after #2370 deploys), legacy flat archives on `GET /backups` fall back to the DEFAULT graph bucket even when they were C5-era custom dumps (#2370 index makes this the exception). Restore of a legacy flat custom archive is refused regardless (cross-graph guard).
- **Tombstoned-graph archive pools are never pruned** — per-graph prune runs only for enumerated ACTIVE graphs and the team-wide drain skips nested keys, so a deleted graph's `backups/{org_id}/{gid}/` pool accumulates until #2304's purge decision lands (its research item 4 covers backup-artifact disposition; the mechanism is recorded here).
- **Failing-default drain drops C5-era custom history (#2415)** — while the DEFAULT is failing, the sweep's legacy-flat cleanup prunes pre-#2313 custom-era FLAT dumps of ACTIVE customs that backed up THIS pass (their current data is protected by the same-run nested pool, but the flat was the custom's only PRE-cutover historical snapshot; tombstoned/errored/unresolvable flats are left in place — their disposition is #2304's purge decision).
