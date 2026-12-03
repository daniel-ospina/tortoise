# tortoise/pi-hooks — the Pi seam (capture + per-turn read)

This directory is the **Pi leg of the harness seams** — two independent
extensions, both written by `tortoise install pi`. Pi's only hook surface is an
extension (it has no `settings.json` shell-hook mechanism like Claude Code), so
the Pi seam is in-repo extensions instead of shell scripts. Pi loads **every**
top-level file under `~/.pi/agent/extensions/` as an extension, with no
basename dedupe, so the two halves are deliberately two files: folding them
together would make a capture-only install silently start injecting context.

| File | Role |
|---|---|
| `tortoise-capture.ts` | the CAPTURE extension (#3575) — install-probe on `session_start`, session filing on `session_shutdown` |
| `tortoise-capture.test.ts` | behavioral tests (`node --test tortoise/pi-hooks/tortoise-capture.test.ts`) |
| `tortoise-volunteer.ts` | the per-turn READ extension (**#2119**) — `before_agent_start` → the shared `tortoise volunteer` reflex → an injected `message` (silent by default, `display: true` renders the `surfaced` disclosure marker). A DEGRADED reflex (`degraded_reason`: `timeout` / `assembly_error` / `breaker_open`) now says so on the turn instead of injecting nothing silently (**#13039**), and one `volunteer:` health line per `session_start` reports the seam's own state. The re-measurement that made it possible is in `docs/research/2026-09-01-gbrain-learnings/platform-seams.md` |
| `tortoise-volunteer.test.ts` | its behavioral suite (`node --test tortoise/pi-hooks/tortoise-volunteer.test.ts`), including the CLI contract run for real against a fake `tortoise` on PATH |
| `store-sync.ts` | **#3515 — the store-sync BACKSTOP.** Reads Pi's own session `.jsonl` with a per-file cursor and ships it as `capture_lane: "store_sync"` through the SAME payload builder as the hook. Covers the death modes the in-process hook cannot see (SIGKILL, crash, closed terminal). Run by `tortoise store-sync`; also spawned detached on `session_start`, excluding the live session |
| `cursor-store.ts` | the per-file cursor: `tmp`+`fsync`+`rename`, a last-good `.bak`, and a **fail-closed** load. Advance-on-2xx ONLY, never on read |
| `store-sync.test.mjs` | the backstop's unit rows (`node --test tortoise/pi-hooks/store-sync.test.mjs`) — cursor math, partial tail, truncation/replacement, the shared branch contract, backoff classification |

The architecture these implement — the Pi lifecycle guarantees **as measured**, the
thirteen required pieces, the four exclusions and the two-part verification — is
`docs/architecture/PI-CAPTURE-ARCHITECTURE.md`.

## Install (done by the product, not by hand)

`HARNESS_INSTALL.pi` (and `HARNESS_CAPTURE_INSTALL.pi`) name the install
command — the product's own path, which copies this file into Pi's global
extension directory:

```bash
# The SUPPORTED install, and the only one this record ships: the product's own
# seam installer, which VERIFIES the end state and refuses — naming what it
# found — rather than reporting success while two producers stay registered.
# Its order is the safety property: the copies, then the legacy entry-point
# retirement, then the second producer's, so no failure can leave the box with
# no producer at all.
tortoise install pi
```

⛔ **A hand-copied duplicate of this procedure used to ship here, and it was
REMOVED rather than patched (#14342 round 9).** It re-implemented the
installer's shape analysis in shell, so it silently diverged from it on three
shapes a user can actually have: it renamed a `reflect-hook.ts` DIRECTORY to
`reflect-hook.ts.disabled` (which Pi still loads through the directory's
`index.ts`), it edited THROUGH a symlinked `.tortoise-capture.disabled` and so
renamed `index.ts` inside a foreign checkout, and it unlinked the legacy
producer symlink *before* the copies — the zero-producer window the installer
defers for a measured reason (`ENOSPC` on a fresh home). Each was a silent
non-fix, reported by nothing. A snippet that must reproduce the installer's
refusal conditions will drift again; the installer is the surface with the
tests, so it is the one that ships.

Pi auto-discovers `~/.pi/agent/extensions/*.ts` on the next start. Installing
the extensions *is* the opt-in — there is deliberately no `autoCapture`-style
default-false flag — and it is the one IN-REPO capture seam that reads no
`TORTOISE_CAPTURE`, unlike the in-repo Claude Code, Codex and Cursor hooks,
which file nothing until the machine sets `TORTOISE_CAPTURE=1` (#3615). The
READ half's opt-in is the same install (the W4 user-exposure posture recorded
in `platform-seams.md`: "per-turn injection ships behind the `install`
command"); `TORTOISE_VOLUNTEER_DISABLE=1` is its runtime kill switch and
`tortoise install pi --uninstall` removes only that file. Its own settings live
under a `volunteer` key in `~/.pi/agent/tortoise-config.json`
(`{"volunteer": {"display": true}}` renders the disclosure marker; the default
injects silently because a bubble per turn is a worse experience than the
whole seam being off). (The
agent-infra `reflect-hook` is a **second producer** and lives outside this repo:
until agent-infra `7e77470e4` (2026-10-16, #803) it uploaded on key presence
alone, and it now shares `extensions/shared/capture-gate.ts` — an explicit
`"cloud": true` opt-in *and* a key. The disposition of that copy, the measured
proof that it is **real code and not a symlink**, and **every module that must
move with the consolidation**, are in §Migration below.) The
server can still refuse the capture POST with a
409 while the organization has agent sessions switched off (Memory sources >
Agent sessions; that toggle is default-ON, ToS-covered, and can only refuse —
never enable).

## A degraded read is not an empty graph (#13039)

`POST /v1/context` is deliberately exempt from the transport wait bound so it can
fail **open** — `200`, an empty block, and `degraded_reason` (`timeout` |
`assembly_error` | `breaker_open`) instead of an error. The read seam used to
discard that reason, so a degraded turn looked exactly like "the graph holds
nothing relevant" — measured 4/4 on the hosted production graph on 2026-11-16.

Two things changed, and they are different surfaces:

- **the turn discloses it.** A degraded response injects
  `Tortoise memory unavailable this turn (degraded_reason=…) — … an empty memory
  here is NOT evidence that the graph holds nothing relevant.` — rendered on the
  transcript when `volunteer.display` is true, carried silently into the model's
  context when it is false (a `custom_message` enters the context either way). A
  partial block under degradation is kept and labelled best-effort. A clean-empty
  response stays **silent**, because routine silence is not a degradation.
- **the box reports it.** One `volunteer: …` line per `session_start`, mirroring
  the capture half's `capture: …`: `OK` (a transport resolved, nothing recorded),
  `DEGRADED (degraded_reason=…, N consecutive turns since …)`, `INERT` (nothing
  can run at all — the case an install fixes), `UNREADABLE` (the status record
  exists and cannot be read, so `OK` would be a claim with no evidence). The
  record is `~/.tortoise/volunteer-status.json`; a healthy turn clears the run
  and prints one `volunteer: RECOVERED` line.

⛔ The disclosure is **not** deduped. The digest guard exists for re-mentioned
GRAPH CONTENT; a run of identical degradations is precisely the shape that must
keep talking.

## Migration: the install must not leave two capture producers (#3713, #3512)

Pi's extension loader (`discoverExtensionsInDir` in `dist/core/extensions/loader.js`)
enumerates directory entries and does **no basename dedupe** — and, unlike the
package manager's `collectAutoExtensionEntries`, it applies **no dot-prefix
filter**: a top-level `tortoise-capture.ts` and
a `tortoise-capture/index.ts` are **two** independent extensions. On a host
that already has the legacy agent-infra extension at
`~/.pi/agent/extensions/tortoise-capture/` (a symlink to
`agent-infra/extensions/tortoise-capture/`, which registers its own
`agent_end` capture gated on `autoCapture`), installing this seam **alongside**
it makes both producers POST `/v1/sessions` for the same `session_id` —
doubled work, and the server's in-flight dedup hands the loser a 409.

The install step therefore disables the legacy entry — but only **after** the
replacement seam is written and verified, so a failed copy can never leave a box
with no producer at all:

- a **symlink** is unlinked (`rm`, no `-r`) — the agent-infra checkout it
  points at is untouched;
- a **real directory** is moved to `~/.pi/agent/extensions/.tortoise-capture.disabled`
  **and its entry point is retired inside it** (`index.ts` → `index.ts.disabled`).
  On the **upgrade** shape — an older install already performed the rename, so
  `tortoise-capture/` is gone and `.tortoise-capture.disabled/` is what is on
  disk — the entry point is retired *there*, with no second rename; that step
  runs **after** the replacement seam is verified, so a failed write never
  leaves a box with no producer at all.

⛔ **The dot prefix alone retires NOTHING, and this record claimed it did
(#14342).** Pi's `discoverExtensionsInDir` applies **no** dot-prefix filter: a
direct entry loads iff its name *ends with* `.ts`/`.js` (`isExtensionFile`), and
**every** subdirectory is resolved through `resolveExtensionEntries`
(`package.json` `pi.extensions`, else `index.ts`/`index.js`). So
`.tortoise-capture.disabled/index.ts` was a **loaded** extension — the guard
moved the producer aside and Pi kept registering it, leaving exactly the
duplication the guard exists to remove, plus a receipt that said otherwise. The
entry point is retired by the loader's own rule and the result is **asserted**:
a retirement that still loads fails the install rather than reporting success.
The same rule is why the second producer below is retired to
`reflect-hook.ts.disabled` — a name `isExtensionFile` rejects.

It never runs `rm -rf`. If you deliberately keep **both** producers, the
collision is the runtime problem tracked by **#3713** — the artifact-side
hardening (treat the server's `409 already in flight` as a benign "another
producer has this session_id" rather than `was NOT filed`, and/or a
server-side producer/idempotency key) belongs to that issue, **not** to this
install guard.

### The second producer, and the disposition of the agent-infra copy (#3512)

The guard above covers the legacy **directory**. The other producer agent-infra
installs is a **top-level file**, `~/.pi/agent/extensions/reflect-hook.ts` — a
second, independent extension whose only handler is the `session_shutdown`
(`quit`) capture: it writes a JSONL fallback into
`~/.tortoise/session-events/` and POSTs the same `/v1/sessions` endpoint.

**The installer disables it too, as of #14342.** After the capture artifact is
VERIFIED in place (`assert_seam_target`), `_disable_pi_second_producer` renames
it to `reflect-hook.ts.disabled` — a name Pi's loader does not load (it takes
top-level `*.ts` / `*.js`, so a `.disabled` suffix is not a loadable extension),
with the bytes preserved. A **directory** at that name is retired in place
instead (`index.ts` → `index.ts.disabled` inside it, directory name unchanged):
a suffixed *directory* is still resolved through its index file, so renaming it
would retire nothing. A retired copy that already exists is RE-ASSERTED
when its bytes are identical (the bytes survive at the retired path, so removing
the live duplicate destroys nothing — and the farm re-materializes this file, so
that is the steady state), and refused when they differ or when the retired path
is not a regular file. The
ORDERING is the safety property, not a style choice: disabling the other
producer before the replacement is verified would open a window with NO producer
at all, and capture silently stopping is worse than the duplication. A seam that
installs while both producers stay registered is reported as a failure, never as
a green install.

#### Why it is a duplicate — measured, not inferred (#14342)

On the reference box, 2026-11-25:

| | capture spool (this seam) | `session-events/` (reflect-hook) |
|---|---|---|
| sessions / records | 265 | 17 894 |
| writes when | every `turn_end` (plus `session_shutdown`) | `quit` only |
| on disk | 265 sessions' meta + turn logs | 22 day-files, 106 MB |
| filed by | `capture_spool` / `store_sync` | `session_events_drain` (the store-sync leg) |

**265 of 265** spool sessions were also in `session-events` — spool-only: zero.
Compared turn for turn: **179 byte-identical**, and the other **86 differ only
by the truncation marker** (the spool annotates a 5 000-character cut,
reflect-hook hard-slices), i.e. 1 415 559 vs 1 415 558 characters of content.
The four fields only reflect-hook records
(`metadata.team/projectRoot/prs/charCount`) are **dropped at filing time**:
`session_events_drain`'s payload builder forwards only
`harness`/`session_id`/`conversation`/`machine_id`/`source`/`model`. Nothing
unique reaches the graph — so this is a duplicate payload in a second substrate,
not a second capability.

#### The residual, stated

agent-infra's farm **re-materializes** `extensions/reflect-hook.ts` from its
`manifest.json` (entry 13), so this guard holds on a box where
`tortoise install pi` runs and is **reverted by the next farm sync** — observed:
every agent-infra extension carries the same farm mtime while a hand-disabled
copy keeps its own. The durable removal is the #3512 decision above (reduce
agent-infra's copy to a shim of `tortoise/pi-hooks/`, carrying no capture code
of its own), which is `daniel-ospina/agent-infra#1671`. Until that lands, the
installer's guard is the product-side answer and the farm is the reason it can
regress. The harder half, stated: any agent-infra release that EDITS
`reflect-hook.ts` lands new bytes, which the guard refuses (it will not delete
bytes it cannot prove are preserved) — so `tortoise install pi` fails on every
box until a human moves the retired copy aside, one box at a time. That is a
designed fail-closed choice, not a data-safety defect.

#### What this costs, stated — the `#10017` census authority

`tools/turn_parity_census.py` takes its local record from
`~/.tortoise/session-events/` (`--local-record-dir`) and its module records the
owner's ruling that *that substrate, not the hosted store, is the authority*.
Its only writer is `reflect-hook` — this seam writes `capture-spool/`. So a box
that installs this seam and disables the second producer keeps **no** record
rows, and a future census run has nothing to compare against. That is a
consequence of the recorded decision ("the authority is the local record"), not
a bug in this guard, so it is **disclosed rather than silently absorbed**: the
authority has to move (the census reading the spool, or this seam also emitting
the census record) before the census is meaningful on an installed box. Raised
on #14342; not decided here.

#### The shapes this guard does and does not cover

Covered, by the loader's rule: a top-level `reflect-hook.ts` (retired to
`.disabled`) and a directory entry point (retired to `index.ts.disabled`). A
directory declaring `pi.extensions` in `package.json` is **refused**, because
retiring its files would leave that manifest pointing at nothing — the operator
moves it aside.

Not covered, and named so it is not mistaken for coverage: a *variant* name
inside the extensions directory (`reflect-hook.ts.bak.ts`,
`reflect-hook.old/index.ts`) is a producer Pi loads, and neither guard touches
it. `agent-infra`'s `pi-bootstrap/cell-install.sh` has a by-pattern deny for
extension VARIANTS (`denied_extension_stem`) — and its deny list is
`(cmux-session.ts tortoise-capture)`, so it does **not** cover a
`reflect-hook*` variant either. Nothing currently refuses those: the hole is
named here so it is not mistaken for coverage.

⛔ **ONE MEASURED INSTANCE IS LIVE — IT EXECUTES, AND IT RESHAPES THE REAL
PRODUCER'S ENVIRONMENT.** The reference box carries
`extensions/reflect-hook.test.ts` beside the `reflect-hook.ts` this guard
retires (the provenance table in this README already lists it as a real file,
not a symlink). It is a loadable `*.ts` with the producer stem, so Pi's
`discoverExtensionsInDir` pushes it and the loader **runs the module at
startup**, then drops it for having no default export — agent-infra's whole
recorder suite executing inside every Pi start, whose tail is
`if (failed > 0) process.exit(1)`: a Pi that exits during extension load.

The suite also **assigns `process.env.TORTOISE_FALLBACK_DIR`** to a `mkdtemp`
directory it later deletes (`reflect-hook.test.ts:28`), and the real producer
binds that variable at module scope when it is imported (`reflect-hook.ts:61`,
`process.env.TORTOISE_FALLBACK_DIR || ~/.tortoise/session-events`). So whether
the LIVE producer's local record is diverted into a temp directory depends on
**load order** — and this is where this record states its own limit instead of
reassuring: on this box the consequence is NOT observed
(`~/.tortoise/session-events/<day>.jsonl` is still growing and no
`/tmp/reflect-hook-test-*` survives), so either the live startup path differs
from `discoverAndLoadExtensions` in a way not yet found, or those records are
written by a process that does not load the suite. **UNRESOLVED — do not read
this as harmless.**

What IS established: the suite swaps `fetch` out for its own run, so it cannot
file a duplicate *session*, and the install is not wrong to report green. It is
deliberately NOT added to `PI_SECOND_PRODUCER_OTHER_NAMES`: refusing on it would
make `tortoise install pi` red on that box for a file that cannot
double-capture. The durable fix belongs in **agent-infra: do not ship
`extensions/*.test.ts` into the live extensions directory** — not a wider guard
here.

#### Other records still describe the pre-install state

`docs/architecture/PI-CAPTURE-ARCHITECTURE.md` and the onboarding skills
(`tortoise/onboarding/SKILL.md`, mirrored under
`website/apps/dashboard/public/skills/`) describe `reflect-hook` as a live
producer. Those are dated measurements of a machine in its BOTH-producers state,
and they remain accurate about it — but on a box where this seam is installed
the producer is retired, so read them as the precondition this section removes.

The two surfaces a human actually **copies into a shell** — the install snippet
above and the dashboard's `PI_CAPTURE_INSTALL`
(`website/apps/dashboard/src/harnesses.js`, pinned by `harnesses.test.js` and the
wizard snapshots) — shipped the disproven dotfile rule as an instruction until
review round 8 of #14342: following them retired nothing. Both now name
`tortoise install pi`, which performs the entry-point retirement and the second
producer's, in that order — neither surface re-implements it. If
the routine changes, change all of them in one commit — a snippet that drifts
from this section is the false claim, not a stale measurement.

#### Residuals this guard does NOT close (filed as notes, not chased)

- **The legacy DIRECTORY has no convergence arm.** The farm's manifest also
  carries `extensions/tortoise-capture/`, so a copy-mode or second-clone farm
  can re-materialize the legacy directory after an install renamed it aside.
  The install then refuses (both names present) and — because that refusal
  returns early — the second producer's convergence never runs on that box, so
  `tortoise install pi` stays red until a human moves one aside, once per farm
  cycle. The measured reference box's farm denies that stem by name and
  converges green.
- **`legacy_extension_obstacle` mirrors every refusal it can EXPRESS, and the
  arms it cannot are named here.** It covers: the legacy rename collision, a
  symlinked `.tortoise-capture.disabled` that Pi still loads, the second
  producer's taken-name collision, a **symlinked or non-regular preservation
  target** at the second producer's retired name, a **still-loadable RETIRED
  name** for the second producer (a suffixed link to a directory, which refuses
  on every re-run), a loadable **`reflect-hook.js`** — the same producer under
  the other extension Pi accepts (`PI_SECOND_PRODUCER_OTHER_NAMES`) — and a
  **symlink to an index-bearing directory** at the second producer's name (the
  install renames the link and then still refuses, so it refuses on every run
  while mutating on each one).
  NOT mirrored, so `hooks status`/`doctor` can still name a verb that refuses
  for them: a manifest-declared or unreadable-`package.json` directory (at
  either producer's name), and an existing
  `index.ts.disabled`/`index.js.disabled` inside a directory producer.
  ⛔ **DERIVE THIS LIST FROM THE ARMS — DO NOT TRUST IT, AND DO NOT COUNT IT.**
  A count is what drifted before, and hand-maintenance drifted it again: an
  earlier revision of this bullet called two arms UNMIRRORED that the predicate
  had already gained (the still-loadable retired name, round 24; the symlinked
  preservation target, round 25) while omitting the `reflect-hook.js` arm
  entirely — and still closed with "it is the full set". The symlink-to-a-
  directory arm was a third instance: the installer refused (and renamed the
  link) on a shape the hint answered `''` for. Re-read
  :func:`legacy_extension_obstacle` before quoting it. The mirror is the one
  thing that drifts; that is its documented hazard, not a new one, and
  `test_pi_legacy_obstacle_matches_the_installers_own_refusal` pins the shape it
  covers.
- **A TOCTOU window** remains between the digest comparison and the
  `unlink()` in the re-assert arm; the farm never writes the retired path, so
  the window needs a concurrent writer on the same box.
- **A symlink at a producer path pointing at a DIRECTORY** is a genuinely
  awkward shape, and the earlier sentence here ("loaded by Pi as a file attempt
  (which fails)") was WRONG — measured against real Pi in round 20: a
  `*.ts`-named link to a directory IS registered when the target carries
  `index.ts`/`index.js` **or** a `package.json` `main`, and is ignored when the
  target carries only `pi.extensions` or nothing. Retiring it renames the LINK
  to `*.ts.disabled`, which is NON-suffixed, so Pi then resolves it through
  `resolveExtensionEntries` (manifest, else index) and **not** through `main`:
  an index-bearing target is therefore STILL loaded, the installer REFUSES
  (the renamed link is checked, not just the path it came from), and a
  `main`-only target becomes inert, so that install legitimately succeeds. A
  loaded link already at `PI_DISABLED_DIRNAME` is refused BEFORE any rename, so
  every re-run sees the same shape instead of the second run finding the name
  vacated and going green. The `index`-bearing form is not converged — a human
  moves it aside.
- **The loader rule is TRANSCRIBED, not executed, and nothing pins it to Pi's
  version.** `_pi_entry_is_loadable` (`tortoise/capture_install.py`)
  models `dist/core/extensions/loader.js`, and the test helper
  `_registered_producers` (`tests/test_capture_install.py`) models the
  same rule again. They share the MANIFEST reader (`_pi_manifest_entries`), so
  that half cannot drift between them — but the suffix test and the
  `index.ts`/`index.js` fallback are written twice, and
  `_assert_pi_entry_not_loadable` (`tortoise/capture_install.py`) grades
  the end state with the SAME function that decided the retirement, so it adds
  no independent signal. ⛔ **Measured against real Pi, not read off the source**
  (`discoverAndLoadExtensions`, `pi-coding-agent` 1.2.0): a ``reflect-hook.ts``
  that is a SYMLINK TO A DIRECTORY is **registered** when the target carries
  ``index.ts`` or a ``package.json`` ``main``, and is ignored when the target
  carries only ``pi.extensions`` or nothing at all — Pi pushes the path
  (``isFile() || isSymbolicLink()``) and then resolves the directory by NODE
  resolution, NOT through ``resolveExtensionEntries``. An earlier revision of
  this note claimed the opposite ("attempted as a file and counted as
  nothing") and the test oracle was made stricter to match; that was WRONG, and
  a stricter oracle is the LENIENT direction — it would let a regression that
  leaves the producer as a link to a directory pass the one-producer assertion
  while Pi registered two. **The oracle must never under-count.** The
  `pi.extensions`-only target is therefore correctly NOT counted by the oracle
  (it agrees with Pi there), while `_pi_entry_is_loadable` is deliberately
  coarser still: it answers loadable for that shape too, which is why the
  residual below refuses rather than retiring. Both are correct against the Pi measured on 2026-11-26:
  `isExtensionFile` is `endsWith('.ts') || endsWith('.js')`, and every
  subdirectory is resolved through `resolveExtensionEntries` (manifest, else
  `index.ts`/`index.js`) with **no dot-prefix filter** anywhere in
  `discoverExtensionsInDir`. ⛔ If a later Pi adds a dot filter —
  `collectAutoExtensionEntries` already has one, which is why the dot-prefix
  contrast is accurate today but not guaranteed — or renames the suffix rule,
  then `reflect-hook.ts.disabled` starts loading while every transcription still
  answers "not loadable": a GREEN install with TWO producers, and no test reds.
  **Re-measure the rule on every Pi bump.** The durable fix — pin it as a
  versioned fixture table consumed by both call sites, so a bump shows up as a
  diff to re-measure instead of as three transcriptions agreeing — is tracked as
  tortoise#14724 (agent-infra#1671 is the separate shim decision). This note is
  the tripwire until then.

#### The backlog is a decision, not a delete

Where the product seam is NOT installed, `session-events/` is the **only**
local capture on the box — so it is not a duplicate there, it is the sole copy,
and deleting it destroys undelivered work (the failure #10479 exists to
prevent). The order is: restore the product seam, then drain the backlog
through its existing store-sync leg, then apply a retention (seal/compress with
`tools/seal_session_events.py`) — never a delete to make a directory small.

#### The substrate is retired as a WRITE PATH, not as data (#3713)

The producer decision, stated once so a later lane does not re-litigate it:

- **The survivor is the product's own seam** (`tortoise/pi-hooks/`, the durable
  spool). It has a working drain, a content-derived `capture_key` that makes a
  second POST an upsert, and it is the artifact this repo ships.
- **The losers are retired in code, not by remembering to.** `#14695` extends
  the install's #3713 guard to agent-infra's `reflect-hook.ts`: after
  `assert_seam_target` has verified the replacement is on disk, it is renamed to
  `reflect-hook.ts.disabled` — a name Pi's loader does not load — so the retire
  is structural, not a setting. `tests/test_capture_install.py`'s
  `test_pi_install_leaves_exactly_one_registered_capture_producer` reads that
  through the loader's OWN rule, not an exact path.
  **⛔ The residual, stated rather than glossed:** the guard runs when
  *Tortoise's* installer runs, and agent-infra's farm is idempotent — it
  re-materialises `reflect-hook.ts` on a bootstrap (the one-shot-guard-vs-
  idempotent-farm finding this issue opened with). So "retired" holds from an
  install until the next farm sync, and the next install re-asserts it. Tortoise
  cannot stop a file it does not own from being written; the cross-repo fix is
  agent-infra#1671 (reduce both recorders to the shim) and the loader-rule
  tripwire is tortoise#14724. **This PR adds no third guard** — the owner
  rejected one, and a guard here would be the symptom-fix, not the fix.
- **What follows for `session-events/`: the WRITER goes, the DATA stays.**
  `reflect-hook` was the substrate's only writer, so retiring it makes this
  directory stop growing — and it stays exactly where it is. Every record keeps
  its drain (`tortoise/session_events_drain.py`), its seal
  (`tools/seal_session_events.py`) and now its dedupe
  (`tools/dedupe_session_events.py`). "Retire the producer" is not "delete the
  substrate", and ~73,500 of the owner box's 74,351 sessions exist nowhere else.

**MEASURED, 2026-12-02, and it confirms the thesis from the other side.** A cell
carrying exactly **one** producer (`reflect-hook.ts` present, the product seam
not installed):

```text
~/.tortoise/session-events/   36 settled day-files (today excluded), 137 MB
                              26,352 records
                              26,339 distinct session_ids
                                   0 redundant records
                                  13 unparsable lines (torn, preserved)
```

The box that filed #3713 carried **three** producers and 47,209 repeats (38 %).
This box carries one and zero. **The duplication is the two-producer defect, not
a property of the substrate** — which is why the purge below must be safe on a
box that has neither problem, and why `--check` doubles as the only executable
detector of the defect (a duplicate in this directory IS the signature of two
writes for one session).

#### Purging only the provably redundant (`tools/dedupe_session_events.py`)

The rule is **`(session_id, content_digest(conversation))`** — content equality,
deliberately STRICTER than the `same session_id + same turn count` measure the
issue offers. Two records can agree on the turn COUNT and disagree on the turns
(a resumed session, a truncated retry); dropping those is a silent loss dressed
as a dedupe, so the tool reports both measures independently and drops by the
strict one only. Nothing is destroyed: the redundant copies move to
`.dedupe/<stamp>/` (gzip, per-line sha256, round-trip verified before the day
file is published) and `--restore` puts them back.

⛔ **The non-obvious constraint: a rewrite may not cause a SKIP.** The drain's
cursor is a consumed-record COUNT bound to `(device, inode)`, so dropping a
record from a file it has partly consumed would shift that index and skip
records that were never filed. The rewrite therefore publishes onto a **new
inode**, which makes the drain's own `_Cursor.note_identity` reset that day's
index space — the cost is a re-read (a re-POST the server upserts on
`session_id`), not a lost capture. An in-place truncate-and-rewrite is the
data-loss bug this design exists to avoid, and
`tests/test_3713_one_capture_producer.py` pins the inode change directly.

**MEASURED on a copy of this box's real 137 MB corpus, with the two-producer
shape injected onto real records (9,612 copies re-appended across 12 days):**

| | records | bytes | distinct `(session_id, turns)` | unparsable |
|---|---|---|---|---|
| before | 35,529 | 179,043,717 | 26,339 | 15 |
| after | 26,354 | 137,024,031 | **26,339** | **15** |

9,175 copies moved (42,019,686 bytes), 11.7 MB retained in the quarantine, and
`--verify` confirmed **all 9,175 dropped captures still resolve**. The distinct
set is unchanged on both sides — which is the invariant, and it is why "74,351
distinct minus 47,209 repeats" is arithmetic rather than evidence. Two duplicate
*torn* lines were deliberately NOT dropped: a line with no identity can never be
proven redundant, so the fail-closed direction wins over the byte count.

**Its egress gate changed under this record.** Until agent-infra `7e77470e4`
(2026-10-16 UTC, agent-infra #803 / #848) `reflect-hook` uploaded whenever the API
key was present; it now shares `extensions/shared/capture-gate.ts` with the
other recorder — an explicit `"cloud": true` in the operator config *and* a
key, with env (`TORTOISE_CAPTURE_CLOUD=0`) and a repo-local
`{"cloud": false}` able to **deny only**. Re-measured **2026-10-17** against
`agent-infra@origin/main`, so that a lane does not have to trust a description:

| In `agent-infra` | Measured 2026-10-17 |
|---|---|
| `extensions/tortoise-capture/index.ts` + `index.test.ts` | **real files** (33,983 B + 39,290 B) — **not** a shim, **not** a symlink |
| `extensions/reflect-hook.ts` + `reflect-hook.test.ts` | **real files** (16,758 B + 21,584 B) — **not** a symlink |
| `extensions/shared/capture-gate.ts` | **added by agent-infra#803** — the one egress gate both recorders now share; imported by both recorders and by both recorder suites (`reflect-hook.test.ts`, `tortoise-capture/index.test.ts`) |
| `extensions/shared/capture-attribution.ts` | imported by both recorders and by `reflect-hook.test.ts` — no other extension imports it |
| CI | `reflect-hook.test.ts` has its own step in agent-infra's `.github/workflows/ci-main.yml` (agent-infra#611), and both `shared/*.test.ts` suites run through that job's `extensions/shared/*.test.ts` glob; `tortoise-capture/index.test.ts` is executed by **no** agent-infra workflow — the extension glob is `extensions/*/test*.mjs`, which does not match a `.ts` file |
| Ship-list | `manifest.json` lists **both** (`reflect-hook.ts`, `tortoise-capture/`), so `bin/agent-infra.js` materializes both on a farm machine |

**What must move with the consolidation — the complete inventory, measured.**
Both recorders import **both** shared modules: `extensions/tortoise-capture/index.ts`
imports `../shared/capture-attribution.js` + `../shared/capture-gate.js`, and
`extensions/reflect-hook.ts` imports `./shared/capture-attribution.js` +
`./shared/capture-gate.js`; **no other agent-infra extension imports either**.
A reducer who moves only `capture-attribution.ts` — the single module this
record named before `7e77470e4` added the gate — leaves both recorders
importing a module that is no longer beside them: exactly the "capture
installed but unwired" window the PR ordering in
`daniel-ospina/agent-infra#1671` exists to prevent.

**The modules' own suites move with them, and each recorder's suite with its
owner.** The inventory above is the runtime half; the test half is the same
pair, and it is CI-executed: `extensions/shared/capture-gate.test.ts` (20,873 B)
and `extensions/shared/capture-attribution.test.ts` (18,073 B) both import the
module they sit beside, and both run through the `extensions/shared/*.test.ts`
glob in `ci-main.yml`. Move the two `.ts` modules and leave these two behind and
agent-infra's CI goes red on a missing import — the mirror of the unwired
window, in the test half. Each recorder's own suite
(`tortoise-capture/index.test.ts`, `reflect-hook.test.ts`) moves with **its**
body, i.e. with the consolidation that is **#3515**'s.

**The disposition (recorded decision for #3512):** the agent-infra copy is **kept
as a shim** — it is reduced to a pointer at this directory and carries **no
capture code of its own**, so it cannot drift; the farm workflow keeps working
without a second code path. **Deletion is a later step, not this decision**, and
its trigger is the first product release that ships this extension as the
install source. The shim's "source of truth is `tortoise/pi-hooks/`" marker
**cannot live in the shim itself** — a symlink has no content — so it belongs in
a **sibling file** beside it.

> **Current state: the shim is the TARGET, not a description of the repo.**
> Measured 2026-10-17 (table above), **no copy is a shim yet** — both recorders
> are real files on `agent-infra@origin/main`. Their CI coverage is **not**
> equal, and the table above says so: `reflect-hook.test.ts` has its own
> `ci-main.yml` step, while `tortoise-capture/index.test.ts` is executed by
> **no** agent-infra workflow (the extension glob is `extensions/*/test*.mjs`,
> which does not match a `.ts` file). Reading "kept as a shim" as already-done
> is how a lane skips the reduction and leaves two live producers; the
> reduction itself is `daniel-ospina/agent-infra#1671`, and it is **open**.

The cross-repo deliverable (the shim, the dev-machine repoint and the **PR
ordering** so no window exists where capture is installed but unwired) is
**daniel-ospina/agent-infra#1671**. The **consolidation of the two recorder
bodies into ONE** is **#3515**'s — the hybrid architecture is what defines the
single recorder's shape — and the product-side handling of a live **second**
producer (this one, and the legacy directory above) is **#3713**'s.

The product half is already landed: the extension here is the artifact
`capture_install._install_pi` writes, it ships in the wheel, and
`tests/test_pi_capture_disposition.py` pins the **README** half of the record
(`#3512`) against this tree, so a `tortoise/pi-hooks/` edit cannot name a home
that does not exist. (The plan's own copy of the record is covered by the #3554
carve-out in `tools/ci_selection.py`: a plan-only edit selects `core` and runs
`test_pi_capture_disposition.py`, which pins the plan's copy too.)

## Verification — what is executable, what is manual-only

**This section is the canonical statement of the Pi verification status** — procedure, actor, pass
condition and blockers. Where another artifact summarizes it, this section governs.

### Executably verified (hermetic, runs in CI)

| Check | What it proves |
|---|---|
| `node --test tortoise/pi-hooks/tortoise-capture.test.ts` | the extension's full hermetic suite — `extractTurns`, truncation, payload, credential precedence, the spool, and the real `session_start` / `session_shutdown` handlers fired against a mock `pi` with an injected `fetch` (no network, no LLM) |
| `tests/test_pi_capture_hooks.py` | the source pins **plus the installed artifact**: it installs the seam into a temp `HOME` and loads/fires the file `capture_install` writes, asserting the capture receipt. A sibling anti-vacuity test proves that check would fail on a non-self-contained install |

`tests/test_pi_capture_hooks.py` is registered under `core` (and `onboarding`); a change under
`tortoise/pi-hooks/` selects `core` via the `tortoise/` fallback, so the guard runs on the PR that
edits the seam.

The `node`-backed checks need **Node ≥ 22.18** (default-on TypeScript type stripping and module-syntax

detection — this suite passes **no** `--experimental-strip-types` flag, so its floor tracks the version
where stripping became the default rather than the version that first accepted the flag).
Locally they *skip* when Node is missing or older, because the source-level pins above still ran. In
**CI the two installed-artifact checks FAIL instead of skipping** — they are the only executable proof
that the seam works at its install location, so a runner that cannot run them must fail by name rather
than report green with the check silently absent. The gate is self-enforcing: it fails whenever `CI`
is set, so no CI lane can execute this file without a usable Node and still report green — which is why
the lane that provisions Node (`actions/setup-node@v4`, Node 22) is not restated here as a claim to
keep in sync. The shape is the one `tests/test_pack_shipping_wheel.py` uses for its toolchain-gated
pack gate; the fail-never-skip ruling it serves is `bff_test_helpers.require_toolchain` (#3501), which
always fails and takes an explicit named opt-out (`AUTH_ALLOW_NO_TOOLCHAIN`) rather than a CI branch.
The pre-existing source-suite check (`test_extension_behavioral_suite`) keeps its own skip contract and
is deliberately **not** routed through that gate.

### Manual-only

**That a real `pi` process loads the installed extension and calls `turn_end` / `session_shutdown`
against the live API.** This needs a live harness and an LLM call, so it is not CI-able.

Procedure — run at release/installation time by a maintainer with a live `pi` install and a capture
credential (at 2026-09-22, the **B1 lane**, which owns objective 1's exit evidence:
`~/.pi/agent/state/lane-reports/B1-LIVE-FOUR-HARNESS-2026-09-22.md`):

1. Ensure `TORTOISE_API_KEY` is set and the organization's Agent-sessions toggle is **on** (otherwise
   the server refuses the capture with a 409 and no receipt prints).
2. Run a non-dogfood session with only this seam loaded:

   ```bash
   pi --no-extensions -e ~/.pi/agent/extensions/tortoise-capture.ts -p "<trivial prompt>"
   ```

   `--no-extensions` disables discovery **and** settings-registered extensions, so the probe is
   single-producer even on a host carrying the legacy `tortoise-capture/` (`#3713`).
3. **Pass condition = `retrievable` — read the specific captured content back.** A row in
   `GET /v1/sessions` alone proves only `captured` (the write landed), never `retrievable`. The
   authoritative session-scoped read is `GET /v1/sessions/{id}` (turns + extracted points). The
   alternative the scoping evidence measured — `GET /v1/search?q=<a distinctive phrase from the
   captured turns>` — is a **graph-wide** ranked read, not a session read: it proves `retrievable`
   only when a hit's `sessionId` equals the probed session's id, never from a non-empty result set
   alone. The `[tortoise-capture] captured session(s) → <apiUrl> (filed N≥1)` line is
   supporting evidence (a 2xx is implied, not printed).
4. **A read-back 504 is `UNMEASURABLE` — never PASS, never FAIL** (the read path is query-dependent,
   `#4661`). **No receipt line while the session IS present in `GET /v1/sessions` is the `#4675`
   post-commit-504 false negative, not a seam failure** — never score it FAIL; attempt the content
   read-back, else `UNMEASURABLE`.

### Blockers on a live verdict

- **`#4661`** — the read path 504s; a read-back is UNMEASURABLE.
- **`#4675`** — a post-commit 504 is indistinguishable from a pre-commit one, so the client records
  no receipt for a session that DID land (the client's terminality rule).
- **`#3713`** — launch-blocking for the claim *"Pi capture works"* (recorded decision
  2026-09-22T17:20Z), **not** for a clean-machine install; its sequencing blocker `#3971` has merged
  (`73acefddf`).

Until `#4661` and `#4675` are resolved the live leg can yield **no verdict**, so objective 1's
done-state must not read as verified. Automating the probe into `session verify` is **`#4710`**; the
version-contract route to stale-install detection is **`#4680`**.

## Configuration

The extension reads `TORTOISE_API_KEY` / `TORTOISE_API_URL` from the
environment (both are already required by the Pi MCP setup), falling back to
`~/.pi/agent/tortoise-config.json` (`apiKey` / `apiUrl`). The key and the URL
are **co-sourced** (mirroring `tortoise/__main__.py::_resolve_config_path`, issue
`#2369` D1.1): an env key may use the env URL, but a **file**-sourced key
always resolves its URL from the same file or the built-in default — a
poisoned `TORTOISE_API_URL` can never redirect a stored credential (and the
captured conversations) to another host. The **hook lane** requires no local
`tortoise` CLI or Python install, and there is **no `agent-infra` dependency** —
`agent-infra` is not shipped to users.

⚠️ **The per-turn READ half resolves its key differently, on purpose.** This
page covers BOTH Pi halves (see the file table at the top), and for
`tortoise-volunteer.ts` an env-only `TORTOISE_API_KEY` is **not** a credential:
the key is read from `~/.pi/agent/tortoise-config.json` only, and its `apiUrl`
comes from that same file or the built-in default (`#2369` D1b — the posture
`tortoise volunteer` itself takes via `include_env=False`). So exporting only
`TORTOISE_API_KEY` gives you the **capture** seam hosted and the **read** seam
local. To run the read seam hosted, put `apiKey` in that JSON file. This
divergence from `tortoise-capture.ts` is recorded, not an oversight: a bare env
key must never authorize transmitting prompt text from a per-turn seam.

The **store-sync backstop** is different: it is run by `tortoise store-sync`, so it
needs to *resolve* the `tortoise` CLI. It does not need a console script on `PATH`;
the chain (#15002), in order, is:

1. `$TORTOISE_CLI` — **only if it is executable**; a stale or typo'd value is
   IGNORED (and the log says so) rather than allowed to shadow a working CLI.
   `$TORTOISE_BIN` is deliberately not an input: the shell hooks *assign* it, so
   an ambient value is a leftover from another shell, not a request.
2. `tortoise` on `PATH`.
3. The checkout a **shell-hook** install recorded in `~/.tortoise/hook-src-dir`,
   then `$TORTOISE_SRC_DIR` — running that checkout's `.venv/bin/tortoise` if it
   has one, else `python -m tortoise` with the checkout as its working directory
   and an interpreter chosen as: the checkout's `.venv/bin/python`, then
   `$PYTHON_BIN` (the remedy the shell hooks' own recovery text prescribes), then
   `python3`/`python` from `PATH`.

Rung 3's first source needs an owner: it is written by the **shell-hook**
installer (Claude/Cursor/Codex), and a **Pi-only install writes no record at all**
— `get_layout_optional("pi")` is `None` by design, so
`hook_install.record_hook_src_dir_for_install` returns `False` without writing
anything (#4680). On such a box the record is simply absent and
`$TORTOISE_SRC_DIR` is the way to hand the sweep a checkout without installing
`tortoise` on `PATH`.

On **Windows** every rung follows the platform's shape instead of the POSIX one:
`tortoise` and `tortoise.exe` are probed (a `pip` console script carries the
extension), "executable" means the file **exists** — libuv reports `0o666`/`0o444`
for a runnable `tortoise.exe`, so an exec-bit test would reject every candidate and
recreate `cli_missing` — `PATH` is split on `;`, and a checkout's venv script is
`.venv\Scripts\tortoise.exe` with `.venv\Scripts\python.exe` as the interpreter.
An `npm`-style `tortoise.cmd`/`.bat` is a **second** rung, run through `ComSpec`
(`/d /s /c`), because `spawn` refuses a batch target outright (`UV_EINVAL`) —
finding one and then handing it to `spawn` would record `cli_unrunnable` and leave
the backstop inert. (This resolver replaced a bare `spawn("tortoise")`, which let
libuv resolve through `PATHEXT`; keeping that working is why the platform, not the
host, decides what a console script is and how it must be started.)

The resolution it chose is recorded in `<spool-parent>/capture-status.log` —
`~/.tortoise/capture-status.log` under the default spool, and NOT that path under
`TORTOISE_CAPTURE_SPOOL_DIR` (the log sits beside the spool it describes, which is
the same rule the health lines below follow). Only
when **none** of those resolve is the backstop **inert** — the SIGKILL/crash
recovery in this document does not happen then, and the signal is one warning per
process (``store-sync sweep: no `tortoise` CLI resolved …`` — see
`tortoise-capture.ts`).

This is the same SHAPE as the shell hooks' chain, not a port: `$TORTOISE_CLI` is
an input here only (no hook reads it), and the recorded `hook-src-dir` — where it
exists — is tried before `$TORTOISE_SRC_DIR` because this seam installs under
`~/.pi/agent/extensions/`, where `$HOME` is not a checkout.

It resolves a candidate that EXISTS and is EXECUTABLE; it does not run a probe (a
blocking python spawn on the `session_start` path is what the `setImmediate` here
exists to avoid). So a candidate that starts and then cannot import reports its own
non-zero exit, and one that cannot exec at all reports `cli_unrunnable` — never
`cli_missing`, which would send you to install a script you already have.

Recognising the CLI is not the same as being able to FILE: a stored credential
the server rejects, or capture consent that was never given, leaves the spool
backed up with the resolver working perfectly. `tortoise store-sync --json` names
both (an `HTTP 401` on the first POST, or the spool leg's `declined`).

## Relation to the other capture surfaces

- `tortoise/claude-hooks/` — the Claude Code seam (SessionStart/SessionEnd
  shell hooks).
- `tortoise-capture.ts` (here) — the Pi seam. It POSTs to the same
  `/v1/sessions` endpoint with the same `harness` / `session_id` /
  `conversation` shape as `tortoise session capture`, so server-side
  idempotency and extraction are identical.
- `tortoise sessions import --harness pi --file <session.jsonl>` — historical
  backfill (separate from live capture).

## Capture reliability: the durable spool (#3963)

Capture is **not** session-end-only. The extension keeps the cadence the field
converges on — **cheap capture frequently, costly extraction deferred**:

| Pi event | Action |
|---|---|
| `session_start` | install probe **and** replay: file any session still in the spool (an interrupted/laptop-closed session is filed here) |
| `turn_end` | **append** the new turn(s) to the local spool (no network) |
| `agent_end` | snapshot + retry **other** sessions' pending filings (never the live one) |
| `session_shutdown` | snapshot the final turns, then the **final flush** |

The spool lives at `~/.tortoise/capture-spool/` (override
`TORTOISE_CAPTURE_SPOOL_DIR`): per session a small meta file plus an
**append-only** `*.turns.jsonl`. It is bounded by **count and bytes** — never a
TTL: #3870 (owner) ruled the spool is kept until the user deletes it, so a
count/byte ceiling evicts and **records the reason** in `discarded.jsonl`. The
victim is the **safe** loss first: an entry whose content is already on the wire
(`filed_key == capture_key`, same lane and stamp) is reaped before any unfiled
entry, which is the only copy of an undelivered conversation (#6388). Within a
class the order is oldest-first, and the entry just written is never evicted. A
quarantined turn log (`*.turns.jsonl.orphan[N]`) goes first even among those: a
corrupt meta moved it out of every scan, so no drain can file it and no reader
can list it — the safest loss of the three — and its record says `UNREACHABLE`,
with the class it cannot know left as `unknown` (the corrupt meta, the only copy of
the filing stamp, is removed when the log is quarantined).

Idempotency is `session_id` (the server's upsert key) plus a content-addressed
client key `sha256(session_id \0 sha256(turns))`, so replaying the same spool
files one session and issues one POST. Transient failures (network / 5xx /
retryable 4xx / #3713's in-flight 409) back off and retry; a permanent 4xx is
recorded **with a reason** and the entry is marked terminal and KEPT (never
unlinked — #7708), so a refused capture is never silently destroyed. A terminal
entry is skipped by later drains; clear the mark with
`tortoise session drain --retry-terminal` once the refusal's cause is fixed.

The Claude Code leg implements the same contract in `tortoise/capture_spool.py`,
wired through `tortoise session capture` (write-before-upload) and
`tortoise session drain` (run by `session-start.sh`). See
`docs/plans/2026-09-17-3963-capture-spool.md`.

### The drain is bounded, and a blocked box says so (#2100)

A capture feature is observability: it must never be able to make a machine's
capacity unusable. It could, and did — agent-infra#2100 measured one cloud cell
whose spool had grown to 3.3 MB / 320 **quota-deferred** entries, where every
lane produced 259–262 B of banner-only output and looked dead while two sibling
boxes ran normally.

Three properties close that, and they are all pinned in the suite:

- **Nothing the handlers do AFTER the durable snapshot runs on the tick Pi
  awaits.** `session_start` and `agent_end` write their snapshot inline (that is
  the #3963 durability guarantee — a kill must not lose the turn) and then only
  *schedule* (`setImmediate`) the health line and the replay. Fire-and-forget
  alone was not enough: an `async` body runs synchronously up to its first
  `await`, so `void flush(…)` still charged the spool scan and its turn reads to
  the turn's critical path.
  `session_shutdown` is the exception by nature — Pi runs it before exit — so
  there the bounds are what protect the exit, and the *live* session is filed
  first (one `onlySessionId` pass) rather than ranked behind older entries it
  can only be filed by shutdown.
- **One pass is bounded.** At most `FLUSH_MAX_ATTEMPTS` (8) POSTs and
  `FLUSH_BUDGET_MS` (5 s) of wall clock, checked between entries (never
  mid-POST, so a completed attempt's outcome is always recorded). Entries the
  pass never reached stay queued — counted as `remaining` and continued in the
  background on an `unref()`d timer, so a pending continuation can never keep a
  finished Pi process alive either. Removal on the bound is the spool's own
  count/byte ceiling, unchanged.
- **A quota refusal is a NAMED state, not a growing backlog.** The first 402
  carrying one of the server's categories (`quota_exceeded` for the plan
  allowance, `cohort_cost_cap` for the org spend cap — the two are named
  separately, because a spend cap reported as "quota" sends the owner to buy a
  plan that cannot lift it) stops the pass (the remaining entries cannot
  succeed either) and is recorded in `<spool>/status.json`, so the *next*
  process reports it without re-POSTing to rediscover it. A filed entry clears
  the marker — a stale `BLOCKED` would be its own lie — and so does observing
  nothing pending at all (see below).

Every `session_start` reports exactly one health line, which is the per-box
surface an operator (or a lane log that produced 259 B) reads. Where it is
reported depends on the session (#15002): with an interactive UI it goes to the
terminal's **status bar** (`ctx.ui.setStatus`) and to
`<spool-parent>/capture-status.log` — never to the console. `console.log` was
never an inert log channel here: in an **interactive** session nothing redirects
it — `dist/main.js` calls `takeOverStdout()` only when
`appMode !== "interactive"` — so the write goes straight to the terminal Pi's TUI
is drawing on, which is how an extension's line landed in the middle of what the
user was typing. The core API behind the redirect
(`dist/core/output-guard.js::takeOverStdout()`, which rewrites
`process.stdout.write` onto **stderr**) is what governs the OTHER mode: a
headless run (`pi -p`) has no UI to bind, so its console output is **stderr**, the
log stream a lane captures — and there the rate limit does not apply, because it
exists to keep a FOOTER from strobing and no footer is bound.
With a UI bound, the line is reported on a CHANGE only, and a plain update held
back by `STATUS_MIN_INTERVAL_MS` is **shown** when the interval elapses, not
dropped; a failure is never held back and does not open the window, so the health
line that follows it is shown too.

```text
capture: OK (0 queued)
capture: DRAINING (12 queued)
capture: BLOCKED (320 queued, 402 quota)
capture: INACTIVE (no TORTOISE_API_KEY, 3 queued)
capture: UNREADABLE (cannot list …/capture-spool/entries)
```

The store-sync backstop that shares this directory (`~/.tortoise/store-sync/`)
appends up to two terms to whichever of those states it finds, and the Python
leg prints the **same** string (`, 2 store-sync dead-lettered` — a permanent
refusal crossed a per-file cursor, so those turns never re-ship; and
`, store-sync FAILED (node_unavailable)` — the last sweep ran and failed, so the
crash/kill recovery is inert). Both come from the receipt's substrates, and the
production spawn discards the receipt, so the line is where they have to appear:

```text
capture: OK (0 queued), 2 store-sync dead-lettered, store-sync FAILED (node_unavailable)
```

`queued` is **pending** work — recomputed from the spool on every call as
entries that are neither FILED (the server already accepted exactly that
content; the entry is kept, not unlinked) nor TERMINAL (kept, never retried — see
`#7708`). Counting raw meta files would count spool *occupancy*, which only grows
on a healthy box: `OK (0 queued)` would never print and `BLOCKED` could never
clear. The recorded marker is only trusted while something is still pending, so
a quota that has since lifted, or a spool another leg has drained, cannot keep
claiming a block — nothing pending reads `OK` and clears the marker.

The Python leg's `flush_spool` carries no attempt cap or budget of its own: it
runs on explicit commands (`session capture`, `session drain`), never on a turn
path — `claude-hooks/session-start.sh` backgrounds the drain with
`nohup … >/dev/null 2>&1 &`, which is why this defect was Pi-only. It shares
everything else with the Pi leg, because both write the same spool **and the
same `<spool>/status.json`**: the same named `blocked` state (same two 402
categories, classified by STATUS and the server's code, never by prose) and the
same health line, byte for byte (a parity test executes this TypeScript against
a directory the Python leg wrote). That is deliberate — two records, or two
spellings, would let the two surfaces of one box disagree about whether it is
blocked, which is the false PASS #2100 removes.

Operators reach the same line from the CLI: `tortoise session health` prints it
(local-only, no credential, always exits 0 — the blocked box is exactly the one
that must be able to answer), `tortoise doctor` carries it as a `Capture spool`
row (`❌` blocked, `⚠️` unreadable, `ℹ️` draining/inactive — a pending capture on
a live box and a keyless install are normal states, and painting them as
warnings is how a real block gets ignored), and a hand-run `session drain` prints
it to stderr when the spool is blocked or unreadable.
