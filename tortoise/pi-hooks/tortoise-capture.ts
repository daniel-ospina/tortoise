// tortoise-hook-version: 52
// Generation 52 (#14508, #14518): the drain claim takedown restores a regular
// claim whose read-back failed instead of deleting the only copy, `reclaim`
// treats a failed write as "re-read the claim" rather than blaming a peer, and
// the holder line now carries the lease deadline and claim path like Python's.
// Generation 48 (#11674) covers the storage-deferred and processing-paused
// backlog modes from #17698 (05d55bc804).
//
// tortoise-capture — the in-repo Pi capture extension (#3575, #1727 T1).
//
// The `tortoise-hook-version` marker above is the install-contract generation
// for this seam (see tortoise/hook_install.py): column-0, one per file, bumped
// on ANY behavioural edit. It is what lets `tortoise session verify --harness
// pi` tell an already-installed copy that it is stale — before #4680 the Pi
// seam carried no marker at all, so a copy predating a seam change kept
// capturing with the old logic: `session verify` called it UNVERIFIABLE-IN-CI
// rather than STALE, and `tortoise doctor` printed no freshness row for it at
// all. Generation 1 is the first contract for this seam.
//
// Generation 2 (#4897): `extractTurns` no longer cuts a >TURN_MAX_CHARS turn
// SILENTLY. A clipped turn now carries a truncation marker with its true
// length (see `clipTurnContent`), so the bytes this seam POSTs changed and
// every already-installed generation-1 copy must read as stale and be
// reinstalled — an old copy would keep storing an unmarked 5,000-char wall.
//
// Generation 3 (#5109): `resolveConfig` now WARNS (once per path, stderr, path
// + mode only, never refusing) when the FILE-sourced credential store is
// group/other-readable — the read side of a store our writers pin `0600`. That
// is a behavioural edit to this artifact, so the generation moves with it: an
// already-installed generation-2 copy must read as STALE (`found < expected`),
// not as `modified-artifact` ("marker matches but its bytes differ — local
// edit"), which would tell every existing Pi user they had edited a file they
// never touched and make the generation number incomparable across installs.
// Any later behavioural edit here moves it again — the marker is the install
// contract, not a changelog (see `hook_install.detect_artifact_install`).
//
// Generation 4 (#3512): a PROSE-ONLY edit — the note below said the second
// producer (`agent-infra`'s `reflect-hook`) was ungated, which agent-infra
// `7e77470e4` (2026-10-16, #803) had already closed by putting both recorders
// on `extensions/shared/capture-gate.ts`. No line of behaviour changed here,
// and the generation moves anyway, because `detect_artifact_install` compares
// BYTES once the markers agree: an installed generation-3 copy carrying the
// old comment would otherwise read as `modified-artifact` ("marker matches (3)
// but its bytes differ — local edit") — an accusation against a file the user
// never touched, which is exactly the harm this marker exists to prevent. A
// bump makes it read as STALE ("reinstall"), the correct advice whenever the
// shipped bytes move. `session verify`'s "it captures with older logic"
// wording is imprecise for this one generation; the classification and the
// repair it prompts are right.
//
// Generation 21 (#11802): the capture drain stops DESTROYING a spool entry it
// could not read. Reading and parsing were one `catch`, so a `PermissionError`
// at `open` was recorded as "meta is not valid JSON" — a claim about bytes the
// process never opened — and the transcript was quarantined while the meta (the
// only copy of the session id, the capture instant and the retry state) was
// unlinked. 1,356 of 3,384 lost sessions were this class. A read refusal is now
// `meta_unreadable`, RETAINED and retryable with both files left in place; only
// a real parse failure keeps the quarantine path. A behavioural edit, so the
// generation moves with it: a generation-20 install must read as STALE
// ("reinstall"), never as `modified-artifact` ("local edit"). Both halves of the
// Pi seam move together — `contract_version_for("pi")` grades them as ONE
// contract.
// Generation 35 (#15002): the two defects the owner read off his own pane.
// (1) STATUS AND DIAGNOSTIC LINES NO LONGER GO TO THE CONSOLE when an
// interactive UI is bound — every `log()`/`warn()` now routes to
// `ctx.ui.setStatus` (the footer) plus `<spool-parent>/capture-status.log`, on a
// CHANGE only and rate-limited. `console.log` was never an inert log channel
// here: in an INTERACTIVE session nothing redirects it — `dist/main.js` calls
// `takeOverStdout()` only when `appMode !== "interactive"` — so the write lands
// on the same terminal Pi's TUI is drawing on, which is why an extension's
// console lines interleaved with the editor. The output guard behind the
// redirect (`dist/core/output-guard.js::takeOverStdout()`, which rewrites
// `process.stdout.write` onto **stderr**) governs the OTHER mode: a headless run
// (`pi -p`) binds no UI, so its console channel is stderr — the log stream a lane
// captures. No message is deleted — failures are shown in the footer and
// recorded on disk.
// (2) THE RECOVERY SWEEP RESOLVES THE CLI — `spawn("tortoise")` was a bare PATH
// lookup, so on a box whose CLI is only `python -m tortoise` (no console script)
// it raised ENOENT and recorded `cli_missing` forever, leaving the crash/kill
// recovery backstop INERT. `resolveTortoiseCli` resolves through the same SHAPE
// of chain the repo's own shell hooks use (`tortoise/claude-hooks/session-turn.sh`),
// adapted for a seam installed at `<home>/.pi/agent/extensions/`: a usable
// `$TORTOISE_CLI` → `tortoise` on PATH → the checkout a SHELL-hook install recorded
// in `<home>/.tortoise/hook-src-dir` (a `pi` install writes none, #4680), then
// `$TORTOISE_SRC_DIR` (its `.venv/bin/tortoise`
// first, then `$PYTHON_BIN` / `python3` / `python` with `-m tortoise` and that
// checkout as cwd). It resolves a candidate that EXISTS and is EXECUTABLE — it
// does not run a probe (see the boxed contract on the function), so a candidate
// that starts and cannot run reports its own non-zero exit and one that cannot
// exec reports `cli_unrunnable`. It never marks a spool entry terminal.
// Generation 24 (#13039): the capture half's bytes move ONLY so the pair can
// share one contract number — the behaviour change is entirely in
// `tortoise-volunteer.ts` (the per-turn READ seam), which `contract_version_for
// ("pi")` grades TOGETHER with this file and answers `None` for when the two
// markers disagree. A marker-only edit still changes the sha256, so this is a
// NEW generation, not a re-pin: an installed generation-23 pair must read STALE
// ("reinstall") and pick up the read seam's degradation disclosure.
// Generation 23 (#12603): the REFUSAL path reads the session back. The
// unrecorded-outcome marker (#12379) had exactly one producer and it was
// Python-CLI's `__main__._session_post._refused`; a 2xx receipt carries no
// `outcome_known` and a refusal carries no body at all, so this leg's stamp
// branch had NO live input and `session health` on a Pi box reported nothing for
// a session in the measured #12374 state (a 504 after the server committed:
// `extracted: 0`, `outcome_known: false`). A RETRYABLE refusal is now followed by
// `GET /v1/sessions/<id>` — the same read `session verify` makes, no new
// surface — the served turns are windowed and matched against what was just
// POSTed (`expected_turns`), and `_extraction_verdict`'s precedence decides:
// `extracted >= 1` means extraction ran, else an explicit `outcome_known: false`
// stamps the marker in the same write as the retry backoff. The defer itself is
// unchanged, and the read is bounded by `CONFIRM_READ_TIMEOUT_MS`. BEHAVIOUR
// MOVED on shipped bytes, so a generation-22 install must read STALE
// ("reinstall"), never `modified-artifact` ("local edit"). Both halves of the Pi
// seam move together — `contract_version_for("pi")` grades them as ONE contract.
// Generation 22 (#12460): the filing path READS the 2xx body. `post()` returned
// only `{ok, status, detail}`, so `flushSpool` could not see what the server said
// about the capture — a synthesised confirmation body's `confirmed`, or (the
// shape this leg actually receives) the raw capture receipt's `extracted` — and
// therefore could neither STAMP nor CLEAR the
// unrecorded-outcome marker (#12379) that the Python drain writes
// into the SAME spool meta. A session the server had RESOLVED kept being named by
// `session health` as "filed with no recorded outcome at the time" until its entry
// was evicted, while a Python-side filing of the same verdict cleared it: two
// legs, one shared directory, opposite answers about one session. `PostResult.body`
// now carries the parsed body and the filing CAS applies the predicate pair
// (`outcomeUnrecorded` stamps, `outcomeRecorded` clears; anything else leaves the
// marker alone). Between them the two predicates read both vocabularies
// (`outcomeUnrecorded` the `extraction_outcome` key, `outcomeRecorded` the
// `confirmed` verdict and the `extracted` count). On this leg only the
// receipt is reachable, so `extracted >= 1` is its live clause; on the Python leg
// that same receipt is the routine 2xx TOO (`__main__`'s `PostOutcome` carries
// `json.loads(resp.read())`), and the synthesised `confirmed` body is an ADDITIONAL
// shape from its confirm-on-refusal path.
// BEHAVIOUR MOVED on shipped bytes, so the generation moves with it — a
// generation-21 copy installed from main still cannot clear the marker and must
// read as STALE (its read half changes by its header line only).
//
// Generation 19 (#11662): the MARKER moves onto bytes that already shipped —
// the same shape as generation 4. #11636 edited this artifact and left the
// header at 18, so `detect_artifact_install` graded every install made from the
// pre-#11636 generation-18 bytes as `modified-artifact` ("marker matches (18)
// but its bytes differ — local edit"): the user was told they had hand-edited a
// file they never touched. Nothing in this file behaves differently from
// generation 18's bytes; the bump exists so those installs read as STALE
// ("reinstall"), which is the truthful advice. Both halves of the Pi seam move
// together — `contract_version_for("pi")` grades them as ONE contract.
//
// Generation 18 (capture-loss, #10479 review): the ADMISSION GUARD stopped
// re-parsing every meta on every turn. It asked `spoolSaturated` (a `JSON.parse`
// of every meta) synchronously from `turn_end`, on a population the cap raise
// took 1000 -> 20 000 — measured 1.4 s per refused turn on a keyless box, the
// normal state of the cells this PR is about. `admissionSaturated` now answers
// two hard cases without the parse: a re-observed refusal at an unchanged
// `<name-digest>:<mtime_ns>` state, through ceilings and a projection no smaller
// than the one that was refused, and one directory listing when the spool is
// nowhere near a ceiling. Every other shape still pays the real scan, so the
// cached verdict cannot outlive its condition. A behavioural edit to the shipped
// bytes, so an installed generation-17 copy must read as STALE.
//
// Generation 17 (capture-loss, #10479 review): the refusal-ledger dedupe became a
// BOUNDED MAP instead of one stamp, and its key became identical to the Python
// leg's. A single slot let two concurrently-refused sessions overwrite each
// other and re-amplify one ledger line per turn each — the normal state on a
// keyless box, where every session is refused — and the leg stored the stamp as
// a NUMBER where Python stores `<name-digest>:<mtime_ns>`, so neither leg could
// ever suppress a repeat the other recorded for the same session. The stamp now
// carries the name digest (a coarse mtime alone could hide a removal plus a
// re-admission inside one tick and drop a genuinely NEW refusal), and the window
// is `CAPTURE_REFUSAL_STAMP_MAX` distinct (session, reason) pairs, evicted
// oldest-written first so an eviction can only ever cause a RE-record.
//
// Generation 16 (capture-loss, #10479): this seam no longer DISCARDS an
// undelivered capture to make room, and it says so on the health line. Four
// behavioural edits, all pinned by tests: (a) `pruneSpool`'s candidate set is
// FILED entries only — an undelivered entry is the only copy of a conversation
// that never reached the graph, so a full spool now REFUSES new work
// (`spoolSaturated`, recorded as `spool_saturated`) instead of unlink-ing the
// oldest; (b) the per-entry bound is asked about what is ALREADY on disk, and a
// write that would push a legal entry past it is refused
// (`entry_growth_refused`) rather than marking a fileable transcript terminal;
// (c) `spoolSaturated` credits reclaimable ORPHAN bytes, so the refusal cannot
// outlive a condition `pruneSpool` is entitled to clear; (d) a sixth health
// state `capture: SATURATED` exists, because the other five could not say
// "refusing every new capture" — a ceiling filled by terminal entries read
// `OK (0 queued)`, byte-identical to a healthy box. Every one of these ships in
// the same bytes as the rule they implement, so an installed generation-15 copy
// must read as STALE rather than keep evicting undelivered captures.
//
// Generation 14 (#3515 review): the clock tolerance is ONE value shared by the
// two arms that compare a persisted `at` with our spawn stamp. Generation 13
// added it to the exit-0 arm only, leaving the precedence arm exact — so on a
// platform whose `at` resolves to a second (or after a backwards step) the
// extension stopped recognising the CLI's just-written record as THIS sweep's and
// overwrote `worker_missing` with `exit_1`, which is exactly the generation-11
// defect. Both arms now derive the slack from `CLOCK_SLACK_S`.
//
// Generation 13 (#3515 review): the exit-0 corroboration gained a ONE-SECOND
// tolerance on `at`. Without it, any writer whose stamp is second-granular in the
// same second read as older, and this branch OVERWROTE a healthy status and
// reported `exit_0_without_status` on a box whose backstop was working — a
// fail-closed over-report, every sweep. The reason fallback also strips the
// punctuation that breaks the health line's comma-delimited grammar (only known
// classes were tokenised before), and the CLI's writer now narrows an EXISTING
// store directory to 0700 the way the extension's does.
//
// Generation 12 (#3515 review): exit 0 is corroborated, and the health line's
// reason is a TOKEN. A sweep that exits 0 without writing a fresh status left the
// PREVIOUS verdict standing — the CLI's bookkeeping write is best-effort, and a
// `tortoise` on PATH that is not the shipped CLI can exit 0 without sweeping — so
// the extension now reads the status on a zero exit and records
// `exit_0_without_status` when it is absent or older than this spawn. The
// persisted `reason` is a TOKEN for the classes that are known
// (`no_credential`, `no_header_id`, `permission_denied`, `no_space`, `bad_json`)
// instead of the CLI's free-form stderr prose: the precedence fix is what made
// that prose reach the line, where it duplicated the line's own
// "no TORTOISE_API_KEY" and embedded an unquoted sentence in a comma-delimited
// field. Anything unrecognised has that punctuation replaced before it is
// persisted. The full text stays on stderr and in `--json`.
//
// Generation 11 (#3515 review): the extension's record is now SUBORDINATE to the
// CLI's own, and the spawn names the directory it writes to. `close` fires AFTER
// the CLI's `main` has already written `{ok: false, reason: "worker_missing"}`
// and exited non-zero, so an unconditional write replaced that named diagnosis
// with an opaque `exit_1` on every GRACEFUL failure — the seam's whole product,
// thrown away on its commonest path. A record whose `at` is at or after this
// sweep's spawn time is the CLI's, and it wins. The spawn also passes
// `--cursor-dir <derived store>`, because the CLI otherwise defaults to
// `$HOME/.tortoise/store-sync` while both legs of the line read
// `<spool-parent>/store-sync`: under the documented `TORTOISE_CAPTURE_SPOOL_DIR`
// override the two silently disagreed (the dead-letter count read 0 and the
// failure degraded to `exit_N`). The bookkeeping directory is created `0o700`
// with a `0o600` status file for the extension's own write (the CLI's writer sets
// its own mode).
//
// Generation 10 (#3515 review): a sweep's failure is recorded from EVERY path
// that can produce one, and a killed sweep names its SIGNAL. Generation 9 wired
// the recorder to the child's `exit`, which a CLI that is ABSENT from PATH never
// emits — it emits `error` (ENOENT) and `close` with a negative code — so a box
// whose `tortoise` CLI disappeared kept printing `capture: OK` over an inert
// crash/kill recovery. The listener is `close` (it fires for a child that ran
// and for one that never started); `code === null` means the sweep was KILLED
// (OOM, shutdown) and the reason is `signal_<SIG>` rather than the literal
// string `exit_null`; and the outer `catch` records a failed spawn too.
//
// Generation 9 (#3515 review): the extension now RECORDS a sweep failure it
// alone can observe. `sweep-status.json` was written only by the CLI's `main`,
// so a failure BEFORE it runs — a `node` too old to parse the shipped worker, a
// removed `node`, a truncated artifact — wrote nothing and left an EARLIER
// healthy status on disk: the line printed `capture: OK` over a backstop that
// had just died, which is the silent death the seam exists to end (and worse
// than the original, because the line now looks informed). `recordSweepFailure`
// writes `ok: false` from the child's exit path, and both legs of the line
// render it. (The listener moved from `exit` to `close` in generation 10, and
// generation 11 made the record subordinate to the CLI's own — see above.) Generation 8's bytes are preserved as the generation-8 digest; this is a
// new byte set, so it is a new generation rather than a rewritten entry.
//
// Generation 8 (#3515 review): the `capture:` health line now also reports the
// store-sync backstop's DEAD-LETTER count. A permanent refusal dead-letters a
// session's window and CROSSES its cursor, so those turns can never re-ship;
// the count lived only in the worker's receipt, and the one production caller
// spawns it with `stdio: "ignore"` — i.e. the loss was counted into a document
// nothing reads. The count belongs on the only line a user sees per session.
//
// Generation 7 (#3515): `session_start` now also starts the STORE-SYNC
// BACKSTOP — a detached one-shot `tortoise store-sync` that drains Pi's own
// session `.jsonl` (the death modes this hook cannot see: SIGKILL, crash,
// closed terminal), excluding the live session. Behaviour moved, so the
// generation moves with it: an already-installed generation-6 copy must read as
// STALE, or the box keeps the hook-only seam that loses killed sessions.
//
// Generation 5 (#2100): the drain is now BOUNDED and never runs on the turn's
// critical path, a quota refusal is a NAMED per-box state instead of a silent
// per-item backoff, and every `session_start` prints one `capture:` health
// line. agent-infra#2100 measured what the absence cost: a box whose spool had
// grown to 3.3 MB / 320 quota-deferred entries produced 259–262 B of
// banner-only output per lane and looked dead, while two sibling boxes with the
// same harness ran normally. Behaviour moved, so the generation moves — an
// already-installed generation-4 copy must read as STALE, or the box keeps the
// unbounded drain that filled its spool.
//
// This is the Pi leg of the capture-INSTALL seam. It is installed BY THE
// PRODUCT — `HARNESS_INSTALL.pi` copies this file into
// `~/.pi/agent/extensions/tortoise-capture.ts` — so a Pi user who clicks
// "Session recording" on the dashboard gets a real capture step, not an
// assertion. It is the Pi equivalent of `tortoise/claude-hooks/`:
//
//   session_start    → POST /v1/sessions/install-probe  { harness: "pi" }
//   session_shutdown → POST /v1/sessions               { harness, session_id,
//                                                        source, conversation }
//
// Installing this extension IS the opt-in, and it is the one IN-REPO capture
// seam that reads no TORTOISE_CAPTURE — unlike the in-repo Claude Code, Codex
// and Cursor hooks, which file nothing until the machine sets
// TORTOISE_CAPTURE=1 (#3615). (A second producer — agent-infra's `reflect-hook`
// — lives outside this repo and is NOT shipped to users. It uploaded on key
// presence alone until agent-infra `7e77470e4` (2026-10-16, #803), and now
// shares `extensions/shared/capture-gate.ts` there: an explicit `"cloud": true`
// opt-in *and* a key, with env and a repo-local config able to deny only. The
// measured disposition, and every module that must move when the two recorders
// consolidate, are in tortoise/pi-hooks/README.md §Migration (#3512).) There is
// deliberately NO `autoCapture`-style default-false flag, so the shipped
// capture step can never silently do nothing. The server can still refuse the
// capture POST with a 409 while the organization has agent sessions switched
// off (Memory sources > Agent sessions) — that toggle is default-ON
// (ToS-covered) and can only refuse, never enable.
//
// Self-contained on purpose: it talks to the same hosted API the generated
// `.mcp.json` points at, using `TORTOISE_API_KEY` / `TORTOISE_API_URL` (both
// already required by the Pi install) or `~/.pi/agent/tortoise-config.json`.
// It has NO dependency on agent-infra (which is not shipped to users) and does
// NOT require a local `tortoise` CLI or Python install. Success is logged ONLY
// on a 2xx — a failed capture is reported honestly, and never blocks Pi.
//
// Idempotency: `session_id` is the server's upsert key, so a re-capture of the
// same session converges to one Session (matching `tortoise session capture`).

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createHash } from "node:crypto";
import {
  accessSync,
  constants as fsConstants,
  appendFileSync,
  chmodSync,
  closeSync,
  existsSync,
  fsyncSync,
  lstatSync,
  linkSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmdirSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir, hostname, userInfo } from "node:os";
import { basename, delimiter, dirname, join, resolve as resolvePath } from "node:path";
import { spawn } from "node:child_process";

// ── Constants ─────────────────────────────────────────────────────────────

export const HARNESS = "pi";
export const DEFAULT_API_URL = "https://api.premiselabs.co";
export const CONFIG_PATH = join(homedir(), ".pi", "agent", "tortoise-config.json");
/**
 * Hosted POST /v1/sessions turn cap — the bound the BFF HANDLER enforces
 * (`tortoise/quota.py::MAX_SESSION_TURNS`; `hosted_api._capture_session_impl`
 * raises HTTP 400 above it), NOT `SessionRequest.conversation`'s
 * `max_length=1000` (a Pydantic boundary the handler then rejects). The
 * backfill leg derives its cap from the same constant
 * (`tortoise/session_import/parsers.py::MAX_TURNS`); `tests/test_pi_capture_hooks.py`
 * pins this literal to it so the two legs cannot drift.
 */
export const MAX_TURNS = 500;
/** Hosted per-turn stored window (tortoise sdk._CAPTURE_TURN_CAP).
 *
 * ⛔ ONE number, owned by Python. The extension is shipped standalone (it
 * cannot import a Python constant), so this literal is the client's copy and
 * `tests/test_pi_capture_hooks.py` pins it to `sdk._CAPTURE_TURN_CAP` — a
 * divergence reds a test instead of storing a different window per lane. */
export const TURN_MAX_CHARS = 5000;
/**
 * Sentinel prefix of the truncation marker appended when a turn is clipped at
 * `TURN_MAX_CHARS` (#4897). MUST stay identical to the Python sentinel
 * (`sdk._CAPTURE_TRUNCATION_SENTINEL`): the server stores a client-clipped
 * turn verbatim, so a reader on either side has to recognise the other's
 * marker. Pinned by `tests/test_pi_capture_hooks.py`.
 */
export const TRUNCATION_SENTINEL = "…[truncated:";

/** The marker appended INSIDE the window when a turn is cut (#4897). */
export function truncationMarker(total: number): string {
  return ` ${TRUNCATION_SENTINEL} original length ${total} chars]`;
}

/**
 * Code points treated as BLANK by `clipTurnContent` — the exact Python set
 * (`tortoise/sdk.py::_CAPTURE_BLANK_CHARS`). Spelled out explicitly instead of
 * using `String.prototype.trim()` because this is the client half of a
 * TWO-LANGUAGE contract (#4897 review round 15, P3): `trim()` strips U+FEFF but
 * NOT U+001C-U+001F or U+0085, while Python's `str.strip()` does the reverse —
 * so the two clippers disagreed on exactly those five code points and the
 * "byte-identical stored turns" claim was false for them. This is the UNION of
 * the two sets, so no input either side called blank becomes non-blank on the
 * other. Pinned to the Python literal by the cross-language parity case in
 * `tests/test_pi_capture_hooks.py`.
 */
export const BLANK_CHARS =
  "\u0009\u000a\u000b\u000c\u000d" +          // tab, LF, VT, FF, CR
  "\u001c\u001d\u001e\u001f" +                // file/group/record/unit separator
  "\u0020\u0085\u00a0\u1680" +
  "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" +
  "\u2028\u2029\u202f\u205f\u3000\ufeff";

/** `content` is blank iff this finds nothing (see `BLANK_CHARS`). */
const NON_BLANK_RE = new RegExp(`[^${BLANK_CHARS}]`);

/**
 * `content` unchanged when it fits `cap`; otherwise cut AND marked (#4897).
 *
 * Code-point safe on purpose: iteration is over `Array.from(content)`, so a
 * multi-byte character (a surrogate pair) straddling the cut is never split
 * into a lone surrogate, and counting CODE POINTS (not UTF-16 units) matches
 * the server, whose `len()` counts code points — so a client-clipped turn is
 * always `<= cap` on the server and the server's own cap re-application is a
 * no-op.
 *
 * The marker is reserved INSIDE the cap, so the result is `<= cap` code points
 * and `clip(clip(x)) === clip(x)`: a marker appended after a full-width cut
 * would be destroyed by the server's second application.
 */
export function clipTurnContent(
  content: string,
  cap: number = TURN_MAX_CHARS,
): string {
  const points = Array.from(content);
  if (points.length <= cap) return content;
  // ⛔ A BLANK RETENTION IS NOT MARKED — the SAME predicate as the Python
  // clipper (#4897 review round 14, P3; blankness unified in round 15). The
  // marker means "there is more"; for a body that holds nothing that statement
  // is misleading, and a marker-ONLY turn is what made the server's v1 extractor
  // mint a Point whose entire content was the marker itself. The server now skips
  // such a turn at extraction, and `NON_BLANK_RE` keeps the two clippers
  // byte-identical on blank input too — `trim()`/`strip()` disagree on five code
  // points, so the blankness test is the explicit shared set, not either
  // language's builtin.
  if (!NON_BLANK_RE.test(content)) return points.slice(0, cap).join("");
  let marker = truncationMarker(points.length);
  let keep = cap - Array.from(marker).length;
  if (keep < 0) {
    // `cap` too small to carry the full marker (never the production 5000).
    // Fall back to the bare sentinel so the cut stays VISIBLE.
    marker = TRUNCATION_SENTINEL;
    keep = Math.max(cap - Array.from(marker).length, 0);
  }
  const out = points.slice(0, keep).join("") + marker;
  // The degenerate branch can still exceed the cap by the sentinel's own
  // width; trim by code points (never a UTF-16 slice, which could split a
  // surrogate).
  const outPoints = Array.from(out);
  return outPoints.length <= cap ? out : outPoints.slice(0, cap).join("");
}
/** Bounded network budget — Pi must never be blocked by a capture. */
export const REQUEST_TIMEOUT_MS = 10_000;
/**
 * Install-probe budget — MUCH shorter than the capture's, because Pi AWAITS
 * `session_start` (`AgentSession.bindExtensions` → `await emit("session_start")`),
 * so a probe that hangs stalls startup. An endpoint that BLACKHOLES (SYN
 * dropped by a firewall / VPN / captive portal — not refused) would otherwise
 * burn the full capture budget on every start. Best-effort telemetry only.
 */
export const PROBE_TIMEOUT_MS = 2_000;

/**
 * #2100: how much filing work ONE drain pass may do before it yields.
 *
 * The defect these bound: a drain attempted EVERY entry that was past its
 * backoff window, on every opportunity, and the `session_start` call ran its
 * synchronous prologue (spool scan + turn reads) inside a handler Pi AWAITS.
 * A 3.3 MB / 320-entry quota-blocked spool therefore sat between a lane and
 * its first model call, and the lane produced nothing (259–262 B of banner).
 *
 * These are bounds on a PASS, not on retention and not a capture cadence: the
 * spool's own ceilings stay COUNT and BYTES only (#3870 — no TTL / max-age),
 * and "no N-turns cadence" above still holds. A pass that stops early leaves
 * every un-attempted entry in the spool, unfiled and un-dropped, and the
 * extension continues in the background (see `FLUSH_MAX_CHAIN`).
 *
 * `FLUSH_MAX_ATTEMPTS` of 8 with the 10 s `REQUEST_TIMEOUT_MS` keeps the WORST
 * case (a blackholed endpoint) at ~80 s of background work, which nothing
 * awaits — and the wall-clock budget usually binds first anyway.
 */
export const FLUSH_MAX_ATTEMPTS = 8;
/** Wall-clock budget for one pass, checked between entries (never mid-POST). */
export const FLUSH_BUDGET_MS = 5_000;
/** Background continuation passes after a bounded pass. Bounded: an always-full
 *  spool must not become a self-feeding drain loop. */
export const FLUSH_MAX_CHAIN = 4;
/** Delay before a continuation pass. `unref()`d, so it never holds Pi open. */
export const FLUSH_FOLLOW_UP_DELAY_MS = 250;

/** #2100: the per-box status file. Lives in the spool ROOT (never `entries/`),
 *  so it is invisible to the spool's own accounting, and is written atomically.
 *  It is the durable half of the health line: a fresh process (every Pi lane is
 *  one) must be able to say WHY the spool is not moving, without re-POSTing to
 *  find out. */
export const SPOOL_STATUS_FILE = "status.json";
/**
 * How much of a refusal body reaches the SHARED `status.json`.
 *
 * ⛔ THE TRANSPORT HAS ALREADY BOUNDED IT, and a SECOND, SMALLER slice here
 * re-cuts exactly what that bound exists to keep whole (#14700 review, P2-5).
 * The Python twin hit the same defect one file over and fixed it the same way
 * (`capture_spool._STATUS_DETAIL_CHARS`, 8192 = its transport's widest arm); both
 * legs write ONE `status.json`, so 500 here turned a 507-char graph-layer `409`
 * (the `g_<26hex>` id `_provision_graph` mints — the shape that actually overflows)
 * that arrived whole on the Python leg into a mid-JSON fragment on this one — and
 * the reader that parses it (`serverRefusalField`) then had to recover from a cut
 * this layer made.
 */
export const STATUS_DETAIL_CHARS = 8192;
/** The server's machine-readable plan-allowance category (`hosted_api` 402 body). */
export const QUOTA_EXCEEDED_CODE = "quota_exceeded";
/**
 * #2100: the OTHER 402 category — the org's COHORT SPEND CAP.
 *
 * Both arrive as 402 on `/v1/sessions`, and the server is explicit that a
 * caller must be able to tell them apart: reading a spend cap as "you are out
 * of plan allowance" would send the user to buy a bigger plan that cannot lift
 * it (`tortoise/cohort_cost.py`, `COHORT_COST_REFUSAL_CODE`). The classification
 * below (`classifyFailure`: 402 stays TRANSIENT → defer) is unchanged; only the
 * NAME the operator reads changes.
 */
export const COHORT_COST_CAP_CODE = "cohort_cost_cap";
/** Every 402 category this client can name. */
const REFUSAL_CODES = [QUOTA_EXCEEDED_CODE, COHORT_COST_CAP_CODE] as const;

/**
 * #14350 (D1): the server's machine-readable CAPACITY category
 * (`hosted_api._CAPTURE_CAPACITY_CODE`).
 *
 * ⛔ Why this category is special. Every other refusal here is a verdict about
 * the ENTRY — its harness is malformed, its org is out of quota, the network
 * failed — and so it is charged to the entry's `attempts`. A capacity refusal is
 * a verdict about the BOX, in the same instant, for every entry: the server is
 * running `_CAPTURE_MAX_IN_FLIGHT` captures right now. Charging it to the entry
 * is what turned a 908-entry backlog into `attempts` 10–17 — one saturated pass
 * charged EVERY pending entry, and exponential backoff then pushed most of them
 * hours out, so the head stopped falling while every surface reported a drain in
 * progress (#14342 §7.3).
 */
export const CAPTURE_CAPACITY_CODE = "capture_capacity_saturated";

/**
 * #14700: the server's machine-readable IN-FLIGHT-CONFLICT category
 * (`hosted_api._CAPTURE_SESSION_IN_FLIGHT_CODE`) — the code the in-flight `409`
 * has carried since #14704.
 *
 * ⛔ Why a SECOND code and not the capacity one. Both refusals arrive on
 * `POST /v1/sessions` and both clear by waiting, which is why this client used to
 * fold them into one anonymous `deferred` count — and that fold is the defect: a
 * `429` says the BOX is full (wait for a slot) while a `409` says THIS session is
 * being captured by somebody else (wait for the winner, then replay). One label
 * for two causes is a log line nobody can triage, which is exactly what #14700
 * measured: `HTTP 409 retry_after=30s` — no `code`, no message, no cause — beside
 * `HTTP 429 code=capture_capacity_saturated retry_after=30s`.
 *
 * ⛔ The PYTHON leg names the same string (`capture_spool.CAPTURE_IN_FLIGHT_CODE`).
 * The two legs share ONE spool directory and ONE `status.json`, so a label only
 * one leg writes reads as an unlabelled refusal from the other — the cross-leg
 * divergence class this file already carries three review findings about.
 */
export const CAPTURE_IN_FLIGHT_CODE = "capture_session_in_flight";

/**
 * #14700: the org-POLICY `409` on the same route — "Session recording is
 * disabled for this team/graph" (`hosted_api._CAPTURE_RECORDING_DISABLED_CODE`).
 *
 * ⛔ THE ONLY `409` ON THIS ROUTE THAT DOES NOT CLEAR BY WAITING. A human
 * switches recording on (the dashboard, or
 * `tortoise_manage_sources(enable, agent_sessions)`); a retry never can. So this
 * code — and ONLY this code — goes terminal in `flushSpool`: recorded, KEPT on
 * disk (#7708 never unlinks the turn log), marked `terminal_failure`, and
 * re-armed by `session drain --retry-terminal`. Charging it to `attempts` instead
 * spent four backoffs on a policy no wait clears and then left the turn unfiled
 * behind a label an operator read as "we are over quota" — the defect #14700
 * measured.
 *
 * ⛔ The PYTHON leg names the same string
 * (`capture_spool.CAPTURE_RECORDING_DISABLED_CODE`), because both legs read and
 * write ONE `status.json` and one spool: a code only one leg knows renders one
 * box two ways.
 */
export const CAPTURE_RECORDING_DISABLED_CODE = "capture_recording_disabled";

/**
 * #14700: the refusal reasons that describe a STANDING state rather than a moment,
 * so `queued === 0` must not erase them.
 *
 * ⛔ The policy `409` terminalises the entry it refused — so the SAME act that
 * records this cause is what takes the entry out of the pending count. A health
 * line that reads `queued === 0` as "the block is over" therefore DELETES the only
 * durable trace of a capture that will never be retried, and renders
 * `capture: OK (0 queued)` — byte-identical to a healthy box, which is the false
 * PASS the whole arm exists to remove.
 *
 * ⛔ NOT every reason belongs here: a capacity/quota record IS a moment (a free slot
 * or a plan change clears it) and self-healing it on an empty queue is correct. The
 * Python leg keeps the same set (`capture_spool._STANDING_REFUSAL_REASONS`) — one
 * shared `status.json`.
 */
export const STANDING_REFUSAL_REASONS: ReadonlySet<string> = new Set([
  CAPTURE_RECORDING_DISABLED_CODE,
]);

/**
 * The class name a `409` gets when the server sent NO category (#14700).
 *
 * ⛔ BOTH of this route's conflicts are typed as of #14700 — the in-flight
 * duplicate carries `capture_session_in_flight` and the org-policy arm carries
 * `capture_recording_disabled`
 * (`hosted_api._capture_recording_disabled_body`) — so an untyped `409` is no
 * longer "the one without a code": it is a server OLDER than the typed body
 * (#14704 typed the first arm, #14700 the second), a proxy or gateway that
 * rewrote the body, or a future server arm. The client names the MECHANISM it
 * observed and leaves the server's bytes in `detail`.
 * `capture_recording_disabled` would assert a cause this leg never saw — the same
 * lie as describing a 409 as a capacity refusal — and, since THAT code is the
 * terminal one, would strand a capture whose only problem was two writers racing
 * one session, a condition that clears by itself.
 */
export const CAPTURE_STATE_CONFLICT_CODE = "capture_state_conflict";

/**
 * #14350: the drain claim — ONE drainer per spool, across BOTH legs.
 *
 * The spool directory is shared by this leg and the Python CLI, and both drain
 * it: every `session_start` fires one, `agent_end` another, shutdown a final
 * flush, and `tortoise session drain` can be run by hand. N concurrent drains
 * POST into ONE server ceiling of 8 captures, which is the self-feeding shape
 * #14342 starts from. The claim is the exclusion; `tortoise/drain_claim.py`
 * states the protocol (atomic create via `link`, a lease, three staleness rules)
 * and the Python leg implements the same file. **Anything that changes here must
 * change there**: a divergence is invisible — each leg would take its own claim
 * — and it would restore the defect silently.
 */
export const DRAIN_CLAIM_FILE = "drain.claim";

/**
 * #14350: how long a claim stays valid without a refresh — from the transport,
 * not from comfort. The longest step between refreshes is ONE POST, bounded by
 * `REQUEST_TIMEOUT_MS` (10 s) plus `CONFIRM_READ_TIMEOUT_MS` on the refusal path
 * plus local work; the Python drain uses 120 s for the same bound and the two
 * legs must agree or one would steal the other's live claim.
 */
export const DRAIN_CLAIM_TTL_MS = 120_000;

/**
 * The claim's on-disk format version — MIRRORS `tortoise.drain_claim.CLAIM_VERSION`.
 *
 * It is not decoration: `claimIsStale` stales out a record carrying any other
 * value, because a format this build does not know must never be interpreted by
 * today's semantics (the whole point of a version field, and the trait that was
 * missing when review found it read nowhere).
 *
 * ⛔ v2 = the timestamps are MILLISECONDS, which is what THIS leg always wrote.
 * v1 was written in SECONDS by the Python leg, so each leg read the other's live
 * claim as long expired and STOLE it — two drainers, the exact defect the claim
 * removes (found in review; measured across processes against the real
 * predicate). Bumping the version is what makes a surviving v1 record SAFE: it is
 * unattributable (rule 1) rather than misevaluated by a factor of 1000.
 */
export const DRAIN_CLAIM_VERSION = 2;

/** An unresolved-takedown marker older than this has outlived every lease it was
 *  honouring; mirrors `sweepStaleTempFiles`'s default bound (300_000 ms) so the
 *  acquire-path block cannot outlive the sweeper that would collect it. */
const UNRESOLVED_MARKER_MAX_AGE_MS = 300_000;

/** The JS Date range (ms) and safe-integer bound — the holder line formats the
 *  SAME sentence on both legs, so both apply the same numeric bounds before
 *  formatting a pid or a lease clock (#14508 follow-up). */
const MAX_JS_DATE_MS = 8.64e15;
const MAX_SAFE_PID = 9007199254740991;

/** The four answers a `DrainClaim.reclaim` can give (mirror of the Python
 *  `RECLAIM_*` constants in `tortoise/drain_claim.py`). A boolean could not
 *  carry them: a failed refresh WRITE and a peer TAKEOVER both stop the pass, and
 *  collapsing them told the operator "a peer took it over" for a cause nothing
 *  observed (#14518 follow-up), while answering "still ours" let the pass resume
 *  draining on an EXPIRED on-disk lease a contender may already have taken. */
export type ReclaimOutcome = "rearmed" | "held" | "takeover" | "write_failed";

/** Whether a `ReclaimOutcome` lets the pass continue: a fresh lease (`rearmed`)
 *  or a still-ours, still-UNEXPIRED restored lease (`held`). */
export function reclaimSucceeded(outcome: ReclaimOutcome): boolean {
  return outcome === "rearmed" || outcome === "held";
}

export interface DrainClaimRecord {
  version: number;
  token: string;
  leg: string;
  pid: number;
  host: string;
  boot_id?: string;
  started_at: number;
  expires_at: number;
}

export interface SpoolDestination {
  endpoint: string;
  org_id?: string | null;
  graph_id?: string | null;
  /** False when org_id came only from the credential store, not .tortoise.json;
   *  it stays destination identity but is never asserted as X-Tortoise-Org. */
  org_asserted?: boolean;
}

export interface CaptureConfig {
  apiUrl: string;
  apiKey: string;
  /** #17320: secret-less project routing fields (never host/secret from .tortoise.json). */
  org?: string;
  writeGraphPresent?: boolean;
  writeGraph?: string | null;
  readOnly?: boolean;
  routing?: boolean;
  destination?: SpoolDestination;
}

export interface Turn {
  role: "user" | "assistant";
  content: string;
  /** #16006: optional source identity, carried through the spool wire format
   *  (`serialiseTurn`/`parseSpoolTurns`/`contentDigest`/`captureKey`) so a
   *  multi-document capture arrives labelled. Only non-empty strings; an
   *  absent/empty value is OMITTED (byte-identical to a plain chat turn), and
   *  a present non-string is REFUSED rather than silently downgraded. */
  doc_id?: string;
  source_id?: string;
  source_ref?: string;
}

export interface PostResult {
  ok: boolean;
  status?: number;
  detail?: string;
  /** #14700: the wait the server ADVERTISED on the `Retry-After` HEADER, in
   *  seconds, unclamped — `undefined` when it advertised none. The twin of
   *  `capture_spool.PostOutcome.retry_after_s`, and it exists for the same
   *  reason: `POST /v1/sessions` answers two `409`s whose distinction is the WAIT,
   *  and a pre-#14704 server puts it ONLY here, over a bare prose body. Without
   *  it this leg cannot tell "another writer has it, wait 30 s" from "recording
   *  is switched off for this org" on those deployments — and guessing wrote a
   *  false `capture: BLOCKED` for the normal race (review finding). */
  retry_after_s?: number;
  /** #12460: the PARSED 2xx body, when there was one — the only place the
   *  server's own account of a capture lives. ⛔ It is NOT a `confirmed` pair on
   *  this leg: that verdict is synthesised by the Python CLI's `_session_post`
   *  for a refusal that committed, and the Pi hook posts to `/v1/sessions`
   *  directly. What arrives here is the capture RECEIPT
   *  (`{session_id, turns, extracted, points, extraction_mode, …}`), which is
   *  why `outcomeRecorded` has to read `extracted` rather than only the mirrored
   *  verdict vocabulary. Absent when there was no usable body (no body, a
   *  non-JSON body, or a read that failed): an uninformative body is not
   *  evidence, and `undefined` says so without inventing a verdict. */
  body?: unknown;
}

export type Env = Record<string, string | undefined>;
/** Cached — `deriveMachineId` runs on every `turn_end`. */
let cachedMachineId: string | undefined;
export type FetchLike = (
  input: string,
  init?: Record<string, unknown>,
) => Promise<{
  ok: boolean;
  status: number;
  json: () => Promise<unknown>;
  /** A real `Response` carries this, and `post()` prefers it on an ERROR body so a
   *  refusal the transport cut mid-JSON still reaches the reader (#14700). Optional
   *  because this file's own doubles implement only `json()` — `post()` handles
   *  both, and a double that omits it keeps the old path. */
  text?: () => Promise<string>;
}>;

// ── Config ────────────────────────────────────────────────────────────────

// ── #5109: the READ side of the credential store ──────────────────────────

/**
 * Store paths already warned about, keyed by path — ONCE PER PROCESS. Every
 * `turn_end` resolves the same store, so a line per resolution would drown the
 * one warning that matters. Exported so a test can prove the key is the path
 * (not a global boolean) and clear it between cases.
 */
export const _CREDENTIAL_MODE_WARNED = new Set<string>();

/** #3515 piece 5: the CLI the sweep looks for, and a once-per-process flag so a
 *  machine without it warns ONE time instead of on every session start. */
export const CANDIDATE_CLIS = ["tortoise"];
let _SWEEP_UNAVAILABLE_WARNED = false;
/** The in-flight sweep children, so shutdown/drain can tell when their handlers
 *  (which call `warn`) have run — a real child outlives the row that spawned it. */
const _liveSweepChildren = new Set<{ on(ev: string, cb: () => void): unknown }>();

// ── The CLI the sweep runs (#15002, defect 2) ─────────────────────────────
//
// `spawn("tortoise")` is a PATH lookup and nothing else. On a box where the
// `tortoise` console script was never installed — a repo checkout, a `uv run`,
// any developer machine whose CLI is `python -m tortoise` — the spawn raises
// ENOENT, the seam records `cli_missing`, and the crash/kill recovery backstop
// is INERT while the health line keeps saying so. That is the standing state
// this resolver closes.
//
// ⛔ IT IS NOT A PORT OF THE SHELL HOOKS' CHAIN, and saying so would be a lie a
// maintainer would act on. It is the same SHAPE, with two deliberate
// divergences, both stated at the rung they apply to:
//   * `$TORTOISE_CLI` is an input HERE ONLY — no shell hook reads it (they all
//     ASSIGN `$TORTOISE_BIN`, which is why that name is not an input here), and
//   * the recorded `hook-src-dir` is tried BEFORE `$TORTOISE_SRC_DIR`, the
//     reverse of `session-turn.sh`, because this seam is installed under
//     `~/.pi/agent/extensions/` where `$HOME` is not a checkout.
// `$PYTHON_BIN` is honoured because the hooks honour it as an interpreter
// override.
//
// ⛔ WHAT IT DOES AND DOES NOT MEASURE. It resolves a candidate that EXISTS and
// is EXECUTABLE; it does not run the candidate. Probing "does this interpreter
// import the package" (`tortoise/claude-hooks/session-start.sh`'s
// `_tortoise_py_qualifies`, the #4848 rule "EXISTENCE IS NOT USABILITY") would
// mean a blocking python spawn on the `session_start` path this seam is careful
// to keep cheap (see the `setImmediate` in the handler) — so the probe is NOT
// done here, and the honest consequence is named instead: a candidate that
// starts and then cannot import reports its own non-zero exit, and one that
// cannot exec at all reports `cli_unrunnable` (never `cli_missing`, which would
// send the operator to install a script they already have).
//
// ⛔ It never marks spool entries terminal to make the numbers look better.
// Nothing here touches the spool.
export const TORTOISE_CLI_ENV_KEYS = ["TORTOISE_CLI"] as const;
export const TORTOISE_SRC_DIR_ENV = "TORTOISE_SRC_DIR";
/** The interpreter override the shell hooks honour as `PYTHON_BIN`; supported
 *  here too, so one escape hatch works for both seams. */
export const PYTHON_BIN_ENV = "PYTHON_BIN";
/** The record a SHELL-hook install writes
 *  (`hook_install.record_hook_src_dir_for_install`) — Claude/Cursor/Codex only.
 *  A `pi` install has no shell-hook layout, so it writes NOTHING here
 *  (`get_layout_optional("pi") is None`, the #4680 ruling); on a Pi-only box the
 *  record is absent and `$TORTOISE_SRC_DIR` is the way in. */
export const HOOK_SRC_DIR_RELPATH = join(".tortoise", "hook-src-dir");

/** A CLI invocation the sweep can spawn: `argv[0]` plus any prefix args. */
export interface TortoiseCli {
  argv: string[];
  /** Working directory for a `-m` invocation (the checkout the package is in). */
  cwd?: string;
  kind: "path" | "module";
  /** Which candidate won — recorded so a diagnosis names the resolution. */
  source: string;
  /**
   * The resolved target is a Windows batch shim and `argv` is its ComSpec wrap
   * (`[comspec, "/d", "/s", "/c", shim]`). The spawn site MUST then build ONE
   * pre-quoted command line and pass `windowsVerbatimArguments: true` — see
   * `sweepSpawnArgs`. Flagged explicitly rather than sniffed from `argv`, so a
   * future wrap shape cannot silently stop matching the spawn.
   */
  batch?: boolean;
}

interface ResolveCliSeams {
  home?: string;
  /** `PATH` split on the platform delimiter. */
  pathVar?: string;
  isExecutable?: (p: string) => boolean;
  /** Overrides the existence check for `<dir>/tortoise/__init__.py`. */
  isModuleDir?: (p: string) => boolean;
  /** Called when an explicit override was set but is not usable, so the caller
   *  can record that it was IGNORED rather than silently obeyed or dropped. */
  onReject?: (key: string, value: string) => void;
  /** `process.platform`, so the Windows shape of a console script is testable on
   *  a POSIX box. */
  platform?: NodeJS.Platform;
  /** The `PATH` list separator; `;` on Windows. */
  delimiter?: string;
}

/** Windows has no execute bit: libuv reports `0o666` (or `0o444` read-only) for
 *  a perfectly runnable `tortoise.exe`, so an exec-bit test there rejects EVERY
 *  candidate — including `$TORTOISE_CLI` — and the backstop records
 *  `cli_missing` forever. That is the #15002 symptom this resolver exists to
 *  remove, so the platform decides what "executable" means: existence on win32
 *  (as `cmd` does), the exec bit elsewhere. */
function _defaultExecutable(p: string, platform: NodeJS.Platform = process.platform): boolean {
  try {
    // A REGULAR file on EVERY platform, not merely something with an executable
    // bit: a `tortoise` DIRECTORY (a checkout on PATH is the natural way to get
    // one) passes a mode-only test, and `_which` would then STOP there — pinning
    // rung 2 to something `execvp` cannot start and never reaching a working
    // `tortoise` later on PATH, so the recovery backstop went inert on a box that
    // HAS the CLI. `spawn("tortoise")`, which this chain replaced, skipped
    // non-regular files for exactly that reason.
    //
    // win32 additionally has no exec bit (libuv reports 0o666 for a runnable
    // `.exe`), so there existence IS the test — see the platform note above.
    const st = statSync(p);
    return st.isFile() && (platform === "win32" || (st.mode & 0o111) !== 0);

  } catch {
    return false;
  }
}

/** The names a console script can have on this platform. POSIX: the bare name.
 *  win32: `pip` installs an `entry_points` console script as `name.exe` (and
 *  `npm`-style launchers as `name.cmd`), and `spawn("tortoise")` — what this
 *  resolver REPLACED — let libuv resolve those through `PATHEXT`. Probing them
 *  is what keeps a Windows box working. */
function _cliNames(name: string, platform: NodeJS.Platform): string[] {
  return platform === "win32" ? [name, `${name}.exe`] : [name];
}

/** Names a win32 console script can ALSO have, and that `spawn` refuses to run
 *  directly: Node's `process_wrap.cc` returns `UV_EINVAL` for any `IsWindowsBatchFile`
 *  target (`IsWindowsBatchFile` matches an `.cmd`/`.bat` extension) — it requires a
 *  shell, deliberately, because CreateProcess would otherwise run a batch file it
 *  was handed. `npm`-installed shims are exactly these, and the bare `spawn("tortoise")`
 *  this resolver replaced let CreateProcess resolve them, so probing them is only
 *  honest if we also run them the way Windows requires. */
function _batchNames(name: string, platform: NodeJS.Platform): string[] {
  return platform === "win32" ? [`${name}.cmd`, `${name}.bat`] : [];
}

/** Run a batch shim through `ComSpec`, which is what `spawn` demands — never
 *  `shell: true`, which would re-quote the argv we control.
 *
 *  ⛔ `process.env.ComSpec` is deliberately NOT read here. The caller already
 *  hands a `{...process.env, ...deps.env}` view, so reaching for the REAL
 *  environment again was both redundant and unsealed: it made the resolver
 *  read the developer's box through a seam that is supposed to be hermetic,
 *  and it made one suite row host-dependent (green on POSIX, red on every
 *  Windows host, where `ComSpec` is always set). */
function _wrapBatch(file: string, platform: NodeJS.Platform, env: Env): string[] {
  if (platform !== "win32" || !/\.(cmd|bat)$/i.test(file)) return [file];
  const comspec = String(env.ComSpec || env.COMSPEC || "cmd.exe");
  return [comspec, "/d", "/s", "/c", file];
}

/** The resolution object for a candidate, wrapped when it is a batch shim. */
function _resolved(
  file: string,
  platform: NodeJS.Platform,
  env: Env,
  source: string,
  extra: { cwd?: string } = {},
): TortoiseCli {
  const argv = _wrapBatch(file, platform, env);
  return {
    argv,
    kind: "path",
    source,
    ...(argv.length > 1 ? { batch: true } : {}),
    ...extra,
  };
}

/** One token of a verbatim Windows command line.
 *
 *  `cmd.exe` treats `&|<>^()` as operators OUTSIDE quotes and literally INSIDE
 *  them, so quoting is what makes an ordinary path (`C:\Program Files\…`, a
 *  store under `C:\Users\John Smith\…`) safe.
 *
 *  ⛔ THERE IS NO WAY TO PUT A LITERAL `"` IN A QUOTED CMD TOKEN. `cmd.exe` has no
 *  backslash escape — it toggles on `"` — so `\"` would END the quoted run and
 *  every `&`/`|` after it would become a command separator: a session id carrying a
 *  quote would be a shell injection inside the owner's process, not an argument.
 *  The caller therefore REFUSES such a token (`_batchTokensRepresentable`) rather
 *  than pretending to escape it. A Windows path cannot contain one, so this is
 *  about the one token that is not a path.
 *  ⚠️ `%` and `!` are still expanded inside quotes — pre-existing behaviour for
 *  every token here, and unchanged by this seam. */
function _cmdQuote(token: string): string {
  if (!/[\s&|<>^()]/.test(token)) return token;
  return `"${token}"`;
}

/** Can every token be represented in a `cmd.exe` command line at all?
 *
 *  A token containing `"` cannot (see `_cmdQuote`), and NEITHER can one containing
 *  a newline (the command line ends there). An EMPTY token cannot either: it joins
 *  to nothing, so the argument list SHIFTS and the following token is read as its
 *  value. The sweep refuses the batch path in every such case and records why,
 *  instead of building a line whose parse differs from what we intended — the
 *  fail-open shape every other seam in this file refuses. */
function _batchTokensRepresentable(tokens: string[]): boolean {
  return tokens.every((t) => t.length > 0 && !/["\r\n]/.test(t));
}

/** The batch shim's full command line, wrapped in the ONE pair of quotes that
 *  `cmd.exe /s` is documented to strip.
 *
 *  ⛔ WHY NOT JUST PASS THE SHIM AS AN ARGV ELEMENT. `cmd.exe`'s quote rules
 *  (`cmd /?`): with `/S`, rule 1 (the preservation rule) NEVER applies and rule
 *  2 always does — "if the first character is a quote character … strip the
 *  leading character and remove the LAST quote character on the command line".
 *  Node quotes ONLY the elements that need it, so a shim path containing a
 *  space becomes the first quoted token and `/s` deletes its leading quote and
 *  whatever the last quote on the line happened to close — the child then fails
 *  to start and the Windows backstop goes inert, the exact #15002 symptom this
 *  rung exists to remove. `/s` is only safe when EVERYTHING below it is ONE
 *  pre-quoted string, which is why the whole line is built here and the spawn
 *  passes `windowsVerbatimArguments: true` so Node does not re-quote it.
 *  (This is the shape `cross-spawn` — the de-facto implementation of this
 *  problem — settled on; Node's own docs avoid `/s` altogether.) */
function _verbatimCmdLine(tokens: string[]): string {
  return `"${tokens.map(_cmdQuote).join(" ")}"`;
}

/** The argv the sweep spawn is called with, given the resolved CLI and the
 *  sweep's own arguments (`store-sync --no-spool --cursor-dir …`).
 *
 *  Pure and exported so the quoting is verifiable on a POSIX host: the whole
 *  point of the fix is the STRING `cmd.exe` will parse, which no `argv`-shape
 *  assertion can see. */
export function sweepSpawnArgs(cli: TortoiseCli, tail: string[]): string[] | null {
  // ⛔ `argv.slice(1)` IS the module rung's `-m tortoise` prefix. Dropping it
  // spawns `python store-sync --no-spool …`, which cannot start on exactly the box
  // #15002 was filed about (a checkout with no console script): the sweep records
  // `exit_1` forever and the backstop is inert — the original defect, back under a
  // green tree. The end-to-end row cannot see it, because a console script's prefix
  // is `[]`.
  if (!cli.batch) return [...cli.argv.slice(1), ...tail];
  const shim = cli.argv[cli.argv.length - 1];
  const tokens = [shim, ...tail];
  if (!_batchTokensRepresentable(tokens)) {
    // Fail CLOSED and say so: a token we cannot represent would produce a command
    // line whose parse differs from our intent (a quote ends the quoted run and the
    // next `&` becomes a separator). `null` — not an empty array — because the
    // caller must be able to tell REFUSED from "nothing to run", and a caller that
    // spawned an empty argv would start a bare `cmd.exe`.
    return null;
  }
  return [...cli.argv.slice(1, -1), _verbatimCmdLine(tokens)];
}

function _which(
  name: string,
  pathVar: string,
  isExecutable: (p: string) => boolean,
  platform: NodeJS.Platform = process.platform,
  sep: string = delimiter,
  names: string[] = _cliNames(name, platform),
): string | null {
  for (const dir of pathVar.split(sep)) {
    if (!dir) continue;
    for (const candidateName of names) {
      const candidate = join(dir, candidateName);
      if (isExecutable(candidate)) return candidate;
    }
  }
  return null;
}

/**
 * Resolve the `tortoise` CLI the recovery sweep should run, or `null`.
 *
 * Pure apart from the filesystem probes the seams inject, so the whole chain is
 * testable on a fixture without spawning anything.
 */
export function resolveTortoiseCli(
  env: Env = typeof process === "undefined" ? {} : process.env,
  seams: ResolveCliSeams = {},
): TortoiseCli | null {
  const home = seams.home ?? homedir();
  // `deps.env` is the CREDENTIAL seam (`resolveConfig`'s input), and the suite
  // injects it hermetically — without PATH. The CLI lookup is about the actual
  // machine, so an injected env that carries no PATH must not blind it.
  const pathVar = seams.pathVar
    ?? (String(env.PATH ?? "") || String(process.env.PATH ?? ""));
  // The platform decides what a console script looks like and what "executable"
  // means: win32 has no exec bit and its scripts carry `.exe`/`.cmd`.
  const platform = seams.platform ?? process.platform;
  const sep = seams.delimiter ?? (platform === "win32" ? ";" : delimiter);
  const isExecutable = seams.isExecutable ?? ((p: string) => _defaultExecutable(p, platform));
  const isModuleDir = seams.isModuleDir
    ?? ((p: string) => existsSync(join(p, "tortoise", "__init__.py")));


  // 1. An EXPLICIT override wins WHEN IT IS USABLE. It is validated, not taken
  //    at its word: a stale or typo'd value that shadowed a perfectly good
  //    `tortoise` on PATH would turn a working box's backstop inert (review
  //    finding 1 on cycle 3 of #15019). A value that fails the check falls
  //    THROUGH to PATH, so the operator's override can never be worse than not
  //    setting it — and the rejection is recorded so the resolution says why.
  //
  //    ⛔ `TORTOISE_BIN` is NOT an input. Every shell hook ASSIGNS it
  //    (`TORTOISE_BIN="$(command -v tortoise || true)"` then re-resolves), so an
  //    ambient value is a leftover from some other shell, not a request; the
  //    only override this seam honours is `TORTOISE_CLI`.
  for (const key of TORTOISE_CLI_ENV_KEYS) {
    const explicit = String(env[key] ?? "").trim();
    if (!explicit) continue;
    if (isExecutable(explicit)) {
      // A `.cmd`/`.bat` override is a batch target too: `spawn` refuses one
      // (`UV_EINVAL`, `IsWindowsBatchFile`), so the rung a Windows operator is MOST
      // likely to use — their `npm` shim — would record `cli_unrunnable` and leave
      // the backstop inert, while the identical file on `PATH` was handled.
      return _resolved(explicit, platform, env, `$${key}`);
    }
    // Ignored, not obeyed: say so where the operator will look.
    seams.onReject?.(key, explicit);
  }

  // 2. The console script on PATH — the pre-existing behaviour, unchanged.
  //
  //    ⛔ DIRECTORY-MAJOR, like `cmd.exe` and libuv: every name is tried in the
  //    FIRST directory before the second directory is looked at. Scanning all
  //    directories for `.exe` and only then all directories for `.cmd` would let a
  //    stale `…\Python\Scripts\tortoise.exe` later on `PATH` beat a freshly
  //    installed `%APPDATA%\npm\tortoise.cmd` earlier on it — the sweep would run a
  //    CLI the operator does not have first, and a pre-`store-sync` one leaves the
  //    backstop inert while a working CLI sits on `PATH`.
  for (const name of CANDIDATE_CLIS) {
    const names = [..._cliNames(name, platform), ..._batchNames(name, platform)];
    const found = _which(name, pathVar, isExecutable, platform, sep, names);
    if (found) return _resolved(found, platform, env, `PATH:${found}`);
  }

  // 3. The checkout the installer recorded, then `$TORTOISE_SRC_DIR` LAST —
  //    the reverse of the shell hooks' order on purpose: from an installed
  //    extension `../..` is `$HOME`, so an ambient `TORTOISE_SRC_DIR` pointing
  //    at a half-built tree must not shadow the checkout that installed us.
  const recorded = (() => {
    try {
      const text = readFileSync(join(home, HOOK_SRC_DIR_RELPATH), "utf-8").trim();
      return text || "";
    } catch {
      return "";
    }
  })();
  const dirs = [recorded, String(env[TORTOISE_SRC_DIR_ENV] ?? "").trim()];
  for (const dir of dirs) {
    if (!dir || !isModuleDir(dir)) continue;
    // 3a. A venv console script inside the checkout still beats an interpreter.
    //     win32 venvs put it in `Scripts/`, with an extension — the same probe
    //     the PATH rung uses, or a Windows checkout resolves to nothing.
    const venvDirs = platform === "win32" ? ["Scripts"] : ["bin"];
    for (const sub of venvDirs) {
      for (const candidateName of [..._cliNames("tortoise", platform), ..._batchNames("tortoise", platform)]) {
        const venvBin = join(dir, ".venv", sub, candidateName);
        if (isExecutable(venvBin)) {
          return _resolved(venvBin, platform, env, `module-dir:${venvBin}`);
        }
      }
    }
    // 3b. `python -m tortoise` from the checkout: `-m` puts the CWD on
    //     `sys.path`, so no PYTHONPATH is needed.
    //     The interpreter order is the venv's own, then `$PYTHON_BIN` (the
    //     remedy the shell hooks' recovery text prescribes), then PATH — so a
    //     box whose `python3` is too old has a documented way out that does not
    //     require a console script.
    const venvPy = platform === "win32"
      ? join(dir, ".venv", "Scripts", "python.exe")
      : join(dir, ".venv", "bin", "python");
    const envPy = String(env[PYTHON_BIN_ENV] ?? "").trim();
    const python = isExecutable(venvPy)
      ? venvPy
      : envPy && isExecutable(envPy)
        ? envPy
        : _which("python3", pathVar, isExecutable, platform, sep)
          ?? _which("python", pathVar, isExecutable, platform, sep);
    if (python) {
      return {
        // `-P` keeps CPython from prepending the process cwd to sys.path for
        // `-m` (CWE-427: a planted tortoise/ package in the agent's workspace
        // would otherwise execute instead of this checkout's).
        argv: [python, "-P", "-m", "tortoise"],
        cwd: dir,
        kind: "module",
        source: `module-dir:${dir}`,
      };
    }
  }
  return null;
}

/**
 * #5109 (the capture-hook half): say so when a credential store is
 * group/other-readable.
 *
 * EVERY writer of this store already pins it closed — the CLI writes it 0600
 * and the directory 0700 (#1708) — but nothing verified that on READ, so a
 * store whose mode had drifted (restored from a backup, re-created by hand,
 * `cp`'d without `-p`) was opened and its value used at whatever mode it
 * carried, silently. This is the sibling of
 * `tortoise/__main__.py::_warn_if_credential_store_is_readable`: same check,
 * same shape, the OTHER in-repo reader.
 *
 * What this is, and is not (mirrored from the CLI half, deliberately):
 *
 * * It WARNS, it does not refuse. A `0644` store behind a `0700` parent is not
 *   reachable by another user (#5109's own 2026-10-09 correction), so refusing
 *   would over-block a setup that is not exposed.
 * * It NEVER prints the credential — the path and the mode only. A warning
 *   that quotes what it warns about would write the secret into the very
 *   transcript this issue is about.
 * * It goes to **stderr** (`warn`), never stdout — and since this seam's `warn`
 *   now routes to the footer/record rather than the console (#15002), the point
 *   stands: this is a hazard hint, not a capture event, and it must never land
 *   in an interactive pane.
 * * It cannot fail the command. A store we cannot `stat` is not this check's
 *   business — credential resolution already succeeded by reading it.
 */
export function warnIfCredentialStoreIsReadable(path: string): void {
  let mode: number;
  try {
    mode = statSync(path).mode & 0o777;
  } catch {
    return; // absent / unstattable — nothing to check (never throw)
  }
  if ((mode & 0o077) === 0) return; // no group/other bits at all → silence
  if (_CREDENTIAL_MODE_WARNED.has(path)) return;
  _CREDENTIAL_MODE_WARNED.add(path);
  warn(
    `${path} is mode ${mode.toString(8).padStart(4, "0")} — group/other can ` +
      `read the credential stored in it. Fix: chmod 600 ${path}`,
  );
}

// ── #17320: secret-less `.tortoise.json` project routing ─────────────────
export interface ProjectRoutingFile {
  path: string;
  org?: string;
  writeGraphPresent: boolean;
  writeGraph?: string | null;
  readOnly: boolean;
  readGraphsPresent: boolean;
  readGraphs?: string[] | "*";
}

const _ROUTING_WARNED = new Set<string>();
function _safeRoutingText(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const v = value.trim();
  if (!v) return undefined;
  if (v.includes(",") || v === "*" || v === "__none__") return undefined;
  for (let i = 0; i < v.length; i++) {
    const code = v.charCodeAt(i);
    if (code < 0x20 || code > 0x7e) return undefined;
  }
  return v;
}


/** Load the nearest `.tortoise.json` (cwd -> checkout root), strict allowlist. */
export function loadProjectRouting(cwd: string = process.cwd()): ProjectRoutingFile | undefined {
  let base: string;
  try {
    base = resolvePath(cwd);
  } catch {
    return undefined;
  }
  const dirs: string[] = [base];
  let cur = base;
  let mainRoot: string | undefined;
  for (;;) {
    const marker = join(cur, ".git");
    let markerStat;
    try {
      markerStat = lstatSync(marker);
    } catch {
      markerStat = undefined;
    }
    if (markerStat) {
      if (dirs[dirs.length - 1] !== cur) dirs.push(cur);
      if (markerStat.isFile()) {
        try {
          const raw = readFileSync(marker, "utf8").trim();
          if (raw.startsWith("gitdir: ")) {
            const gitdir = realpathSync(resolvePath(cur, raw.slice("gitdir: ".length).trim()));
            const commonRaw = readFileSync(join(gitdir, "commondir"), "utf8").trim();
            const commonDir = realpathSync(resolvePath(gitdir, commonRaw));
            const backlinkRaw = readFileSync(join(gitdir, "gitdir"), "utf8").trim();
            const backlink = realpathSync(resolvePath(gitdir, backlinkRaw));
            // Mirror project_routing.checkout_roots: only a real linked
            // worktree (<main>/.git/worktrees/<name>) may redirect routing.
            if (backlink === realpathSync(marker)
                && basename(commonDir) === ".git"
                && dirname(gitdir) === join(commonDir, "worktrees")) {
              mainRoot = dirname(commonDir);
            }
          }
        } catch {
          /* malformed worktree metadata: fall back to the worktree root only */
        }
      }
      break;
    }
    const parent = dirname(cur);
    if (parent === cur) break;
    cur = parent;
  }
  if (mainRoot && !dirs.includes(mainRoot)) dirs.push(mainRoot);
  for (const dir of dirs) {
    const path = join(dir, ".tortoise.json");
    let st;
    try {
      st = lstatSync(path);
    } catch {
      continue;
    }
    if (st.isSymbolicLink() || !st.isFile() || st.size > 64 * 1024) {
      if (!_ROUTING_WARNED.has(path)) {
        _ROUTING_WARNED.add(path);
        console.warn(`⚠️  ${path}: unsafe .tortoise.json — ignoring project routing.`);
      }
      return undefined;
    }
    let data: unknown;
    try {
      data = JSON.parse(readFileSync(path, "utf8"));
    } catch {
      return undefined;
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) return undefined;
    const obj = data as Record<string, unknown>;
    for (const key of Object.keys(obj)) {
      if (key !== "org" && key !== "write_graph" && key !== "read_graphs") {
        const bucket = `${path}\0${key}`;
        if (!_ROUTING_WARNED.has(bucket)) {
          _ROUTING_WARNED.add(bucket);
          console.warn(`⚠️  ${path}: ignoring forbidden key '${key}' — .tortoise.json may only declare org, write_graph and read_graphs.`);
        }
      }
    }
    let org: string | undefined;
    if ("org" in obj) {
      org = _safeRoutingText(obj.org);
      if (org === undefined) return undefined;
    }
    let writeGraphPresent = false;
    let writeGraph: string | null | undefined;
    let readOnly = false;
    if ("write_graph" in obj) {
      writeGraphPresent = true;
      if (obj.write_graph === null) {
        writeGraph = null;
        readOnly = true;
      } else {
        writeGraph = _safeRoutingText(obj.write_graph);
        if (writeGraph === undefined) return undefined;
      }
    }
    let readGraphsPresent = false;
    let readGraphs: string[] | "*" | undefined;
    if ("read_graphs" in obj) {
      readGraphsPresent = true;
      if (obj.read_graphs === "*") {
        readGraphs = "*";
      } else if (Array.isArray(obj.read_graphs)) {
        const entries: string[] = [];
        for (const item of obj.read_graphs) {
          const v = _safeRoutingText(item);
          if (v === undefined) return undefined;
          if (!entries.includes(v)) entries.push(v);
        }
        readGraphs = entries;
      } else {
        return undefined;
      }
    }
    return { path, org, writeGraphPresent, writeGraph, readOnly, readGraphsPresent, readGraphs };
  }
  return undefined;
}

/** Serialize the two capture routing headers (never host/secret). */
export function projectRoutingHeaders(cfg: CaptureConfig): Record<string, string> {
  const headers: Record<string, string> = {};
  if (cfg.org) headers["X-Tortoise-Org"] = cfg.org;
  if (cfg.writeGraphPresent) {
    headers["X-Tortoise-Write-Graph"] = cfg.writeGraph ?? "__none__";
  }
  return headers;
}

/**
 * Resolve apiUrl/apiKey: env first, then `~/.pi/agent/tortoise-config.json`.
 * The Pi install already exports both into the launching shell, so the happy
 * path needs no config file at all.
 *
 * CO-SOURCE (#2369 D1.1, mirrored from `tortoise/__main__.py::_resolve_config_path`):
 * one identity = one source chain. When the KEY came from the env, the env
 * `TORTOISE_API_URL` may apply (default when unset). When the key came from
 * the FILE, its URL resolves from the SAME file or the built-in default ONLY —
 * a poisoned env must never redirect a stored `tt_…` credential (and every
 * captured conversation with it) to an attacker host.
 */
export function resolveConfig(
  env: Env = typeof process === "undefined" ? {} : process.env,
  configPath: string = CONFIG_PATH,
  cwd: string = typeof process === "undefined" ? "." : process.cwd(),
): CaptureConfig {
  let file: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(readFileSync(configPath, "utf-8"));
    if (parsed && typeof parsed === "object") file = parsed as Record<string, unknown>;
  } catch {
    // absent / unreadable config — env vars or defaults apply
  }
  // Empty/whitespace env keys are treated as unset (the CLI's strip rule) so a
  // blank env key can never shadow a stored one or join a split-brain chain.
  const envKey = String(env.TORTOISE_API_KEY ?? "").trim();
  const fileKey = typeof file.apiKey === "string" ? file.apiKey.trim() : "";
  const fileUrl = typeof file.apiUrl === "string" ? file.apiUrl : "";

  const apiKey = envKey || fileKey;
  // #5109: a FILE-sourced key is the only case worth checking — an env key has
  // no store on disk to have drifted. Checked here rather than in the caller
  // because `resolveConfig` IS this runtime's credential-USE seam.
  if (!envKey && fileKey) warnIfCredentialStoreIsReadable(configPath);
  // ENV key → env URL chain; FILE key → file URL chain (never env).
  const apiUrl = String((envKey ? env.TORTOISE_API_URL : fileUrl) || DEFAULT_API_URL).replace(/\/+$/, "");
  const cfg: CaptureConfig = { apiKey, apiUrl };
  const routing = loadProjectRouting(cwd);
  // `.tortoise.json` owns the routing org; fall back to the SAME config
  // record's declared org so a repo that omits `org` still freezes an org-bound
  // destination (#17320). Never a separate store hint, and never the file's org
  // when an env key supplied the credential: that org can drift from the key
  // and must not authorize a credential it does not own.
  const routingOrg = routing?.org;
  const org = routingOrg ?? (envKey ? undefined : _safeRoutingText(file.org_id));
  if (routing) {
    cfg.routing = true;
    // Only the project's own `org` is a routing ASSERTION sent as
    // `X-Tortoise-Org`; a credential-store org is frozen into the destination
    // for identity/hold checks but never asserted, because a store org that
    // has drifted from its key makes every capture a permanent 403 (#17410).
    if (routingOrg) cfg.org = routingOrg;
    if (routing.writeGraphPresent) {
      cfg.writeGraphPresent = true;
      cfg.writeGraph = routing.writeGraph ?? null;
      if (routing.readOnly) cfg.readOnly = true;
    }
  }
  cfg.destination = {
    endpoint: apiUrl,
    org_id: org ?? null,
    org_asserted: Boolean(routing?.org),
    graph_id: routing?.writeGraphPresent
      ? (routing.writeGraph ?? null)
      : null,
  };
  return cfg;
}

/**
 * machine_id = sha256 hex of `{hostname}\0{username}` — mirrors
 * `tortoise/session_attribution.py::derive_machine_id` (never-throw). It is
 * client-claimed install attribution, never security-trusted (server stores it
 * verbatim as an additive Session property).
 */
export function deriveMachineId(): string {
  if (cachedMachineId !== undefined) return cachedMachineId;
  let host = "";
  let user = "";
  try {
    host = hostname();
  } catch {
    host = "unknown-host";
  }
  try {
    user = userInfo().username;
  } catch {
    user = "unknown";
  }
  if (!host) host = "unknown-host";
  if (!user) user = "unknown";
  cachedMachineId = createHash("sha256").update(`${host}\0${user}`, "utf8").digest("hex");
  return cachedMachineId;
}

// ── Turn extraction ───────────────────────────────────────────────────────

function flattenContent(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  const parts: string[] = [];
  for (const part of content) {
    if (part && typeof part === "object" && typeof (part as { text?: unknown }).text === "string") {
      parts.push((part as { text: string }).text);
    }
  }
  return parts.join("\n");
}

/**
 * Convert Pi session entries into the canonical hosted conversation turns.
 * Pi entries are `{ type: "message", message: { role, content } }`; system
 * prompts, tool results, bash/custom/compaction entries are context noise and
 * skipped (the same user/assistant-only convention as the Claude capture).
 */
export function extractTurns(entries: Array<Record<string, unknown>>): Turn[] {
  const turns: Turn[] = [];
  for (const entry of entries) {
    if (!entry || entry.type !== "message") continue;
    const message = (entry.message ?? {}) as Record<string, unknown>;
    const role = String(message.role ?? "");
    if (role !== "user" && role !== "assistant") continue;
    const text = flattenContent(message.content).trim();
    if (!text) continue;
    // #4897: clip WITH a marker rather than `slice(0, TURN_MAX_CHARS)`. A cut
    // turn now records its true length, so a reader can tell "the user said
    // this much" from "we cut it here" — the silent mid-word cut is the defect.
    turns.push({ role, content: clipTurnContent(text) });
    // Keep the MOST RECENT turns — matching the backfill leg's
    // `window_turns` (`turns[-MAX_TURNS:]`). Dropping the oldest is the
    // whole point: recent context is what memory wants. An early `break`
    // here would keep the OLDEST MAX_TURNS instead (#3707).
    if (turns.length > MAX_TURNS) turns.shift();
  }
  return turns;
}

/** `source` is the session-file stem (basename only — never a full path). */
export function sourceName(sessionFile: string | undefined | null): string {
  if (!sessionFile) return HARNESS;
  return basename(String(sessionFile)).replace(/\.jsonl$/i, "") || HARNESS;
}

/** Best-effort `provider/model` label from the active Pi model. */
export function modelLabel(model: unknown): string | undefined {
  if (!model || typeof model !== "object") return undefined;
  const m = model as { provider?: unknown; id?: unknown };
  const provider = typeof m.provider === "string" ? m.provider : "";
  const id = typeof m.id === "string" ? m.id : "";
  const label = provider && id ? `${provider}/${id}` : id || provider;
  // Server bound (model max_length=128) + control-char rejection.
  const clean = label.replace(/[\x00-\x1f]/g, "").trim();
  return clean ? clean.slice(0, 128) : undefined;
}

/** #3516 §B / #3515 piece 12: the closed set of clocks a leg may CLAIM. Pinned
 *  here as well as at the server (`_SESSION_CAPTURED_AT_SOURCE_VALUES`) because
 *  the spool is the leg that can lose the conversation: a source the server
 *  refuses is a 422, a 422 is classified PERMANENT, and the drain then unlinks
 *  the entry's turn log — the only copy. Normalising here makes that refusal
 *  unreachable from either spool leg. */
const CLIENT_CAPTURED_AT_SOURCES = new Set([
  "cli_observed",
  // #3515 piece 12: the store-sync backstop's clock is the JSONL entry's own
  // `timestamp` — its own member, because recording it as `file_mtime` would
  // state a provenance the value does not have.
  "entry_timestamp",
  "file_mtime",
  "unknown",
]);

/** #7708: the CLOSED producer-lane vocabulary, mirroring the server's
 *  `hosted_api._SESSION_CAPTURE_LANE_VALUES` (the set that produces the 422).
 *  Pinned here (not imported — this is a different language) for the same reason
 *  as `CLIENT_CAPTURED_AT_SOURCES`: the spool is the leg that can lose the
 *  conversation. Distinct from the EXTRACTION lane (m2/v2): same word, different
 *  meaning. A test asserts this equals the server's set, so drift reds. */
export const CAPTURE_LANES = new Set(["hook", "store_sync"]);

/** The ONE lane normalisation, used by the writer and every comparison site.
 *
 *  Returns the value iff it is a recognised lane, else `undefined` ("no lane").
 *  A non-string or an unrecognised token can therefore never be stored, posted,
 *  or used as part of a filing identity — the server's 422 for a bad lane is
 *  unreachable from either spool leg, and a stored falsy lane (`""`/`0`/`false`)
 *  normalises to the SAME `undefined` the payload omits, so the skip clause and
 *  the compare-and-swap agree with the wire (without this, `undefined === ""` is
 *  false on both and the entry re-POSTs its whole transcript on every drain —
 *  the #4714 amplification loop). */
export function normaliseLane(value: unknown): string | undefined {
  return typeof value === "string" && CAPTURE_LANES.has(value) ? value : undefined;
}

/** A usable client capture instant, or `undefined`.
 *
 *  `typeof !== "number"` already refuses `true`/`false` (a JSON bool is not a
 *  clock), and `Number.isFinite` refuses `NaN`/`Infinity` — which do NOT
 *  round-trip: `JSON.stringify` emits `null` for them, so the Python leg would
 *  read a stamp of `null` where this leg wrote a number. */
function finiteInstant(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

/** Resolve the client stamp as a PAIR: the instant with ITS OWN clock.
 *
 *  Never resolved independently. A source names the clock that PRODUCED the
 *  instant, so pairing a stored instant with a later writer's source relabels a
 *  real observation with a clock that did not make it — and because `unknown`
 *  DISABLES the floor while an absent source PASSES it, that relabelling flips
 *  a verifiable session to unverifiable (#3516 §B review: reproduced PASSED ->
 *  DISABLED).
 *
 *  Precedence is first-writer-wins on the INSTANT (matching the lane's monotone
 *  rule and the server's `coalesce`), with the source taken from the SAME
 *  writer. Falsiness is not absence: `0.0` is the epoch and is a real value. */
function stampPair(
  prior: SpoolMeta | undefined,
  snapshot: { clientCapturedAt?: number; clientCapturedAtSource?: string },
): [number | undefined, string | undefined] {
  const candidates: Array<[unknown, unknown]> = [
    [prior?.client_captured_at, prior?.client_captured_at_source],
    [snapshot.clientCapturedAt, snapshot.clientCapturedAtSource],
  ];
  for (const [instant, source] of candidates) {
    const at = finiteInstant(instant);
    if (at === undefined) continue;
    // piece 12 row 1: the Pi recorder always has a clock and claims NO source,
    // and an absent source PASSES the floor. Absent stays absent — never filled
    // in from the other writer.
    if (source === undefined || source === null) return [at, undefined];
    // An unrecognised token becomes `unknown`, which DISABLES the floor:
    // dropping it instead would leave the source absent, PASSING a session
    // whose clock we demonstrably cannot name.
    return [
      at,
      typeof source === "string" && CLIENT_CAPTURED_AT_SOURCES.has(source)
        ? source
        : "unknown",
    ];
  }
  return [undefined, undefined];
}

/** The server cap on the client-claimed attribution fields
 *  (`hosted_api.SessionRequest`): `machine_id` ≤256, `model` ≤128. Beyond
 *  either is a 422, which `flushSpool` classifies PERMANENT → the entry goes
 *  terminal. The WRITER bounds both (`deriveMachineId` emits 64 hex chars;
 *  `modelLabel` slices to 128), but the DRAIN forwards the on-disk meta — so a
 *  hand-edited / foreign / corrupt `meta.json` (the PR's own threat model) could
 *  put an over-long field on the wire and strand the capture, the same class the
 *  harness normalisation closed (#8531 review). TOTAL read: a non-string is
 *  OMITTED, and control chars / surrounding whitespace are stripped exactly as
 *  the Python leg's `sanitize_attribution_field` does, so the two legs agree. */
export function boundAttribution(value: unknown, maxLength: number): string | undefined {
  if (typeof value !== "string") return undefined;
  const clean = value.replace(/[\x00-\x1f]/g, "").trim();
  return clean ? clean.slice(0, maxLength) : undefined;
}

/** The wire's session id: a NON-BLANK string, or `undefined` (the server mints).
 *
 *  ⛔ The twin of the Python leg's `capture_spool._normalise_session_id`
 *  (#9599), and it is load-bearing, not tidying. A present but BLANK id
 *  (`"   "`, `"\t"`) is truthy, so every `?? ""`/`||` default upstream keeps
 *  it; the server now answers `POST /v1/sessions` with **422**, and
 *  `classifyFailure` calls a 422 PERMANENT — so an un-normalised blank would
 *  strand the capture in the spool FOREVER instead of letting the server mint
 *  an id. Sending `undefined` (the key is dropped by JSON.stringify) is the
 *  same "name no session, let the server mint" contract the Python spool
 *  wires, which is what the two legs must agree on.
 *
 *  A padded-but-REAL id (`"  s1  "`) passes through unchanged: it is a
 *  legitimate identity (#9599's recorded position), and trimming here would
 *  silently file the capture under a DIFFERENT session than the client named.
 *
 *  ⚠️ `String.prototype.trim` and Python's `str.strip` do NOT agree on the
 *  whitespace class: `trim` misses `\u001c-\u001f` and `\u0085`, which Python
 *  treats as blank, and it ADDS `\uFEFF` (a BOM), which Python does not. Both
 *  directions are wrong for this wire: the first would put a blank on the wire
 *  the server refuses PERMANENTLY, the second would silently replace a
 *  client-named id with a minted one. So the class is spelled out rather than
 *  borrowed from `trim` — `[^\S\uFEFF]` is "whitespace, but not the BOM", plus
 *  the two ranges Python has and JS `\s` lacks. The twin has to be the SAME
 *  rule, not a similar one, and both halves are pinned in the test.
 */
const BLANK_SESSION_ID = /^(?:[^\S\uFEFF]|[\u001c-\u001f\u0085])*$/;

export function normaliseSessionId(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  return BLANK_SESSION_ID.test(value) ? undefined : value;
}

/** A STABLE local session id for a session that arrived with none (#9599).
 *
 *  The exact twin of Python's `__main__._local_session_id` (#3963): anchored to
 *  the resolved transcript PATH — never its content — so every per-turn
 *  snapshot of one conversation addresses ONE spool entry, with the stem kept
 *  readable and the path digest disambiguating two files with one basename.
 *
 *  ⛔ It has to be the SAME derivation on both legs: they share one spool
 *  directory, so a different spelling would split one session across two
 *  entries (or, worse, collide two sessions onto one).
 *
 *  Returns `undefined` when there is no path to anchor to — the caller then
 *  treats the session as unnamed and declines to spool, which is what an
 *  absent id already did.
 */
/** Python's `Path(p).resolve()` — the LONGEST EXISTING PREFIX, then the rest.
 *
 *  ⛔ Node's `realpathSync` is not a drop-in: it throws ENOENT for a missing
 *  LEAF, so a fallback to the lexical `resolve()` would key a session on a
 *  different string than Python whenever the leaf does not exist yet (a hook
 *  spooling before its transcript is created) AND the path crosses a symlink —
 *  one session, two entries, once the file appears. `resolve(strict=False)`
 *  never raises for that: it resolves what exists and appends the remainder, so
 *  the same walk is done here.
 */
function pythonResolve(file: string): string {
  const whole = resolvePath(file);
  const remaining: string[] = [];
  let head = whole;
  for (;;) {
    try {
      const real = realpathSync(head);
      return remaining.length ? join(real, ...remaining.reverse()) : real;
    } catch {
      const parent = dirname(head);
      if (parent === head) return whole; // filesystem root: nothing resolved
      remaining.push(basename(head));
      head = parent;
    }
  }
}

export function localSessionId(sessionFile: unknown): string | undefined {
  if (typeof sessionFile !== "string" || !sessionFile) return undefined;
  // ⛔ The digest anchors on the REAL path, and the stem on the ORIGINAL one —
  // exactly what Python's `Path(p).resolve()` + `Path(p).stem` do. Getting
  // either wrong splits one session across two spool entries on the very
  // platforms that matter: a lexical anchor differs from Python's realpath on
  // macOS (`/tmp` -> `/private/tmp`) and anywhere a harness reaches its
  // transcript through a symlinked directory.
  const anchor = pythonResolve(sessionFile);
  const digest = createHash("sha256").update(anchor, "utf8").digest("hex").slice(0, 12);
  return `${pythonStem(sessionFile).slice(0, 240)}-${digest}`;
}

/** `pathlib.Path.stem` for the trailing-dot case Node's `extname` gets wrong.
 *
 *  `Path('a.jsonl.').stem` is `'a.jsonl.'` — Python treats a TRAILING dot as no
 *  suffix — while `basename(x, extname(x))` strips it, because Node's `extname`
 *  returns `'.'` for that name. And `Path('.gitignore').stem` is `.gitignore`,
 *  so a leading dot is not a suffix either.
 */
function pythonStem(file: string): string {
  const base = basename(file);
  const dot = base.lastIndexOf(".");
  if (dot <= 0 || dot === base.length - 1) return base;
  return base.slice(0, dot);
}

/** The POST /v1/sessions payload — the same shape `tortoise session capture` sends. */
export function buildCapturePayload(args: {
  sessionId: string;
  turns: Turn[];
  source: string;
  machineId: string;
  model?: string;
  /**
   * #3516 §B: the lane of the SPOOL ENTRY being drained — never a constant.
   * The lane describes the entry's PRODUCER, not the process doing the
   * draining: `flushSpool` drains entries written by other legs, and a
   * hardcoded 'hook' here would stamp a lane on a lane-less backfill/import
   * entry — defeating falsifiability in the false-POSITIVE direction. The
   * in-process hook passes 'hook' when it SPOOLS (see `spoolSnapshot`).
   */
  captureLane?: string;
  /** #3516 §B / #3515 piece 12: the client's OWN capture instant (unix seconds)
   *  and the clock it came from, for the timestamp floor. Omitted = absent, and
   *  a drain must forward exactly what the ENTRY carries — inventing an instant
   *  on a lane-less pre-#3516 entry would make the floor pass on nothing. */
  clientCapturedAt?: number;
  clientCapturedAtSource?: string;
}): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    harness: HARNESS,
    // #9599: NORMALISED at the WIRE, like the lane/stamp/machine_id below — a
    // blank id from the shared spool directory would otherwise be a permanent
    // 422 (classified PERMANENT, which strands the capture). Omitted rather
    // than `null`, matching how `machine_id`/`capture_lane` signal absence.
    // See `normaliseSessionId`.
    session_id: normaliseSessionId(args.sessionId),
    source: args.source,
    conversation: args.turns,
    // #8531 review: capped at the WIRE (`machine_id` ≤256, `model` ≤128 are
    // server bounds; exceeding either is a PERMANENT 422 that strands the
    // entry). Both reads are TOTAL and delegate to the writers' own rule, so the
    // writer and the wire cannot disagree.
    machine_id: boundAttribution(args.machineId, 256),
  };
  // #7708: NORMALISED at the WIRE, not only at the writer. The drain forwards
  // whatever is on disk, and the two legs share one directory — so a meta the
  // OTHER leg (or a hand-edit) left with an unrecognised token would otherwise
  // be posted verbatim, and the server's refusal is a 422. A stored falsy lane
  // normalises to the same `undefined` the skip clause and the CAS use, so all
  // three agree.
  const drainLane = normaliseLane(args.captureLane);
  if (drainLane) payload.capture_lane = drainLane;
  const postedAt = finiteInstant(args.clientCapturedAt);
  if (postedAt !== undefined) {
    payload.client_captured_at = postedAt;
    const src = args.clientCapturedAtSource;
    if (src !== undefined && src !== null) {
      payload.client_captured_at_source =
        typeof src === "string" && CLIENT_CAPTURED_AT_SOURCES.has(src)
          ? src
          : "unknown";
    }
  }
  const wireModel = boundAttribution(args.model, 128);
  if (wireModel) payload.model = wireModel;
  return payload;
}

// ── Hosted POSTs ──────────────────────────────────────────────────────────

async function post(
  cfg: CaptureConfig,
  path: string,
  body: Record<string, unknown>,
  fetchImpl: FetchLike,
  timeoutMs: number = REQUEST_TIMEOUT_MS,
): Promise<PostResult> {
  if (!cfg.apiKey) return { ok: false, detail: "no TORTOISE_API_KEY configured" };
  if (cfg.readOnly) {
    return { ok: false, detail: "capture skipped: write_graph is null (read-only project)" };
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetchImpl(`${cfg.apiUrl}${path}`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${cfg.apiKey}`,
        "Content-Type": "application/json",
        ...(path === "/v1/sessions/install-probe" ? {} : projectRoutingHeaders(cfg)),
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (res.ok) {
      // #12460: the 2xx BODY is the evidence. What the server said about the
      // capture lives there — the raw receipt's `extracted` on this leg, or a
      // synthesised confirmation body's `confirmed` on the Python drain's — and
      // it is the ONLY input the
      // spool marker's stamp/clear is allowed to act on (see `outcomeRecorded` /
      // `outcomeUnrecorded`). A body that is empty, not JSON, or says nothing about
      // the outcome leaves `body` undefined — the filing succeeded, and "succeeded"
      // is not "recorded how extraction ended".
      let parsed: unknown;
      try {
        parsed = await res.json();
      } catch {
        // a 2xx with no usable JSON body carries no verdict
        parsed = undefined;
      }
      return parsed === undefined
        ? { ok: true, status: res.status }
        : { ok: true, status: res.status, body: parsed };
    }
    let detail = `HTTP ${res.status}`;
    // ⛔ THE RAW BODY, best-effort (#14700). Reading `res.json()` alone DROPPED a
    // body the transport cut mid-JSON: the parse throws, `detail` stays a bare
    // `HTTP 409`, and every reader of it — including `serverRefusalField`'s prefix
    // fallback — sees no `{` at all. Measured in review: the body was already
    // discarded one function before the fallback that exists for it could run, so
    // that fallback was unreachable on the one arm it was written for. `text()`
    // then parse keeps the bytes for the reader; a body that IS valid JSON takes
    // the same path it always did.
    try {
      // ⛔ BOTH SHAPES. A real `Response` has `text()`; this file's own test doubles
      // (and any caller's `FetchLike`) may implement only `json()`. Preferring
      // `text()` keeps a CUT body readable; falling back to `json()` keeps every
      // existing double working — and a `post()` that silently dropped a body it
      // could have read is the defect this arm is about.
      if (typeof res.text === "function") {
        const raw = await res.text();
        let parsed: { detail?: unknown } | undefined;
        try {
          parsed = raw ? (JSON.parse(raw) as { detail?: unknown }) : undefined;
        } catch {
          parsed = undefined;
        }
        // ⛔ ONE COMPOSITION POINT, CAPPED ONCE — and that is the whole point. A cap
        // on the non-JSON arm alone left the PARSED arm unbounded: measured through
        // this real client, a well-formed 422 echoing its input (`{"detail": [{"loc":
        // …, "input": "x"*200000}]}` — the pydantic shape a capture POST produces)
        // still wrote a 200 226-char discard line, while the same body unparseable
        // gave 4 292. The string reaches `quarantineEntry`'s discard record,
        // `terminal_failure.detail` on the entry meta, and the console, so the bound
        // has to be on the SUFFIX, whichever arm built it. The Python transport
        // bounds its copy in `__main__._bounded_error_body` (prose 500 /
        // machine-readable 8192); this leg is ONE flat ceiling because it cannot tell
        // a typed body from prose until it has read it, and 4096 is above every typed
        // refusal measured on this route.
        const suffix = parsed && parsed.detail ? JSON.stringify(parsed.detail) : raw;
        if (suffix) detail += ` — ${suffix.slice(0, 4096)}`;
      } else {
        const parsed = (await res.json()) as { detail?: unknown };
        const suffix = parsed && parsed.detail ? JSON.stringify(parsed.detail) : undefined;
        if (suffix) detail += ` — ${suffix.slice(0, 4096)}`;
      }
    } catch {
      // an unreadable error body — the status is enough
    }
    // #14700: the advertised wait, from the header (the body may also carry one).
    // Total: an absent/short-circuited `headers` (every test double) answers
    // `undefined`, and an unparseable value is not a verdict.
    const retryAfterS = headerRetryAfter(res.headers);
    return { ok: false, status: res.status, detail, ...(retryAfterS !== undefined ? { retry_after_s: retryAfterS } : {}) };
  } catch (err) {
    const reason = err instanceof Error && err.name === "AbortError"
      ? `timed out after ${timeoutMs / 1000}s`
      : err instanceof Error
        ? err.message
        : String(err);
    return { ok: false, detail: reason };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Install-probe beacon — harness + timestamp ONLY, zero conversation content.
 * Budgeted at PROBE_TIMEOUT_MS: it is best-effort install telemetry, and Pi
 * awaits `session_start`, so it must never hold up startup.
 */
export function postInstallProbe(
  cfg: CaptureConfig,
  fetchImpl: FetchLike = fetch as unknown as FetchLike,
): Promise<PostResult> {
  return post(cfg, "/v1/sessions/install-probe", { harness: HARNESS }, fetchImpl, PROBE_TIMEOUT_MS);
}

/** File one session — the server upserts on `session_id`. */
export function postCapture(
  cfg: CaptureConfig,
  payload: Record<string, unknown>,
  fetchImpl: FetchLike = fetch as unknown as FetchLike,
  timeoutMs: number = REQUEST_TIMEOUT_MS,
): Promise<PostResult> {
  return post(cfg, "/v1/sessions", payload, fetchImpl, timeoutMs);
}

// ── Durable capture spool (#3963) ─────────────────────────────────────────
//
// The defect this closes: capture happened ONLY on `session_shutdown`, so an
// interrupted / killed / laptop-closed session filed NOTHING — invisibly. The
// transcript is already durable on disk; what is lost is the FILING.
//
// Cadence (see ~/.pi/agent/state/research-capture-cadence-precedent.md):
//   * cheap capture FREQUENTLY — each `turn_end` appends the new turn(s) to a
//     local write-ahead log. The append is O(new turns), NOT O(whole session).
//     (The snapshot itself is the harness's own O(conversation) read.)
//   * costly extraction DEFERRED — the network POST (which triggers server-side
//     LLM extraction) is attempted only at an opportunity AFTER the session is
//     no longer live: `session_start` (a later session replays an interrupted
//     one), `agent_end` for a DIFFERENT session, or `session_shutdown` as the
//     final flush.
//
// Deliberately NOT "every N turns": the field converges on per-turn capture
// with deferred extraction, and no product ships a product-defined N-turns
// cadence — an N is a tunable inside a named pattern, not the pattern itself
// (research §c.2). There is no N constant here.
//
// Bounds are COUNT and BYTES — never time. #3870 (owner) ruled that the local
// capture spool is type-2 user data kept "until the user deletes it", and that
// a TTL / max-age / "prune after N days" CONTRADICTS that ruling. A count or
// byte bound is a size bound, not a clock — and it is an ADMISSION bound, not an
// eviction trigger: only a FILED entry (whose content is already on the wire) or
// a quarantined `.orphan` (unreachable to every surface) may ever be reclaimed.
// A spool at a ceiling with nothing reclaimable is SATURATED: it REFUSES the
// write, records the refusal, keeps the backlog, and reports
// `capture: SATURATED`. The oldest undelivered entry is never reaped to make
// room (capture-loss, 2026-11-01; supersedes #6388).
//
// Idempotency: `session_id` remains the SERVER's upsert key. On top of it the
// client derives a content-addressed capture key
// `sha256(session_id \0 sha256(turns))` — stable across replays, distinct when
// the conversation actually changed. A snapshot whose capture key was already
// filed short-circuits before the network, so replaying a spool twice files
// ONE session and issues ONE POST.

export const SPOOL_DIR = join(homedir(), ".tortoise", "capture-spool");
/** The store-sync backstop's cursor store (whose dead-letter substrate is the
 *  count the health line reports). `tortoise/store_sync.py::default_cursor_dir`
 *  is the same path — one directory, two readers. */
export const STORE_SYNC_DIR = join(homedir(), ".tortoise", "store-sync");
/**
 * Spool ceilings. Count AND bytes (the issue's contract). These are NOT a TTL —
 * see the #3870 note above.
 *
 * `SPOOL_MAX_ENTRY_BYTES` must exceed the SERVER's own legal maximum, or a
 * legal capture is discarded as oversized: the handler accepts `MAX_TURNS`
 * (500) turns of up to `TURN_MAX_CHARS` characters — the client clip reserves
 * the #4897 truncation marker inside that window — and non-ASCII text
 * is up to 4 UTF-8 bytes per character → ~10 MB of JSON. 16 MiB leaves room for
 * the envelope. (A 4 MiB ceiling silently discarded legal CJK sessions.)
 */
// ⛔ The COUNT ceiling is an ADMISSION bound, not an eviction trigger: it may
// only ever evict a FILED entry (see `pruneSpool`). Measured on pi-cell-3,
// 2026-11-01: 1000 spool entries = 5,463,464 bytes (5.4 KiB each), i.e. the
// 1000-entry cap bound at ~5 MiB while the BYTE ceiling below allows 256 MiB —
// so the count cap provided no disk protection and was the only thing evicting
// UNDELIVERED captures (80 of them, `discarded.jsonl`). 20000 x 5.4 KiB ~= 108
// MiB, still under the byte ceiling, which makes the BYTES the effective bound
// and gives an indefinite keyless backlog a stated retention window: at the
// measured fleet rate (~333 sessions/day) 20000 entries ~= 60 days.
export const SPOOL_MAX_ENTRIES = 20000;
export const SPOOL_MAX_TOTAL_BYTES = 256 * 1024 * 1024;
export const SPOOL_MAX_ENTRY_BYTES = 16 * 1024 * 1024;
/** Exponential backoff for TRANSIENT failures only (network / 5xx / retryable 4xx). */
export const RETRY_BASE_MS = 30_000;
export const RETRY_MAX_MS = 6 * 60 * 60 * 1000;
/** Mirrors the Python leg's `_MAX_ATTEMPTS`: the backoff saturates long before. */
export const MAX_ATTEMPTS = 64;

/** Discard reasons — every one is written to `discarded.jsonl` (observable). */
/** An entry that can never be filed: its bytes exceed `maxEntryBytes`, so no
 *  attempt could ever succeed. RECORDED and KEPT when the entry already exists on
 *  disk (marked `terminal_failure`, never retried) — NEVER unlinked
 *  (capture-loss residual 5). It used to be the ONE branch that deleted a
 *  PREVIOUSLY SPOOLED capture: a 1 KB conversation was destroyed by one
 *  oversized turn, below every other ceiling. A fresh snapshot that is oversized
 *  was never on disk, so there the record alone is the whole story. */
export const DISCARD_ENTRY_TOO_LARGE = "entry_too_large";
/** A WRITE that would take a LEGAL, fileable entry past `maxEntryBytes`.
 *  Nothing is removed and nothing is abandoned: the stored entry (a PREFIX of
 *  this snapshot, under the bound) is left untouched and filable, and the next
 *  admitted write re-offers the refused turns. This is the arm that replaced a
 *  silent abandonment — marking the entry `terminal_failure` here meant a legal
 *  capture sat on disk that no drain would ever POST, no health line counted,
 *  and no instrument reported (capture-loss, #10479 review). */
export const DISCARD_ENTRY_GROWTH_REFUSED = "entry_growth_refused";
export const DISCARD_COUNT_EXCEEDED = "spool_count_exceeded";
export const DISCARD_BYTES_EXCEEDED = "spool_total_bytes_exceeded";
export const DISCARD_TRANSCRIPT_EMPTY = "transcript_empty";
/** The turn log EXISTS with bytes but yields no parseable turn — a torn UTF-8
 *  append, a non-UTF-8 tail, or a path that is not a readable file. The entry
 *  is RECORDED and KEPT (marked terminal), NEVER unlinked (#7708 follow-up): a
 *  read/decode failure must not delete the only copy of a conversation. */
export const DISCARD_TRANSCRIPT_TORN = "transcript_torn";
export const DISCARD_CORRUPT = "corrupt_entry";
/** A turn in the incoming snapshot carries a source identity that is present
 *  but NOT a non-empty string (`doc_id`/`source_id`/`source_ref`). The write is
 *  REFUSED before anything is read or written, and the stored entry (if any) is
 *  left byte-identical — serialising it would silently drop the label and file
 *  an unlabelled turn (#16006). */
export const DISCARD_CORRUPT_IDENTITY = "corrupt_source_identity";
/** The meta could not be READ (EACCES, EIO, EISDIR, or an ENOENT raced between
 *  `readdir` and `open`) — we never saw its bytes, so we know nothing about
 *  whether they are valid (#11802).
 *
 *  Distinct from {@link DISCARD_CORRUPT}, which now means only "the bytes were
 *  read and are not a usable meta". The two used to share one `catch`, and the
 *  shared arm reported a READ refusal as "meta is not valid JSON" — a
 *  statement about bytes the process never opened — then quarantined the turn
 *  log and unlinked the meta.
 *
 *  This arm RECORDS and KEEPS: `retained: true`, the meta and the turn log
 *  left exactly where they are, so the next drain retries. A read refusal is a
 *  property of WHO IS ASKING, not of the entry — the same file is often
 *  perfectly readable a second later, or by another uid — so destroying it
 *  turns a permission mismatch into permanent loss. The meta is also the only
 *  copy of the `session_id` and `client_captured_at` that anchor the
 *  `AgentSession` Event (`docs/ONTOLOGY.md` §5, content-addressed `eventId`),
 *  and of the retry state (`capture_key`/`attempts`/`filed_key`), so removing
 *  it makes the entry unfilable by ANY verb. */
export const DISCARD_META_UNREADABLE = "meta_unreadable";
/** A filesystem error while writing the spool — recorded, never silent. */
export const DISCARD_WRITE_FAILED = "spool_write_failed";
/** The spool's own `entries/` listing cannot be read — every capture is invisible. */
export const DISCARD_SPOOL_UNREADABLE = "spool_unreadable";
/** The spool is at a ceiling with NOTHING evictable, so a NEW session is
 *  REFUSED rather than deleting an undelivered one (capture-loss). A refusal is
 *  a DELAY, not a loss: the harness's own session log still holds the
 *  conversation, and a later drain can file it. A cap eviction is a LOSS — the
 *  turn log is unlinked (`_discard_entry` / `discardEntry`) and no surface can
 *  deliver it again. */
export const DISCARD_SPOOL_SATURATED = "spool_saturated";
/** #7708: a PERMANENT HTTP refusal. The entry is RECORDED and KEPT (the turn
 *  log is the only copy), and marked `terminal_failure` so the drain does not
 *  retry it — terminal, never destructive. */
export const DISCARD_HTTP_REJECTED = "http_rejected";
/** The refusal dedupe stamp, in the spool ROOT beside `status.json` (the
 *  Python leg's `CAPTURE_REFUSAL_STAMP_FILE` — one spool, two legs, so the file
 *  NAME is part of the contract). */
export const CAPTURE_REFUSAL_STAMP_FILE = ".refusal-stamp.json";
/** How many DISTINCT refused (session, reason) pairs the stamp remembers (the
 *  Python leg's `CAPTURE_REFUSAL_STAMP_MAX` — same file, same window). One slot
 *  was not enough: with A and B both refused while the spool sits unchanged, a
 *  single stamp lets them overwrite each other and each then appends one ledger
 *  line per turn. Bounded on purpose — an unbounded map would just be the
 *  append-only file it replaced. */
export const CAPTURE_REFUSAL_STAMP_MAX = 32;

/** One remembered refusal: the key parts plus the ledger line it produced.
 *  `entries_stamp` is a STRING (`<name-digest>:<mtime_ns>`) so a stamp written by
 *  either leg can suppress a repeat the other observes. */
export interface RefusalStamp {
  session_id?: string;
  reason?: string;
  entries_stamp?: string;
  /** The verdict's INPUTS, so the write path can reuse it without a scan
   *  (`admissionSaturated`). Absent on stamps written before that existed —
   *  which simply never short-circuits, the safe direction. */
  bounds?: string;
  projected_bytes?: number;
  replaces_session_id?: string | null;
  record?: DiscardRecord;
}

export interface SpoolMeta {
  version: 1;
  session_id: string;
  harness: string;
  source: string;
  /** Local only. Python needs the actual Pi JSONL for sessions backlog --process. */
  transcript_path?: string;
  /** Pending evidence for Python's _deferral_reason, never a price or a ledger row. */
  backlog_key?: string;
  backlog_receipt?: {
    extraction_mode?: string;
    errors?: true;
    confirmed?: "filed";
    // Replay warnings are candidates until classified by Python.
    warning_keys?: Record<string, string>;
  };
  machine_id: string;
  model?: string;
  /** #3516 §B: the PRODUCER lane ('hook'). Set-only-when-present, carried
   *  forward. The Python leg forwards it to `/v1/sessions` verbatim, so an
   *  entry spooled by the Pi hook must carry it — or a later drain files the
   *  capture lane-less and a WORKING hook reads as not-live (#3515 piece 8). */
  capture_lane?: string;
  /** #3516 §B / #3515 piece 12: the CLIENT capture instant and its clock. The
   *  floor compares this against the install time, so it must survive the spool
   *  and reach the wire; the two legs share this directory, so both must carry
   *  the keys or one leg drains the other's entry without them. */
  client_captured_at?: number;
  client_captured_at_source?: string;
  created_at: string;
  updated_at: string;
  turns_count: number;
  /** sha256 of the canonical turns — the dedup signal + the capture key's source. */
  content_digest: string;
  /** Stable client-generated idempotency key: sha256(session_id \0 content_digest). */
  capture_key: string;
  /** Consecutive TRANSIENT upload failures (a permanent refusal marks the
   *  entry terminal instead of discarding it — #7708). */
  attempts: number;
  /** Epoch MILLISECONDS before which a retry must not be attempted. 0 = ready.
   *  Milliseconds in BOTH legs (they share this directory) — a seconds value
   *  written by one leg reads as "in backoff until the year 57000" to the other. */
  next_attempt_at_ms: number;
  /** capture_key of the last 2xx upload — a replay of identical content is a no-op. */
  filed_key?: string;
  /** #3516 §B: the LANE the 2xx actually carried. `filed_key` is content-derived,
   *  so on its own it says the content was delivered — not that the lane was. An
   *  entry filed lane-less and then upgraded must be re-posted, or the lane is
   *  stranded and a working hook reads as not-live. Entries filed before this
   *  field existed have neither lane nor `filed_lane`, so they compare equal. */
  filed_lane?: string;
  /** #3516 §B: the STAMP the 2xx actually carried. Same reasoning as
   *  `filed_lane` — the stamp is metadata, not content, so a content-only
   *  marker would strand a stamp that appeared after the filing. Omitted when
   *  the wire carried none, so entries filed before this field existed compare
   *  equal. */
  filed_stamp?: number;
  filed_at?: string;
  /** #12379: the drain filed this entry with an extraction outcome the server
   *  never recorded (`extraction_outcome: "unknown"`) — the durable trace
   *  `session health` counts. Both legs run the same predicate pair (`flushSpool`
   *  stamps via `outcomeUnrecorded`, clears via `outcomeRecorded`; the drain does
   *  the same in `capture_spool._flush_one`).
   *
   *  ⛔ HOW THIS LEG PRODUCES IT (#12603): not from a POST body — a 2xx receipt
   *  (`{session_id, turns, extracted, …}`) carries no `outcome_known`, and a
   *  refusal carries no body at all — but from the CONFIRM-ON-REFUSAL READ
   *  (`refusalOutcomeVerdict`): a retryable refusal is followed by
   *  `GET /v1/sessions/<id>`, the served turns are matched against what was just
   *  posted (`expected_turns`), and the served outcome decides — an explicit
   *  `extraction.outcome_known: false` stamps this key, while a recorded outcome
   *  (`extracted >= 1`, or `outcome_known: true`) CLEARS it. That is the same
   *  question `__main__._session_post._refused` asks on the Python leg, asked from
   *  the one read this leg is allowed to make.
   *  Before #12603 this key had NO producer here (the branch was live code with
   *  no live input, and a Pi box reported nothing for a session in the measured
   *  #12374 state). See `outcomeUnrecorded` for the predicate.
   *
   *  It is CARRIED across snapshots, because a growing session rewrites the meta
   *  on every turn and a new turn does not resolve the state (a NULL-outcome
   *  session replays instead of re-extracting). Without the carry a stamped entry
   *  loses its only durable trace the next time the Pi leg re-snapshots it — the
   *  two legs share this directory. */
  extraction_outcome?: string;
  /** #16006: true once this entry has held source-identity keys, so removing
   *  the last origin cannot be confirmed by a text-only GET read. */
  origin_sensitive?: boolean;
  /** #17320: destination frozen at spool time (endpoint/org/graph only — never secrets). */
  destination?: SpoolDestination;
  endpoint?: string;
  org_id?: string | null;
  graph_id?: string | null;
  /** #17320: SHA-256 fingerprint of the capture credential, stored only for
   *  org-unbound destinations so a replay under another key is held. */
  credential_fingerprint?: string;
  /** #16006: set during Phase 1 of a non-append replacement before writing the
   *  new turn log; cleared once Phase 3 commits meta.json (or on CAS filing). */
  pending_digest?: string;
  /** #16627: standing org-level 409 capture_recording_disabled marker, stored
   *  orthogonally from payload-specific permanent 4xx rejections. */
  policy_stop?: { reason: string; detail?: string; at: string; code?: string };
  /** #16627: exact capture_key permanently refused by a content-level 4xx. */
  rejected_key?: string;
  /** #16627: payload-specific permanent 4xx marker for `rejected_key`. */
  rejected_failure?: { reason: string; detail?: string; at: string; code?: string };
  /** #7708: set when a PERMANENT HTTP refusal was recorded. The entry is KEPT
   *  but `flushSpool` skips it — terminal, never destructive. Cleared when a
   *  later snapshot REBUILDS the meta (genuinely new content → a fresh,
   *  backoff-gated attempt); a byte-identical re-snapshot returns before the
   *  meta is rebuilt, so the marker survives and the entry is not re-POSTed. */
  terminal_failure?: { reason: string; detail?: string; at: string; code?: string };
}

export interface DiscardRecord {
  at: string;
  session_id: string;
  capture_key?: string;
  reason: string;
  detail?: string;
  /** Whether the capture SURVIVED the record (kept on disk, still filable).
   *  Explicit because a reason can be shared by arms with opposite outcomes —
   *  `entry_too_large` keeps a previously spooled entry and never existed for a
   *  fresh oversized snapshot. A record that carries no flag is classified by
   *  its reason (`RETAINED_DISCARD_REASONS`, Python leg), so a line written by
   *  an older leg still classifies. */
  retained?: boolean;
}

export interface SpoolSnapshot {
  sessionId: string;
  transcriptPath?: string;
  turns: Turn[];
  source: string;
  machineId: string;
  model?: string;
  /** #3516 §B: the lane this snapshot's PRODUCER claims ('hook' for the
   *  in-process hook). Omitted/undefined = no lane — never fabricated. */
  captureLane?: string;
  clientCapturedAt?: number;
  clientCapturedAtSource?: string;
  destination?: SpoolDestination;
  credentialFingerprint?: string;
}

export interface SpoolBounds {
  maxEntries: number;
  maxTotalBytes: number;
  maxEntryBytes: number;
}

export const DEFAULT_BOUNDS: SpoolBounds = {
  maxEntries: SPOOL_MAX_ENTRIES,
  maxTotalBytes: SPOOL_MAX_TOTAL_BYTES,
  maxEntryBytes: SPOOL_MAX_ENTRY_BYTES,
};

export interface FlushSummary {
  attempted: number;
  filed: number;
  /** Transient failures left in the spool for a later opportunity. */
  deferred: number;
  /** Entries not attempted: already filed, or still inside a backoff window. */
  skipped: number;
  /**
   * Entries INSIDE their backoff window — deferred by a previous refusal, not
   * by anything wrong now. Counted separately from `skipped` because since
   * #4714 moved 402 from "discard" to "defer", a quota-blocked spool reaches a
   * steady state where EVERY flush skips and nothing is attempted: without this
   * counter the flush logs nothing at all and captures sit unfiled invisibly.
   */
  heldByBackoff: number;
  /**
   * Entries deliberately NOT attempted because they are the session that is
   * LIVE right now (`excludeSessionId`). Counted separately from `skipped`:
   * "already filed" and "held back for its own final flush" are different
   * states, and a silent hold-back reads as a drop in the log.
   */
  heldBack: number;
  /** Subset of `heldBack` held only by the per-harness idle floor (#17757). */
  idleHeld: number;
  /** #7708: entries marked TERMINAL by a previous permanent refusal — KEPT on
   *  disk (never unlinked) but never retried. Counted separately so a spool
   *  whose entries are all terminal still reports on every flush instead of
   *  reaching the silent steady state `heldByBackoff` was added to close. */
  terminal: number;
  /** #2100: entries that COULD be attempted but the pass never reached, because
   *  it stopped at its attempt cap, its time budget, or a quota refusal. They
   *  stay in the spool, unfiled and un-dropped — this counter is what proves a
   *  bounded pass lost nothing, and what tells the caller to continue. */
  remaining: number;
  /** #17320: legacy entries with no frozen destination metadata, and
   *  destination-bound entries whose destination does not match this runtime. */
  heldUnresolvedDestination?: number;
  heldUnresolvedCredential?: number;
  /** #2100: why the pass stopped early. Absent on a pass that reached the end. */
  stopped?: "attempts" | "budget" | "quota" | "capacity" | "claim";
  /** #2100: the quota refusal this pass hit, if any (402 / `quota_exceeded`).
   *  A quota-blocked box is a NAMED state (`capture: BLOCKED`), not a growing
   *  silent backlog of per-item deferrals. */
  quota?: QuotaRefusal;
  /** #14350 (D1): this pass did NOT run because another drainer holds the
   *  spool's claim (`tortoise.drain_claim` / `drain.claim`). The correct answer
   *  for the second of two concurrent drains: every entry it would have
   *  attempted is still on the spool and the HOLDER is working the same list. */
  heldByClaim?: boolean;
  /** #14350: the operator line naming who holds the claim (leg + pid). */
  claimHolder?: string;
  /** #14350: the pass STOPPED because it no longer held the claim (a peer took
   *  it over after our refresh was missed). Recorded rather than thrown: the
   *  correct response — stop being the second drainer — has already happened. */
  lostClaim?: boolean;
  /** ⛔ WHY the pass lost its claim, so a WRITE FAILURE is distinguishable from a
   *  peer TAKEOVER (#14518 follow-up): `"write_failed"` means the restored record
   *  was still ours but its lease had expired and the refresh could not be
   *  published; `"takeover"` means the record was not ours. Mirrors the Python
   *  leg's `lost_claim_reason`. */
  lostClaimReason?: "takeover" | "write_failed";
  /** #14350: the claim could not be CREATED (an unwritable spool root), so this
   *  pass ran WITHOUT the cross-process exclusion. Never a silent state. */
  claimUnavailable?: boolean;
  /** ⛔ WHICH unclearable thing made the exclusion unavailable, when one did.
   *  The Python leg carries the same field (`FlushSummary.claim_unavailable_reason`)
   *  and the operator line prints it instead of a hard-coded guess: the old text
   *  said "the spool root is not writable" for a NON-EMPTY DIRECTORY at the claim
   *  path too, which is a false diagnosis of a real fault (#14423 cycle-7 review,
   *  P1 — the Pi leg had no such cause at all). */
  claimUnavailableReason?: string;
  /** ⛔ Whether THIS pass HELD the drain claim, so a pass that attempts NOTHING
   *  still clears a stale `claim_unavailable` fact. `attempted > 0` is not a
   *  proxy: a pass over an empty or backoff-only spool holds the claim, attempts
   *  nothing, and is exactly the pass that must clear it (#14423 cycle-8 review).
   *  The Python leg passes the same thing explicitly.
   *
   *  ⛔ IT LIVES ON THE PASS SUMMARY, NOT ON `CaptureStatus` (#14480 review, F3):
   *  `status.json` never carries it, so declaring it on the durable record
   *  advertised a per-pass field no pass ever writes — and left
   *  `claim_unavailable`'s own doc block attached to the wrong field. */
  claimHeld?: boolean;
  /** #14350: the CAPACITY refusal that ended this pass, if any. Nothing was
   *  charged to the entry's `attempts` and no backoff was armed — that is the
   *  difference between this and a per-entry deferral, and it is what keeps the
   *  head monotone. */
  capacity?: CapacityRefusal;
  /** #14700: the identity of the last STATE-CONFLICT refusal (`409`) this pass
   *  saw. `code` is ALWAYS present (see `conflictRefusal`), which is what makes
   *  an unlabelled conflict line unreachable.
   *
   *  ⛔ It does NOT stop the pass and it does NOT charge nothing: a conflict is
   *  about ONE session (two producers racing it, or an org policy refusing this
   *  write), so the entries behind it may file perfectly well. The entry keeps its
   *  backoff and the bytes stay in the spool: KEEP-AND-RETRY is `captureOutcome`'s
   *  decision (#5051) under the never-destroy rule (#7708) — #14704 recorded the
   *  server-side typed code, and THIS change adds the class, the label and the
   *  durable record for the one class no wait clears. */
  conflict?: ConflictRefusal;
  /** #14700: how many conflict refusals this pass saw (a count beside the
   *  identity, for the same reason `quotaRefusals`/`capacity` are apart). */
  conflictRefusals?: number;
  /** #14700: the conflict that is RECORDABLE as the box's last refusal — a `409`
   *  whose class no client-side wait is known to clear, seen on an entry the pass
   *  left PENDING (on its backoff clock). Mirrors `capture_spool`'s
   *  `conflict_record`, including WHY it is a separate slot and not a flag beside
   *  `conflict`: that field is last-WINS, so pairing it with a boolean made the
   *  durable record depend on queue order (a pass that saw a policy `409` and then
   *  an in-flight one recorded the in-flight code and wrote nothing).
   *
   *  The class test lives in `recordableConflict` — ONE predicate, the twin of
   *  `capture_spool._is_recordable_conflict`. */
  conflictRecord?: ConflictRefusal;
  /** #14700: conflict-scoped deferral count. `deferred` is the PASS total (it also
   *  counts 5xx/quota deferrals), so deriving this from it mis-reported the drain
   *  line in both legs. */
  conflictDeferred?: number;
  /** #14700: conflict refusals a concurrent writer resolved inside the pass
   *  (`entryFiled` fired) — conflict-scoped for the same reason. */
  conflictSkipped?: number;
  /** @14700: how many deferred attempts were refused under each `code=` label.
   *  `deferred N` alone counts refusals without naming one, so a `409` (a policy no
   *  wait clears) and a `429` (the box at its ceiling) read identically. Every
   *  deferred attempt lands in exactly one bucket, and `refusalCode` is total.
   *  Mirrors `capture_spool.FlushSummary.refusal_codes`. */
  refusalCodes?: Record<string, number>;
  /** #14700 review (P2): how many entries this pass found PARKED by the policy
   *  `409` (`terminal_failure.code == capture_recording_disabled`) — counted
   *  BEFORE any filter, so a TARGETED pass sees them too.
   *
   *  ⛔ IT IS THE **RE-ARM** LIST, not the standing carry's evidence: the carry
   *  re-derives that at record time (`countPolicyParked`), so a peer that parks an
   *  entry INSIDE this pass's window cannot make the carry conclude the evidence is
   *  gone. It must be this pass's PASS-START view, because a pass must not re-arm
   *  the entries it just parked. Mirrors `capture_spool.FlushSummary.policy_parked`. */
  policyParked?: number;
  discarded: DiscardRecord[];
}

/** The server's CAPACITY refusal, as the client can name it (#14350). */
export interface CapacityRefusal {
  status: number;
  /** The server's machine-readable category, when its body carries one. */
  code?: string;
  /** The server's own `Retry-After` seconds, when its body carries one. */
  retry_after?: number;
  detail?: string;
}

/** The server's STATE-CONFLICT refusal (`409`), as the client can name it (#14700). */
export interface ConflictRefusal {
  status: number;
  /** The server's own category (`capture_session_in_flight`) when it sent one,
   *  else `capture_state_conflict`. NEVER absent — that is the whole point. */
  code: string;
  /** The server's own `Retry-After`/`retry_after` seconds, when it sent one. */
  retry_after?: number;
  /** #14700: TRUE only for the typed org-policy refusal — the one `409` on this
   *  route that no client-side wait clears. `flushSpool` routes a terminal
   *  conflict to `quarantineEntry` (recorded, KEPT, `terminal_failure`) instead of
   *  arming a backoff. ⛔ Never delete on this: terminal means kept. */
  terminal?: boolean;
  detail?: string;
}

/** The server's quota refusal, as the client can name it (#2100). */
export interface QuotaRefusal {
  status: number;
  /** The server's machine-readable category when its body carries one
   *  (`quota_exceeded` | `cohort_cost_cap`). */
  code?: string;
  detail?: string;
}

/** The per-box capture state a health line reports (#2100). */
export type CaptureState =
  | "ok"
  | "draining"
  | "blocked"
  | "inactive"
  | "unreadable"
  /** At a ceiling with nothing evictable: every NEW capture is refused. The
   *  sixth state exists because the other five could not say it (capture-loss). */
  | "saturated";

/** What `status.json` holds. Advisory: it records the LAST refusal this leg saw;
 *  the health line always recomputes `queued` from the spool and treats an empty
 *  spool as `ok` regardless, so a stale marker can never claim a block that no
 *  longer exists. */
export interface CaptureStatus {
  version: 1;
  state: CaptureState;
  /** Short reason token for the operator (`quota_exceeded`, `no_api_key`…). */
  reason?: string;
  /** The HTTP status behind a `blocked` state, when there is one. */
  status?: number;
  detail?: string;
  /** Entries queued when the state was recorded (advisory, never the authority). */
  queued?: number;
  /** ⛔ The last pass ran WITHOUT the one-drainer claim, and here is what stopped
   *  it from taking one. DURABLE on purpose, and decorated onto whatever state the
   *  pass earned: a pass that ran unclaimed may have filed nothing, so no other
   *  rule in `recordOutcome` writes at all, and the reason would reach only stderr
   *  — which the firing path discards (`nohup … >/dev/null 2>&1 &`). Without this
   *  field the box reports `capture: OK`/`DRAINING` while N drainers POST into the
   *  same ceiling (#14423 cycle-7 review, P1). Mirrors the Python leg's
   *  `claim_unavailable` / `claim_unavailable_reason` fields exactly. */
  claim_unavailable?: boolean;
  claim_unavailable_reason?: string;
  updated_at: string;
}

/** #16006: the optional source-identity keys a turn may carry through the spool
 *  wire format — the same three, in the same order, as
 *  `capture_spool._SOURCE_IDENTITY_KEYS` and `extractor_v2._PROVENANCE_KEYS`. */
const SOURCE_IDENTITY_KEYS = ["doc_id", "source_id", "source_ref"] as const;

/** #16006: true when any turn carries a source-identity key. Matches
 *  `canonicalTurn`'s inclusion rule: absent/`undefined`/`null`/`""` stay
 *  plain-chat-equivalent while any stated non-empty value fails closed so a
 *  text-only GET read never confirms origin durability. */
function hasSourceIdentity(turns: readonly Turn[]): boolean {
  return turns.some((turn) => {
    if (!turn || typeof turn !== "object" || Array.isArray(turn)) return false;
    const rawTurn = turn as unknown as Record<string, unknown>;
    return SOURCE_IDENTITY_KEYS.some((key) => {
      const value = rawTurn[key];
      return value !== undefined && value !== null && value !== "";
    });
  });
}

/** The canonical wire form of one turn: `role`, `content`, then any stated
 *  source identity, in a fixed key order. The fixed order is what makes
 *  `contentDigest`/`captureKey` byte-identical to `serialiseTurn` (the log
 *  bytes) and to the Python leg's `_serialise_turn`/`content_digest`. A
 *  present, non-empty, NON-string identity value throws: it is a corrupted
 *  identity, and silently dropping it would turn a labelled turn unlabelled. */
function canonicalTurn(turn: Turn): { role: string; content: string } & Record<
  (typeof SOURCE_IDENTITY_KEYS)[number],
  string | undefined
> {
  if (
    typeof turn !== "object" ||
    turn === null ||
    typeof turn.role !== "string" ||
    typeof turn.content !== "string"
  ) {
    throw new Error("capture turn must carry string 'role' and 'content'");
  }
  const obj: Record<string, unknown> = { role: turn.role, content: turn.content };
  const rawTurn = turn as unknown as Record<string, unknown>;
  for (const key of SOURCE_IDENTITY_KEYS) {
    const value = rawTurn[key];
    if (value === undefined || value === null || value === "") continue;
    if (typeof value !== "string" || value.trim().length === 0) {
      throw new Error(
        `capture turn ${JSON.stringify(key)} must be a non-empty string when present, ` +
          `got ${typeof value}`,
      );
    }
    obj[key] = value;
  }
  return obj as { role: string; content: string } & Record<
    (typeof SOURCE_IDENTITY_KEYS)[number],
    string | undefined
  >;
}

/** Two turns are the SAME for the append/rewrite decision (#16006). A changed
 *  `doc_id`/`source_id`/`source_ref` is a DIVERGENCE — a full rewrite — never an
 *  append that would carry the old label forward silently while the snapshot
 *  states a new one. Tolerant like the pre-existing comparison: an absent/empty
 *  label compares equal on both sides, so a plain chat turn still extends a
 *  plain chat prefix byte-for-byte. */
function turnPrefixEqual(a: Turn, b: Turn): boolean {
  if (a.role !== b.role || a.content !== b.content) return false;
  const recA = a as unknown as Record<string, unknown>;
  const recB = b as unknown as Record<string, unknown>;
  for (const key of SOURCE_IDENTITY_KEYS) {
    if ((recA[key] || "") !== (recB[key] || "")) return false;
  }
  return true;
}

function safeDestinationValue(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const v = value.trim();
  if (!v) return undefined;
  if (v.includes(",")) return undefined;
  for (let i = 0; i < v.length; i++) {
    const code = v.charCodeAt(i);
    if (code < 0x20 || code > 0x7e) return undefined;
  }
  return v;
}

export function normaliseDestination(value: unknown): SpoolDestination | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const raw = value as Record<string, unknown>;
  const endpoint = safeDestinationValue(raw.endpoint);
  if (endpoint === undefined) return undefined;
  const trimmed = endpoint.replace(/\/+$/, "");
  if (!trimmed) return undefined;
  return {
    endpoint: trimmed,
    org_id: safeDestinationValue(raw.org_id) ?? null,
    graph_id: safeDestinationValue(raw.graph_id) ?? null,
    ...(typeof raw.org_asserted === "boolean"
      ? { org_asserted: raw.org_asserted }
      : {}),
  };
}

function metaDestination(meta: unknown): SpoolDestination | undefined {
  if (!meta || typeof meta !== "object" || Array.isArray(meta)) return undefined;
  const raw = meta as Record<string, unknown>;
  const nested = normaliseDestination(raw.destination);
  if (nested) return nested;
  if ("endpoint" in raw || "org_id" in raw || "graph_id" in raw) {
    return normaliseDestination({
      endpoint: raw.endpoint,
      org_id: raw.org_id,
      graph_id: raw.graph_id,
      org_asserted: raw.org_asserted,
    });
  }
  return undefined;
}

function destinationKey(dest: SpoolDestination | undefined): string | undefined {
  if (!dest) return undefined;
  return JSON.stringify([dest.endpoint, dest.org_id ?? null, dest.graph_id ?? null]);
}

// A filing belongs to the posted routing scope, even if a credential
// upgrade changes only the org assertion (outside the capture key).
function sameSpoolRoute(before: SpoolMeta, after: SpoolMeta): boolean {
  const a = metaDestination(before);
  const b = metaDestination(after);
  return destinationKey(a) === destinationKey(b)
    && (a?.org_asserted !== false) === (b?.org_asserted !== false)
    && before.credential_fingerprint === after.credential_fingerprint;
}

/** Whether one credential can serve both frozen destinations. The graph is part
 *  of the entry's identity (dedup/headers), not of the credential's scope: a
 *  shared spool drained from another repo in the same org may carry a different
 *  (or absent) graph and still resolve the same credential. */
/** #17320: one-way fingerprint of a capture credential (never the secret). */
export function keyFingerprint(apiKey: string | undefined): string | undefined {
  if (typeof apiKey !== "string" || !apiKey.trim()) return undefined;
  return createHash("sha256").update(apiKey, "utf8").digest("hex");
}

function sameCredentialScope(a: SpoolDestination, b: SpoolDestination): boolean {
  return a.endpoint === b.endpoint && (a.org_id ?? null) === (b.org_id ?? null);
}

/** sha256 hex of the canonical turns (ordered `{role, content}` objects). */
export function contentDigest(turns: Turn[]): string {
  return createHash("sha256")
    .update(JSON.stringify(turns.map(canonicalTurn)), "utf8")
    .digest("hex");
}

function keyForDigest(
  sessionId: string,
  digest: string,
  destination?: SpoolDestination,
): string {
  let seed = `${sessionId}\u0000${digest}`;
  const d = normaliseDestination(destination);
  if (d) {
    seed += `\u0000dest\u0000${JSON.stringify([d.endpoint, d.org_id ?? null, d.graph_id ?? null])}`;
  }
  return createHash("sha256").update(seed, "utf8").digest("hex");
}

/** The client-generated idempotency key: stable per (session, content, destination). */
export function captureKey(
  sessionId: string,
  turns: Turn[],
  destination?: SpoolDestination,
): string {
  return keyForDigest(sessionId, contentDigest(turns), destination);
}

function savedSha256(value: unknown): string | undefined {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value) ? value : undefined;
}

function matchesSavedChat(meta: SpoolMeta, turns: Turn[], digest: string): boolean {
  const raw = meta as unknown as Record<string, unknown>;
  const hasKey = "capture_key" in raw && raw.capture_key !== undefined;
  const hasDigest = "content_digest" in raw && raw.content_digest !== undefined;
  if (!hasKey && !hasDigest) return false;
  const dest = metaDestination(meta);
  const agrees = (candidate: string): boolean =>
    (!hasDigest || raw.content_digest === candidate) &&
    (!hasKey || raw.capture_key === keyForDigest(meta.session_id, candidate, dest));
  if (agrees(digest)) return true;
  if (turns.every((t) => !hasSourceIdentity([t]))) {
    const contentFirst = turns.map((t) => ({ content: t.content, role: t.role }));
    const legacyDigest = createHash("sha256")
      .update(JSON.stringify(contentFirst), "utf8")
      .digest("hex");
    return agrees(legacyDigest);
  }
  return false;
}

function matchesSavedTurns(
  meta: SpoolMeta,
  turns: Turn[],
  digest: string,
  originSensitive: boolean,
): boolean {
  if (typeof meta.pending_digest === "string" && meta.pending_digest && meta.pending_digest === digest) {
    return true;
  }
  const dest = metaDestination(meta);
  if (originSensitive) {
    if (
      meta.content_digest === digest &&
      meta.capture_key === keyForDigest(meta.session_id, digest, dest)
    ) {
      return true;
    }
  } else if (matchesSavedChat(meta, turns, digest)) {
    return true;
  }
  // Preserve #7708 crash-after-append recovery: the fsync'd append landed but
  // the meta write did not, so the saved meta describes the stored PREFIX.
  // Applies to a labelled prefix too (#16627 review): the digest/key compare is
  // the same exact identity check, and dropping it retained the entry forever.
  const tc = meta.turns_count;
  if (typeof tc === "number" && Number.isInteger(tc) && tc > 0 && tc < turns.length) {
    const prefix = turns.slice(0, tc);
    const prefixDigest = contentDigest(prefix);
    const matched = originSensitive
      ? meta.content_digest === prefixDigest &&
        meta.capture_key === keyForDigest(meta.session_id, prefixDigest, dest)
      : matchesSavedChat(meta, prefix, prefixDigest);
    if (matched) return true;
  }
  return false;
}

function retainUnverified(dir: string, meta: SpoolMeta, digest: string): DiscardRecord {
  const savedKey = savedSha256(meta.capture_key);
  const savedDigest = savedSha256(meta.content_digest);
  const stamp = createHash("sha256")
    .update(`${savedKey ?? ""}:${savedDigest ?? ""}:${digest}`, "ascii")
    .digest("hex");
  return recordRefusal(
    dir,
    {
      session_id: meta.session_id,
      capture_key: savedKey,
      reason: DISCARD_TRANSCRIPT_TORN,
      retained: true,
      detail: "turns do not match the saved capture — kept for resubmission",
    },
    { stamp },
  );
}

/** UTF-8 bytes with AN UNPAIRED SURROGATE encoded as its 3-byte sequence
 *  (WTF-8), matching Python's ``str.encode("utf-8", "surrogatepass")`` in
 *  ``capture_spool._utf8``. For every well-formed string this is identical to
 *  Node's `"utf8"` encoding; it differs only for a lone surrogate, which Node
 *  otherwise replaces with U+FFFD and the two legs would derive different entry
 *  stems from the same `session_id` (#14359 shape 2 — the stem validation must
 *  never misread the other leg's canonical meta as corrupt). */
function wtf8(s: string): Buffer {
  const bytes: number[] = [];
  for (let i = 0; i < s.length; i++) {
    const cp = s.codePointAt(i)!;
    if (cp > 0xffff) i++;
    if (cp < 0x80) bytes.push(cp);
    else if (cp < 0x800) bytes.push(0xc0 | (cp >> 6), 0x80 | (cp & 0x3f));
    else if (cp < 0x10000) {
      bytes.push(0xe0 | (cp >> 12), 0x80 | ((cp >> 6) & 0x3f), 0x80 | (cp & 0x3f));
    } else {
      bytes.push(
        0xf0 | (cp >> 18),
        0x80 | ((cp >> 12) & 0x3f),
        0x80 | ((cp >> 6) & 0x3f),
        0x80 | (cp & 0x3f),
      );
    }
  }
  return Buffer.from(bytes);
}

/** Filesystem-safe, collision-resistant stem for a session id. */
export function entryKey(sessionId: string): string {
  return createHash("sha256").update(wtf8(sessionId)).digest("hex").slice(0, 32);
}

function entriesDir(dir: string): string {
  return join(dir, "entries");
}
function metaPathFor(dir: string, sessionId: string): string {
  return join(entriesDir(dir), `${entryKey(sessionId)}.meta.json`);
}
function logPathFor(dir: string, sessionId: string): string {
  return join(entriesDir(dir), `${entryKey(sessionId)}.turns.jsonl`);
}
// Python may move an import source while either leg is filing. The
// source override belongs to this entry for accounting and eviction.
function piSourcePathFor(dir: string, sessionId: string): string {
  return join(entriesDir(dir), `${entryKey(sessionId)}.pi-source.json`);
}
function discardPath(dir: string): string {
  return join(dir, "discarded.jsonl");
}

function atomicWrite(path: string, text: string): void {
  const tmp = `${path}.tmp-${process.pid}-${Date.now()}`;
  // 0600: the spool holds full conversation text (the rest of ~/.tortoise uses
  // the same private-file convention for credentials).
  //
  // fsync before the rename: the whole point of the spool is surviving a kill or
  // a power loss, and a rename without an fsync can leave a zero-length file.
  const fd = openSync(tmp, "w", 0o600);
  try {
    writeFileSync(fd, text, { encoding: "utf8" });
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  renameSync(tmp, path);
}

/** Remove our own abandoned `*.tmp-*` scratch files (see the Python twin).
 *
 * A killed process leaves a temp that matches neither the meta glob nor
 * `spoolEntryBytes`, so it is never counted or pruned and could grow the spool
 * past its byte ceiling forever. These are OUR scratch artifacts, not user data
 * (the #3870 no-TTL ruling covers captures), so an mtime sweep is safe.
 */
function sweepStaleTempFiles(dir: string, maxAgeMs = 300_000): void {
  const now = Date.now();
  for (const directory of [dir, entriesDir(dir)]) {
    let names: string[] = [];
    try {
      names = readdirSync(directory);
    } catch {
      continue;
    }
    for (const name of names) {
      if (!name.includes(".tmp-")) continue;
      // A drain-claim protocol temp (moving marker/quarantine) owned by a LIVE
      // process is not scratch: deleting it while that process is suspended would
      // let a contender acquire and the resumed owner displace a LIVE holder
      // (#14508 follow-up). The scanner owns expiry for those; a dead owner still
      // ages out here on the bound.
      if (claimTempOwnerAlive(name)) continue;
      const path = join(directory, name);
      try {
        if (now - statSync(path).mtimeMs > maxAgeMs) unlinkSync(path);
      } catch {
        // best effort
      }
    }
  }
}

/** True when the turn log ends at a record boundary. A process killed mid-append
 * leaves a partial line; appending to it FUSES the new turn into the garbage
 * tail, the tail is skipped on read-back, and the lost turn is still covered by
 * the meta digest — a silent, unrecoverable loss. The caller rewrites instead.
 */
function logHasCompleteRecords(path: string): boolean {
  try {
    const buf = readFileSync(path);
    return buf.length === 0 || buf[buf.length - 1] === 0x0a;
  } catch {
    return false;
  }
}

function serialiseTurn(turn: Turn): string {
  return `${JSON.stringify(canonicalTurn(turn))}\n`;
}

/** Read the write-ahead turn log. Unparseable lines are skipped (best effort).
 *
 * Any role is returned: the store IS the record and the meta's `turns_count` /
 * `content_digest` are computed over it, so filtering a role here would post
 * fewer turns than the digest covers while still stamping the entry FILED.
 * Non-conversational roles are excluded at CAPTURE time (`extractTurns`).
 */
export const TURNS_OK = "ok";
export const TURNS_ABSENT = "absent";
export const TURNS_UNREADABLE = "unreadable";

/** `readSpoolTurns` PLUS why it is empty (#12487).
 *
 *  `readSpoolTurns` returns `[]` for an ABSENT log, an EMPTY log and a log it
 *  could not open — and `writeSpoolEntry` must tell those apart for the same
 *  reason it must for the meta: "nothing stored" and "stored bytes I could not
 *  see" cannot share one decision. A RESYNC (see `writeSpoolEntry`'s
 *  unusable-prior arm) may move a stored log aside, and moving a log this
 *  process cannot read is a way to hide a conversation from every surface that
 *  could deliver it. Mirrors `capture_spool._read_turns_state`.
 */
export function readSpoolTurnsState(
  dir: string,
  sessionId: string,
): { turns: Turn[]; state: string } {
  const path = logPathFor(dir, sessionId);
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch (err) {
    // Absent, or unreadable (EACCES, a DIRECTORY in its place, ELOOP). Returning
    // [] lets `flushSpool` record a `transcript_empty` discard. Throwing here
    // aborted the WHOLE drain loop — one corrupt entry permanently wedged every
    // other session's filing, with no ledger line (the Python twin guards this).
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    return { turns: [], state: code === "ENOENT" ? TURNS_ABSENT : TURNS_UNREADABLE };
  }
  return { turns: parseSpoolTurns(text), state: TURNS_OK };
}

export function readSpoolTurns(dir: string, sessionId: string): Turn[] {
  return readSpoolTurnsState(dir, sessionId).turns;
}

function parseSpoolTurns(text: string): Turn[] {
  const turns: Turn[] = [];
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    try {
      const parsed = JSON.parse(line) as Record<string, unknown> & {
        role?: unknown;
        content?: unknown;
      };
      // #8531 review: `role.length > 0` is the writers' contract — neither leg
      // ever emits an empty role (`extractTurns` requires user/assistant;
      // Python filters to the same pair) — and Python now applies the SAME
      // non-empty predicate (`capture_spool.read_spool_turns`). Before that the
      // legs disagreed about the same bytes: TS skipped `{"role":"",...}` and
      // routed the log to `transcript_torn`, Python filed it as a turn.
      if (
        typeof parsed.role === "string" &&
        parsed.role.length > 0 &&
        typeof parsed.content === "string"
      ) {
        const turn: Turn = { role: parsed.role, content: parsed.content };
        // #16006: carry the optional identity keys — but only as non-empty
        // strings. A present non-string identity on a stored line is a CORRUPT
        // line (no shipped writer emits one): skipping it is the flag, never a
        // silent downgrade into an unlabelled turn.
        let corrupt = false;
        for (const key of SOURCE_IDENTITY_KEYS) {
          const value = parsed[key];
          if (value === undefined || value === null || value === "") continue;
          if (typeof value !== "string" || value.trim().length === 0) {
            corrupt = true;
            break;
          }
          turn[key] = value;
        }
        if (corrupt) continue;
        turns.push(turn);
      }
    } catch {
      // corrupt line — skipped; a wholly unreadable entry is discarded upstream
    }
  }
  return turns;
}

/** All spool metas.
 *
 *  Two distinct non-meta outcomes, and they are NOT the same event (#11802):
 *
 *  - `meta_unreadable` — the meta could not be READ (EACCES/EIO/EISDIR, or an
 *    ENOENT that raced another drain's unlink). Nothing is concluded about the
 *    entry, and NOTHING IS DESTROYED: the record is `retained: true`, the meta
 *    and its turn log stay exactly where they are, and the next drain retries.
 *  - `corrupt_entry` — the bytes WERE read and are not a usable meta (invalid
 *    JSON, or valid JSON with no usable `session_id`). This keeps the #7708
 *    repair path: record it, quarantine the turn log, remove the meta.
 *
 *  Sharing one repair between them reported a permission refusal as data
 *  corruption and destroyed 1,356 sessions the draining process was never
 *  allowed to read (#11802). Pinned by
 *  `tests/test_capture_spool.py` (Python leg) and `tortoise-capture.test.ts`
 *  (this leg), in BOTH directions.
 *
 *  Non-UTF-8 bytes (#12484): Node's `readFileSync(…, "utf8")` never throws — it
 *  substitutes U+FFFD and this leg FILES the entry — while Python's decoder
 *  raised `UnicodeDecodeError` and took the corrupt path, DESTROYING it. Both
 *  legs drain ONE directory, so whichever touched the file first decided
 *  delivered-vs-destroyed on the same bytes. Python has moved to the same
 *  RETAINED class this leg's reader implies (a read-class refusal, never a
 *  destroy). ⚠️ Stated, not claimed: the legs still do not AGREE on filing —
 *  filing it on the Python side is unsafe, because every read there derives its
 *  path from the meta's `session_id` and a recovered-with-replacement id would
 *  address a different file name. What is gone is the DESTRUCTIVE divergence.
 *
 *  Mirrors `capture_spool._scan_spool`, including its third element: the stems
 *  this scan could NOT read (#12483), so the ceilings can count their bytes
 *  without a second walk of `entries/`. */
export function listSpoolEntries(
  dir: string,
  opts: { repair?: boolean } = {},
): { metas: SpoolMeta[]; discards: DiscardRecord[]; unreadable: string[] } {
  // `repair: false` reads the same files and SKIPS the corrupt ones: no ledger
  // line, no quarantine, no unlink. For a READER that must not mutate the spool
  // it describes — the health line (`spoolHealthLine` → `spoolSaturated`), the
  // same contract `countPendingEntries` states. The repair belongs to the drain's
  // own scan. An unreadable `entries/` is still RECORDED even when `repair` is
  // false: that is not a change to an entry, and a spool that cannot be listed
  // must never read as an empty one. Mirrors `capture_spool.list_spool_metas`.
  const repair = opts.repair !== false;
  const metas: SpoolMeta[] = [];
  const discards: DiscardRecord[] = [];
  // #11802 review cycle 2: an unreadable meta is STATE, not a per-turn event, so
  // it is recorded ONCE per distinct unreadable SET (see the aggregate below)
  // rather than once per file per scan.
  const unreadable: { stem: string; message: string }[] = [];
  // Stems whose meta was READ but is unusable (not JSON, wrong shape, no
  // session_id). Separate from `unreadable` because the LEDGER distinguishes
  // them — but both are entries this scan cannot see through, so both go back to
  // the callers that must COUNT them (#14347 review, cycle 2, finding 2).
  const corrupt: string[] = [];
  const root = entriesDir(dir);
  let names: string[];
  try {
    names = readdirSync(root);
  } catch (err) {
    // ENOENT is a fresh install — absent is not a failure.
    //
    // Deliberately NOT an `existsSync` pre-check: `existsSync` returns FALSE for
    // an unreadable directory (EACCES), so it reported "nothing to file" for a
    // spool it could not read, with no ledger line — the same silent-empty
    // failure the guard below exists to close. Any other error is recorded.
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") {
      return { metas, discards, unreadable: [] };
    }
    discards.push(
      recordDiscard(dir, {
        session_id: "spool",
        reason: DISCARD_SPOOL_UNREADABLE,
        detail: `cannot list ${root}: ${err instanceof Error ? err.message : String(err)}`,
      }),
    );
    return { metas, discards, unreadable: [] };
  }
  for (const name of names) {
    if (!name.endsWith(".meta.json")) continue;
    const path = join(root, name);
    // ⛔ READING and PARSING are two different diagnoses and must not share one
    // `catch` (#11802). A read refusal proves we never saw the bytes; a parse
    // failure proves we saw them and they are unusable. Collapsing them made
    // this function report "meta is not valid JSON" about files the process
    // never opened, and — worse — act on that conclusion destructively.
    let raw: string;
    try {
      raw = readFileSync(path, "utf8");
    } catch (err) {
      // ENOENT here is a race with another drain's unlink, not a corruption —
      // wrong MOMENT, not wrong bytes. Every errno in this arm is the same
      // class: the entry was not read, so nothing may be concluded about it.
      // Collected whether or not `repair` is on: collecting is not a mutation,
      // and the health line — which must not mutate — is one of the two readers
      // that need the stems (#12483). Only the LEDGER RECORD is gated on
      // `repair`.
      unreadable.push({
        stem: name.replace(/\.meta\.json$/, ""),
        message: err instanceof Error ? err.message : String(err),
      });
      continue;
    }
    let meta: SpoolMeta | undefined;
    try {
      meta = JSON.parse(raw) as SpoolMeta;
    } catch {
      // Now this really IS a parse failure: the bytes were read and rejected.
      meta = undefined;
    }
    // #14359 shape 2: every reader/writer addresses an entry by
    // `entryKey(session_id)`, so a meta whose file stem disagrees with its own
    // `session_id` names an entry that is NOT the file on disk — treating it as
    // a second meta for that session under-counted its bytes and inflated the
    // entry count. It is an unusable meta, counted through the unreadable class
    // like any other corrupt stem, never a duplicate entry.
    if (
      !meta ||
      typeof meta.session_id !== "string" ||
      !meta.session_id ||
      name !== `${entryKey(meta.session_id)}.meta.json`
    ) {
      const stem = name.replace(/\.meta\.json$/, "");
      // ⛔ COLLECTED WHATEVER `repair` IS — the same rule the read class above
      // follows. A corrupt meta is an entry that occupies disk and that
      // `metas.length` cannot see, so a read-only scan that silently dropped it
      // UNDER-COUNTED the ceiling it was asked about; that is how the write
      // path's admission probe, once it stopped repairing, would have lost a
      // whole class. Collecting is not a mutation; only the recorded line and the
      // quarantine below are.
      corrupt.push(stem);
      if (!repair) continue;
      const why =
        meta && typeof meta.session_id === "string" && meta.session_id
          ? `meta session_id disagrees with its file name: ${path}`
          : meta
            ? `meta has no usable session_id: ${path}`
            : `meta is not valid JSON: ${path}`;
      discards.push(
        recordDiscard(dir, {
          session_id: `unreadable:${stem}`,
          reason: DISCARD_CORRUPT,
          detail: why,
        }),
      );
      // Remove the corrupt META, but QUARANTINE the turn log, not delete it
      // (#7708): the transcript has nothing to do with the corruption and is
      // the only copy, so a bad `meta.json` must not become data loss. An
      // absent/empty log is removed.
      quarantineLog(join(root, `${stem}.turns.jsonl`));
      try {
        unlinkSync(path);
      } catch {
        // nothing more we can do — the record above is the observable signal
      }
      continue;
    }
    metas.push(meta);
  }
  // ── #11802: ONE record per distinct unreadable SET ─────────────────────────
  // An unreadable meta is STATE ("these entries cannot be read by this uid"),
  // not a per-turn event. Recorded per FILE per scan, `discarded.jsonl` grows
  // with turns: the repairing scan also runs on the per-turn write path
  // (`pruneSpool`), and 1,356 unreadable entries is the measured population.
  //
  // Two things make this bounded, and the FIRST is the subtle one:
  //  - The dedupe stamp is a digest of the unreadable STEM SET, NOT `entries/`
  //    mtime. A turn writes a NEW (readable) meta, which moves `entries/` mtime
  //    on every turn — so a dir-stamp key suppresses nothing on exactly the path
  //    this exists for. The stem set is unchanged by a new session, so a steady
  //    state is ONE line no matter how many turns pass.
  //  - ONE aggregate per distinct SET consumes ONE slot of the (32-wide)
  //    refusal window, so N unreadable entries in a STABLE set cost one slot, not
  //    N. That is not the same as "cannot crowd the window": the digest is in the
  //    pair key, so K distinct sets occupy up to K slots and can evict an
  //    admission refusal once K approaches 32 (measured, review cycle 4). That
  //    outcome is FAIL-SAFE — `refusedAtCurrentState` misses and pays a full scan
  //    instead of short-circuiting, and the evicted refusal simply re-records
  //    once — so it costs work, never correctness. Stated exactly because the
  //    invariant a reader trusts here is what decides whether the window is safe.
  //
  //  ⚠️ The trade, stated: the record names a COUNT and one example path, not one
  //  record per entry, so an operator holding only `discarded.jsonl` cannot
  //  enumerate all of them from the ledger — they read the count here and list
  //  `entries/` for the rest. Boundedness is worth that; an unbounded per-entry
  //  ledger is not an audit trail, it is a second problem.
  if (unreadable.length && repair) {
    const stems = unreadable.map((u) => u.stem).sort();
    const stamp = stemSetStamp(stems);
    const example = unreadable[0]!.message;
    discards.push(
      recordRefusal(
        dir,
        {
          // The digest is IN the pair key, not only in the stamp. Only ONE
          // observation is remembered per (session_id, reason), so a fixed id
          // would remember just the newest set — and an alternating set (the
          // ENOENT race this very arm names, or real prune churn) would re-record
          // BOTH directions on every alternation, forever. Keying on the set
          // makes each distinct set its own pair: bounded by the 32-wide window —
          // a set is recorded once while the number of DISTINCT unreadable sets
          // seen inside that window stays <= 32; past that a cycling set is
          // evicted and re-records, which costs one ledger line per scan and
          // never correctness.
          session_id: `unreadable:${stamp}`,
          reason: DISCARD_META_UNREADABLE,
          // RETAINED: every one of these metas AND its turn log stay on disk,
          // unquarantined and un-unlinked, so the next drain retries. Never a
          // loss — a read refusal is reversible (fix the permission / run as
          // the right uid), and each entry keeps its ONLY copy of the session
          // id and the retry state.
          retained: true,
          detail:
            `cannot read ${unreadable.length} spool meta(s): ${example}` +
            " — left in place and retryable; the bytes were never seen, so these" +
            " are NOT corrupt entries",
        },
        { stamp },
      ),
    );
  }
  // #12483: the stems go BACK to the caller because a retained-unreadable entry
  // is on disk and in no parsed list — both ceilings would otherwise compute the
  // spool's size without it (measured: 5,228 bytes held against a 1,000-byte
  // ceiling, predicate answering False). One scan, both answers. The CORRUPT
  // class comes back too: it is just as invisible to `metas.length`, and a
  // read-only probe that dropped it would stop counting what it cannot parse.
  //
  // ⛔ AND SO DOES A META-LESS TURN LOG (#14347 review, cycle 3, finding 3). The
  // writer stores the log BEFORE the meta and `discardEntry` unlinks the meta
  // FIRST, so an ENOSPC or a failed second unlink leaves a byte-bearing
  // `<key>.turns.jsonl` with no meta — in neither `metas`, `unreadable` (built
  // from `.meta.json` names) nor `orphanPaths` (matches only `.orphan`). Nothing
  // counted it, so BOTH ceilings were blind to bytes on disk. It goes in the
  // THIRD element (what the ceilings must count that no parsed meta can) and NOT
  // into `unreadable`, whose ledger record says "cannot read N spool meta(s)" —
  // an absent meta is not an unreadable one. Mirrors `capture_spool._scan_spool`.
  const metaStems = new Set(
    names
      .filter((name) => name.endsWith(".meta.json"))
      .map((name) => name.replace(/\.meta\.json$/, "")),
  );
  const strayLogs = names
    .filter((name) => name.endsWith(".turns.jsonl"))
    .map((name) => name.replace(/\.turns\.jsonl$/, ""))
    .filter((stem) => !metaStems.has(stem) && fileSize(join(root, `${stem}.turns.jsonl`)) > 0);
  return {
    metas,
    discards,
    unreadable: [...unreadable.map((u) => u.stem), ...corrupt, ...strayLogs].sort(),
  };
}

/** Bytes on disk for entries whose meta this process could NOT read (#12483).
 *
 *  A retained-unreadable entry (#11802) has no parsed meta, so it is in neither
 *  `metas.length` nor `spoolEntryBytes` — and its turn log keeps its live
 *  `.turns.jsonl` name, so `orphanPaths` does not see it either. Nothing counted
 *  it, and the BYTE CEILING therefore stopped enforcing: with a 5,000-byte turn
 *  log beside one filed entry, `entries/` held 5,228 bytes while
 *  `spoolSaturated(maxTotalBytes: 1000)` returned false — writes kept being
 *  admitted past the ceiling with no refusal and no `capture: SATURATED`.
 *
 *  ⛔ NOTHING HERE IS EVICTABLE, and that is the point. `pruneSpool` may only
 *  evict FILED entries and orphans; an entry with no readable meta cannot be
 *  ranked, its delivered-ness is unknowable, and its class is REVERSIBLE (fix
 *  the access — #10175's rule for a saturated spool with nothing reclaimable).
 *  So these bytes count toward `total` and never toward the reclaimable credit.
 *
 *  `stat` needs no read permission, so an EACCES meta still contributes its size
 *  — which is the only reason this reading is possible at all. Mirrors
 *  `capture_spool._unreadable_entry_bytes`.
 */
function unreadableEntryBytes(dir: string, stems: string[]): number {
  const root = entriesDir(dir);
  let total = 0;
  for (const stem of stems) {
    total += fileSize(join(root, `${stem}.meta.json`));
    total += fileSize(join(root, `${stem}.turns.jsonl`));
    total += fileSize(join(root, `${stem}.pi-source.json`));
  }
  return total;
}

/** Size on disk of one spool entry (meta + turn log). */
export function spoolEntryBytes(dir: string, sessionId: string): number {
  let total = 0;
  for (const path of [metaPathFor(dir, sessionId), logPathFor(dir, sessionId), piSourcePathFor(dir, sessionId)]) {
    try {
      total += statSync(path).size;
    } catch {
      // absent half contributes 0
    }
  }
  return total;
}

/** Whether the turn log exists with bytes — the gate between the TWO
 *  empty-transcript outcomes (#7708). An ABSENT/zero-byte log is
 *  `transcript_empty` (removed — provably nothing to keep); a log with bytes is
 *  `transcript_torn` (recorded, marked terminal and KEPT). `statSync` does not
 *  need read permission, so a present-but-unreadable log counts as content. */
function turnLogHasContent(dir: string, sessionId: string): boolean {
  try {
    return statSync(logPathFor(dir, sessionId)).size > 0;
  } catch {
    return false;
  }
}

/** Whether two paths currently name the same file (dev+ino). Used only to
 *  retire a hard link when the live path still holds the bytes we linked —
 *  never to unlink a path another writer moved a different file onto (#14374). */
function sameInode(a: string, b: string): boolean {
  try {
    const sa = statSync(a);
    const sb = statSync(b);
    return sa.dev === sb.dev && sa.ino === sb.ino;
  } catch {
    return false;
  }
}

/** Hard-link `log` into a fresh `.orphan[N]` slot — SOURCE LEFT IN PLACE.
 *
 *  The slot is chosen ATOMICALLY: `linkSync` fails with `EEXIST` when the name
 *  exists, so two concurrent quarantines can never pick the same suffix and
 *  overwrite each other's bytes. The source name is NEVER removed here: the
 *  write path links the old bytes aside and then lands the replacement with ONE
 *  `renameSync(tmp, log)`, so the log is never absent (#14374). Returns the
 *  orphan path, or undefined when the link failed. */
function linkLogOrphan(log: string, nameBase: string = log): string | undefined {
  let target = `${nameBase}.orphan`;
  let suffix = 1;
  while (true) {
    try {
      linkSync(log, target);
      return target;
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === "EEXIST") {
        suffix += 1;
        target = `${nameBase}.orphan${suffix}`;
        continue;
      }
      return undefined;
    }
  }
}

/** Release a linked-aside orphan after a failed write, and describe it.
 *  Shared by the Phase-1 meta write failure and the log/meta write failure so
 *  neither path can leave a second link the other collapses (#16627 review). */
function failedWriteOrphanNote(
  orphanedLog: string | undefined,
  logPath: string,
  divergentBytes: number,
): string | undefined {
  if (orphanedLog === undefined) return undefined;
  if (sameInode(orphanedLog, logPath)) {
    let dropped = false;
    try {
      unlinkSync(orphanedLog);
      dropped = true;
    } catch {
      // best effort
    }
    return dropped
      ? `the stored turn log was linked aside to ${basename(orphanedLog)}` +
          " and then re-collapsed onto the live name because the replace never" +
          " landed — the entry still holds its stored bytes"
      : `the stored turn log was linked aside to ${basename(orphanedLog)}` +
          " and the replace never landed — the entry still holds its stored" +
          " bytes, and the extra link stayed (it could not be removed) and" +
          " still counts against the byte ceiling";
  }
  return (
    `the stored turn log (${divergentBytes} byte(s)) was QUARANTINED to` +
    ` ${basename(orphanedLog)} — preserved on disk for forensics and` +
    " still counted against the byte ceiling"
  );
}

/** Move a turn log ASIDE instead of unlinking it — kept FOR FORENSICS.
 *  Used when the META is corrupt and the transcript (which the corruption never
 *  touched, and which is the only copy) must survive (#7708). The live name is
 *  retired ATOMICALLY into a private probe (never a stat-then-unlink on the
 *  live name); an empty retired log is dropped (nothing to keep), and a log with
 *  bytes is hard-linked into a `<name>.turns.jsonl.orphan[N]` slot with an
 *  atomic EEXIST retry — a log another writer lands at the live name after the
 *  retire is never touched (#14374). Best-effort: a failed retire leaves the
 *  log in place.
 *
 *  NOT re-fileable — the honesty this owes a reader who finds an `.orphan`: the
 *  entry key is `sha256(session_id)[:32]` and the corrupt meta (the only copy of
 *  the session id) is REMOVED, so no verb can rebuild the session id the server
 *  needs. The bytes are kept FOR FORENSICS, not for a retry. (The wording here
 *  once said "recoverable", which overstated what the name can deliver.) */
export function quarantineLog(
  log: string,
  deps: {
    /** Test seam: runs AFTER the atomic retire of the live name and BEFORE the
     *  inode decision, so a test can land a writer's log at the live name in
     *  that window and assert it is never the name this call unlinks (#14374). */
    afterRetire?: (probe: string, log: string) => void;
  } = {},
): string | undefined {
  // ⛔ NO STAT-THEN-UNLINK ON THE LIVE NAME — not even for the empty case: a
  // log another writer lands between a `size <= 0` check and the unlink would
  // be deleted from its only name (#14374). Retire the live name ATOMICALLY
  // into a private probe first, and decide on the probe — a writer that lands
  // a log at the live name afterwards keeps it.
  const probe = `${log}.orphan.retire.${process.pid}.${Date.now()}`;
  try {
    renameSync(log, probe);
  } catch {
    // absent, or un-renameable: leave the live name alone
    return undefined;
  }
  deps.afterRetire?.(probe, log);
  let probeSize = 0;
  try {
    probeSize = statSync(probe).size;
  } catch {
    // retired probe vanished — nothing to keep
  }
  if (probeSize <= 0) {
    // nothing to keep — drop the retired empty probe
    try {
      unlinkSync(probe);
    } catch {
      // best effort
    }
    return undefined;
  }
  const target = linkLogOrphan(probe, log);
  if (target === undefined) {
    // no orphan slot could be created: put the bytes back under a fresh hard
    // link (never clobbers a log another writer landed meanwhile)
    try {
      linkSync(probe, log);
      try {
        unlinkSync(probe);
      } catch {
        // best effort
      }
    } catch {
      // name taken again — keep the probe (orphan-class) rather than unlink it
    }
    return undefined;
  }
  // the probe and the orphan are the same inode: drop the private name only
  try {
    unlinkSync(probe);
  } catch {
    // best effort; the orphan still holds the bytes
  }
  // ⛔ THE SUCCESS PATH MUST RETURN THE TARGET (#14347 review, cycle 2,
  // finding 5). Without it this function returned `undefined` on SUCCESS too, so
  // an admitted resync recorded "were QUARANTINED to (none) — preserved on disk"
  // while the `.orphan` sat right there, and the caller's `undefined &&
  // fileSize > 0` refusal guard passed only by accident of the missing return.
  return target;
}

/** Quarantined turn logs in the entries dir, OLDEST first (#8531 review).
 *
 *  `quarantineLog` moves a corrupt-meta entry's transcript aside as
 *  `<key>.turns.jsonl.orphan[N]`. Nothing else reads that name, so without this
 *  accounting the bytes are invisible to `spoolEntryBytes` and to the meta scan:
 *  the spool could grow past `maxTotalBytes` without bound the moment a meta was
 *  quarantined — one full transcript per corrupt meta. A rename preserves mtime,
 *  so an orphan carries the age of the transcript it holds and oldest-first
 *  eviction is deterministic. */
function orphanPaths(dir: string): string[] {
  const root = entriesDir(dir);
  let names: string[];
  try {
    names = readdirSync(root);
  } catch {
    return [];
  }
  const found: { path: string; mtime: number; name: string }[] = [];
  for (const name of names) {
    if (!name.includes(".turns.jsonl.orphan")) continue;
    const path = join(root, name);
    try {
      const st = statSync(path);
      if (!st.isFile()) continue;
      found.push({ path, mtime: st.mtimeMs, name });
    } catch {
      continue;
    }
  }
  return found
    .sort((a, b) =>
      a.mtime !== b.mtime ? a.mtime - b.mtime : a.name < b.name ? -1 : a.name > b.name ? 1 : 0,
    )
    .map((entry) => entry.path);
}

/**
 * Record a discard — append to `discarded.jsonl` AND remove the entry files.
 * This is the "never a silent drop" contract: every removed/dropped entry has a
 * durable, greppable line naming the session and the reason.
 */
export function recordDiscard(
  dir: string,
  rec: {
    session_id: string;
    capture_key?: string;
    reason: string;
    detail?: string;
    at?: string;
    retained?: boolean;
  },
): DiscardRecord {
  const full: DiscardRecord = { at: rec.at ?? new Date().toISOString(), ...rec };
  try {
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    appendFileSync(discardPath(dir), `${JSON.stringify(full)}\n`, { encoding: "utf8", mode: 0o600 });
  } catch {
    // a full disk must not throw out of a capture path
  }
  return full;
}

function refusalStampPath(dir: string): string {
  return join(dir, CAPTURE_REFUSAL_STAMP_FILE);
}

/** The last stamped refusals, most recent LAST — a TOTAL read, never a throw.
 *
 * Accepts the SINGLE-record shape written before the map existed
 * (`{session_id, reason, entries_stamp, record}`) as a one-entry history, so an
 * upgrade on a live box does not have to re-learn the refusal it had just
 * suppressed. */
function readRefusalStamps(dir: string): RefusalStamp[] {
  try {
    const parsed = JSON.parse(readFileSync(refusalStampPath(dir), "utf8"));
    if (!parsed || typeof parsed !== "object") return [];
    const history = (parsed as { refusals?: unknown }).refusals;
    if (Array.isArray(history)) {
      return history.filter((s): s is RefusalStamp => !!s && typeof s === "object");
    }
    return "session_id" in parsed ? [parsed as RefusalStamp] : [];
  } catch {
    return [];
  }
}

/** A cheap fingerprint of the spool state a refusal was measured against.
 *
 * `<digest of the meta-name set>:<entries/ mtime>` — the EXACT string the Python
 * leg's `_entries_dir_stamp` produces, because the two legs share this one stamp
 * file and a stamp one leg wrote must suppress a repeat the other observes for
 * the same session (the store-sync backstop re-offers a session the hook leg
 * already refused). A number here could never equal Python's string, so the two
 * legs silently re-recorded each other's refusals — the safe direction, but not
 * the stated rule and not the one the ledger's "bounded" claim relies on.
 *
 * `entries/`'s mtime moves on create, unlink and rename — exactly the
 * transitions that can change "is anything evictable?" — and does NOT move when
 * a refused session re-snapshots, because a refusal writes nothing at all. The
 * NAME DIGEST is what makes membership changes exact: filesystem timestamps are
 * coarse (tmpfs ticks at ~4 ms), so a removal and a re-admission inside one tick
 * would otherwise look like the same state and a genuinely NEW refusal would be
 * dropped from the ledger — the one surface a refusal has.
 *
 * Fails toward RECORDING, exactly like the Python leg. */
function entriesDirStamp(dir: string): string {
  try {
    const names = readdirSync(entriesDir(dir))
      .filter((name) => name.endsWith(".meta.json"))
      .sort();
    const digest = createHash("sha256").update(names.join("\n"), "utf8").digest("hex").slice(0, 16);
    const { mtimeNs } = statSync(entriesDir(dir), { bigint: true });
    return `${digest}:${mtimeNs}`;
  } catch {
    return "unreadable";
  }
}

/** A stable dedupe stamp for a SET of names (#11802).
 *
 *  `entriesDirStamp` above exists to answer "is this refusal verdict still true?",
 *  so it deliberately includes `entries/` mtime — which ANY write to the
 *  directory moves. That is right for an admission refusal and wrong for a set of
 *  unreadable files: a turn writes a new (readable) meta, the mtime moves, and a
 *  dir-stamp key therefore suppresses nothing on exactly the per-turn path the
 *  dedupe is for. This stamp changes only when the SET changes.
 *
 *  ⛔ Do NOT "restore" the mtime term here. It was the cycle-1 bug: the key
 *  looked right and suppressed nothing in production, while passing a test that
 *  never wrote between scans.
 *
 *  Byte-identical to the Python leg's `_stem_set_stamp`, so the two legs — which
 *  share one spool root and one ledger — dedupe each other's records, for every
 *  entry EITHER leg writes (stem = an `entryKey()` hex digest). Scope, stated
 *  because it is not the whole directory: both sort the stem list (JS by UTF-16
 *  code unit, Python by code point) and the scan does not filter names to key
 *  shape, so a foreign/hand-placed file whose ordering differs between the two
 *  sorts yields two digests and the legs record one line each for the same set —
 *  cost, never correctness (the retention decision is per entry, not per digest). */
function stemSetStamp(stems: string[]): string {
  return `set:${createHash("sha256").update(stems.join("\n"), "utf8").digest("hex").slice(0, 16)}`;
}

/** The ceilings a refusal was measured against, as ONE string.
 *
 * `<maxEntries>:<maxTotalBytes>` — the EXACT string the Python leg's
 * `_bounds_stamp` produces, because `admissionSaturated` reuses a refusal stamp
 * and that reuse is only sound for the SAME ceilings. A single string (not a
 * key/value map) so the two legs do not have to agree on a camelCase spelling
 * across two languages. */
function boundsStamp(bounds: SpoolBounds): string {
  return `${bounds.maxEntries}:${bounds.maxTotalBytes}`;
}

/** `(entry count, bytes)` from ONE directory listing, PARSING no file.
 *
 * The write path asks `spoolSaturated` on EVERY turn — synchronously from the
 * `turn_end` hook — and the real predicate `JSON.parse`s every meta (measured
 * 1.4 s at 20 000 entries, the ceiling this PR raises 20x). Both numbers here
 * are UPPER bounds on what `saturatedForMetas` computes, which makes "under
 * both ceilings here" a proof of "not saturated there".
 *
 * ⛔ THE COUNT IS EXACT, AND THAT MATTERS (#14347 review, cycle 4, P1; cycle 5,
 * P2). The real count is `metas + unreadable + corrupt + strayLogs`
 * (`listSpoolEntries`'s return). Every `.meta.json` NAME lands in exactly one of
 * parsed/unreadable/corrupt, so the meta-name count IS the first three terms —
 * not merely an upper bound on them. The fourth is a byte-bearing
 * `<key>.turns.jsonl` with no sibling meta: the shape this writer produces when
 * it stores the log BEFORE the meta and the meta write fails. A count read from
 * meta names alone cannot see it, so it is added here from the same listing
 * (`strayStems` minus `metaStems`), and a ZERO-byte log is skipped because the
 * real count skips it too. Counting it keeps this exit EXACT rather than
 * declining it: returning `undefined` whenever such a log existed also worked,
 * but nothing reaps a meta-less log (`pruneSpool` reaps metas and `.orphan`
 * only), so one abandoned session left every later turn paying the full parse.
 *
 * Returns `undefined` — never a guess — for anything it cannot bound: an
 * unreadable directory, a dirent whose stat fails, or a NON-REGULAR dirent (a
 * symlinked entry's own size is the length of a path while `spoolEntryBytes`
 * follows the link, so summing it would UNDER-count — the one direction that
 * could admit a write the real predicate refuses). `undefined` means "do the
 * full scan". Mirrors the Python leg's `_cheap_spool_scan`. */
export function cheapSpoolScan(dir: string): { names: number; total: number } | undefined {
  try {
    const base = entriesDir(dir);
    let names = 0;
    let total = 0;
    const metaStems = new Set<string>();
    const strayStems = new Set<string>();
    for (const entry of readdirSync(base, { withFileTypes: true })) {
      if (!entry.isFile()) return undefined;
      const size = lstatSync(join(base, entry.name)).size;
      total += size;
      if (entry.name.endsWith(".meta.json")) {
        names += 1;
        metaStems.add(entry.name.slice(0, -`.meta.json`.length));
      } else if (entry.name.endsWith(".turns.jsonl") && size > 0) {
        strayStems.add(entry.name.slice(0, -`.turns.jsonl`.length));
      }
    }
    for (const stem of strayStems) if (!metaStems.has(stem)) names += 1;
    return { names, total };
  } catch {
    return undefined;
  }
}

/** Did THIS session already get refused for THIS reason at THIS spool state?
 *
 * A refusal writes nothing at all, so the state it was measured against is the
 * state the next turn sees again — and on a saturated box that state is
 * re-derived from a full parse of every meta on every single turn. The stamp
 * `recordRefusal` already keeps for the ledger's dedupe answers it for free.
 *
 * SOUND BY CONSTRUCTION, in both directions:
 *
 *  - The stamp is `<meta-name digest>:<entries/ mtime_ns>`, and every way
 *    saturation can change moves one of those: an admission or a reaping changes
 *    the NAME SET, while a filed/terminal marker, an entry's growth and a
 *    quarantine all rename a file INSIDE `entries/` and so move its mtime. Same
 *    stamp therefore means the same metas, bytes, filed set and orphans.
 *  - A SATURATED verdict is MONOTONE in the projection: the count term is
 *    identical for the same `replaces` shape, and the byte term only grows with
 *    `projectedBytes`. So a refusal recorded at a SMALLER-OR-EQUAL projection
 *    stays true; a write that shrank is re-scanned rather than guessed.
 *  - The ceilings must MATCH: a stamp written under different `SpoolBounds` (or
 *    by a leg that did not record them) proves nothing about this call.
 *
 * Anything else returns `false` — i.e. pay the real scan. Fails toward WORKING,
 * never toward a refusal that outlives its own condition. The Python leg's
 * `_refused_at_current_state` is the twin. */
function refusedAtCurrentState(
  dir: string,
  sessionId: string,
  reason: string,
  bounds: SpoolBounds,
  projectedBytes: number | undefined,
  replacesSessionId: string | undefined,
): boolean {
  const stampNow = entriesDirStamp(dir);
  const boundsNow = boundsStamp(bounds);
  for (const stamp of readRefusalStamps(dir)) {
    if (stamp.session_id !== sessionId) continue;
    if (stamp.reason !== reason) continue;
    if (stamp.entries_stamp !== stampNow) continue;
    if (stamp.bounds !== boundsNow) continue;
    if ((stamp.replaces_session_id ?? null) !== (replacesSessionId ?? null)) continue;
    const recorded = stamp.projected_bytes;
    if (typeof recorded !== "number" || !Number.isFinite(recorded)) continue;
    if ((projectedBytes ?? 0) < recorded) continue; // the write SHRANK: re-derive
    return true;
  }
  return false;
}

/** Record a REFUSAL once per (session, reason, spool state).
 *
 * A refusal is not a one-off event: a refused session re-snapshots on EVERY
 * `turn_end`, it has no `prior` to hang a dedupe marker on (nothing was ever
 * written for it), and an unconditional `recordDiscard` therefore appends one
 * line per turn for as long as the box stays saturated. `discarded.jsonl` lives
 * in the spool ROOT and is counted against no ceiling, so that is unbounded
 * growth in the very directory the "bounded disk" claim is about — the same
 * amplification class the `entry_too_large` branch already guards (#4714).
 *
 * The key is (session_id, reason, `entries/` stamp): the same session, refused
 * for the same reason, while the spool itself has not changed, is the SAME
 * event. The history holds the last `CAPTURE_REFUSAL_STAMP_MAX` distinct
 * (session, reason) pairs — a single slot let two concurrently-refused sessions
 * overwrite each other and re-amplify per turn, which is the normal state on a
 * keyless box, not a corner. A different session, a different reason, or any
 * change in the entry set is always recorded. The Python leg's `_record_refusal`
 * is the twin and keys IDENTICALLY (same string stamp, same window), because the
 * two legs share this one ledger. Eviction is oldest-written first, so the only
 * failure an eviction can produce is a RE-record.
 *
 * Returns the ledger line either way — the prior one when this is a suppressed
 * repeat — so a caller may report "the state" without inventing an event. */
export function recordRefusal(
  dir: string,
  rec: {
    session_id: string;
    capture_key?: string;
    reason: string;
    detail?: string;
    retained?: boolean;
  },
  verdict?: {
    bounds?: SpoolBounds;
    projectedBytes?: number;
    replacesSessionId?: string;
    /** Override the `entries/` dir stamp as the dedupe stamp. Used by the
     *  unreadable-set aggregate (#11802), whose identity is the SET of stems and
     *  NOT the directory state — see {@link stemSetStamp}. */
    stamp?: string;
  },
): DiscardRecord {
  const fingerprint = {
    session_id: rec.session_id,
    reason: rec.reason,
    entries_stamp: verdict?.stamp ?? entriesDirStamp(dir),
    // The verdict's INPUTS, alongside its key — `admissionSaturated` reuses this
    // stamp to answer "is this refusal still true?" without a scan, and that
    // reuse is only sound for the same ceilings and a projection no smaller than
    // the one that was refused. `null`, never a dropped key, so both legs write
    // the identical JSON.
    ...(verdict
      ? {
          bounds: verdict.bounds ? boundsStamp(verdict.bounds) : null,
          projected_bytes: verdict.projectedBytes ?? null,
          replaces_session_id: verdict.replacesSessionId ?? null,
        }
      : {}),
  };
  const history = readRefusalStamps(dir);
  for (const stamp of history) {
    if (stamp.session_id !== fingerprint.session_id) continue;
    if (stamp.reason !== fingerprint.reason) continue;
    if (stamp.entries_stamp !== fingerprint.entries_stamp) continue;
    if (stamp.record && typeof stamp.record === "object") return stamp.record;
  }
  const full = recordDiscard(dir, rec);
  try {
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    // Drop this pair's previous observation, append the fresh one LAST, and keep
    // the window bounded — oldest-written pair evicted first.
    const refreshed = history.filter(
      (stamp) => stamp.session_id !== fingerprint.session_id || stamp.reason !== fingerprint.reason,
    );
    refreshed.push({ ...fingerprint, record: full });
    atomicWrite(
      refusalStampPath(dir),
      `${JSON.stringify({ refusals: refreshed.slice(-CAPTURE_REFUSAL_STAMP_MAX) })}\n`,
    );
  } catch {
    // the stamp is an optimisation, never a precondition for recording
  }
  return full;
}

function removeEntryFiles(dir: string, sessionId: string): void {
  for (const path of [metaPathFor(dir, sessionId), logPathFor(dir, sessionId), piSourcePathFor(dir, sessionId)]) {
    try {
      unlinkSync(path);
    } catch {
      // already gone
    }
  }
}

/**
 * Record a discard, then remove the entry files.
 *
 * `deps` is a testability seam in the same style as `CaptureDeps` / `fetchImpl`:
 * the ORDER of these two effects is the contract ("never a silent drop"), and
 * the only way to observe it in-process is to spy on both calls.
 */
export function discardEntry(
  dir: string,
  meta: SpoolMeta,
  reason: string,
  detail?: string,
  deps: {
    record: (dir: string, rec: Omit<DiscardRecord, "at"> & { at?: string }) => DiscardRecord;
    remove: (dir: string, sessionId: string) => void;
  } = { record: recordDiscard, remove: removeEntryFiles },
): DiscardRecord {
  // Record FIRST, then remove the files. The ledger line is the contract
  // ("never a silent drop"): unlinking first leaves a SIGKILL / ENOSPC window
  // in which an unfiled capture is deleted with NO record. A leftover entry
  // behind a record is at worst a duplicate line; a missing line is
  // unreconcilable.
  const record = deps.record(dir, {
    session_id: meta.session_id,
    capture_key: meta.capture_key,
    reason,
    detail,
  });
  deps.remove(dir, meta.session_id);
  return record;
}

/**
 * Record a TERMINAL HTTP refusal WITHOUT unlinking the entry (#7708).
 *
 * A permanent 4xx is a *filing* failure, not a *capture* failure: the turn log
 * on disk is still the only copy, and deleting it turns one refused payload
 * into permanent data loss. The ledger record is written FIRST — the same
 * "never a silent drop" ordering as `discardEntry` — then the entry is marked
 * `terminal_failure` and KEPT. `flushSpool` skips a terminal entry, so the drain
 * reaches a final state without the amplification an unmarked retry re-opens.
 *
 * `deps` is the same kind of testability seam as `discardEntry`'s.
 */
export function quarantineEntry(
  dir: string,
  meta: SpoolMeta,
  reason: string,
  detail: string,
  nowMs: number,
  deps: {
    record: (dir: string, rec: Omit<DiscardRecord, "at"> & { at?: string }) => DiscardRecord;
    read: (dir: string, sessionId: string) => SpoolMeta | undefined;
    write: (dir: string, meta: SpoolMeta) => void;
  } = { record: recordDiscard, read: readSpoolEntry, write: writeMeta },
  /** #14700: the SERVER's refusal class, stamped beside the marker so a later pass
   *  can identify WHICH refusal parked the entry without parsing `detail` (prose
   *  for an operator, #4614). Only the policy `409` passes one today — the one
   *  class a later pass may re-arm (`rearmPolicyParkedEntries`) — and it must be
   *  recoverable from the shared meta, because the arm that parks the entry and
   *  the pass that re-arms it are different processes (and may be different LEGS).
   *  Mirrored by `capture_spool._quarantine_entry(code=…)`. */
  code?: string,
  /** #16627: exact posted key/digest for CAS-guarding permanent content 4xx refusals. */
  posted?: { key?: string; digest?: string },
): DiscardRecord {
  const record = deps.record(dir, {
    session_id: meta.session_id,
    capture_key: posted?.key ?? meta.capture_key,
    reason,
    detail,
  });
  const fresh = deps.read(dir, meta.session_id);
  // Guarded on the re-read: if a concurrent prune removed the entry, writing
  // the marker over the stale in-memory meta would resurrect an ORPHAN terminal
  // entry with no turn log. The ledger line is already recorded either way.
  if (fresh) {
    const marker = {
      reason,
      detail,
      at: new Date(nowMs).toISOString(),
      // Omitted when absent, so a marker written for a content-shaped refusal
      // keeps the shape it always had (and the two legs stay byte-comparable).
      ...(code ? { code } : {}),
    };
    if (code === CAPTURE_RECORDING_DISABLED_CODE) {
      if (entryFiled(fresh)) return record;
      fresh.policy_stop = marker;
      syncTerminalFailure(fresh);
    } else if (
      reason === DISCARD_HTTP_REJECTED &&
      posted?.key !== undefined &&
      posted?.digest !== undefined
    ) {
      const freshTurns = readSpoolTurns(dir, meta.session_id);
      if (
        entryFiled(fresh) ||
        freshTurns.length === 0 ||
        contentDigest(freshTurns) !== posted.digest
      ) {
        return record;
      }
      const hasPending =
        typeof fresh.pending_digest === "string" && fresh.pending_digest.length > 0;
      let keyMatches: boolean;
      if (hasPending && fresh.pending_digest === posted.digest) {
        keyMatches = true;
      } else {
        // #16627: a pending marker for ANOTHER digest names a replacement whose
        // log replace never landed, so it does not outrank the on-disk turns
        // the server just rejected (their digest was verified == posted.digest
        // above). Fall back to the saved-content match and let the reconcile
        // below clear the stale marker.
        keyMatches =
          fresh.capture_key === posted.key ||
          matchesSavedTurns(
            fresh,
            freshTurns,
            posted.digest,
            hasSourceIdentity(freshTurns) || fresh.origin_sensitive === true,
          );
      }
      if (!keyMatches) {
        // An in-flight edit superseded the rejected payload (or a peer filed it).
        return record;
      }
      if (fresh.capture_key !== posted.key || hasPending) {
        fresh.content_digest = posted.digest;
        fresh.capture_key = posted.key;
        fresh.turns_count = freshTurns.length;
        delete fresh.pending_digest;
      }
      fresh.rejected_key = posted.key;
      fresh.rejected_failure = marker;
      syncTerminalFailure(fresh);
    } else if (reason === DISCARD_HTTP_REJECTED && policyStopMarker(fresh)) {
      if (typeof fresh.capture_key === "string" && fresh.capture_key) {
        fresh.rejected_key = fresh.capture_key;
        fresh.rejected_failure = marker;
      }
      syncTerminalFailure(fresh);
    } else {
      delete fresh.policy_stop;
      fresh.terminal_failure = marker;
    }
    // The marker is dropped when a later snapshot REBUILDS the meta, so advance
    // the window here too — otherwise the first flush after a content change
    // re-POSTs a still-refused payload at turn cadence rather than on the
    // backoff clock.
    fresh.attempts = clampAttempts(fresh.attempts) + 1;
    const rawWindow = clampWindow(fresh.next_attempt_at_ms);
    const priorWindow = rawWindow <= nowMs + RETRY_MAX_MS ? rawWindow : 0;
    fresh.next_attempt_at_ms = Math.max(priorWindow, nowMs + backoffDelay(fresh.attempts));
    deps.write(dir, fresh);
  }
  return record;
}

/**
 * Write (or extend) the spool entry for a session snapshot.
 *
 * Appends only the NEW turns when the incoming list extends the stored log
 * (the common case: the session grew by a turn). Falls back to a full rewrite
 * when history changed (a MAX_TURNS window shift, a branch, a compaction), so
 * the log can never silently diverge from the conversation.
 *
 * Returns the entry size and any discards triggered by the size bounds —
 * the caller reports them, they are never swallowed.
 */
export function writeSpoolEntry(
  dir: string,
  snapshot: SpoolSnapshot,
  bounds: SpoolBounds = DEFAULT_BOUNDS,
  deps: {
    /** Test seam: runs AFTER the hard link into the orphan slot and BEFORE the
     *  atomic replace, so a test can assert the turn log is never absent at any
     *  point of a non-extending rewrite (#14374). */
    afterLinkLogOrphan?: (orphan: string, log: string) => void;
  } = {},
): { written: boolean; bytes: number; discards: DiscardRecord[] } {
  const discards: DiscardRecord[] = [];
  if (snapshot.turns.length === 0) {
    return { written: false, bytes: 0, discards };
  }
  const snapDest = normaliseDestination(snapshot.destination);
  // #16006: a turn carrying a present-but-NON-string source identity is
  // REFUSED before anything is read or written. Serialising it would silently
  // drop the label and file an unlabelled turn — the exact lost-label shape the
  // identity carry exists to prevent. The canonical form is computed up front so
  // the refusal happens before the digest/keys below (which throw on the same
  // corruption).
  try {
    for (const turn of snapshot.turns) canonicalTurn(turn);
  } catch (err) {
    discards.push(
      recordRefusal(dir, {
        session_id: snapshot.sessionId,
        reason: DISCARD_CORRUPT_IDENTITY,
        retained: true,
        detail: err instanceof Error ? err.message : String(err),
      }),
    );
    return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
  }
  try {
    mkdirSync(entriesDir(dir), { recursive: true, mode: 0o700 });
  } catch (err) {
    // A spool directory that cannot be created is a LOSS — record it.
    discards.push(
      recordDiscard(dir, {
        session_id: snapshot.sessionId,
        capture_key: captureKey(snapshot.sessionId, snapshot.turns, snapDest),
        reason: DISCARD_WRITE_FAILED,
        detail: err instanceof Error ? err.message : String(err),
      }),
    );
    return { written: false, bytes: 0, discards };
  }
  const metaPath = metaPathFor(dir, snapshot.sessionId);
  const logPath = logPathFor(dir, snapshot.sessionId);

  // #12487: `prior === undefined` has TWO causes and only one of them is safe
  // to treat as a fresh session. When the meta is UNUSABLE, the turn log is
  // still addressable — its path comes from the CALLER's session id, not from the
  // meta — so the stored turns are read anyway and the decision below is made on
  // what is actually on disk. Mirrors `capture_spool.write_spool_entry`.
  const priorRead = readSpoolEntryState(dir, snapshot.sessionId);
  const prior = priorRead.meta;
  const priorDest = metaDestination(prior);
  let destination: SpoolDestination | undefined;
  const priorFp = typeof prior?.credential_fingerprint === "string" && prior.credential_fingerprint
    ? prior.credential_fingerprint : undefined;
  const snapFp = typeof snapshot.credentialFingerprint === "string" && snapshot.credentialFingerprint
    ? snapshot.credentialFingerprint : undefined;
  if (priorDest) {
    const priorOrgless = priorDest.org_id === null || priorDest.org_id === undefined;
    const priorInferred = priorDest.org_asserted === false;
    const sameEndpoint = !!snapDest && snapDest.endpoint === priorDest.endpoint;
    const priorGraph = priorDest.graph_id ?? null;
    const snapGraph = snapDest?.graph_id ?? null;
    const graphPreserved = priorGraph === null || priorGraph === snapGraph;
    const fpOk = !priorFp || (!!snapFp && priorFp === snapFp);
    const canUpgradeOrg = priorOrgless
      && !!snapDest
      && snapDest.org_id !== null && snapDest.org_id !== undefined
      && sameEndpoint
      && graphPreserved
      && fpOk;
    const assertionUpgrade = priorInferred
      && !priorOrgless
      && !!snapDest
      && snapDest.org_asserted !== false
      && sameEndpoint
      && (snapDest.org_id ?? null) === (priorDest.org_id ?? null)
      && snapGraph === priorGraph
      && !!priorFp && !!snapFp && priorFp === snapFp;
    const fpConflict = (priorOrgless || priorInferred)
      && !!priorFp && snapFp !== undefined && snapFp !== priorFp;
    if (canUpgradeOrg || assertionUpgrade) {
      destination = snapDest;
    } else {
      destination = priorDest;
      if (snapDest && destinationKey(snapDest) !== destinationKey(priorDest)) {
        discards.push(
          recordRefusal(dir, {
            session_id: snapshot.sessionId,
            capture_key: captureKey(snapshot.sessionId, snapshot.turns, snapDest),
            reason: "destination_mismatch",
            retained: true,
            detail: "this session is already frozen to a different destination; refusing to reassign or overwrite it",
          }),
        );
        return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
      }
      if (fpConflict
          || (priorInferred && snapFp !== undefined && !!snapDest
              && snapDest.org_asserted !== false && !assertionUpgrade)) {
        discards.push(
          recordRefusal(dir, {
            session_id: snapshot.sessionId,
            capture_key: captureKey(snapshot.sessionId, snapshot.turns, snapDest),
            reason: "destination_mismatch",
            retained: true,
            detail: "this session is already frozen to a different capture credential; refusing to reassign it",
          }),
        );
        return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
      }
    }
  } else {
    destination = snapDest;
  }
  const frozenFp = destination
    && ((destination.org_id === null || destination.org_id === undefined)
        || destination.org_asserted === false)
    ? (priorFp ?? snapFp) : undefined;
  // ⛔ AN ABSENT META IS NOT AN EMPTY ENTRY (#14347 review, cycle 3, finding 3).
  // This function writes the LOG first and the meta second, and `discardEntry`
  // unlinks the meta first — so an ENOSPC (the normal condition on the box this
  // PR exists for) or a failed second unlink leaves a byte-bearing
  // `.turns.jsonl` with no meta. Reading that as a fresh session REPLACED the log
  // with no record and no `.orphan`, and its bytes are none of `metas`,
  // `unreadable` or `orphanPaths` — so BOTH ceilings were blind to them: exactly
  // #12483's false PASS, one state over. The log path comes from the CALLER's
  // session id, so the stored turns are as addressable here as in the UNUSABLE
  // arm. Mirrors `capture_spool.write_spool_entry`.
  const strayLogBytes = fileSize(logPath);
  const metaAbsent = priorRead.state === PRIOR_META_ABSENT;
  const unusablePrior =
    priorRead.state === PRIOR_META_UNUSABLE || (metaAbsent && strayLogBytes > 0);
  // ⛔ `prior === undefined` IS NOT "THE ENTRY IS ON DISK" (#14347 review F2).
  // In the UNUSABLE arm `prior` is undefined BY DEFINITION while the entry —
  // meta AND turn log — still occupies bytes. Every question that is really
  // about disk occupancy (is this write a REPLACEMENT? is the stored content
  // over `maxEntryBytes`?) must ask THIS. Asking the wrong one counted a growth
  // of an unreadable entry TWICE, so the writer refused at ~half the byte
  // ceiling while the health line reported the same spool healthy. Mirrors
  // `capture_spool.write_spool_entry`.
  const entryOnDisk = priorRead.state !== PRIOR_META_ABSENT || strayLogBytes > 0;
  // ONE spelling of "why this prior cannot be used", so no record below can
  // describe an ABSENT meta as one it "could not read" (the ledger may not lie
  // in either direction).
  const priorDesc = metaAbsent
    ? `the stored meta (${basename(metaPath)}) is ABSENT and a ${strayLogBytes}-byte` +
      ` turn log (${basename(logPath)}) is the only record of this entry`
    : `the stored meta (${basename(metaPath)}) could not be read or used`;
  const storedRead = entryOnDisk
    ? readSpoolTurnsState(dir, snapshot.sessionId)
    : { turns: [] as Turn[], state: TURNS_ABSENT };
  let stored = storedRead.turns;

  // #3516 §B: the entry's lane is set-only-when-present, FIRST-WRITER-WINS, and
  // carried forward — NOT `model`'s rule (that one is not carried forward).
  // `prior` wins when both are set, so a later snapshot can only FILL IN an
  // absent lane, never RELABEL one: a `store_sync` snapshot can never DOWNGRADE
  // a stored `hook` (the pinned "delivery lane is monotone" contract), which is
  // also the rule the SERVER applies via `sdk._write_session_and_turns`'
  // coalesce — the spool must not be the odd leg out, because its lane is what
  // gets delivered. The resolution is TRUTHY (`||`, not `??`), because BOTH
  // legs read and write this one directory and must state ONE rule. The input
  // that distinguishes them is a stored EMPTY lane with a truthy new one: `""
  // || "hook"` fills the lane in, while `??` keeps `""` and the spread below
  // then OMITS the key. (A stored empty lane is reachable only from a crafted
  // or corrupt meta — which is why it has its own test.)
  //
  // #7708: BOTH operands are NORMALISED BEFORE the comparison. Reading the raw
  // values would let a stored foreign lane ("bogus") count as "the entry has a
  // lane", so a valid snapshot lane would neither win the resolution nor set
  // `laneUpgrade` — and the byte-identical dedup early-return would then strand
  // the valid lane forever (the hook-reads-not-live false negative #3516
  // exists to remove). One normaliser, used everywhere.
  const priorLane = normaliseLane(prior?.capture_lane);
  const snapLane = normaliseLane(snapshot.captureLane);
  const lane = priorLane ?? snapLane;
  // #3516 §B / piece 12: the stamp and its clock resolve as a PAIR, so a later
  // writer can never relabel an earlier writer's instant with its own clock.
  // The store-sync backstop ships the SAME session after this leg, and a later,
  // weaker clock must not replace the hook's own observation.
  const [clientCapturedAt, clientCapturedAtSource] = stampPair(prior, snapshot);
  // A snapshot carrying a lane the entry has never had is an UPGRADE, not a
  // no-op. `sameContent` is content-addressed and the lane is NOT part of the
  // content, so without this bypass an entry first written lane-less (a
  // pre-#3516 spool, or an `sessions import` entry the hook then re-captured
  // byte-identically) would keep its lane-less meta forever — and a WORKING
  // hook would file as not-live, the false-negative this feature exists to
  // remove.
  const laneUpgrade = snapLane !== undefined && priorLane === undefined;
  // The SAME upgrade bypass for the stamp: it is metadata, not content, so a
  // byte-identical re-snapshot that newly carries one must not be deduped away
  // — the entry would stay timeless forever and the floor could never run.
  const stampUpgrade =
    finiteInstant(snapshot.clientCapturedAt) !== undefined &&
    finiteInstant(prior?.client_captured_at) === undefined;

  const newDigest = contentDigest(snapshot.turns);
  const newCaptureKey = keyForDigest(snapshot.sessionId, newDigest, destination);
  const labelled = hasSourceIdentity(snapshot.turns);
  const originSensitive =
    labelled || prior?.origin_sensitive === true || hasSourceIdentity(stored);
  const storedMatches =
    stored.length === snapshot.turns.length &&
    (stored.length > 0 ? contentDigest(stored) === newDigest : snapshot.turns.length === 0) &&
    (stored.length === 0 || logHasCompleteRecords(logPath));

  // Dedup: a snapshot that is byte-identical to what is stored already is a
  // no-op — no rewrite, no re-upload (incremental capture must not amplify
  // identical writes).
  const sameContent =
    prior !== undefined &&
    (!snapshot.transcriptPath || snapshot.transcriptPath === prior.transcript_path) &&
    storedMatches &&
    destinationKey(metaDestination(prior)) === destinationKey(destination) &&
    prior.content_digest === newDigest &&
    prior.capture_key === newCaptureKey &&
    (!originSensitive || prior.origin_sensitive === true) &&
    !prior.pending_digest &&
    !laneUpgrade &&
    !stampUpgrade;
  if (sameContent) {
    return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
  }

  const extendsStored =
    stored.length > 0 &&
    // The log must end at a record boundary, or a torn append would fuse the
    // new turn into the garbage tail (see logHasCompleteRecords).
    logHasCompleteRecords(logPath) &&
    snapshot.turns.length > stored.length &&
    stored.every(
      (t, i) => turnPrefixEqual(t, snapshot.turns[i]),
    );

  let extendsLog = extendsStored;
  // ⛔ THE LOG AXIS IS NOT NESTED INSIDE THE META AXIS (#14347 review, cycle 3,
  // finding F1 — the Python twin is `capture_spool.write_spool_entry`).
  // `storedRead.state` is resolved for EVERY on-disk entry, but its only reader
  // used to sit inside `if (unusablePrior)` below — so a READABLE meta beside an
  // UNREADABLE turn log skipped the guard entirely, `stored` was `[]` so
  // `extendsStored` was false, and the write reached `atomicWrite(logPath,
  // logText)`. A rename inside a writable directory needs no read permission on
  // the target, so a mode-`000` log was REPLACED by the snapshot with
  // `written: true` and NO record at all. That is #11802's rule — a read refusal
  // is not a corruption, and NOTHING IS DESTROYED — applied one axis over, which
  // is also the shape the external comparables take for an unreadable SOURCE
  // (restic: an *incomplete* snapshot, exit 3, never a valid-empty replacement).
  // So the refusal runs whenever the state is KNOWN, not only when the meta also
  // failed: refuse, retain, leave the entry byte-identical.
  if (entryOnDisk && storedRead.state === TURNS_UNREADABLE) {
    // The record says which of the two files could NOT be read. Both arms share
    // `DISCARD_META_UNREADABLE` ("the stored state could not be read", retained,
    // reversible) because a new reason would have to be mirrored into the
    // retention set and the Python leg for no behavioural gain; the `detail` is
    // what a reader needs, and it is exact in both arms.
    const what = unusablePrior
      ? `${priorDesc} — and that turn log could not be read either`
      : `the stored turn log could not be read (its meta ${basename(metaPath)} could)`;
    discards.push(
      recordRefusal(
        dir,
        {
          session_id: snapshot.sessionId,
          capture_key: captureKey(snapshot.sessionId, snapshot.turns, destination),
          reason: DISCARD_META_UNREADABLE,
          retained: true,
          detail:
            `${what}, so this snapshot was REFUSED and the entry left` +
            " byte-identical: nothing can be concluded about what is on disk," +
            " and a resync would hide a conversation that some other uid may" +
            " still be able to deliver",
        },
        {
          stamp: unusablePrior
            ? `unusable-meta:${snapshot.sessionId}`
            : `unreadable-turns:${snapshot.sessionId}`,
        },
      ),
    );
    return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
  }

  // The stored turn count this write would QUARANTINE if it is admitted —
  // resolved before the guards and APPLIED after them (#14347 review F3).
  let divergentTurns = 0;
  let divergentBytes = 0;
  // ⛔ NOTHING ABOUT THE DISPOSITION IS RECORDED YET (#14347 review, cycle 3,
  // finding 2). The admission guard ~230 lines below can still REFUSE this
  // write, and a record emitted here asserted what the write DID — "the write
  // APPENDED N new turn(s)" — for a write that was refused and never happened.
  // The disposition is CARRIED and recorded on the admitted path, once the write
  // it describes has actually happened. Mirrors `capture_spool.write_spool_entry`.
  let unusableDisposition: "append" | "fresh" | undefined;
  let appendedTurns = 0;
  if (unusablePrior) {
    // ⛔ THE WRITE PATH MUST NOT OVERWRITE WHAT IT COULD NOT USE AS A PRIOR
    // (#12487). Measured on the Python twin (the same code): `written: true` with
    // no record, the log fell from 6 lines to 1, and
    // `filed_key`/`attempts`/`next_attempt_at_ms` were wiped — because `stored`
    // was assumed empty, so `extendsStored` was false and the log was REWRITTEN
    // from the snapshot alone.
    //
    // THREE DISPOSITIONS, decided by what is actually knowable:
    //  1. THE LOG CANNOT BE READ EITHER — nothing about this entry is known, and
    //     a resync would MOVE a conversation no surface could then deliver.
    //     REFUSE; the state is reversible (fix the access) and the entry is left
    //     byte-identical. This is #12487's own case.
    //  2. THE SNAPSHOT EXTENDS THE STORED LOG — an append adds only turns that
    //     were not on disk, so it cannot destroy anything. ADMIT it and write the
    //     meta fresh (repairing the entry). The retry/filing state is the one
    //     thing that cannot be carried (it lived in the unreadable meta); the
    //     server's capture key makes the resulting re-POST idempotent, and the
    //     alternative — never spooling this live session again — turns one
    //     corrupt byte into an ongoing silent loss.
    //  3. THE SNAPSHOT DIVERGES — RESYNC by QUARANTINING the stored log (its
    //     bytes are PRESERVED for forensics and still counted by the byte
    //     ceiling) and writing the fresh snapshot. Never an overwrite.
    //
    // The record is stamped by SESSION, not by `entries/` state: an admitted
    // append rewrites the meta, which moves the directory mtime on every turn, so
    // a per-state stamp would re-record per turn forever (#4714's amplification
    // class).
    // (disposition 1 — the log cannot be read either — is enforced ABOVE,
    // outside this arm: the log axis is an axis, not a sub-case of the meta one.
    // See `if (entryOnDisk && storedRead.state === TURNS_UNREADABLE)`.)
    if (extendsLog) {
      unusableDisposition = "append";
      appendedTurns = snapshot.turns.length - stored.length;
    } else {
      // ⛔ NOTHING IS MOVED YET (#14347 review F3). The guards BELOW can still
      // REFUSE this write, and a refusal must leave the entry byte-identical.
      // Quarantining here renamed the stored log BEFORE the decision, so a
      // REFUSED write had already moved the only addressable copy of the
      // transcript its own refusal text promised was "kept". The disarm and the
      // record are deferred to the admitted path; refusing is not a no-op, it
      // is a mutation. Mirrors `capture_spool.write_spool_entry`.
      divergentTurns = stored.length;
      // ⛔ THE GATE IS "THE LOG HAS BYTES", NOT "THE LOG PARSED TO TURNS"
      // (#14347 review, cycle 2, finding 1). `stored` is the PARSED list, so a log
      // that HAS bytes but parses to ZERO turns — a torn first append, a foreign
      // format — left `divergentTurns == 0`, skipped the quarantine entirely and
      // was OVERWRITTEN by the full-snapshot write: `written: true`, no record, no
      // `.orphan`. That is #12487's own signature, reintroduced by gating a BYTE
      // decision on a PARSE result. Mirrors `capture_spool.write_spool_entry`.
      divergentBytes = fileSize(logPath);
      stored = [];
      extendsLog = false;
      if (divergentBytes === 0) {
        // ⛔ THE FOURTH STATE — and it is NOT disposition 3 (#14347 review,
        // cycle 11, finding 2). The meta is unusable and there is NO stored turn
        // log at all, so nothing diverges and nothing can be quarantined: the
        // `divergentBytes > 0` quarantine below is skipped, `quarantineNote`
        // stays undefined, and the write proceeded with NO record — while both
        // sibling arms RECORD that the entry's retry/filing state could not be
        // carried ("it lived in the unreadable meta"). Measured on the Python
        // twin: `written: true, discards: []` and the meta's `filed_key` gone.
        // No transcript bytes are at risk here (there are none), so the write is
        // right and the SILENCE is the defect — #4714's amplification class.
        // Mirrors `capture_spool.write_spool_entry`.
        unusableDisposition = "fresh";
      }
    }
  }

  // ⛔ THE STORED LOG BYTES THIS NON-EXTENDING WRITE CANNOT USE (#14359 /
  // #14374). On the UNUSABLE-meta arm that is `divergentBytes` above. On a
  // READABLE meta a log that holds bytes the parse could not use (zero turns)
  // or that ends torn (no complete-record boundary) is the same class: those
  // bytes are linked aside as an orphan before the rewrite, never silently
  // replaced. A DELIBERATE rewrite of a complete, parsed log (a MAX_TURNS
  // window shift, a branch, a compaction) is NOT this class and keeps no
  // orphan — copying a whole log per turn would spend the byte ceiling on
  // litter. Mirrors `capture_spool.write_spool_entry`.
  if (
    !unusablePrior &&
    !extendsLog &&
    divergentBytes === 0 &&
    turnLogHasContent(dir, snapshot.sessionId) &&
    (stored.length === 0 || !logHasCompleteRecords(logPath))
  ) {
    divergentBytes = fileSize(logPath);
    divergentTurns = stored.length;
    stored = [];
    extendsLog = false;
  }

  // The ledger may not lie in EITHER direction: the arm that produced the
  // quarantine describes it accurately (#14374).
  const quarantineArm = unusablePrior ? "unusable-meta" : "readable-meta-unusable-bytes";
  const quarantineDesc = unusablePrior
    ? priorDesc
    : `the stored meta (${basename(metaPath)}) is readable but its turn log holds` +
      " bytes this write cannot use";

  const logText = extendsLog
    ? snapshot.turns.slice(stored.length).map(serialiseTurn).join("")
    : snapshot.turns.map(serialiseTurn).join("");
  const appendedBytes = Buffer.byteLength(logText, "utf8");

  const now = new Date().toISOString();
  const meta: SpoolMeta = {
    version: 1,
    session_id: snapshot.sessionId,
    harness: HARNESS,
    source: snapshot.source,
    transcript_path: snapshot.transcriptPath || prior?.transcript_path,
    machine_id: snapshot.machineId,
    ...(snapshot.model ? { model: snapshot.model } : {}),
    ...(lane ? { capture_lane: lane } : {}),
    ...(clientCapturedAt !== undefined
      ? { client_captured_at: clientCapturedAt }
      : {}),
    ...(clientCapturedAt !== undefined && clientCapturedAtSource
      ? { client_captured_at_source: clientCapturedAtSource }
      : {}),
    ...(destination
      ? {
          destination: { ...destination },
          endpoint: destination.endpoint,
          org_id: destination.org_id ?? null,
          graph_id: destination.graph_id ?? null,
        }
      : {}),
    ...(frozenFp ? { credential_fingerprint: frozenFp } : {}),
    created_at: prior?.created_at ?? now,
    updated_at: now,
    turns_count: snapshot.turns.length,
    content_digest: contentDigest(snapshot.turns),
    capture_key: newCaptureKey,
    // The backoff belongs to the ENTRY, not to one snapshot. A session that
    // keeps growing writes a new meta on EVERY turn; resetting these here
    // re-armed the retry window each time, so a deferred 402 was re-POSTed at
    // turn cadence with no backoff at all (#4714) — the "capped cadence" this
    // module promises held only for a STATIC entry. A new turn is not a new
    // upload attempt, so carry them forward. The filing path resets them
    // (attempts=0) and a genuinely fresh entry starts at zero.
    attempts: clampAttempts(prior?.attempts),
    next_attempt_at_ms: carriedWindow(prior?.next_attempt_at_ms),
    // #12379: the "extraction outcome was never recorded" marker is CARRIED by
    // a snapshot, not rebuilt — the turn path cannot decide it either way. The
    // STAMP decision runs on this leg's REFUSAL path
    // (`refusalOutcomeVerdict`, #12603) and in the two FILING legs: the
    // drain's CAS (`capture_spool._flush_one`) and this leg's own `flushSpool`
    // CAS. The CLEAR decision runs on the same three, each running the SAME
    // predicate pair, pinned equal across the two files: clear on `confirmed` in
    // `{filed, unextracted}` OR on an integer `extracted >= 1`, nothing else.
    // Since #12603 the refusal path clears too, on a turn-matched read whose
    // `_extraction_verdict` is `FILED` or `UNEXTRACTED` — the same detail Python
    // turns into `confirmed`, so the two legs no longer disagree about one shared
    // meta. The PREDICATES are still not byte-identical, and the one narrowing is
    // stated where it lives (`refusalOutcomeVerdict`: a detail with NO
    // `extraction` block is `"inconclusive"` here and `UNEXTRACTED` there), which
    // can only leave a marker standing that Python would drop. The health line's
    // historical wording survives exactly the case neither leg can resolve: a
    // later filing that does NOT record the ending — a REPLAY (see
    // `refusalOutcomeVerdict`'s residual note).
    //
    // The carry itself matters because the two legs share this directory: a
    // growing session rewrites the meta on EVERY turn, so a fresh meta literal
    // without it would erase a stamped entry's only durable trace on the next
    // Pi snapshot. A new turn cannot resolve the state (a NULL-outcome session
    // replays rather than re-extracts), so preserving it is the safe answer for
    // the leg that cannot decide.
    ...(prior?.[UNRECORDED_OUTCOME_KEY] === UNRECORDED_OUTCOME_VALUE
      ? { [UNRECORDED_OUTCOME_KEY]: UNRECORDED_OUTCOME_VALUE }
      : {}),
    // A lane UPGRADE also invalidates the filing marker: `filed_key` is
    // content-derived (the lane is not part of it), so an entry already filed
    // lane-less would otherwise keep its marker and be skipped by the drain
    // forever — the lane would never reach the wire. Mirrors the Python
    // writer's `and not lane_upgrade`.
    // The carry must NOT require `storedMatches` outright: the torn-log repair
    // path is exactly where the stored log disagrees with `prior.content_digest`
    // and the snapshot restores the identical turns that were already filed —
    // dropping the marker there re-POSTs a byte-identical, already-filed entry
    // (#3516 §B). A COMPLETE stored log holding different turns is the opposite
    // case (a legacy/foreign log under a stale receipt): there the snapshot is a
    // correction that must be delivered, not marked filed (#16006).
    ...(prior?.filed_key &&
    prior.content_digest === newDigest &&
    (storedMatches || !logHasCompleteRecords(logPath)) &&
    !prior.pending_digest &&
    !laneUpgrade &&
    // #3516 §B: the SAME invalidation for a stamp UPGRADE — the stamp is not
    // part of `filed_key` either, so an entry filed without one would keep its
    // marker and be skipped forever, and the stamp would never reach the wire.
    // Mirrors the Python writer's `and not stamp_upgrade`.
    !stampUpgrade
      ? { filed_key: prior.filed_key, filed_lane: prior.filed_lane,
          filed_stamp: prior.filed_stamp, filed_at: prior.filed_at }
      : {}),
    ...(originSensitive ? { origin_sensitive: true } : {}),
    ...(prior && policyStopMarker(prior) ? { policy_stop: { ...policyStopMarker(prior)! } } : {}),
    ...(prior &&
    prior.rejected_failure &&
    typeof prior.rejected_failure === "object" &&
    !Array.isArray(prior.rejected_failure) &&
    typeof prior.rejected_key === "string" &&
    prior.rejected_key === newCaptureKey
      ? {
          rejected_key: prior.rejected_key,
          rejected_failure: { ...prior.rejected_failure },
        }
      : {}),
  };
  if (prior?.capture_key === newCaptureKey && sameSpoolRoute(prior, meta)) {
    meta.backlog_receipt = prior.backlog_receipt;
    meta.backlog_key = prior.backlog_key;
  }
  syncTerminalFailure(meta);
  const metaText = `${JSON.stringify(meta, null, 2)}\n`;
  // Size the entry as it will exist AFTER this write: the new meta, plus the
  // existing log when appending (or only the new log when rewriting).
  const logBytesAfter = extendsLog
    ? fileSize(logPath) + appendedBytes
    : appendedBytes;
  const entryBytes = Buffer.byteLength(metaText, "utf8") + logBytesAfter;

  // Per-entry bound: an entry that can never be filed (too large to be a legal
  // capture) is RECORDED with a reason rather than written and forgotten — and
  // NEVER unlinked when there is anything on disk to keep (residual 5).
  if (entryBytes > bounds.maxEntryBytes) {
    const detail = `entry is ${entryBytes} bytes > maxEntryBytes=${bounds.maxEntryBytes}`;
    // ⛔ THE BOUND IS ASKED TWICE, ABOUT TWO DIFFERENT THINGS. `entryBytes` is
    // what THIS WRITE would put on disk; what the drain would later POST is what
    // is ALREADY on disk. Marking the entry terminal abandons delivery forever
    // (`flushSpool` skips it, `countPendingEntries` excludes it), so it is only
    // correct when the STORED content is itself over the bound and no attempt
    // could ever file it. When the stored content is under the bound — the
    // reviewer's 1032-byte conversation, destroyed by one oversized turn — the
    // entry is legal and fileable, and all this write needs is to be REFUSED.
    // Mirrors the Python writer's `capture_spool.write_spool_entry`.
    if (entryOnDisk) {
      const onDisk = spoolEntryBytes(dir, snapshot.sessionId);
      if (onDisk > bounds.maxEntryBytes) {
        if (prior === undefined) {
          // On disk and over the bound, but the META cannot be read — so it
          // cannot be marked terminal either (#14347 review F2, consequence 4).
          // This used to fall into the FRESH arm below, recording
          // `retained: false` / `bytes: 0` about an entry that is on disk.
          discards.push(
            recordRefusal(dir, {
              session_id: snapshot.sessionId,
              capture_key: meta.capture_key,
              reason: DISCARD_ENTRY_TOO_LARGE,
              retained: true,
              detail:
                `${detail}, and the content already on disk (${onDisk} bytes) is` +
                ` also over that bound, so this entry can never be filed — and` +
                ` ${priorDesc}, so it cannot be marked terminal either. The` +
                " write is REFUSED and the entry left byte-identical (a retained" +
                " refusal, never a reported loss)",
            }),
          );
          return { written: false, bytes: onDisk, discards };
        }
        // The stored entry can never be filed: RETAINED and marked terminal,
        // exactly like a permanent HTTP refusal (`quarantineEntry`, #7708). This
        // branch used to be the one place that deleted a PREVIOUSLY SPOOLED
        // capture: one oversized turn destroyed a small, perfectly fileable
        // transcript, below every other ceiling. A refusal is a delay the
        // operator can reverse (`--retry-terminal`), an unlink is a loss nobody
        // can.
        const marker = terminalMarker(prior);
        if (marker !== undefined && marker.reason === DISCARD_ENTRY_TOO_LARGE) {
          // Already recorded + terminal for THIS reason: a growing session
          // re-snapshots on every turn, and a transcript that cannot shrink below
          // the bound must not append a ledger line per turn.
          return { written: false, bytes: onDisk, discards };
        }
        discards.push(quarantineEntry(dir, prior, DISCARD_ENTRY_TOO_LARGE, detail, Date.now()));
        return { written: false, bytes: onDisk, discards };
      }
      // The stored content is UNDER the bound and perfectly fileable; it is THIS
      // WRITE that would cross it. Refuse the growth and leave the entry exactly
      // as it was — filable, counted, and delivered by the next drain. Marking
      // it terminal here was a silent abandonment: a legal capture on disk, never
      // filed, never counted, never reported.
      discards.push(
        recordRefusal(dir, {
          session_id: snapshot.sessionId,
          capture_key: meta.capture_key,
          reason: DISCARD_ENTRY_GROWTH_REFUSED,
          retained: true,
          detail:
            `this GROWTH (${entryBytes} bytes) would take the entry past` +
            ` maxEntryBytes=${bounds.maxEntryBytes}, but the content already on` +
            ` disk (${onDisk} bytes) is under that bound — the write is REFUSED` +
            " and the stored entry is left untouched and fileable (a refused" +
            " growth is a delay, not a loss)",
        }),
      );
      return { written: false, bytes: onDisk, discards };
    }
    // A FRESH snapshot that is oversized was never on disk — there is nothing to
    // retain, so the record alone is the whole story. `retained: false` says so ON
    // THE RECORD: this reason's other arm retains everything, and the reason alone
    // cannot tell the two apart. It is NOT de-duped: nothing was written for this
    // session, so it has no entry to carry a marker (same as the Python leg).
    discards.push(
      recordDiscard(dir, {
        session_id: snapshot.sessionId,
        capture_key: meta.capture_key,
        reason: DISCARD_ENTRY_TOO_LARGE,
        retained: false,
        detail,
      }),
    );
    return { written: false, bytes: 0, discards };
  }

  // ⛔ ADMISSION CONTROL — never eviction — when the spool is full of work that
  // has never been delivered (capture-loss). Refuse the write, loudly and in the
  // ledger, and KEEP the backlog: its turn logs are the only copy the spool
  // holds, while the conversation this write could not admit is still in the
  // harness's own session log. A cap that deletes undelivered work to admit new
  // work destroys exactly what the queue exists to deliver.
  //
  // The question is asked about the spool as it will EXIST AFTER this write
  // (`entryBytes`, and `replacesSessionId` for a GROWTH) — not about the spool as
  // it is now. Asking about the present left the ceilings unenforceable in both
  // directions: a new entry could cross the byte ceiling on its own, and an
  // EXISTING entry could grow past it with no eviction path at all (measured
  // 3.07x the byte ceiling with an empty ledger — capture-loss residual 6).
  const replacesSessionId: string | undefined = entryOnDisk
    ? snapshot.sessionId
    : undefined;
  if (
    admissionSaturated(dir, bounds, {
      projectedBytes: entryBytes,
      // #14347 review F2: an entry that occupies disk is a REPLACEMENT, whether
      // or not its meta was readable. `undefined` here counted the entry twice
      // and inflated the count term by one for a write that adds no entry.
      replacesSessionId,
      // …and a REPLACEMENT adds no COUNT either — the count term now CARRIES
      // the classes that used to be invisible to it (#14347 review, cycle 5,
      // finding 1). The cycle-2 F4 operand was `prior === undefined`, written
      // when `saturatedForMetas` counted `metas.length` alone: back then an
      // entry whose meta could not be read was in NEITHER that list NOR
      // anything else, so it had to be added by hand. `parsedCount` became
      // `metas.length + unreadableCount` in the same commit, so the same entry
      // is now counted by BOTH operands and the write path over-counts by one:
      // a spool holding one readable plus one read-refused entry at
      // `maxEntries: 2` reported `draining` and refused the refused entry's own
      // growth — permanently, because the refusal stamp replays and the
      // projection only grows.
      //
      // The correct question is the POST-WRITE entry count, and it is the same
      // question whether or not the meta was readable: an entry already on disk
      // is already in one of the counted classes, so it adds 0; only a session
      // that is not there at all adds 1.
      addsEntry: !entryOnDisk,
      // The bytes this write is about to quarantine are in neither
      // `entryBytes` nor the replaced entry's size (#14347 review, cycle 2,
      // finding 3), so without this an admitted resync could land the spool over
      // the ceiling and the `pruneSpool` on the SAME call would evict the orphan
      // it had just promised to keep.
      pendingOrphanBytes: divergentBytes,
      sessionId: snapshot.sessionId,
    })
  ) {
    discards.push(
      recordRefusal(
        dir,
        {
          session_id: snapshot.sessionId,
          capture_key: meta.capture_key,
          reason: DISCARD_SPOOL_SATURATED,
          retained: true,
          detail:
            `spool is at its ceiling (maxEntries=${bounds.maxEntries},` +
            ` maxTotalBytes=${bounds.maxTotalBytes}) with NOTHING evictable —` +
            ` this ${entryOnDisk ? "session GROWTH" : "NEW session"} was REFUSED rather` +
            " than evicting an UNDELIVERED entry; the turns the spool already" +
            " holds are kept, and any newer turn is still in the harness session log",
        },
        // The verdict's inputs, so the NEXT turn of a refused session can be
        // answered from this stamp instead of re-parsing every meta.
        {
          bounds,
          projectedBytes: entryBytes,
          replacesSessionId,
        },
      ),
    );
    return {
      written: false,
      bytes: entryOnDisk ? spoolEntryBytes(dir, snapshot.sessionId) : 0,
      discards,
    };
  }

  let quarantineNote: string | undefined;
  let orphanedLog: string | undefined;
  if (divergentBytes > 0) {
    // ⛔ THE LOG IS NEVER ABSENT (#14374). Link the old bytes into a fresh
    // orphan slot FIRST — the log KEEPS its name and its bytes — and let the
    // rewrite below land with ONE atomic `renameSync(tmp, log)`. There is no
    // window where the entry is (meta, no turn log), which every drain reads as
    // "provably empty" and unlinks.
    //
    // ⛔ THE LINK HAPPENS HERE, ON THE ADMITTED PATH ONLY (#14347 F3): the
    // admission guard above can still REFUSE this write, and a refusal must
    // leave the entry byte-identical.
    orphanedLog = linkLogOrphan(logPath);
    if (orphanedLog === undefined) {
      discards.push(
        recordRefusal(
          dir,
          {
            session_id: snapshot.sessionId,
            capture_key: meta.capture_key,
            reason: DISCARD_META_UNREADABLE,
            retained: true,
            detail:
              `${quarantineDesc}, and its stored turn log could not be linked aside` +
              ` (${divergentTurns} parsed turn(s) still at ${basename(logPath)}) —` +
              " so this snapshot was REFUSED and the entry left byte-identical:" +
              " writing it would overwrite the very turns this path exists to" +
              " preserve",
          },
          { stamp: `${quarantineArm}-unlinkable:${snapshot.sessionId}` },
        ),
      );
      return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
    }
    deps.afterLinkLogOrphan?.(orphanedLog, logPath);
    // ⛔ THE RECORD IS CARRIED, NOT EMITTED (#14347 review, cycle 3, finding 2):
    // it says the entry WAS rewritten, and the write below can still fail — a
    // write failure must not leave that claim on the ledger. It is emitted after
    // the write, under its OWN stamp, because this disposition and the append one
    // are two different EVENTS about one session and the shared stamp suppressed
    // the second (a session that appends on turn N and diverges later had its
    // quarantine record swallowed, leaving the earlier "APPENDED … and
    // overwrote nothing" as the ledger's account of turns that had left the
    // queue). The stored log is described by BOTH its bytes and its parsed
    // turns: the gate is the bytes, so a byte-bearing/zero-parse log must not
    // report "the stored 0 turn(s) were quarantined" about 22 bytes.
    // ⛔ THE NOTE MAY NOT LIE IN EITHER DIRECTION (#14374). Only the
    // unreadable-meta arm loses the retry/filing state (it lived in the
    // unreadable meta); a READABLE meta is carried forward by the meta write
    // above, so the note must not claim otherwise.
    quarantineNote = unusablePrior
      ? `this snapshot diverges from the stored log, so the stored turn log` +
        ` (${divergentBytes} byte(s), ${divergentTurns} parsed turn(s)) was QUARANTINED to` +
        ` ${basename(orphanedLog)}` +
        " — preserved on disk for forensics and still counted against the byte" +
        " ceiling — and the entry was rewritten from this snapshot; the" +
        " retry/filing state could not be carried forward"
      : `the stored turn log (${divergentBytes} byte(s), ${divergentTurns} parsed turn(s))` +
        ` could not be used by this write, so it was QUARANTINED to ${basename(orphanedLog)}` +
        " — preserved on disk for forensics and still counted against the byte" +
        " ceiling — and the entry was rewritten from this snapshot; the readable" +
        " meta's retry state (attempts/backoff) was carried forward — the filing" +
        " marker was not (content diverged)";
  }

  // #16006: Phase 1 crash-safe invalidation for EVERY non-append replacement
  // of a readable on-disk entry. It runs AFTER the orphan-link refusal above
  // (a refusal must leave the entry byte-identical) and BEFORE the log
  // replace, so a metadata write failure leaves the stored turns untouched
  // and a post-log crash exposes no stale filed_key.
  //
  // #16627 review P2: the pending marker is written for a PLAIN, UNFILED
  // replacement too (branch/compaction/window shift), not only filed /
  // origin-sensitive / already-pending ones. Without it a crash between the
  // log replace and the meta write leaves meta at the old digest while the
  // log holds the new turns — `matchesSavedTurns` then retains the entry on
  // every drain and the capture is never delivered. The marker is the WAL
  // intent record: written BEFORE the log moves, so the drain accepts exactly
  // the digest this writer authorised. The standing 409 marker is carried
  // into the pending meta too (see below), so a replacement never drops a
  // parked policy stop.
  if (!extendsLog && entryOnDisk && prior !== undefined) {
    const pendingMeta: SpoolMeta = {
      ...prior,
      pending_digest: newDigest,
      ...(originSensitive ? { origin_sensitive: true } : {}),
    };
    // Preserve the standing 409 marker across the Phase-1 replacement —
    // including the legacy shape stored ONLY in terminal_failure, which the
    // delete below would otherwise drop before syncTerminalFailure can upgrade
    // it (#16627 review P2).
    const priorPolicy = policyStopMarker(prior);
    if (priorPolicy !== undefined) {
      pendingMeta.policy_stop = { ...priorPolicy };
    }
    delete pendingMeta.filed_key;
    delete pendingMeta.filed_lane;
    delete pendingMeta.filed_stamp;
    delete pendingMeta.filed_at;
    if (
      newDigest !== prior.content_digest ||
      newCaptureKey !== prior.capture_key
    ) {
      delete pendingMeta.rejected_key;
      delete pendingMeta.rejected_failure;
      delete pendingMeta.terminal_failure;
      syncTerminalFailure(pendingMeta);
    }
    try {
      atomicWrite(metaPath, `${JSON.stringify(pendingMeta, null, 2)}\n`);
    } catch (err) {
      const phase1OrphanNote = failedWriteOrphanNote(
        orphanedLog,
        logPath,
        divergentBytes,
      );
      const errText = err instanceof Error ? err.message : String(err);
      discards.push(
        recordDiscard(dir, {
          session_id: snapshot.sessionId,
          capture_key: meta.capture_key,
          reason: DISCARD_WRITE_FAILED,
          detail:
            phase1OrphanNote === undefined ? errText : `${errText}; ${phase1OrphanNote}`,
        }),
      );
      return { written: false, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
    }
  }

  try {
    if (extendsLog) {
      // fsync the append: this is the path holding the MOST RECENT turns, and a
      // power loss (not just a process kill) must not drop them.
      const fd = openSync(logPath, "a", 0o600);
      try {
        appendFileSync(fd, logText, { encoding: "utf8" });
        fsyncSync(fd);
      } finally {
        closeSync(fd);
      }
    } else {
      // ONE atomic rename: the log never loses its name (#14374).
      atomicWrite(logPath, logText);
    }
    atomicWrite(metaPath, metaText);
    sweepStaleTempFiles(dir);
  } catch (err) {
    // ⛔ THE FAILURE RECORD DESCRIBES WHAT ACTUALLY REMAINS ON DISK (#14374):
    // reusing the success note would claim the orphan is preserved even after
    // the cleanup just below unlinked it.
    const orphanNote = failedWriteOrphanNote(
      orphanedLog,
      logPath,
      divergentBytes,
    );
    // A filesystem failure (full disk, read-only home) is a LOSS — record it
    // with a reason rather than returning an empty discard list (the silent
    // drop this issue exists to remove). When the link already ran its bytes'
    // disposition is stated in the ledger too.
    const errText = err instanceof Error ? err.message : String(err);
    discards.push(
      recordDiscard(dir, {
        session_id: snapshot.sessionId,
        capture_key: meta.capture_key,
        reason: DISCARD_WRITE_FAILED,
        detail: orphanNote === undefined ? errText : `${errText}; ${orphanNote}`,
      }),
    );
    return { written: false, bytes: 0, discards };
  }

  // ⛔ THE DISPOSITION RECORD IS EMITTED HERE — AFTER THE WRITE IT DESCRIBES
  // (#14347 review, cycle 3, finding 2). Emitted above the admission guard, a
  // saturated spool returned `[<"the write APPENDED N new turn(s)">,
  // <spool_saturated refusal>]` for a write that never happened; emitted before
  // `atomicWrite`, a failed write left "the entry was rewritten" standing. Each
  // disposition carries its OWN stamp: they share `(session_id, reason)`, and the
  // dedupe key is that pair plus the stamp, so one stamp made the second
  // disposition's record a suppressed repeat of the first. Mirrors
  // `capture_spool.write_spool_entry`.
  if (unusableDisposition === "append") {
    discards.push(
      recordRefusal(
        dir,
        {
          session_id: snapshot.sessionId,
          capture_key: meta.capture_key,
          reason: DISCARD_META_UNREADABLE,
          retained: true,
          detail:
            `${priorDesc}; the write APPENDED ${appendedTurns} new turn(s)` +
            " and overwrote nothing; the entry's retry/filing state could not be" +
            " carried forward (it lived in the unreadable meta), so the entry may" +
            " re-POST once",
        },
        { stamp: `unusable-meta-append:${snapshot.sessionId}` },
      ),
    );
  } else if (unusableDisposition === "fresh") {
    discards.push(
      recordRefusal(
        dir,
        {
          session_id: snapshot.sessionId,
          capture_key: meta.capture_key,
          reason: DISCARD_META_UNREADABLE,
          retained: true,
          detail:
            `${priorDesc}; the entry had NO stored turn log, so there was` +
            " nothing to append to or quarantine; the meta was rewritten from the" +
            " snapshot and the entry's retry/filing state could not be carried" +
            " forward (it lived in the unreadable meta), so the entry may re-POST" +
            " once",
        },
        { stamp: `unusable-meta-fresh:${snapshot.sessionId}` },
      ),
    );
  } else if (quarantineNote !== undefined) {
    discards.push(
      recordRefusal(
        dir,
        {
          session_id: snapshot.sessionId,
          capture_key: meta.capture_key,
          reason: DISCARD_META_UNREADABLE,
          retained: true,
          detail: `${quarantineDesc}; ${quarantineNote}`,
        },
        { stamp: `${quarantineArm}-diverge:${snapshot.sessionId}` },
      ),
    );
  }

  // Post-write prune: keep the spool inside BOTH ceilings, oldest first. Never
  // evict the entry just written. Each eviction is recorded.
  discards.push(...pruneSpool(dir, snapshot.sessionId, bounds, orphanedLog));
  return { written: true, bytes: spoolEntryBytes(dir, snapshot.sessionId), discards };
}

function fileSize(path: string): number {
  try {
    return statSync(path).size;
  } catch {
    return 0;
  }
}

function compareAge(a: SpoolMeta, b: SpoolMeta): number {
  // Deterministic oldest-first. `updated_at` alone ties for entries written in
  // the same clock tick, which made eviction depend on directory order;
  // `session_id` is the final, stable tiebreak.
  for (const key of ["updated_at", "created_at", "session_id"] as const) {
    const av = String(a[key] ?? "");
    const bv = String(b[key] ?? "");
    if (av < bv) return -1;
    if (av > bv) return 1;
  }
  return 0;
}

/**
 * Enforce the spool's COUNT and BYTE ceilings, evicting the SAFEST loss first.
 * Excludes `keepSessionId` (the entry just written) so a write can never evict
 * itself. Returns one DiscardRecord per eviction, with the ceiling named and
 * the CLASS of loss recorded.
 *
 * #6388: the spool is a DELIVERY QUEUE, not an age-ordered cache, so the two
 * classes are ranked BEFORE age — a **filed** entry's content is already on the
 * wire (and Pi's own session log still holds it locally), while an **unfiled**
 * entry is the only copy of a conversation the user never got into the graph.
 * Age alone inverts that priority whenever a MIXED spool holds a backlog older
 * than its successes, which is the shape any partial drain leaves behind: a
 * drain that files the newer sessions while older ones stay deferred (saturated
 * backoff; a keyless window whose entries are only retried once a key appears)
 * appends the successes ABOVE the backlog, and the cap then reaps the backlog it
 * exists to deliver. Within a class the order is UNCHANGED (oldest first).
 * WHEN EVERY CANDIDATE IS UNDELIVERED THE CAP REAPS NOTHING (capture-loss,
 * 2026-11-01): an undelivered entry is the only copy of a conversation that
 * never reached the graph, and evicting it UNLINKS it. The spool is SATURATED
 * instead (`spoolSaturated`), which refuses NEW work and records
 * `spool_saturated` — bounded disk without destroying the backlog. Mirrors
 * `capture_spool.py::prune_spool` (the two legs share one directory).
 *
 * A quarantined turn log (`quarantineLog`) has no meta, so it is absent from the
 * meta scan and from `spoolEntryBytes`: its bytes are counted HERE and it is
 * evicted (oldest first, by mtime) AFTER the filed-entry pass and before any
 * UNFILED live entry. Without this, the byte ceiling stopped applying the moment
 * a meta was quarantined and the spool could grow past it without bound (#8531
 * review). A quarantined log goes LAST of the evictable classes, not first: a
 * FILED entry's content is already on the wire, so reclaiming it is a CERTAIN
 * zero-cost choice, while an orphan's delivered-ness is unknowable
 * (`quarantineLog` removes the corrupt meta, which was the only copy of
 * `filed_key`) — the certain option must be spent before the possible loss. The
 * eviction is still a real loss, and its record names that class in the same
 * `loss` vocabulary the live entries use (#6388).
 */
export function pruneSpool(
  dir: string,
  keepSessionId: string | undefined,
  bounds: SpoolBounds = DEFAULT_BOUNDS,
  keepOrphan?: string,
): DiscardRecord[] {
  const discards: DiscardRecord[] = [];
  const { metas, unreadable } = listSpoolEntries(dir);
  const orphans = orphanPaths(dir);
  // The orphan THIS WRITE just linked (`keepOrphan`, by exact path) is kept:
  // the prune on the same call must not reap the bytes it just preserved
  // (#14374). Every OLDER orphan stays evictable — including another orphan of
  // the same session — so a session can clear its own old orphans on its next
  // write and the health line (which credits every existing orphan) agrees with
  // the writer (#14374 review P2).
  const evictableOrphans = orphans.filter((path) => keepOrphan === undefined || path !== keepOrphan);
  const ranked = metas
    .filter((m) => m.session_id !== keepSessionId)
    .map((m) => ({ meta: m, bytes: spoolEntryBytes(dir, m.session_id) }))
    .sort((a, b) => {
      // #6388: the SAFE loss goes first — `entryFiled` is the SAME predicate the
      // drain's skip clause uses, so "already on the wire" here means exactly
      // what it means there. Within a class, oldest first (unchanged).
      const aFiled = entryFiled(a.meta) ? 0 : 1;
      const bFiled = entryFiled(b.meta) ? 0 : 1;
      if (aFiled !== bFiled) return aFiled - bFiled;
      return compareAge(a.meta, b.meta);
    });

  // #14347 review, cycle 6, finding 2: this scan REPAIRS, so a CORRUPT meta is
  // already unlinked and its log already renamed to `.orphan` by the time we get
  // here — that stem is in `unreadable` but is NO LONGER AN ENTRY. Counting it
  // made prune evict one filed entry per corrupt meta for a count overage that
  // ceased to exist inside the same call. Its bytes are already correct
  // (`unreadableEntryBytes` reads 0 for it) and its log is credited as an orphan;
  // only the COUNT was stale. A stem that still has its meta OR its live turn log
  // is still an entry.
  // A stem that still has its meta OR its live turn log is still an entry —
  // one definition, shared with `spoolSaturated` (`liveUnreadableStems`).
  let count = metas.length + liveUnreadableStems(dir, unreadable).length;
  let total =
    metas.reduce((sum, m) => sum + spoolEntryBytes(dir, m.session_id), 0) +
    // #12483: the retained-unreadable class is on disk and can never be evicted
    // (see `unreadableEntryBytes`), so it counts here too — otherwise the
    // eviction loop spends the filed class trying to reach a ceiling it cannot.
    unreadableEntryBytes(dir, unreadable) +
    orphans.reduce((sum, path) => sum + fileSize(path), 0);
  // ⛔ THE COUNT TERM MUST NAME THE SAME POPULATION AS THE PREDICATE THAT SET
  // THE CEILING (#14347 review, cycle 5, finding 2). `saturatedForMetas` counts
  // `metas.length + unreadableCount`; `count` here was `metas.length` alone, so
  // with K retained-unreadable/stray entries the spool settled at
  // `maxEntries + K` — every admitted write spent one filed entry and the
  // predicate's own ceiling was never reached. Measured on the Python twin:
  // 3 filed + 1 chmod-000 entry at `maxEntries: 3` → `pruneSpool` returned `[]`,
  // the predicate said not-saturated, and the write was admitted with
  // `spool_count_exceeded` while the post-write count was STILL 4. The
  // unreadable class is not evictable (the loop only ever spends filed
  // entries), so it belongs in the ceiling test and never in the decrement.
  const orphanBytes = evictableOrphans.reduce((sum, path) => sum + fileSize(path), 0);
  const evictableBytes =
    ranked.reduce((sum, r) => sum + (entryFiled(r.meta) ? r.bytes : 0), 0) + orphanBytes;
  // ⛔ DO NOT SPEND THE FILED CLASS FOR ROOM THAT CAN NEVER BE MADE (#12483).
  // The PERMANENT classes — an undelivered entry (never evicted) and a
  // retained-unreadable one (no meta to rank) — cannot shrink, so if their bytes
  // ALONE carry the spool over `maxTotalBytes`, evicting filed entries and
  // orphans cannot bring it back under and destroying them buys nothing. The
  // floor is constant while this loop runs (each eviction subtracts the same
  // bytes it removes from the evictable pool), so one check up front is the whole
  // test. The COUNT axis is deliberately not folded in: a count overage IS
  // relievable by a filed entry even when the byte ceiling is not.
  //
  // ⛔ THE LOOP BELOW HONOURS THE SAME FLOOR (#14347 review, cycle 3, finding
  // 1). Without it, a spool breaching BOTH ceilings evicted EVERY filed entry to
  // relieve one count slot (measured on the Python twin: 5 filed 100-byte
  // entries + one 2,000-byte undelivered entry at maxEntries=3,
  // maxTotalBytes=1000 lost all 5) and was still over the byte ceiling
  // afterwards — the same #10175 violation this floor exists to prevent.
  const bytesReachable =
    total > bounds.maxTotalBytes && total - evictableBytes <= bounds.maxTotalBytes;
  if (count <= bounds.maxEntries && !bytesReachable) return discards;
  // The quarantined-log pass runs AFTER the filed-entry pass below, never before
  // it: a FILED entry is a CERTAIN zero-cost reclaim (its content is on the
  // wire), while an orphan's delivered-ness is unknowable — so the certain
  // option is spent FIRST. An orphan is, however, still preferable to an
  // UNFILED live entry: it is unreachable to every surface (a corrupt meta moved
  // it aside, so no drain can file it and no reader can list it), while an
  // unfiled entry still has a surface that can deliver it — and an unfiled entry
  // is never evicted at all (capture-loss). The record names the class in the
  // same `loss` vocabulary the live entries use (#6388).
  for (const { meta, bytes } of ranked.filter(({ meta: m }) => entryFiled(m))) {
    // #14347 review, cycle 3, finding 1: `bytesReachable` false means no eviction
    // can bring the byte term under the ceiling (the permanent classes alone are
    // over it), so a loop still testing `total <= maxTotalBytes` never stops on
    // that axis and spends the whole filed class for a count overage that needed
    // one eviction.
    if (count <= bounds.maxEntries && (total <= bounds.maxTotalBytes || !bytesReachable)) break;
    const reason =
      total > bounds.maxTotalBytes ? DISCARD_BYTES_EXCEEDED : DISCARD_COUNT_EXCEEDED;
    // #6388: name the CLASS of loss. The discard line is the only surface a cap
    // eviction has, and "spool has 1001 entries" alone read (fairly, from that
    // text) as "something was dropped", with no way to tell the safe eviction
    // from the irreversible one.
    // Unreachable-by-construction second arm kept out: the candidate set above is
    // `ranked.filter(entryFiled)`, so ONLY a filed entry can reach this line.
    const loss = "; evicted an already filed entry (its content is on the wire)";
    const detail =
      reason === DISCARD_BYTES_EXCEEDED
        ? `spool is ${total} bytes > maxTotalBytes=${bounds.maxTotalBytes}${loss}`
        : `spool has ${count} entries > maxEntries=${bounds.maxEntries}${loss}`;
    discards.push(discardEntry(dir, meta, reason, detail));
    count -= 1;
    total -= bytes;
  }
  for (const orphan of evictableOrphans) {
    if (total <= bounds.maxTotalBytes || !bytesReachable) break;
    const size = fileSize(orphan);
    discards.push(
      recordDiscard(dir, {
        session_id: `orphan:${basename(orphan)}`,
        reason: DISCARD_BYTES_EXCEEDED,
        detail:
          `spool is ${total} bytes > maxTotalBytes=${bounds.maxTotalBytes}` +
          "; evicted a quarantined log (UNREACHABLE: its meta is gone, so" +
          " whether it was ever filed is unknown)",
      }),
    );
    try {
      unlinkSync(orphan);
    } catch {
      // already gone
    }
    total -= size;
  }
  // ⛔ ONLY a FILED entry is evictable (capture-loss). Its content is already on
  // the wire, so dropping it costs nothing a reader cannot re-fetch; an
  // UNDELIVERED entry is the only copy of a conversation that never reached the
  // graph, and `discardEntry` UNLINKS it. The cap therefore stops here and the
  // spool reports SATURATED instead (`spoolSaturated`), which refuses NEW work
  // rather than destroying old work. Filed-first was already the #6388 ranking;
  // this makes it the whole candidate set.
  return discards;
}

/** The unreadable stems that are STILL ENTRIES after the scan that found them.
 *
 * `listSpoolEntries(repair: true)` unlinks a corrupt meta and renames its turn log
 * to `.orphan` INSIDE the scan, yet still reports the stem. A COUNT taken from
 * that list therefore counts an entry the same call deleted, and the two readers
 * disagreed: `pruneSpool` has excluded those stems since #14347 review cycle 6
 * ("a count overage that ceased to exist inside the same call"), while
 * `spoolSaturated` passed the raw length as `unreadableCount` — so the public
 * predicate answered true for a spool its own repair had just left able to admit
 * a capture, and answered false on the next call (#14347 review, cycle 11,
 * finding 1). Measured on the Python twin at `0bd9cec63fb2`: 2 readable
 * undelivered + 1 corrupt meta at `maxEntries: 3` → `true`, then `false`.
 *
 * One definition, both readers. With `repair: false` nothing is unlinked, so
 * every stem still has its meta and this is a no-op — the health line must keep
 * counting the corrupt entry it can still SEE (it describes the spool it reads).
 */
function liveUnreadableStems(dir: string, stems: string[]): string[] {
  const entriesPath = entriesDir(dir);
  return stems.filter(
    (stem) =>
      existsSync(join(entriesPath, `${stem}.meta.json`)) ||
      existsSync(join(entriesPath, `${stem}.turns.jsonl`)),
  );
}

/**
 * Is the spool at a ceiling with NOTHING evictable?
 *
 * `pruneSpool` may only evict ORPHANS and FILED entries, so a spool whose live
 * entries are all undelivered cannot shrink: it is SATURATED. That state is
 * exactly where a cap silently destroys the product's own data (measured:
 * 80 `spool_count_exceeded` evictions of never-filed sessions on pi-cell-3),
 * so it is a first-class, reported state rather than an eviction trigger.
 *
 * Both ceilings are checked, because either one can bind.
 *
 * ⛔ THE EVICTABLE SET IS `pruneSpool`'s, NOT "filed entries only".
 * `pruneSpool` reaps a quarantined `.orphan` under the byte ceiling, and this
 * predicate folds orphan bytes into `total` — so asking "is anything FILED?"
 * answered a DIFFERENT question than the one the total implies: a spool pushed
 * over its byte ceiling by evictable orphan bytes reported SATURATED, refused the
 * write, and therefore never reached the only call site that prunes (the write it
 * just refused), so the refusal OUTLIVED its own condition and every later
 * capture was refused for a reason prune was entitled to clear. Orphan bytes are
 * therefore CREDITED against the byte test — prune may delete them, so they are
 * room — while a COUNT overage is still only relievable by a filed entry,
 * because prune's orphan pass is byte-gated and never touches the count. A
 * quarantined orphan's delivered-ness is still unknowable (`quarantineLog`
 * removed the meta, the only copy of `filed_key`), which is why it is evicted
 * LAST; it is not a reason to call the spool unshrinkable. Mirrors
 * `capture_spool.spool_saturated`.
 *
 * PROJECTION (capture-loss residual 6): a write path does not ask about the spool
 * as it is, it asks whether the write ITSELF can land — pass its post-write size
 * as `projectedBytes`, and `replacesSessionId` when the write EXTENDS an existing
 * entry rather than adding one. Asking about the PRESENT state only leaves both
 * ceilings unenforceable in the two directions a write can cross them: a NEW
 * entry may be large enough to cross the byte ceiling on its own, and an EXISTING
 * entry may grow past it with no eviction path at all (measured 3.07x the byte
 * ceiling with an empty ledger). With a projection the comparison is `>` (the
 * write must not land OVER a ceiling); without one it stays `>=` (a spool exactly
 * AT a ceiling has no room for even a zero-byte entry). The Python twin
 * (`capture_spool.spool_saturated`) states the same rule.
 */
export function spoolSaturated(
  dir: string,
  bounds: SpoolBounds = DEFAULT_BOUNDS,
  projection: {
    projectedBytes?: number;
    replacesSessionId?: string;
    addsEntry?: boolean;
    pendingOrphanBytes?: number;
  } = {},
  opts: { repair?: boolean } = {},
): boolean {
  // `repair: false` keeps the meta scan from MUTATING the spool (no ledger line,
  // no quarantine, no unlink): the health line must describe the spool it reads
  // (`listSpoolEntries` is the drain's repairing scanner — the same rule
  // `countPendingEntries` follows). The WRITE path calls `admissionSaturated`
  // instead, which answers the two hard cases without scanning and leaves the
  // repair to the `pruneSpool` scan after an admitted write and to `flushSpool`
  // (both scan with repair on). A refused write repairs nothing itself: a refusal
  // is not a change to the spool, and the next drain is the surface that heals it.
  const { metas, unreadable } = listSpoolEntries(dir, opts);
  return saturatedForMetas(
    dir,
    metas,
    bounds,
    projection,
    unreadableEntryBytes(dir, unreadable),
    // The COUNT population is filtered by what the scan left on disk; the BYTES
    // are not, because a stem whose meta is still present must still weigh. Both
    // readers share ONE definition (see `liveUnreadableStems`; #14347 review,
    // cycle 11, finding 1).
    liveUnreadableStems(dir, unreadable).length,
  );
}

/** Is THIS write refused? The write path's entry point to `spoolSaturated`.
 *
 * Same answer, up to two scans cheaper — which matters because this runs
 * synchronously on every `turn_end` against a population this PR raises
 * 1000 -> 20 000 (measured 1.4 s per refused turn at 20 000 entries before these
 * two exits).
 *
 *  1. **The same refusal, again** — a refused session has no `prior`, so it
 *     re-snapshots into the identical spool state every turn. Asked FIRST: it is
 *     one name-only directory listing plus a small read, and on the box this PR
 *     is about it is the answer every turn (`refusedAtCurrentState`).
 *  2. **Nowhere near a ceiling** — one directory listing with no file PARSED
 *     (`cheapSpoolScan`): the common case pays a stat per dirent instead of a
 *     `JSON.parse` per meta.
 *
 * Both exits answer only the two HARD cases (provably still saturated, definitely
 * not saturated). Everything else falls through to the real scan, so neither can
 * invent or outlive a refusal. The Python leg's `_admission_saturated` is the
 * twin and answers identically. */
export function admissionSaturated(
  dir: string,
  bounds: SpoolBounds = DEFAULT_BOUNDS,
  projection: {
    projectedBytes?: number;
    replacesSessionId?: string;
    sessionId?: string;
    addsEntry?: boolean;
    pendingOrphanBytes?: number;
  } = {},
): boolean {
  const { projectedBytes, replacesSessionId, sessionId, addsEntry, pendingOrphanBytes } =
    projection;
  if (
    sessionId !== undefined &&
    refusedAtCurrentState(
      dir,
      sessionId,
      DISCARD_SPOOL_SATURATED,
      bounds,
      projectedBytes,
      replacesSessionId,
    )
  ) {
    return true;
  }
  const cheap = cheapSpoolScan(dir);
  if (cheap !== undefined) {
    const added = addsEntry === false || (addsEntry === undefined && replacesSessionId !== undefined) ? 0 : 1;
    if (
      cheap.names + added <= bounds.maxEntries &&
      cheap.total + (projectedBytes ?? 0) + (pendingOrphanBytes ?? 0) <= bounds.maxTotalBytes
    )
      return false;
  }
  // ⛔ THE PROBE MUST NOT REPAIR (#14347 review, cycle 2, finding 2). This fell
  // through to `spoolSaturated` with `opts` omitted, i.e. `repair` ON — so the
  // write path called the repairing scanner directly, and on a spool near a
  // ceiling a write that was then REFUSED had ALREADY had its meta unlinked and
  // its turn log renamed to `.orphan`, which the next `pruneSpool` evicts. The
  // refusal text said "the turns the spool already holds are kept" about turns
  // the probe had just moved. `spoolSaturated`'s own docstring states the rule
  // this call site broke: "A refused write repairs nothing itself".
  //
  // ⚠️ STATED CONSEQUENCE: with `repair: false` a CORRUPT meta counts as
  // permanent (its orphan-able log is not an orphan yet), so admission is more
  // conservative than the post-repair state. That refusal loses nothing — the
  // entry is intact, the conversation is still in the harness session log, and
  // the DRAIN (`flushSpool`) still repairs and prunes, which unblocks it.
  // Conservative-and-intact beats admitted-and-destroyed.
  return spoolSaturated(
    dir,
    bounds,
    {
      projectedBytes,
      replacesSessionId,
      addsEntry,
      pendingOrphanBytes,
    },
    { repair: false },
  );
}

/** The ceiling arithmetic of `spoolSaturated`, over an ALREADY-READ scan.
 *
 *  Split out so a caller that has just listed the spool does not list it a
 *  second time. `spoolHealthLine` is that caller: it needs the PENDING COUNT
 *  (its own walk of `entries/`) and the SATURATED verdict (this walk), and
 *  paying both parsed every meta twice at a population the cap raise took
 *  1000 → 20 000 — the same double scan the Python leg removed
 *  (`capture_spool._saturated_for_metas`). One scan, both answers; the
 *  arithmetic lives HERE only, so the two legs and the two callers cannot drift.
 */
function saturatedForMetas(
  dir: string,
  metas: SpoolMeta[],
  bounds: SpoolBounds = DEFAULT_BOUNDS,
  projection: {
    projectedBytes?: number;
    replacesSessionId?: string;
    addsEntry?: boolean;
    pendingOrphanBytes?: number;
  } = {},
  unreadableBytes = 0,
  unreadableCount = 0,
): boolean {
  // Bytes `pruneSpool` may reclaim WITHOUT spending an undelivered entry: the
  // orphan class is byte-evictable only (see below). Every orphan that EXISTS
  // is reclaimable credit — the one this write is ABOUT to create is
  // `pendingOrphanBytes`, which is added to the total and NOT to the credit
  // below, and which the write's own prune keeps by exact path. That is the
  // agreement: this predicate never credits bytes the prune refuses (#14374).
  const orphans = orphanPaths(dir);
  const orphanTotalBytes = orphans.reduce((sum, path) => sum + fileSize(path), 0);
  const reclaimableOrphanBytes = orphanTotalBytes;
  let total =
    metas.reduce((sum, m) => sum + spoolEntryBytes(dir, m.session_id), 0) +
    // #12483: a RETAINED-UNREADABLE entry occupies bytes and can never be
    // evicted, so it is added to the total and NOT to the reclaimable credit.
    // Without this the byte ceiling stopped enforcing the moment an entry became
    // unreadable — measured 5,228 bytes in `entries/` against a 1,000-byte
    // ceiling with the predicate answering False.
    unreadableBytes +
    // Bytes a resync is about to quarantine are NOT in the projection (#14347
    // review, cycle 2, finding 3): they become an `.orphan` AFTER the decision,
    // so an admitted resync could land the spool over the byte ceiling and the
    // `pruneSpool` on the SAME call would then evict the orphan it had just
    // promised to keep. They are NOT reclaimable credit either — credit would say
    // "prune may delete them", which is the outcome being avoided.
    (projection.pendingOrphanBytes ?? 0) +
    // Every orphan counts toward the total; only the reclaimable subset is
    // credited (subtracted at every comparison below).
    orphanTotalBytes;
  const { projectedBytes, replacesSessionId } = projection;
  // The COUNT answer and the BYTE answer are different questions (#14347
  // review, cycle 2, finding 4). The caller's answer is the POST-WRITE entry
  // count: `addsEntry` is `true` only when the session is not on disk at all —
  // the write path passes `!entryOnDisk` (#14347 review, cycle 5, finding 1), so
  // an unreadable, corrupt or meta-less-log REPLACEMENT adds nothing. It is NOT
  // `prior === undefined`: that operand was written when `parsedCount` was
  // `metas.length` alone, and it now double-counts the unreadable class, which
  // `unreadableCount` below already carries. Defaults keep every existing
  // caller's behaviour. (The wording is the Python twin's, `capture_spool.py`
  // `_admission_saturated` — see #14347 review, cycle 7, finding 1: this block
  // stated the operand cycle 5 had already removed, twelve lines above the rule
  // it contradicted, so a reader believed whichever leg they opened first.)
  const addsEntry =
    projection.addsEntry ?? (projection.replacesSessionId === undefined);
  // #12483 said "both ceilings": `metas.length` cannot see a read-refused or
  // corrupt entry either, so counting only parsed metas admitted writes past
  // `maxEntries` without limit (measured: 6 unreadable metas against a ceiling of
  // 3). Those entries are permanent — no meta to rank, never evicted — so they
  // belong in the TOTAL and in the FLOOR, exactly like the byte term.
  const parsedCount = metas.length + unreadableCount;
  let strict = false;
  let count = parsedCount;
  if (projectedBytes === undefined && replacesSessionId === undefined) {
    // STRICT: the question is whether ADDING an entry would cross the ceiling, so
    // a spool exactly AT the count ceiling is already saturated.
    strict = true;
    if (parsedCount < bounds.maxEntries && total - reclaimableOrphanBytes < bounds.maxTotalBytes)
      return false;
  } else {
    count = parsedCount + (addsEntry ? 1 : 0);
    if (replacesSessionId !== undefined) {
      // A GROWTH replaces this entry's bytes instead of adding a second copy of
      // them, and adds no count.
      total -= spoolEntryBytes(dir, replacesSessionId);
    }
    total += projectedBytes ?? 0;
    if (count <= bounds.maxEntries && total - reclaimableOrphanBytes <= bounds.maxTotalBytes)
      return false;
  }
  // Over a ceiling that the ORPHAN CREDIT could not absorb. Only a FILED entry
  // may make room now: its content is already on the wire, so dropping it costs
  // nothing a reader cannot re-fetch, while an UNDELIVERED entry is the only copy
  // of a conversation that never reached the graph and `discardEntry` UNLINKS it.
  // The entry being written can never reclaim ITSELF: `pruneSpool` is told to keep
  // it (`keepSessionId`), so counting it would admit a write nothing can make room
  // for.
  //
  // ⛔ BUT "A FILED ENTRY EXISTS" IS NOT "ROOM CAN BE MADE" (#12483). Two classes
  // are permanent by design: an UNDELIVERED entry (never evicted) and a
  // retained-UNREADABLE one (no meta to rank, and the state is reversible). Once
  // those two alone carry the spool over a ceiling, evicting the filed class
  // cannot bring it back under — so admitting the write spends FILED entries for
  // room that does not exist, one write at a time, while the spool keeps
  // reporting "not saturated". The FLOOR below is the size AFTER evicting
  // everything the spool is allowed to evict; if the floor is still over, the
  // answer is REFUSED (#10175's rule: refuse new work, never destroy the queue to
  // admit it). Mirrors `capture_spool._saturated_for_metas`.
  const filed = metas.filter(
    (m) => entryFiled(m) && m.session_id !== replacesSessionId,
  );
  const floorBytes =
    total -
    filed.reduce((sum, m) => sum + spoolEntryBytes(dir, m.session_id), 0) -
    reclaimableOrphanBytes;
  // ⛔ THE STRICT ARM'S FLOOR MUST CARRY THE `+1` THE WRITER WILL ADD (#14347
  // review, cycle 6, finding 1). `strict` means "no projection was offered", and
  // every caller of that arm is asking the question about a NEW capture —
  // `captureHealthLine` above all — so the post-write count is
  // `parsedCount + 1`, exactly as `admissionSaturated` computes it for a fresh
  // session. Without the `+1` the floor is one short of the writer's, and the two
  // disagree whenever `parsedCount - filed.length === maxEntries` with at least
  // one filed entry: measured, three readable undelivered + one FILED at
  // `maxEntries: 3` gave health `DRAINING (3 queued)` while the writer refused
  // every NEW capture with `spool_saturated`. The writer is right (after prune
  // evicts the filed entry the count is 4, still over a ceiling of 3, so room
  // cannot be made and #10175 requires the refusal) — the health line was the
  // false PASS. The byte axis is deliberately NOT given the same `+1`: a new
  // capture's bytes are unknown to a caller that offered no projection, and the
  // `>=` comparison is the conservative stand-in for them.
  const floorCount = count + (strict ? 1 : 0) - filed.length;
  const overCount = strict ? parsedCount >= bounds.maxEntries : count > bounds.maxEntries;
  const overBytes =
    strict
      ? total - reclaimableOrphanBytes >= bounds.maxTotalBytes
      : total - reclaimableOrphanBytes > bounds.maxTotalBytes;
  if (overBytes && (strict ? floorBytes >= bounds.maxTotalBytes : floorBytes > bounds.maxTotalBytes))
    return true;
  if (overCount && floorCount > bounds.maxEntries) return true;
  return filed.length === 0;
}

/**
 * The per-attempt OUTCOME CONTRACT (#5051) — the TS mirror of
 * `tortoise/capture_receipts.py::capture_outcome`, asserted equal to it over
 * the full status space by `tests/test_capture_spool.py`'s parity test.
 *
 * The Python spool and this hook share ONE spool directory
 * (`~/.tortoise/capture-spool`), so a status the two answer differently about
 * is a capture one leg keeps and the other terminalises.
 *
 * `landed`     — 2xx: the commit is durable. Mint the receipt, retire the entry.
 * `retryable`  — the MOMENT was wrong, not the bytes: no status, non-finite,
 *                3xx, 402, 408, 409, 425, 429, EVERY 5xx (503 and 504 are the
 *                same class — #4925).
 * `policy`     — 401/403/407: a REVERSIBLE authorization/entitlement state,
 *                resolved by fixing the credential or the org state, never by
 *                re-sending the same bytes (#4895). KEEP it; never
 *                terminalise it.
 * `permanent`  — these bytes can never succeed: 400, 404, 405, 406, 413, 415,
 *                422, any other 4xx. Terminalise — record + KEEP (#7708).
 *
 * `detail` is accepted for signature symmetry with the Python leg and is
 * deliberately NOT interpreted (see `classifyFailure` below: keying on server
 * prose would couple this client to a wording it ships independently of).
 */
export function captureOutcome(
  status: number | null | undefined,
  detail?: string,
): "landed" | "retryable" | "policy" | "permanent" {
  void detail;
  // TOTAL over "no status": `undefined`, `null`, `NaN`/`Infinity` and — via
  // `typeof` — any non-number a corrupt caller passes. `null >= 300` is FALSE,
  // so an unguarded fall-through sent a transport failure to "permanent" and
  // unlinked the capture while the Python leg kept it.
  if (typeof status !== "number" || !Number.isFinite(status)) return "retryable";
  if (status >= 200 && status < 300) return "landed";
  if (status >= 300 && status < 400) return "retryable";
  if (status >= 500) return "retryable";
  // 401/403/407 are a refusal of the CALLER, not of the bytes.
  if (status === 401 || status === 403 || status === 407) return "policy";
  if (status === 402 || status === 408 || status === 425 || status === 429) return "retryable";
  if (status === 409) return "retryable";
  return "permanent";
}

/**
 * May an entry be retried again? — the SPOOL's question (`#5051`).
 *
 * True for every class except `permanent`, so a `policy` refusal (a suspended
 * org's 403, a rotated key's 401) is KEPT and retried once the caller fixes the
 * credential or the org state, instead of being stranded terminal.
 */
export function mayKeepEntry(status: number | null | undefined, detail?: string): boolean {
  return captureOutcome(status, detail) !== "permanent";
}

/**
 * Classify an upload failure — a PROJECTION of {@link captureOutcome}.
 *
 * The status→class table lives ONCE, in `captureOutcome`. This keeps the
 * narrower, pre-existing answer its callers ask — *"may this become valid by
 * waiting / is this a retry?"* — so the Python/Pi parity contract on
 * `classifyFailure` (pinned by `tests/test_capture_spool.py`) is unchanged by
 * the re-declaration. Consequence sites must NOT read this: whether an entry
 * may be kept is {@link mayKeepEntry}.
 *
 * TRANSIENT (retry with backoff): no status (network / timeout), 5xx, 3xx (a
 * redirect on a stored api_url must not delete the capture), the retryable 4xx
 * family (402 quota-refusal, 408 request-timeout, 425 too-early, 429
 * rate-limit), and EVERY 409.
 *
 * "No status" is TOTAL, and it has to be: `undefined` (the fetch never
 * resolved), `null` (a transport/fetchImpl that models absence as null), and a
 * non-finite value (an unparseable status). A missing status is a network
 * condition, never a server verdict.
 *
 * POLICY ("policy"): 401/403/407 — a reversible authorization/entitlement
 * refusal (#4895).
 *
 * On this idempotent upsert a 409 is either #3713's in-flight concurrency
 * condition (retry then replays) or a policy state (recording disabled) that
 * the user can reverse — a capture must not be destroyed because recording was
 * briefly off. Prose-matching the server's in-flight message is deliberately
 * avoided: the client ships independently of the server, so a reworded detail
 * would silently turn #3713's benign 409 into a lost write.
 *
 * 402 is TRANSIENT (#4714), and the Python leg already classifies it so. The
 * hosted quota gate refuses a capture whose *estimated* point cost would cross
 * the org's cap, and `est` is computed from the INCOMING capture — so the
 * identical capture succeeds the moment a node is freed or the tier changes,
 * exactly the "becomes valid by waiting" property that defines transient here.
 * Classified permanent, `flushSpool` routed it to `discardEntry`, which
 * UNLINKS the meta and the turn log. Both legs share ONE spool directory
 * (`~/.tortoise/capture-spool`), so leaving 402 permanent here re-opens the
 * data loss the Python fix closes: a capture the Python drain correctly defers
 * is destroyed by the next Pi drain. Retry is bounded by the spool's count/byte
 * bound and the ENTRY's `backoffDelay` — carried across turns, so an
 * actively-growing session is retried on the backoff clock rather than once per
 * turn. Under sustained over-quota nothing can file, so nothing is evictable:
 * the ONLY evictable class is an already-filed entry (oldest-first within it),
 * and an all-undelivered spool SATURATES — new work is refused and recorded
 * (`spool_saturated`) while the backlog is kept (capture-loss, 2026-11-01). Both
 * legs state that one policy (`capture_spool.py`).
 *
 * ⚠️ #4614 gave the refusal a machine-readable CATEGORY
 * (`detail.code === "quota_exceeded"`) so a caller no longer has to match the
 * message text. This classifier still keys on the STATUS, deliberately: the
 * category is for REPORTING and for surfaces that can act on it, and treating
 * a `quota_exceeded` 402 as terminal here would re-open #4714's data loss. The
 * two legs must keep answering this the same way (`capture_spool.py`).
 *
 * PERMANENT (record + terminal + KEEP — #7708): every other 4xx — a malformed
 * payload or an
 * out-of-range turn count never becomes valid by waiting. The verdict is
 * unchanged; `flushSpool` no longer UNLINKS a permanently-refused entry.
 */
export function classifyFailure(
  status: number | null | undefined,
  detail?: string,
): "retry" | "policy" | "permanent" {
  const verdict = captureOutcome(status, detail);
  // `landed` is unreachable from a correct caller (every leg checks `ok`
  // first) and projects onto this function's PRE-EXISTING answer for a 2xx
  // (`"permanent"` — a 2xx is not a failure any caller should route), so this
  // stays a pure re-declaration rather than a behaviour change. Every other
  // class passes through unchanged.
  if (verdict === "retryable") return "retry";
  return verdict === "landed" ? "permanent" : verdict;
}

/** `attempts` as a small non-negative int, however corrupt the stored value is.
 *  Clamped because `backoffDelay` computes `2 ** (n - 1)` from it; the backoff
 *  saturates (30 s * 2**10 > 6 h) long before this bound. */
export function clampAttempts(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0
    ? Math.min(Math.floor(value), MAX_ATTEMPTS)
    : 0;
}

/** `next_attempt_at_ms` as a FINITE epoch-ms value — 0 means "retry now".
 *  A non-finite window is not a window: `Infinity > nowMs` is true forever, and
 *  the carry-forward would preserve it across every turn, making a growing
 *  session permanently un-fileable while every surface says "will retry". */
export function clampWindow(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : 0;
}

/** The prior entry's window, bounded to what the write path can produce.
 *  `clampWindow` makes it finite; this makes it PLAUSIBLE. A legitimate window
 *  is at most `written_at + RETRY_MAX_MS` (`backoffDelay` saturates there), so
 *  anything further out is corrupt — and because it is CARRIED forward it would
 *  be re-written on every turn and strand the entry permanently, silently. */
export function carriedWindow(value: unknown): number {
  const window = clampWindow(value);
  return window <= Date.now() + RETRY_MAX_MS ? window : 0;
}

/** Exponential backoff for attempt N (1-based), capped at RETRY_MAX_MS. */
export function backoffDelay(attempts: number): number {
  const exp = Math.max(0, clampAttempts(attempts) - 1);
  return Math.min(RETRY_BASE_MS * 2 ** exp, RETRY_MAX_MS);
}

function writeMeta(dir: string, meta: SpoolMeta): void {
  try {
    atomicWrite(metaPathFor(dir, meta.session_id), `${JSON.stringify(meta, null, 2)}\n`);
  } catch {
    // best effort — the entry simply replays again next opportunity
  }
}

/** The entry's `terminal_failure` marker, or `undefined` — the ONE total read.
 *
 *  A truthy NON-object value (a hand-edited / foreign / corrupt `meta.json`:
 *  `1`, `true`, `"yes"`, `[]`) is NOT a marker. Reading the field by truthiness
 *  alone made such an entry append to `summary.terminal` on EVERY flush — never
 *  retried, silent on every surface (#8531 review). The safe reading of an
 *  unusable marker is "not terminal, retry" (the `clampWindow` reading): the
 *  entry stays filable, and a genuine refusal re-marks it on the next attempt.
 *  `[]` is excluded explicitly — `typeof [] === "object"` and an empty array is
 *  truthy, so a bare object check would still strand it. */
type TerminalMarker = { reason?: string; detail?: string; code?: string };

function terminalMarker(meta: SpoolMeta): TerminalMarker | undefined {
  const marker: unknown = meta.terminal_failure;
  if (!marker || typeof marker !== "object" || Array.isArray(marker)) return undefined;
  return marker as TerminalMarker;
}

function policyStopMarker(meta: SpoolMeta): TerminalMarker | undefined {
  const stop: unknown = meta.policy_stop;
  if (
    stop &&
    typeof stop === "object" &&
    !Array.isArray(stop) &&
    (stop as TerminalMarker).code === CAPTURE_RECORDING_DISABLED_CODE
  ) {
    return stop as TerminalMarker;
  }
  const marker = terminalMarker(meta);
  if (marker?.code === CAPTURE_RECORDING_DISABLED_CODE) return marker;
  return undefined;
}

function rejectedMarker(meta: SpoolMeta): TerminalMarker | undefined {
  const rejected: unknown = meta.rejected_failure;
  if (
    rejected &&
    typeof rejected === "object" &&
    !Array.isArray(rejected) &&
    typeof meta.rejected_key === "string" &&
    meta.rejected_key.length > 0 &&
    meta.rejected_key === meta.capture_key
  ) {
    return rejected as TerminalMarker;
  }
  return undefined;
}

function syncTerminalFailure(meta: SpoolMeta, hadManagedMarker = false): void {
  if ("rejected_key" in meta && meta.rejected_key !== meta.capture_key) {
    delete meta.rejected_key;
    delete meta.rejected_failure;
  }
  const policy = policyStopMarker(meta);
  const rejected = rejectedMarker(meta);
  if (policy) {
    meta.policy_stop = { ...policy } as NonNullable<SpoolMeta["policy_stop"]>;
    meta.terminal_failure = { ...policy } as NonNullable<SpoolMeta["terminal_failure"]>;
  } else if (rejected) {
    meta.terminal_failure = { ...rejected } as NonNullable<SpoolMeta["terminal_failure"]>;
  } else {
    const existing = terminalMarker(meta);
    if (
      existing &&
      (existing.code === CAPTURE_RECORDING_DISABLED_CODE || hadManagedMarker)
    ) {
      delete meta.terminal_failure;
    }
  }
}

/**
 * How many POLICY-parked entries are on disk NOW — or `undefined` when that cannot
 * be determined (#14700).
 *
 * ⛔ `undefined` IS NOT `0` (review finding, P1). An entries directory this process
 * cannot read comes back from `listSpoolEntries` as an EMPTY `metas` plus a
 * recorded `spool_unreadable` discard, so a caller reading that emptiness as
 * "nothing is parked" concluded the standing block's evidence was gone, skipped
 * the carry, and wrote `ok`. The parked capture is terminal, so no later pass
 * re-observes a `409`, nothing files (0 queued), and the capture is stranded
 * behind `capture: OK` for ever — reached through a READ REFUSAL, which proves
 * nothing (#11802). A per-entry `meta_unreadable` is the same ambiguity one level
 * down: the meta that could not be read may be a parked one. Both answer
 * `undefined`, and the caller treats that as "evidence may still be there" — the
 * fail-closed direction. Mirrors `capture_spool.policy_parked_ids`.
 *
 * ⚠️ ONE caller, not two (the earlier doc claimed a shared predicate with the
 * pass's re-arm list — the pass keeps its own pass-start copy on purpose, because
 * a pass must not re-arm the entries it JUST parked, and this asks at RECORD
 * time). The two answers differ by design; the CLASS filter is what must match,
 * and both read `terminalMarker(meta)?.code`.
 */
export function countPolicyParked(dir: string): number | undefined {
  const { metas, discards } = listSpoolEntries(dir);
  for (const d of discards) {
    if (d.reason === DISCARD_SPOOL_UNREADABLE || d.reason === DISCARD_META_UNREADABLE) {
      return undefined;
    }
  }
  let parked = 0;
  for (const meta of metas) {
    if (policyStopMarker(meta)) parked += 1;
  }
  return parked;
}

/**
 * #14700 review (P2): RE-ARM the entries a POLICY `409` parked, once a capture has
 * been FILED in the same pass.
 *
 * Terminalising the policy `409` took the RECOVERY half with it: before this the
 * same refusal was charged to `attempts`, so a brief policy outage recovered BY
 * ITSELF on the next pass once recording was back on. Every queued entry is now
 * terminalised in one pass, and nothing re-armed them except a human running
 * `tortoise session drain --retry-terminal` — and the line that says so vanished
 * from `status.json` as soon as one capture filed, so the parked turns became
 * invisible on every surface an operator reads.
 *
 * A pass that FILED a capture is the server saying it accepts captures again, so
 * the policy has provably lifted and the entries its refusal parked are filable.
 * ⛔ NARROW TO THE ONE REASON: every other `terminal_failure` is a property of the
 * CONTENT (too large, a torn turn log, a permanent 4xx) and a 2xx for a DIFFERENT
 * entry says nothing about it. MIRRORS `capture_spool.rearm_policy_parked_entries`
 * (marker dropped, backoff KEPT — see the write below, and the Python twin's
 * `reset_backoff=False`), because the two legs share ONE spool: a leg that re-armed
 * and a leg that did not would make the parked capture's fate depend on which
 * harness happened to drain next. ⛔ Only the HUMAN exit
 * (`--retry-terminal` / `resetTerminalEntries`) resets the backoff; an automatic
 * re-arm must not, or a policy that is still off re-POSTs the parked entry on
 * every filing pass.
 */
export function rearmPolicyParkedEntries(
  dir: string,
  sessionIds: readonly string[],
): number {
  let cleared = 0;
  for (const sessionId of sessionIds) {
    try {
      const meta = readSpoolEntry(dir, sessionId);
      if (meta === undefined) continue;
      if (!policyStopMarker(meta)) continue;
      // ⛔ THE MARKER ONLY IS DROPPED — `attempts`/`next_attempt_at_ms` are KEPT
      // (review finding: "do not reset the backoff on the automatic re-arm"). The
      // human exit (`--retry-terminal`) resets them so the SAME drain retries now;
      // an AUTOMATIC re-arm must not, or a policy that is still off (or that refuses
      // one graph while another files) is re-POSTed and re-recorded in
      // `discarded.jsonl` on EVERY filing pass, with `attempts` pinned at 1 and the
      // exponential backoff that used to damp it gone. Keeping the window means a
      // still-refused entry is retried on its own growing clock.
      const hadPolicyStop = "policy_stop" in meta;
      delete meta.policy_stop;
      if (terminalMarker(meta)?.code === CAPTURE_RECORDING_DISABLED_CODE) {
        delete meta.terminal_failure;
      }
      syncTerminalFailure(meta, hadPolicyStop);
      writeMeta(dir, meta);
      cleared += 1;
    } catch {
      // Best effort, one entry at a time: a concurrent prune clears nothing.
    }
  }
  return cleared;
}

/**
 * #12379 / #12460: the spool meta key the drain uses for "the server never
 * recorded how extraction ended". MIRRORED byte-for-byte from the Python leg
 * (`capture_spool.UNRECORDED_OUTCOME_KEY` / `UNRECORDED_OUTCOME_VALUE`) — the
 * two legs write ONE shared meta, so a different spelling here would mean
 * neither leg could see the other's marker.
 */
const UNRECORDED_OUTCOME_KEY = "extraction_outcome";
const UNRECORDED_OUTCOME_VALUE = "unknown";

// Keep only the receipt fields Python needs, in the same CAS as filed_key.
// A plain replay says nothing about a previous deferral. In particular it
// must not erase one while the user resumes a session before running doctor.
function rememberBacklogReceipt(meta: SpoolMeta, body: unknown): void {
  if (meta.harness !== HARNESS || !body || typeof body !== "object" ||
      outcomeUnrecorded(body)) return;
  const { extraction_mode, errors, warnings, extracted, confirmed } = body as Record<string, unknown>;
  const mode = typeof extraction_mode === "string" ? extraction_mode : undefined;
  const failed = Array.isArray(errors) && errors.length > 0;
  const notices = Array.isArray(warnings)
    ? warnings.filter((w): w is string => typeof w === "string") : [];
  if (failed || ["no-provider", "extraction-disabled", "processing-paused",
                 "deferred", "credit-paused", "m2-retry-deferred",
                 "error", "empty"].includes(mode ?? "")) {
    meta.backlog_receipt = {
      ...(mode && { extraction_mode: mode }),
      ...(failed && { errors: true }),
    };
  } else if (extractionObserved(extracted) || confirmed === "filed") {
    // The earlier deferral may already be in the ledger. A positive
    // receipt retires it on the next read, without creating a new row.
    meta.backlog_receipt = { confirmed: "filed" };
  } else if (notices.length) {
    // Python owns the exact warning strings. Keep the earlier reason as
    // well, so an unrelated warning cannot erase a pending deferral.
    const receipt = meta.backlog_receipt ??= {};
    receipt.warning_keys = {
      ...receipt.warning_keys,
      ...Object.fromEntries(notices.map(w => [w, meta.capture_key])),
    };
    return;
  } else {
    return;
  }
  // Python checks this key against the filed turns and destination.
  meta.backlog_key = meta.capture_key;
}

/**
 * The `confirmed` verdicts that mean the capture's ending is settled, so a marker
 * standing over one of them is stale.
 *
 * MIRRORED from `capture_spool.RECORDED_OUTCOME_VERDICTS` — `filed` is
 * `extracted >= 1` (#12374's FILED verdict); `unextracted` is the confirmation
 * read's "durable, no points visible yet" (`session_confirm.UNEXTRACTED`) — a
 * verdict that fires on any zero count BEHIND A TURN MATCH (a non-empty mismatch or
 * a grown set returns `TURNS_MISSING`, an absent one `UNKNOWN` — both defer), not
 * only on a store-only capture.
 * ⚠️ `unextracted` rests on the confirmation READ matching the posted
 * turns, NOT on the server having recorded an outcome — that read DOES consult
 * `extraction.outcome_known` since #12374 (`session_confirm._extraction_verdict`
 * returns `PENDING` on an explicit `false`), so it is as strong as the read; the
 * surviving residual is a served detail with NO `extraction` block at all, and
 * #12374's PENDING branch is what qualifies the read. Everything else — `pending` (still unknown), `replayed` (already captured,
 * says nothing about extraction), an absent verdict, a malformed body — leaves
 * the marker alone.
 */
const RECORDED_OUTCOME_VERDICTS = ["filed", "unextracted"] as const;

/**
 * #12379: does this 2xx body say the EXTRACTION OUTCOME was never recorded?
 *
 * THE one definition of the state #12379 owns on this leg; the Python leg's
 * `outcome_unrecorded` is the same predicate over the same wire body. It is
 * NOT "extracted nothing": a keyless capture (#4188) or a team with extraction
 * switched off (#4258) genuinely produced no points and the server SAYS so
 * (`outcome_known: true`) — pricing those as unrecorded would offer a re-attempt
 * for a session that may already have extracted (the #12362 bug).
 *
 * ⚠️ `outcome_known` is read off the STORED session (`capture_ok is not None`),
 * not per write: a keyless RE-capture writes no new outcome, so a session whose
 * `capture_ok` is `null` (built by a driver that never records one) stays
 * `outcome_known: false` — mirroring the Python leg — while one that already
 * carries a recorded lane keeps reading true.
 *
 * Deliberately fail-safe: only the explicit marker counts, so a body from a
 * tree without #12362, a malformed one, or `undefined` never FABRICATES a trace.
 */
function outcomeUnrecorded(body: unknown): boolean {
  return Boolean(
    body && typeof body === "object" && !Array.isArray(body) &&
      (body as Record<string, unknown>)[UNRECORDED_OUTCOME_KEY] === UNRECORDED_OUTCOME_VALUE,
  );
}

/**
 * #12460: does this 2xx body settle how the capture ended?
 *
 * The inverse question, and the ONLY evidence allowed to CLEAR the marker.
 * A CLOSED allow-list, never "anything that is not pending": a typo, a `null`, a
 * future verdict or an uninformative body must leave the marker alone, because
 * clearing over one of them deletes the only trace on the routine
 * resume/clear/compact path where the server answers `replayed` (measured
 * in #12416's review round 1: marker set → replay filing → marker gone, while
 * the condition provably persisted).
 *
 * MIRRORED from `capture_spool.outcome_recorded` — one predicate per leg, and
 * both must stay identical or the two writes to one shared meta flip the marker
 * against each other.
 *
 * ⛔ Two body SHAPES carry this verdict, and only one of them was believed by
 * the first version of this port — it read only the one that never arrives here:
 *
 *  1. The **Python drain's** vocabulary (`confirmed: "filed" | "unextracted"`).
 *     That body is synthesised by `__main__._session_post` for a refusal that
 *     turned out to have committed — the Pi leg POSTs to `/v1/sessions` directly
 *     and never sees it. Kept because it is the same question and a body carrying
 *     it must be read alike; on this leg it is inert today.
 *  2. The **capture receipt** this leg actually receives — the `resp = {…}`
 *     dict in `hosted_api._capture_session_impl` (`tortoise/hosted_api.py`,
 *     `resp = {` .. `"first_capture": …}`): `{session_id, turns, extracted,
 *     points, extraction_mode, …}` — NO `confirmed`, NO `extraction_outcome`.
 *     So the clear has to be derived from the receipt's own evidence, or this
 *     port is dead code that closes the issue without changing behaviour
 *     (measured in this lane's verification: a mirrored-only predicate never
 *     fires in production).
 *
 * The receipt clause, the SAME evidence the Python leg's verdicts rest on
 * (`session_confirm.confirm_capture`):
 *
 *  - `extracted >= 1` ⇒ extraction RAN ⇒ `FILED` ⇒ recorded. This is the
 *    dominant resolved case, and the one #12460's symptom is about. A REPLAY
 *    reports `extracted: 0`, so the routine resume/clear/compact path can never
 *    satisfy it.
 *
 * ⛔ `extracted: 0` in a normal mode is NOT on the list. The capture handler that
 * the transport bound abandoned may still be extracting — the server's own
 * "there is no outcome yet" state — so a zero is AMBIGUOUS, not a negative, and
 * treating it as evidence is the #12362 bug wearing the other mask. The marker
 * stands, which over-reports an unknown state and never hides a resolved one.
 *
 * ⛔ NEITHER IS A STORE-ONLY `extraction_mode`. `no-provider` /
 * `extraction-disabled` says only that THIS REQUEST skipped extraction: the
 * server gates its durable outcome record on `not session_existed`
 * (`hosted_api.py` — `_record_session_state = (not session_existed) if store_only`),
 * so a keyless RE-capture of an existing session records NOTHING while still
 * reporting `extraction_mode: "no-provider"` with `extracted: 0`. Clearing on
 * that destroys the only trace of a session whose outcome was never recorded —
 * exactly the false-PASS direction this trace exists to prevent (found in review
 * of PR #12507, verified against `hosted_api.py`).
 *
 * ⚠️ RESIDUAL, and it is NOT closed by the Python leg either: `confirm_capture`
 * matches the posted turns and reads `extracted`, and it DOES consult
 * `extraction.outcome_known` through `_extraction_verdict` (since #12374) — so its
 * `unextracted` verdict is qualified for a served detail that carries the block.
 * What no leg's `unextracted` verdict can distinguish is a served detail with NO
 * `extraction` block at all (a pre-#3520 server, a fake): `outcome_known` reads
 * `None`, and a `confirmed: "unextracted"` body can therefore still clear this
 * marker over an unrecorded outcome. That is pre-existing (#12379's accepted
 * decision) and is stated here so this paragraph's own reasoning is not read as
 * "the other leg is authoritative".
 */
function outcomeRecorded(body: unknown): boolean {
  if (!body || typeof body !== "object" || Array.isArray(body)) return false;
  const receipt = body as Record<string, unknown>;
  const verdict = receipt.confirmed;
  if (
    typeof verdict === "string" &&
    (RECORDED_OUTCOME_VERDICTS as readonly string[])
      .includes(verdict.trim().toLowerCase())
  ) {
    return true;
  }
  return extractionObserved(receipt.extracted);
}

/**
 * Did the server report that extraction RAN — `session_confirm.session_extracted`
 * plus its `>= 1` test?
 *
 * ONE definition, read by BOTH directions: the CLEAR (`outcomeRecorded`) and the
 * confirm-on-refusal read's `_extraction_verdict` precedence
 * (`refusalOutcomeVerdict`). Two spellings of the same clause is how the
 * two directions come apart: the round-2 review of #12603 caught the precedence
 * arm re-spelling it with a comment claiming a parity it did not have.
 *
 * A bool, a string or a non-numeric reads as 0, so an odd count can never
 * satisfy it. ⚠️ NOT identical to the Python predicate on one input: JSON has no
 * float/integer distinction here (`JSON.parse('{"extracted": 4.0}')` gives `4`,
 * and `Number.isInteger(4)` is true) while Python's `isinstance(4.0, int)` is
 * false — so a float-spelled count counts as observed on this leg and not on the
 * other. Unreachable in practice, because the only producer is
 * `hosted_api`'s `"extracted": len(extracted)`, an integer token.
 */
function extractionObserved(value: unknown): boolean {
  return typeof value === "number" && Number.isInteger(value) && value >= 1;
}

/**
 * #2100: is this entry already FILED — has the server accepted EXACTLY this
 * content, for this lane and this client stamp?
 *
 * ONE definition, read by three places: the drain's skip clause, the
 * post-POST CAS re-read, and the per-box health count. A health line that
 * used a different notion of "filed" from the drain would describe a spool
 * nobody is draining — and a filed entry is NOT pending work: the success
 * path stamps `filed_*` and keeps the entry (nothing unlinks a filed
 * capture), so counting meta files measures spool OCCUPANCY, not backlog.
 */
function entryFiled(meta: SpoolMeta): boolean {
  return Boolean(
    meta.filed_key && !meta.pending_digest && meta.filed_key === meta.capture_key &&
      // Compared against the SAME normalisation the payload uses: the wire
      // carries `finiteInstant(...)`, so comparing the RAW disk value can never
      // match for a value the guards refuse — and the drain never rewrites the
      // meta, so such an entry would re-POST its full transcript on EVERY
      // drain, forever (#4714 amplification).
      normaliseLane(meta.filed_lane) === normaliseLane(meta.capture_lane) &&
      (meta.filed_stamp ?? undefined) === finiteInstant(meta.client_captured_at),
  );
}

/**
 * Bounded allowance for the confirm-on-refusal READ (#12603), in ms.
 *
 * ⛔ NOT `REQUEST_TIMEOUT_MS` (10 s). This read runs inside `session_shutdown`
 * (and every background flush) on the REFUSAL path, i.e. exactly where the
 * transport bound has already been spent once; a second 10 s wait would double
 * the stall. `PROBE_TIMEOUT_MS`'s 2 s is the precedent — the read is a single
 * indexed GET that the #12374 measurement answered in ~0.5 s.
 *
 * Worst case added to ONE pass: `FLUSH_MAX_ATTEMPTS` (8) refusals × 2 s = 16 s
 * on top of the pass's POST budget. Every read is per-ENTRY (once, after that
 * entry's refusal), never per-turn, and the pass budget is still checked
 * BETWEEN entries.
 */
export const CONFIRM_READ_TIMEOUT_MS = 2_000;

/**
 * The refusal statuses whose session can NEVER be confirmed — MIRRORED from
 * `capture_receipts.REFUSAL_STATUSES` (402/403/503), the family the Python leg's
 * `_session_post._refused` excludes BY NAME before it confirms.
 *
 * #4675's recorded 2xx-only rule: a `retryable` refusal is not proof that
 * nothing committed, EXCEPT for these three, where the server has said the
 * session itself is the problem (quota / credential / service). Reading there
 * would be a round trip that can only answer 404, and on a quota-blocked box it
 * would be one per pass — while the two legs would then disagree about whether a
 * 402 confirms. Uniformity is deliberate: a reviewer must not have to work out
 * why one leg confirms a 402 and the other does not.
 * `tests/test_pi_capture_hooks.py` pins this list against the Python table.
 */
const NO_CONFIRM_READ_STATUSES: readonly number[] = [402, 403, 503];

/** The served-body redaction marker (``tortoise.security._REDACTION_VALUE``).
 * A body is never delimiter-neutralized, so this square form is the only marker
 * a BODY can carry. */
const SERVED_BODY_REDACTION_MARKER = /\[REDACTED:[^\[\]]*\]/;
/** The served-ROLE redaction marker: `_capture_turn_frame` neutralizes the
 * framing delimiters in the role (#5445), so a redacted role is served as
 * `(REDACTED:<kind>)`. Recognising the square form in a role would treat a role
 * the user LITERALLY typed as `(REDACTED:foo)` as a wildcard. */
const SERVED_ROLE_REDACTION_MARKER = /\(REDACTED:[^()]*\)/;

/**
 * `GET /v1/sessions/<id>` — the ONE read `session verify` already makes
 * (`session_verify._session_detail`), and the only new call this leg makes.
 *
 * TOTAL: every failure mode (`no key`, non-2xx, no body, unparseable body,
 * transport error, abort) returns `undefined` — never a throw and never a
 * fabricated body. The caller's safe direction is "inconclusive = stamp
 * nothing", so a read that cannot answer must be indistinguishable from one
 * that was never asked.
 *
 * ⚠️ ONE attempt. `session_confirm.confirm_capture` (the Python leg's read)
 * makes `DEFAULT_ATTEMPTS` = 2 attempts `DEFAULT_DELAY_S` = 1.0 s apart with a
 * `DEFAULT_READ_TIMEOUT_S` = 5 s bound each; this is a single 2 s read, because
 * it runs inside `session_shutdown`'s budget. The asymmetry can only LOSE a
 * trace, never fabricate one: a read that 503s (`graph_unavailable`) or 404s once
 * and would answer on Python's second attempt stamps nothing here, and the next
 * pass re-POSTs the entry, gets a REPLAY receipt, and (correctly) clears nothing.
 * Stated here rather than closed because retrying would add up to 4 s per refused
 * entry to a hook path.
 *
 * ⚠️ The id is PERCENT-ENCODED rather than spliced raw into the path (the
 * Python leg's `f"/v1/sessions/{session_id}"`). Pi session ids are usually
 * opaque, but `localSessionId` (#9599) anchors an id to the transcript PATH, so
 * a slash-bearing id is reachable: raw splicing would read a DIFFERENT path (a
 * truncated id) and could return some other session's detail as if it were ours,
 * while encoding it makes the route a miss — which is the fail-safe direction
 * here. Neither leg can address such a session by id; this one just cannot be
 * confused about it.
 */
async function getSessionDetail(
  cfg: CaptureConfig,
  sessionId: string,
  fetchImpl: FetchLike,
  timeoutMs: number = CONFIRM_READ_TIMEOUT_MS,
): Promise<unknown> {
  if (!cfg.apiKey || !sessionId) return undefined;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetchImpl(
      `${cfg.apiUrl}/v1/sessions/${encodeURIComponent(sessionId)}`,
      {
        method: "GET",
        headers: { Authorization: `Bearer ${cfg.apiKey}`, ...projectRoutingHeaders(cfg) },
        signal: controller.signal,
      },
    );
    if (!res.ok) return undefined;
    try {
      return await res.json();
    } catch {
      // a 2xx with no readable JSON body carries no verdict
      return undefined;
    }
  } catch {
    return undefined;
  } finally {
    clearTimeout(timer);
  }
}

/** The deterministic per-turn id — MIRRORED from
 * `session_confirm.turn_point_id` / `sdk._capture_turn_id` (`{session_id}_t{i}`),
 * the server's idempotency contract for a capture's turns. Pinned cross-language
 * by `tests/test_pi_capture_hooks.py::test_the_pi_turn_id_matches_session_confirm`
 * — the extension cannot import Python, so the literal needs a pin or the match
 * goes silently inert when the server's derivation moves. */
function turnPointId(sessionId: string, index: number): string {
  return `${sessionId}_t${index}`;
}

/**
 * The served `turn_points` as `{id: [role, content]}`, or `undefined` when the
 * block is absent/unusable.
 *
 * MIRRORS `session_confirm.turn_points`: a row that is not a mapping with a
 * non-empty string `id` is SKIPPED, a non-string `content` becomes a sentinel
 * that can never equal a real body, and a missing/odd `role` becomes `""` —
 * never the expected role. Total over a malformed payload, because this runs
 * inside a failure path whose contract is "never replace the honest error with
 * a traceback".
 */
function servedTurnPoints(detail: unknown): Map<string, [string, string]> | undefined {
  if (!detail || typeof detail !== "object" || Array.isArray(detail)) {
    return undefined;
  }
  const rows = (detail as Record<string, unknown>).turn_points;
  if (!Array.isArray(rows)) return undefined;
  const out = new Map<string, [string, string]>();
  for (const row of rows) {
    if (!row || typeof row !== "object" || Array.isArray(row)) continue;
    const r = row as Record<string, unknown>;
    const id = r.id;
    if (typeof id !== "string" || !id) continue;
    const content = r.content;
    out.set(id, [
      typeof r.role === "string" ? r.role : "",
      typeof content === "string"
        ? content
        : "\u0000<no content on the returned row>",
    ]);
  }
  return out;
}

/**
 * True when `stored` is `raw` with zero or more spans replaced by a redaction
 * marker.
 *
 * MIRRORS `session_confirm._stored_is_raw_with_markers` (#5394). The server
 * scrubs the text it stores with ITS `_SECRET_SHAPES` table, deployed
 * independently of this extension, so requiring byte identity makes every
 * capture containing a secret read as "not ours" — and the deferred entry never
 * terminalises. The literal (non-marker) spans must still match byte-for-byte,
 * in order, and each marker stands for at least one character: a missing turn,
 * a truncated body, or any difference OUTSIDE a marker still fails, which is
 * what keeps this a MATCH and not a wildcard.
 */
function storedIsRawWithMarkers(
  raw: string,
  stored: string,
  marker: RegExp,
): boolean {
  if (raw === stored) return true;
  const span = new RegExp(marker.source, "g");
  if (!span.test(stored)) return false;
  span.lastIndex = 0;
  const segments: Array<{ isMarker: boolean; text: string }> = [];
  let last = 0;
  for (let m = span.exec(stored); m !== null; m = span.exec(stored)) {
    segments.push({ isMarker: false, text: stored.slice(last, m.index) });
    segments.push({ isMarker: true, text: "" });
    last = m.index + m[0].length;
    if (m[0].length === 0) {
      // Defensive: neither marker can match empty, but a future pattern that
      // could must not spin this loop.
      span.lastIndex += 1;
    }
  }
  segments.push({ isMarker: false, text: stored.slice(last) });
  let pos = 0;
  const end = raw.length;
  const final = segments.length - 1;
  for (let i = 0; i < segments.length; i += 1) {
    const seg = segments[i];
    if (seg.isMarker) {
      // Each marker stands for at least one raw character.
      if (pos >= end) return false;
      pos += 1;
      continue;
    }
    if (i === 0) {
      if (!raw.startsWith(seg.text, pos)) return false;
      pos += seg.text.length;
    } else if (i === final) {
      // fullmatch: the trailing literal must END the raw string.
      return end - seg.text.length >= pos && raw.endsWith(seg.text);
    } else {
      // Leftmost leaves the most room for a sequence with no upper bound but
      // the final literal, so it is optimal — the same reading the Python leg
      // documents and checks against the direct transcription.
      const idx = raw.indexOf(seg.text, pos);
      if (idx < 0) return false;
      pos = idx + seg.text.length;
    }
  }
  return true;
}

/**
 * The exact set the READER's inverse can consume at the start of a body: the
 * reader is `sdk._capture_turn_role_text`, whose pattern is the role prefix
 * followed by a GREEDY `\s*`, so the served body has its leading run of
 * Python-`\s` characters STRIPPED.
 *
 * ⛔ It is NOT `BLANK_CHARS`. That constant is the union of Python's
 * `str.strip()` set and JS `trim()`'s (see its note), and the union's one extra
 * member is **U+FEFF**, which Python's `re \s` does NOT match — so stripping it
 * would make our expectation SHORTER than the body the server serves, and the
 * row would never match. Over-stripping is UNDER-matching in an equality test:
 * the safe direction is Python's set exactly, which is why this is derived from
 * `BLANK_CHARS` by removing that one member rather than by re-spelling the list
 * (and why `tests/test_pi_capture_hooks.py` pins that U+FEFF is the only
 * member of Python's `_CAPTURE_BLANK_CHARS` that its `re \s` refuses).
 */
const FRAME_INVERSE_BLANKS = BLANK_CHARS.replace("\uFEFF", "");

/**
 * The READER's inverse of the stored frame, applied to our own text: the server
 * serves a body with its leading Python-`\s` run stripped (`_capture_turn_role_text`),
 * and `session_confirm.expected_turns` builds its expectation through that same
 * inverse — so the Python leg compares a lstripped body. A port that compares
 * the raw text never matches a turn whose content begins with whitespace, and
 * the whole trace goes silently inert for those captures (round-2 review of
 * #12603 measured exactly that).
 */
function servedFrameInverse(body: string): string {
  let start = 0;
  while (start < body.length && FRAME_INVERSE_BLANKS.includes(body[start])) {
    start += 1;
  }
  return body.slice(start);
}

/**
 * Does the served detail hold EXACTLY the turns we just POSTed?
 *
 * The `expected_turns` model (`session_confirm.py`): the KEY SETS must be
 * identical — a missing, extra, grown or re-windowed turn is a different
 * transcript — and each row's role and body must be our own text, tolerating
 * server-side redaction only (`storedIsRawWithMarkers`).
 *
 * ⛔ THE POSTED TURNS ARE WINDOWED FIRST (`clipTurnContent` + a role slice,
 * mirroring `sdk._capture_turn_window`), because that is the text the server
 * stores and `expected_turns` applies the window before comparing. An entry
 * spooled by the PYTHON leg, or one written before #4897 taught this leg to clip,
 * can carry an over-cap turn; comparing the RAW text there never matches, so the
 * fix would be silently inert for exactly those captures. The client clipper is
 * idempotent (`clipTurnContent(clipTurnContent(x)) === clipTurnContent(x)`) and
 * byte-pinned to the Python one, so windowing an already-clipped turn is a no-op.
 *
 * ⛔ This is what makes the read EVIDENCE about OUR capture rather than about
 * the session id. The id is `{session_id}_t{i}` — deterministic — so only the
 * text distinguishes a concurrent capture that grew the transcript.
 */
function servedTurnsAreOurCapture(
  detail: unknown,
  sessionId: string,
  turns: Turn[],
): boolean {
  const have = servedTurnPoints(detail);
  if (!have || have.size === 0) return false;
  if (have.size !== turns.length) return false;
  for (let i = 0; i < turns.length; i += 1) {
    const row = have.get(turnPointId(sessionId, i));
    if (!row) return false;
    const [servedRole, servedBody] = row;
    // The writer frames the stored text `[<role>] <body>` and neutralizes the
    // framing delimiters IN THE ROLE only (#5445). The READER's inverse then
    // strips the frame's leading whitespace run, so the body is compared through
    // that inverse (`servedFrameInverse(clipTurnContent(...))`), not raw. The
    // role is capped before the brackets are rewritten, the order the writer
    // applies.
    //
    // ⛔ CAP IN CODE POINTS, not UTF-16 units: Python caps with
    // `_normalize_turn_role(role)[:cap]`, which counts CODE POINTS. A `.slice()`
    // counts code units, so a role carrying astral characters (an emoji-only
    // role, say) would be capped at half the length Python allows — and this is
    // an EQUALITY test, so the expectation comes out short and the row never
    // matches. That direction is fail-safe (no stamp), which is precisely why it
    // would never be noticed: no red, no alarm, the trace just goes inert for
    // that capture. `clipTurnContent` is code-point safe on purpose for the same
    // reason.
    const wantRole = Array.from(
      typeof turns[i].role === "string" ? turns[i].role : "unknown",
    )
      .slice(0, TURN_MAX_CHARS)
      .join("")
      .replace(/\[/g, "(")
      .replace(/\]/g, ")");
    if (!storedIsRawWithMarkers(wantRole, servedRole, SERVED_ROLE_REDACTION_MARKER)) {
      return false;
    }
    if (!storedIsRawWithMarkers(servedFrameInverse(clipTurnContent(turns[i].content)),
                                servedBody, SERVED_BODY_REDACTION_MARKER)) {
      return false;
    }
  }
  return true;
}

/** #12603: the confirm-on-refusal read's answers. See
 *  `refusalOutcomeVerdict`. */
export type RefusalOutcomeVerdict = "unrecorded" | "recorded" | "extracted" | "inconclusive";

/**
 * #12603: after a RETRYABLE refusal, what did the server RECORD about extraction
 * for the capture we just posted?
 *
 * - `"unrecorded"` — an explicit `extraction.outcome_known === false` over a
 *   turn-matched read. STAMPS.
 * - `"extracted"` — matching turns with points. Clears both traces.
 * - `"recorded"` — matching turns with an explicit `outcome_known === true`.
 *   Clears only the unknown-outcome trace.
 * - `"inconclusive"` — anything else (no/unreadable body, turn mismatch,
 *   missing or non-boolean `outcome_known`). Decides NOTHING.
 *
 * ⛔ THE CLEAR DIRECTION IS NOT OPTIONAL, and round 4 of this change's review
 * measured why. `_extraction_verdict` answering `FILED` makes the Python leg's
 * `_refused` synthesise `{"confirmed": "filed"}`, which `capture_spool._flush_one`
 * CLEARS on. If this leg read the same detail and only declined to stamp, one
 * shared meta would hold a marker the other leg had already disproved — a
 * standing false alarm on exactly the #12374 shape (504 → stamp on pass 1 →
 * extraction finishes → pass 2's refusal read shows points), and nothing later
 * clears it, because a stamped entry's eventual filing is a REPLAY (`extracted:
 * 0`), which `outcomeRecorded` correctly refuses. Both legs now clear on the
 * same read, for the same reason.
 *
 * ⛔ THE MARKER'S ONLY PRODUCER ON THIS LEG. Before this, the key's sole producer
 * was Python-CLI's `__main__._session_post._refused`, which this leg never calls:
 * `flushSpool`'s `res.body` can only be a 2xx receipt (`{session_id, turns,
 * extracted, …}` — no `outcome_known`, no `extraction_outcome`) or a refusal with
 * no body at all. So on a Pi box the stamp branch was an inert enforcer and
 * `session health` reported nothing for a session in exactly the state #12374
 * measured (the transport bound abandons the handler, which keeps extracting:
 * `extracted: 0` + `outcome_known: false` on the immediate read, points present
 * seconds later).
 *
 * The DEFER itself is unchanged — this is the Python leg's `_refused` QUESTION
 * ("did the refusal actually commit, and how did extraction end?") answered for
 * the one fact this leg needs to make the state visible. The entry keeps
 * retrying.
 *
 * ⚠️ THE STAMP CAN OUTLIVE ITS OWN RESOLUTION, and that is the accepted residual
 * (the Python leg records it too: `tests/test_12379_unrecorded_trace.py`
 * `test_the_unrecorded_marker_is_STICKY_across_a_replay_filing`). Clearing takes a body
 * that RECORDS the ending (`extractionObserved`, or `confirmed` in
 * `{filed, unextracted}`), and the filing a STAMPED entry eventually gets is a
 * REPLAY — its session already exists, so `hosted_api` skips extraction and
 * reports `extracted: 0`, `extraction_mode: "replayed"`, which `outcomeRecorded`
 * correctly refuses. A session that resolves after the stamp therefore keeps
 * reading as "no recorded extraction outcome at the time" until the entry is
 * evicted, unless a later capture RETRIES a failed one and re-extracts. The
 * health line's "at the time" wording is what keeps that honest; it is not a
 * state a client-side predicate can close.
 *
 * FAIL-SAFE: an unreadable body, a non-2xx, a transport error, a turn mismatch,
 * an absent `extraction` block, or any non-boolean `outcome_known` is
 * `"inconclusive"` — it neither stamps nor clears. Over-reporting an unknown
 * state costs a false alarm; stamping on an inconclusive read would assert a
 * server state nobody observed, and clearing on one would delete the only trace
 * of a condition that may still hold.
 *
 * ⚠️ ONE DELIBERATE NARROWING vs `_extraction_verdict`, stated so it is not
 * mistaken for an oversight: a detail with NO `extraction` block reads
 * `None` there, which is not `False`, so Python's `UNEXTRACTED` arm fires and it
 * CLEARS. That is #12379's recorded residual for the FILING legs (a pre-#3520
 * server and a malformed body are indistinguishable from a keyless session on
 * that side). This leg does not extend it to a second write path: a body that
 * says nothing about extraction is evidence about nothing, and the marker this
 * read would delete was placed by an OBSERVED `false`. Consequence, one-sided
 * and safe: on a Pi-filing box such an entry keeps the marker where a Python
 * filing of the same body would drop it — a false alarm, never a lost trace.
 *
 * ⛔ It also mirrors `_extraction_verdict`'s PRECEDENCE, not only its PENDING
 * arm: `extracted >= 1` is `FILED` **before** the qualifier is consulted.
 * Points already stored prove extraction RAN — `outcome_known` is
 * `capture_ok IS NOT NULL` and the points are written before that SET
 * (`sdk.py`), so `extracted > 0` with `outcome_known: false` is a **mid- or
 * failed-commit of a capture that DID extract**, not an unknown outcome. Without
 * this clause the two legs would render OPPOSITE verdicts over one shared meta:
 * Python confirms `filed` and CLEARS, this leg would STAMP.
 */
async function refusalOutcomeVerdict(
  cfg: CaptureConfig,
  sessionId: string,
  turns: Turn[],
  fetchImpl: FetchLike,
  status?: number,
  originSensitive = false,
): Promise<RefusalOutcomeVerdict> {
  // The Python gate this mirrors is `capture_receipts.may_mint_local_receipt`:
  // the refusal must be of the RETRYABLE **class** (so a `policy` 401/407 is
  // excluded — a rotated key or a suspended org is not a post-commit timeout)
  // AND outside the recorded refusal set `NO_CONFIRM_READ_STATUSES`
  // (402/403/503). Both halves, or the two legs disagree about which refusals
  // may be confirmed.
  if (status !== undefined && (
    classifyFailure(status) !== "retry" ||
    NO_CONFIRM_READ_STATUSES.includes(status)
  )) {
    return "inconclusive";
  }
  // The WIRE id, not the raw disk value: the payload carried
  // `normaliseSessionId(...)`, so that is the id the server keyed the session
  // and its deterministic turn ids on.
  const wireId = normaliseSessionId(sessionId);
  if (!wireId || turns.length === 0 || originSensitive || hasSourceIdentity(turns)) {
    return "inconclusive";
  }
  const detail = await getSessionDetail(cfg, wireId, fetchImpl);
  if (!servedTurnsAreOurCapture(detail, wireId, turns)) return "inconclusive";
  // `_extraction_verdict`'s FIRST arm — see the precedence note above. The clause
  // is `extractionObserved`, the SAME definition the CLEAR uses, so the two
  // directions cannot drift; its one documented divergence from
  // `session_extracted` (a float-spelled count) is stated where it lives.
  if (extractionObserved((detail as Record<string, unknown>).extracted)) {
    return "extracted";
  }
  const block = (detail as Record<string, unknown>).extraction;
  if (!block || typeof block !== "object" || Array.isArray(block)) {
    return "inconclusive";
  }
  // ONLY an explicit boolean decides either way. `_extraction_verdict` makes the
  // same choice for the same reason: an invented `false` would turn garbage into
  // the PENDING state that the whole trace rests on.
  const known = (block as Record<string, unknown>).outcome_known;
  if (known === false) return "unrecorded";
  if (known === true) return "recorded";
  return "inconclusive";
}

/**
 * #17757: per-harness minimum idle window enforced on UNTARGETED flushes so
 * another harness's drain (e.g. Pi session_start) cannot prematurely file a
 * still-active Antigravity session. Mirrors `capture_spool.py`'s
 * `HARNESS_DEFAULT_MIN_IDLE_SECONDS` — both legs drain the same spool.
 */
const HARNESS_DEFAULT_MIN_IDLE_SECONDS: Record<string, number> = {
  antigravity: 900,
};

function normaliseMinIdleSeconds(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : 0;
}

function isIdleHeld(
  meta: SpoolMeta,
  nowMs: number,
  onlySessionId: string | undefined,
  minIdleSeconds: number | undefined,
): boolean {
  if (onlySessionId) return false;
  const harness = typeof meta.harness === "string"
    ? meta.harness.trim().toLowerCase()
    : "";
  const threshold = minIdleSeconds === undefined
    ? (HARNESS_DEFAULT_MIN_IDLE_SECONDS[harness] ?? 0)
    : normaliseMinIdleSeconds(minIdleSeconds);
  if (threshold <= 0) return false;
  const raw = typeof meta.updated_at === "string" ? meta.updated_at.trim() : "";
  if (!raw) return false;
  const updatedMs = Date.parse(raw);
  if (!Number.isFinite(updatedMs) || updatedMs > nowMs + 60_000) return false;
  return nowMs - updatedMs < threshold * 1000;
}

/**
 * Replay opportunity. For every spooled session whose content has not been
 * filed, attempt one POST. Transient failures back off; a permanent 4xx is
 * recorded and the entry is marked terminal and KEPT (never unlinked — #7708);
 * entries in a backoff window are skipped (not lost).
 *
 * Filtering keeps the "deferred extraction" honest: `onlySessionId` files just
 * the current session at shutdown; `excludeSessionId` drains OTHER sessions
 * while the current one is still live (so a live session is never filed
 * mid-conversation and then silently frozen by the server's session_id replay).
 */
/**
 * #14350 (D1): ONE drainer per spool — the wrapper that enforces it.
 *
 * An UNTARGETED pass (`onlySessionId` absent) takes the spool's claim and does
 * NOTHING (`heldByClaim`) when another process holds it. Every `session_start`
 * fires a drain, `agent_end` another, shutdown a final flush, and the Python CLI
 * drains the same directory — so N passes used to POST into ONE server ceiling of
 * 8 captures. That is the self-feeding shape #14342 §7.3 measured (908 entries,
 * `attempts` 10–17).
 *
 * ⛔ A TARGETED pass (`onlySessionId`) does NOT take the claim, deliberately:
 * it files ONE named session (the shutdown flush of the LIVE conversation), one
 * POST is the most it can hold, and delaying a session's own filing behind a
 * whole-spool drain is a product regression, not contention control.
 *
 * ⛔ `""` counts as UNTARGETED on both sides of that split — the claim here and
 * the `opts.onlySessionId && …` filter inside the pass — so an empty id can never
 * mean "drain the whole spool, unclaimed" (review finding: it did).
 *
 * The claim is released in a `finally` — a pass that throws must not leave the
 * spool locked until the lease expires — and it is refreshed between entries
 * (`renewIfDue`); a `false` from the refresh means a peer took it over, and the
 * pass then STOPS rather than becoming the second drainer it exists to prevent.
 */
export async function flushSpool(
  cfg: CaptureConfig,
  opts: {
    dir?: string;
    fetchImpl?: FetchLike;
    now?: number;
    excludeSessionId?: string;
    onlySessionId?: string;
    timeoutMs?: number;
    bounds?: SpoolBounds;
    inFlight?: Set<string>;
    maxAttempts?: number;
    budgetMs?: number;
    budgetClock?: () => number;
    /** Omit for the per-harness default (Antigravity 900s); 0 disables. */
    minIdleSeconds?: number;
  } = {},
): Promise<FlushSummary> {
  if (cfg.readOnly) return emptyFlushSummary();
  if (opts.onlySessionId) {
    return flushSpoolPass(cfg, opts, undefined);
  }
  const dir = opts.dir ?? SPOOL_DIR;
  // ⛔ `raced` is the third state `undefined` cannot carry (#14423 review, P2).
  // `acquireDrainClaim` answers `undefined` for TWO different situations: the
  // environment cannot hold a claim at all (`mkdir`/write failed — run UNCLAIMED
  // and say so) and "both takeover attempts lost a race, the path is momentarily
  // EMPTY" — which this function used to read, via `existsSync`, as the first one
  // and therefore run the pass UNCLAIMED beside a peer that is mid-install, i.e.
  // the two-drainer defect R1 states cannot happen. The Python twin fails closed
  // here: ANY `None` from `acquire` becomes `held_by_claim` (`capture_spool.py`).
  const race: { raced: boolean; unresolved?: boolean; obstruction?: string } =
    { raced: false };
  const claim = acquireDrainClaim(dir, { leg: "pi", state: race });
  const heldClaim = claim !== undefined;
  if (!claim) {
    const record = readDrainClaim(dir);
    if (record) {
      const summary = emptyFlushSummary();
      summary.heldByClaim = true;
      summary.claimHolder = drainClaimHolderLine(record, dir);
      return summary;
    }
    // ⛔ AN UNCLEARABLE OBSTRUCTION IS NOT A HOLDER (checked BEFORE the
    // can't-read arm below, because that arm's answer — fail closed — is wrong
    // here): there is no claim record to honour, only something that cannot be
    // one. Running unclaimed cannot create a second drainer, while reporting
    // contention names a process that does not exist and wedges the spool FOREVER
    // — the permanent block #14350 forbids. The reason NAMES the object, in the
    // same words the Python leg uses, because both legs write the same
    // `status.json` for the same spool (R6).
    // ⛔ AN UNRESOLVED TAKEDOWN IS NOT "NOBODY": a possible live claim could not
    // be restored and is preserved in the quarantine with the path vacant. A
    // contender must fail CLOSED rather than win the vacant name beside it
    // (#14508 follow-up). Checked BEFORE the obstruction arm: there is no
    // obstruction record to name, and running unclaimed would be the two-drainer
    // defect. ⛔ ALSO RE-CHECKED HERE FROM DISK, like Python's report-time check
    // in `capture_spool.py`: any arm that wrote the marker yields the same held
    // state even when its own `state.unresolved` flag was not set.
    if (race.unresolved || unresolvedQuarantinePresent(dir) === true) {
      const summary = emptyFlushSummary();
      summary.heldByClaim = true;
      summary.claimHolder =
        "a claim could not be restored and is preserved in the quarantine " +
        "(holder unknown) — nothing attempted";
      return summary;
    }
    if (race.obstruction) {
      const summary = await flushSpoolPass(cfg, opts, undefined);
      summary.claimUnavailable = true;
      summary.claimUnavailableReason =
        `${race.obstruction} exists and is not a claim record (not a regular file) ` +
        "and could not be cleared — this pass ran WITHOUT the one-drainer exclusion";
      return summary;
    }
    // ⛔ SOMETHING AT THE CLAIM PATH THAT WE COULD NOT READ IS NOT "NOBODY":
    // a regular file that a transient error made unreadable (EMFILE, EIO, EACCES)
    // belongs to a holder that may well be draining right now, and running the
    // pass UNCLAIMED beside it is the two-drainer defect this mechanism removes.
    // Fail CLOSED: report it as held, and let the next pass try the read again.
    if (existsSync(drainClaimPathFor(dir))) {
      const summary = emptyFlushSummary();
      summary.heldByClaim = true;
      summary.claimHolder =
        "a claim file exists at this spool but could not be read " +
        "(pid unknown) — nothing attempted";
      return summary;
    }
    // A lost takeover race with an EMPTY path is NOT "the claim cannot be created":
    // the peer that won is installing. Fail CLOSED exactly as the unreadable case
    // above does, and let the next pass try again.
    if (race.raced) {
      const summary = emptyFlushSummary();
      summary.heldByClaim = true;
      summary.claimHolder =
        "another drainer won the claim while this pass was acquiring it " +
        "(holder unknown) — nothing attempted";
      return summary;
    }
    // No claim AND nothing at the path: the claim file could not be CREATED (an
    // unwritable or unlistable spool root). Run the pass UNCLAIMED and say so — a
    // root that cannot hold a 60-byte claim file cannot hold a spool entry either,
    // so the pass can only report the broken spool, and refusing to run would hide
    // that report (the false-PASS direction is the worse error).
    const summary = await flushSpoolPass(cfg, opts, undefined);
    summary.claimUnavailable = true;
    return summary;
  }
  try {
    const summary = await flushSpoolPass(cfg, opts, claim);
    // The claim was HELD for this pass. Recorded on the summary so whoever writes
    // the durable fact knows it may CLEAR a stale `claim_unavailable` — a pass over
    // an empty spool attempts nothing and would otherwise clear nothing.
    summary.claimHeld = heldClaim;
    return summary;
  } finally {
    try {
      claim.release();
    } catch {
      /* the lease expires on its own */
    }
  }
}

function emptyFlushSummary(): FlushSummary {
  return {
    attempted: 0,
    filed: 0,
    deferred: 0,
    skipped: 0,
    heldByBackoff: 0,
    heldBack: 0,
    idleHeld: 0,
    terminal: 0,
    remaining: 0,
    heldUnresolvedDestination: 0,
    heldUnresolvedCredential: 0,
    discarded: [],
  };
}

async function flushSpoolPass(
  cfg: CaptureConfig,
  opts: {
    dir?: string;
    fetchImpl?: FetchLike;
    now?: number;
    excludeSessionId?: string;
    onlySessionId?: string;
    timeoutMs?: number;
    bounds?: SpoolBounds;
    /** Session ids another flush in this process is already handling (#3963). */
    inFlight?: Set<string>;
    /** #2100: POST attempts this pass may make (default `FLUSH_MAX_ATTEMPTS`). */
    maxAttempts?: number;
    /** #2100: wall-clock budget for this pass (default `FLUSH_BUDGET_MS`).
     *  Checked BETWEEN entries, never mid-POST, so one slow POST still finishes
     *  and its outcome is recorded rather than lost. */
    budgetMs?: number;
    /** #2100: clock seam for the budget, separate from `now` (which is the
     *  BACKOFF clock a test may freeze at `1`; sharing it would make every pass
     *  look instantaneous or infinitely long). */
    budgetClock?: () => number;
    /** Omit for the per-harness default (Antigravity 900s); 0 disables. */
    minIdleSeconds?: number;
  } = {},
  /** #14350: the claim this pass holds, when it holds one (`flushSpool` owns
   *  acquire/release; `undefined` is a TARGETED pass, which takes none). */
  claim?: DrainClaim,
): Promise<FlushSummary> {
  const dir = opts.dir ?? SPOOL_DIR;
  const doFetch = opts.fetchImpl ?? (fetch as unknown as FetchLike);
  const nowMs = opts.now ?? Date.now();
  const busy = opts.inFlight;
  const summary: FlushSummary = emptyFlushSummary();

  const maxAttempts =
    typeof opts.maxAttempts === "number" && Number.isFinite(opts.maxAttempts)
      ? Math.max(0, Math.floor(opts.maxAttempts))
      : FLUSH_MAX_ATTEMPTS;
  const budgetMs =
    typeof opts.budgetMs === "number" && Number.isFinite(opts.budgetMs)
      ? Math.max(0, opts.budgetMs)
      : FLUSH_BUDGET_MS;
  const budgetClock = opts.budgetClock ?? (() => Date.now());
  const startedAt = budgetClock();

  const { metas, discards } = listSpoolEntries(dir);
  summary.discarded.push(...discards);
  const ranked = metas.sort(compareAge);
  // #14700 review (P2): the entries a POLICY `409` parked, collected BEFORE any
  // filter, in the same walk (no second scan) so a filing pass can re-arm them.
  // ⛔ The STATUS WRITER asks its own question at RECORD time
  // (`countPolicyParked`), not this list: a pass must not re-arm what it just
  // parked, while the carry must know what is parked at the moment it is written. ⛔ ABOVE `onlySessionId`/`excludeSessionId` ON PURPOSE (review finding):
  // the collection sat inside the terminal branch BELOW those filters, so a
  // TARGETED pass — `session_shutdown` files the live session first, then runs the
  // general pass — filed a capture, re-armed nothing, and its `filed > 0` cleared
  // the standing record: the parked capture stayed terminal behind `capture: OK
  // (0 queued)`, which is the false PASS this whole arm exists to remove. The
  // Python leg collects here for the same reason (`_flush_claimed`).
  const policyParked: string[] = [];
  for (const meta of ranked) {
    if (
      policyStopMarker(meta) !== undefined &&
      typeof meta.session_id === "string" &&
      meta.session_id
    ) {
      policyParked.push(meta.session_id);
    }
  }

  for (const meta of ranked) {
    if (opts.onlySessionId && meta.session_id !== opts.onlySessionId) continue;
    if (opts.excludeSessionId && meta.session_id === opts.excludeSessionId) {
      summary.heldBack += 1;
      continue;
    }
    if (terminalMarker(meta) !== undefined) {
      // A previous PERMANENT refusal (#7708). The entry is KEPT — terminal,
      // never destructive — and never retried. Counted separately so a spool
      // whose entries are all terminal still reports on every flush instead of
      // reaching the silent steady state `heldByBackoff` was added to close.
      // The read is TOTAL: a junk non-object marker is read as "not terminal"
      // so a corrupt value can never strand the entry (#8531 review).
      summary.terminal += 1;
      continue;
    }
    // Read tolerance: a meta written by an OLDER Python producer stored
    // `"filed_lane": null` for a lane-less filing. The Python leg now OMITS the
    // key, so both legs write alike — but a spool written before that fix, or
    // by any producer that emits JSON `null`, must still be read alike, because
    // JSON has no `undefined`: a raw `JSON.parse` yields `null`, and strict
    // `===` against this leg's ABSENT key would bypass the skip and re-POST an
    // entry the other leg had already filed (#3516 §B).
    // #7708: BOTH sides through ONE normaliser, so a stored falsy lane
    // (`""`/`0`/`false`) agrees with the `undefined` the payload omits — a raw
    // `undefined === ""` was false and the entry re-POSTed forever (#4714).
    // #2100: ONE definition of "filed", shared with the health count and the
    // CAS re-read below (see `entryFiled`).
    if (entryFiled(meta)) {
      summary.skipped += 1;
      continue;
    }
    if (isIdleHeld(meta, nowMs, opts.onlySessionId, opts.minIdleSeconds)) {
      summary.heldBack += 1;
      summary.idleHeld += 1;
      continue;
    }
    const metaDest = metaDestination(meta);
    const cfgDest = normaliseDestination(cfg.destination);
    let effectiveCfg = cfg;
    if (metaDest) {
      const metaFp = typeof meta.credential_fingerprint === "string" && meta.credential_fingerprint
        ? meta.credential_fingerprint : undefined;
      const cfgFp = cfg.apiKey ? keyFingerprint(cfg.apiKey) : undefined;
      const orgUnbound = metaDest.org_id === null || metaDest.org_id === undefined;
      // An org-less, fingerprint-less entry predates any credential and is
      // adopted by the first credential for the same endpoint.
      const unboundMeta = orgUnbound && !metaFp;
      if (!cfgDest || cfgDest.endpoint !== metaDest.endpoint
          || (!unboundMeta && !sameCredentialScope(metaDest, cfgDest))) {
        summary.heldUnresolvedCredential = (summary.heldUnresolvedCredential ?? 0) + 1;
        continue;
      }
      if (orgUnbound && metaFp) {
        if ((cfgDest.org_id ?? null) !== null) {
          summary.heldUnresolvedCredential = (summary.heldUnresolvedCredential ?? 0) + 1;
          continue;
        }
        if (!cfgFp || metaFp !== cfgFp) {
          summary.heldUnresolvedCredential = (summary.heldUnresolvedCredential ?? 0) + 1;
          continue;
        }
      }
      // An inferred org (not from `.tortoise.json`) is identity only; only the
      // credential that captured the entry may file it.
      if (!orgUnbound && metaDest.org_asserted === false) {
        if (!metaFp || !cfgFp || metaFp !== cfgFp) {
          summary.heldUnresolvedCredential = (summary.heldUnresolvedCredential ?? 0) + 1;
          continue;
        }
      }
      effectiveCfg = {
        ...cfg,
        org: metaDest.org_asserted === false ? undefined : (metaDest.org_id ?? undefined),
        writeGraphPresent: metaDest.graph_id !== null && metaDest.graph_id !== undefined,
        writeGraph: metaDest.graph_id ?? undefined,
        destination: metaDest,
      };
    } else if (cfgDest) {
      // resolveConfig always freezes a destination; a destination-less cfg is
      // the pre-routing unit-test seam only. Anything real holds legacy entries.
      summary.heldUnresolvedDestination = (summary.heldUnresolvedDestination ?? 0) + 1;
      continue;
    }
    let window = clampWindow(meta.next_attempt_at_ms);
    if (window > nowMs + RETRY_MAX_MS) {
      // No legitimately-written window is further out than now + RETRY_MAX:
      // `backoffDelay` saturates there. Beyond it the value is corrupt, and the
      // safe reading of an unusable window is "retry now" — honouring it would
      // strand the entry indefinitely.
      window = 0;
    }
    if (window > nowMs) {
      summary.heldByBackoff += 1;
      summary.skipped += 1;
      continue;
    }
    if (busy?.has(meta.session_id)) {
      summary.skipped += 1;
      continue;
    }
    // #2100: the three pass bounds. An entry we refuse to REACH is not
    // "skipped" — it was attemptable and is still queued, so it is counted in
    // `remaining` and left untouched (its window is neither armed nor reset).
    // A quota refusal is checked FIRST: once the organization's quota is
    // exhausted, every further POST in this pass is guaranteed to fail, and
    // attempting them only deepens each entry's backoff.
    if (summary.quota) {
      summary.stopped ??= "quota";
      summary.remaining += 1;
      continue;
    }
    // #14350 (D1): a CAPACITY refusal is the box's, not this entry's, so the
    // rest of the pass is guaranteed to meet the same condition — stop before
    // attempting (and refusing) the remaining entries one by one. Like the quota
    // arm: `remaining`, never `skipped`, and nothing armed on the entries.
    if (summary.capacity) {
      summary.stopped ??= "capacity";
      summary.remaining += 1;
      continue;
    }
    // #14350: refresh the lease between entries. `false` means a peer took the
    // claim over after a refresh was missed — stop, rather than become the
    // second drainer this mechanism exists to prevent.
    if (claim && !claim.renewIfDue()) {
      // ⛔ `renew` refuses an EXPIRED record, and the scan above is unbounded and runs
      // inside the lease — so a scan longer than the TTL expired our OWN claim and
      // this pass would attempt nothing, forever. `reclaim` re-arms it with the same
      // compare-and-swap and only while the record is OURS; a real takeover still
      // stops us (#14423 merge-gate review, mirrored from the Python leg).
      // ⛔ A failed REFRESH WRITE with an expired restored lease is its own answer
      // (`write_failed`), not a takeover — and it must NOT resume the pass (#14518
      // follow-up: a contender can take an expired record at the same clock).
      const outcome = claim.reclaim();
      if (!reclaimSucceeded(outcome)) {
        summary.lostClaim = true;
        summary.lostClaimReason = outcome === "write_failed" ? "write_failed" : "takeover";
        summary.stopped ??= "claim";
        summary.remaining += 1;
        continue;
      }
    }
    if (summary.attempted >= maxAttempts) {
      summary.stopped ??= "attempts";
      summary.remaining += 1;
      continue;
    }
    if (budgetClock() - startedAt >= budgetMs) {
      summary.stopped ??= "budget";
      summary.remaining += 1;
      continue;
    }
    busy?.add(meta.session_id);
    try {
      const turns = readSpoolTurns(dir, meta.session_id);
      if (turns.length === 0) {
        // TWO outcomes, decided by whether the log still holds bytes (#7708).
        // An absent/zero-byte log is provably empty; a log with bytes may be
        // the only copy of the conversation, so it is RECORDED and KEPT
        // (terminal) rather than unlinked.
        summary.discarded.push(
          turnLogHasContent(dir, meta.session_id)
            ? quarantineEntry(
                dir, meta, DISCARD_TRANSCRIPT_TORN,
                "turn log has bytes but no parseable turn — kept", nowMs,
              )
            : discardEntry(dir, meta, DISCARD_TRANSCRIPT_EMPTY, "turn log is empty"),
        );
        continue;
      }

      // The digest of what will actually be POSTed (see the CAS below).
      const postedDigest = contentDigest(turns);
      const postedKey = keyForDigest(meta.session_id, postedDigest, metaDestination(meta));
      const originSensitive = hasSourceIdentity(turns) || meta.origin_sensitive === true;
      if (!matchesSavedTurns(meta, turns, postedDigest, originSensitive)) {
        summary.discarded.push(retainUnverified(dir, meta, postedDigest));
        continue;
      }
      summary.attempted += 1;
      const payload = buildCapturePayload({
        sessionId: meta.session_id,
        turns,
        source: meta.source,
        machineId: meta.machine_id,
        model: meta.model,
        // The ENTRY's lane, not this process's: a lane-less import entry
        // drained here must stay lane-less.
        captureLane: meta.capture_lane,
        // #3516 §B / piece 12: the ENTRY's stamp, exactly as it stands — a
        // lane-less pre-#3516 entry has none and must post without the keys.
        clientCapturedAt: meta.client_captured_at,
        clientCapturedAtSource: meta.client_captured_at_source,
      });
      const res = await postCapture(effectiveCfg, payload, doFetch, opts.timeoutMs);
      if (res.ok) {
        // COMPARE-AND-SWAP, on the POSTED CONTENT **AND LANE**. A `turn_end` can
        // append to this very entry while the POST is in flight (a resumed
        // session; a cross-process drain). Stamp `filed_key` only when what is
        // on disk NOW is exactly what was posted; otherwise leave the entry
        // unfiled so the next opportunity re-posts. Comparing meta-to-meta was
        // wrong: a writer killed between its log append and its meta write
        // leaves the meta digest stale, so the check passed while a turn went
        // unfiled forever.
        //
        // The read happens IMMEDIATELY before the write, and the WRITE APPLIES
        // TO THE FRESHLY-READ META — never to a snapshot taken earlier: writing
        // an earlier snapshot back would clobber any concurrent edit that landed
        // in between, including a lane upgrade, which is precisely the edit that
        // must survive.
        //
        // The LANE is part of this identity (#3516 §B): `capture_key` is
        // content-derived and the lane is not part of the content, so without
        // that clause a lane upgrade landing inside the POST window was
        // cancelled and the lane stranded on the wire.
        //
        // A RESIDUAL window remains: a lane-upgrading snapshot landing between
        // the read above and the write below is still clobbered, and the entry
        // then reads as FILED LANE-LESS until some later snapshot re-triggers
        // the upgrade (permanent only if the session never snapshots again). It
        // is accepted rather than closed — the window is two file reads plus one
        // digest (sub-ms for a typical session, up to ~150 ms at the 16 MB
        // `SPOOL_MAX_ENTRY_BYTES` bound), and the racer must be the FIRST lane-ful
        // snapshot of a previously lane-less entry. Closing it needs mutual
        // exclusion in the capture hot path (every turn_end) in two languages,
        // where a stale lock would BLOCK OR LOSE CAPTURES — a worse failure. If
        // it ever must be closed, the lock-free route is a SIDECAR marker file
        // for the drain-owned fields, so no read-modify-write touches meta.json.
        const onDisk = readSpoolEntry(dir, meta.session_id);
        const onDiskTurns = readSpoolTurns(dir, meta.session_id);
        const postedLane = payload.capture_lane as string | undefined;
        // #3516 §B: the stamp is part of the posted identity for the same
        // reason the lane is — metadata, not content — so a stamp appearing
        // while the POST is in flight must not be cancelled and stranded.
        const postedStamp = payload.client_captured_at as number | undefined;
        if (
          onDisk &&
          contentDigest(onDiskTurns) === postedDigest &&
          sameSpoolRoute(meta, onDisk) &&
          // #7708: normalised on BOTH sides, like the skip clause — the wire
          // carried the NORMALISED lane (`postedLane`), so a raw stored
          // falsy/foreign value could never equal it and the CAS would never
          // stamp `filed_key` (the re-POST loop).
          normaliseLane(onDisk.capture_lane) === postedLane &&
          // Normalised on BOTH sides of the CAS, for the same reason as the skip
          // clause: `postedStamp` is what the WIRE carried, so the raw disk value
          // can never equal it.
          finiteInstant(onDisk.client_captured_at) === postedStamp
        ) {
          // #16627: reconcile the meta to the content the CAS just proved is
          // on disk and accepted. A pending marker whose digest is not the
          // one filed is a Phase-1 replacement whose log replace never
          // landed; a STALE digest/key with no marker is a crash-after-append
          // (#7708) whose meta write never landed. In both cases leaving the
          // old digest/key would mis-file the entry under the old identity
          // (keeping a pending marker keeps `entryFiled` false and re-POSTs
          // this content on every drain; a stale key makes the next snapshot
          // re-POST it too).
          onDisk.content_digest = postedDigest;
          onDisk.capture_key = postedKey;
          onDisk.turns_count = onDiskTurns.length;
          delete onDisk.pending_digest;
          onDisk.filed_key = postedKey;
          onDisk.filed_lane = postedLane;
          // `undefined` is OMITTED by JSON.stringify, which is exactly the
          // "the wire carried none" encoding the skip clause expects.
          onDisk.filed_stamp = postedStamp;
          onDisk.filed_at = new Date(nowMs).toISOString();
          onDisk.attempts = 0;
          onDisk.next_attempt_at_ms = 0;
          if (hasSourceIdentity(onDiskTurns)) {
            onDisk.origin_sensitive = true;
          } else {
            delete onDisk.origin_sensitive;
          }
          delete onDisk.terminal_failure;
          delete onDisk.policy_stop;
          delete onDisk.rejected_key;
          delete onDisk.rejected_failure;
          // #12460: the DURABLE half of the trace, in the SAME CAS as
          // `filed_key` so it describes the content that was actually filed —
          // asking the SAME two questions `capture_spool._flush_one` asks
          // (stamp when the outcome is unrecorded, clear when it is recorded),
          // answered from the body THIS leg receives: the raw capture receipt,
          // whose `extracted` count is the evidence — the
          // synthesised `confirmed` body the Python drain sees never reaches
          // this leg.
          //
          // Before this, the filing path read no response body at all, so this
          // leg could neither STAMP the marker nor CLEAR it: a session the
          // server had resolved kept being named by `session health` as "filed
          // with no recorded outcome at the time" until its entry was evicted,
          // while a Python-side filing of the SAME verdict cleared it. Two legs,
          // one shared directory, opposite answers about one session.
          //
          // ⛔ An UNINFORMATIVE body never clears it (round 1's P1 in #12416's
          // review): `replayed`, a bare 2xx, a malformed one — each says nothing
          // about extraction, and a NULL-outcome session replays rather than
          // re-extracts, so clearing there deletes the only trace while the
          // condition persists. Only `outcomeRecorded` may clear, and only
          // `outcomeUnrecorded` may stamp.
          if (outcomeUnrecorded(res.body)) {
            onDisk[UNRECORDED_OUTCOME_KEY] = UNRECORDED_OUTCOME_VALUE;
          } else if (outcomeRecorded(res.body)) {
            delete onDisk[UNRECORDED_OUTCOME_KEY];
          }
          rememberBacklogReceipt(onDisk, res.body);
          writeMeta(dir, onDisk);
        }
        // else: the posted content WAS filed; the entry keeps the newer turns
        // and stays unfiled, so they are re-posted (and stored) next time.
        summary.filed += 1;
        continue;
      }
      if (!mayKeepEntry(res.status, res.detail)) {
        // TERMINAL, NEVER DESTRUCTIVE (#7708): record the refusal and mark the
        // entry terminal while KEEPING the turn log — `discardEntry` here used
        // to unlink the only copy.
        //
        // The question asked here is the CLASS's (#5051), not
        // `classifyFailure`'s: a `policy` refusal (401/403/407 — a suspended
        // org, a rotated key) is NOT terminal, so the entry is kept and
        // retried once the credential or the org state is fixed (#4895). Only
        // a genuinely unrecoverable refusal (422, 400, …) terminalises.
        summary.discarded.push(
          quarantineEntry(
            dir,
            meta,
            DISCARD_HTTP_REJECTED,
            `HTTP ${res.status ?? "none"}: ${res.detail ?? "permanent client error"}`,
            nowMs,
            undefined,
            undefined,
            { key: postedKey, digest: postedDigest },
          ),
        );
        continue;
      }
      // #14350 (D1): THE BOX, NOT THE ENTRY. Checked BEFORE the marker read and
      // before any write, and it does all three things the Python leg does in the
      // same place: name the cause, charge nothing (`attempts` / `next_attempt_at_ms`
      // untouched), and end the pass (the `summary.capacity` guard at the top of
      // the loop stops every later entry). No confirm read either: this entry was
      // not processed at all, so there is no marker direction to decide.
      //
      // ⚠️ Stated asymmetry with the Python drain: that leg may YIELD (honouring
      // `retry_after`) before giving up, because it runs detached. This leg's pass
      // is AWAITED on `session_shutdown`, so it must not sleep — it ends, and the
      // next opportunity continues. Both charge nothing, which is the property
      // that matters.
      const capacity = capacityRefusal(res);
      if (capacity) {
        summary.capacity = capacity;
        summary.stopped ??= "capacity";
        summary.deferred += 1;
        countRefusal(summary, capacity.code ?? CAPTURE_CAPACITY_CODE);
        continue;
      }
      // #14700: A CONFLICT IS NAMED — AND IT DOES NOT STOP THE PASS. WHICH 409 is
      // which matters: the IN-FLIGHT duplicate is about THIS entry (two producers
      // filing the same session id; the winner clears it in ~30 s), so it says
      // nothing about the box; the UNTYPED 409 may be the org's recording-disabled
      // policy, which IS box-wide but is still no reason to stop — a later pass
      // files the queue once the policy is lifted. Either way the normal per-entry
      // deferral below is right (attempts incremented, backoff armed, bytes kept).
      // KEEP-AND-RETRY is `captureOutcome`'s decision (#5051) under the
      // never-destroy rule (#7708); what THIS change adds is the class, the label
      // on every line, and the durable record for the one class no wait clears.
      const conflict = conflictRefusal(res);
      if (conflict) {
        summary.conflict = conflict;
        summary.conflictRefusals = (summary.conflictRefusals ?? 0) + 1;
      }
      // #14700: THE TERMINAL POLICY 409 — the ONE conflict on this route that no
      // client-side wait clears. The DECISION is made further down, below both the
      // `entryFiled` re-read and the `#12603` confirm read (the two guards that
      // decide whether the capture actually landed); this is only where the refusal
      // is classified.
      //
      // ⛔ WHY THIS ARM EXISTS even though the comment above says the retry is
      // untouched. It still is, for every 409 this leg cannot resolve:
      // `captureOutcome` keeps every 409 `retryable`, and it must, because an
      // untyped `409` — which stays `terminal: false` — may be the in-flight race.
      // What changed is that the server now TYPES both arms
      // (`hosted_api._capture_recording_disabled_body`), so "recording is off for
      // this org" stopped being an inference from a missing field and became a code
      // this leg can read. Only THAT code terminates; the shared status table is
      // untouched, so its cross-leg parity over the whole status space holds.
      //
      // ⛔ TERMINAL IS NOT DESTRUCTIVE: `quarantineEntry` writes the ledger record
      // FIRST, then marks the entry `terminal_failure` and KEEPS the turn log
      // (#7708 — the bytes on disk may be the only copy). `session drain
      // --retry-terminal` re-arms it the moment recording is switched back on.
      // What is dropped is four 30 s backoffs on a condition no wait can lift, and
      // the mislabelling that read as a quota story.
      //
      // Unreachable for the IN-FLIGHT code and for an UNTYPED 409 (both
      // `terminal: false`), so neither can be stranded by a guess.
      // #12603: THE MARKER DIRECTION, on the refusal path. A retryable refusal is
      // not proof that nothing committed (#4675) — the transport bound ABANDONS
      // its handler rather than cancelling it — so this asks the ONE question the
      // Python drain's `_refused` asks: are OUR turns stored, and what did the
      // server record about extraction? Both answers are acted on below — stamp
      // on `"unrecorded"`, clear on `"recorded"` — because the Python leg acts on
      // the same read.
      //
      // ⛔ THE READ HAPPENS **BEFORE** THE RE-READ, and that ordering is
      // load-bearing (both reviewers of this change measured the other order as a
      // P1). This is a network `await` of up to `CONFIRM_READ_TIMEOUT_MS`; placing
      // it between the `entryFiled(pending)` guard and `writeMeta` would write
      // back a snapshot taken BEFORE the await, so a cross-process drain that
      // filed the entry — or a `turn_end` that appended to it — during the read
      // would have that write CLOBBERED. The next pass then re-POSTs a session
      // the server replays as `extracted: 0`, which `outcomeRecorded` correctly
      // refuses to clear, so a false marker would stand permanently. Fetching
      // first keeps the read→guard→write pair synchronous, as the pre-#12603
      // code was.
      //
      // ⛔ Only on the RETRYABLE branch (the `mayKeepEntry` guard above): a
      // permanent refusal and a 2xx filing never pay for this read. ⛔ Bounded by
      // `CONFIRM_READ_TIMEOUT_MS`.
      const verdict = await refusalOutcomeVerdict(
        effectiveCfg, meta.session_id, turns, doFetch, res.status, originSensitive);
      if (conflict?.terminal) {
        // ⛔ THE CONFIRM READ HAS ALREADY RUN, and it gates this arm (review
        // finding). `#4675` is why the read exists: a refusal is not proof that
        // nothing committed. When it PROVES our turns are served (any verdict but
        // `inconclusive`), the capture landed, so quarantining it would park
        // content that is already on the server — and the Python leg, whose read
        // runs inside `_session_post`, FILES that same refusal on the one shared
        // spool. Falling through leaves the entry on its backoff clock, where the
        // next replay takes the server's 200 and the marker is stamped or cleared
        // from the same verdict.
        //
        // The placement is a CORRECTNESS point, not a cost one: an extra bounded
        // GET per terminalled entry is cheaper than a permanent false "not
        // retried" on a capture the server already holds.
        // ⛔ THE `entryFiled` RE-READ COMES FIRST (review finding): a conflict whose
        // content a concurrent flush (or a hook racing the moment recording is
        // switched back on) filed inside our POST window RESOLVED, so the box is
        // not "blocked" — the same rule the deferred conflict states for
        // `conflictRecord`. Deciding above the guard produced a spurious ledger
        // record + `terminal_failure` marker for content already on the server.
        const filedFirst = readSpoolEntry(dir, meta.session_id) ?? meta;
        if (entryFiled(filedFirst)) {
          summary.skipped += 1;
          summary.conflictSkipped = (summary.conflictSkipped ?? 0) + 1;
          continue;
        }
        if (verdict === "inconclusive") {
          summary.conflictRecord = conflict;
          const message = serverRefusalMessage(conflict.detail ?? "");
          summary.discarded.push(
            quarantineEntry(
              dir,
              meta,
              DISCARD_HTTP_REJECTED,
              // status + code + the server's own sentence: the three things an
              // operator needs, and the reason #14700 asks for a refusal that is
              // not silent.
              `HTTP 409 code=${conflict.code}: ` +
                `${message ?? "session recording is disabled for this org"}` +
                " — not retried; recording-off is an org policy no wait clears" +
                " (re-arm with 'tortoise session drain --retry-terminal')",
              nowMs,
              undefined,
              // The CLASS beside the marker, so a later pass can re-arm exactly
              // these entries once a capture files — see
              // `rearmPolicyParkedEntries`. `reason` cannot carry it: it stays the
              // ledger's discard class (`http_rejected`).
              conflict.code,
              { key: postedKey, digest: postedDigest },
            ),
          );
          continue;
        }
        // …otherwise the read says our turns ARE served: fall through to the
        // ordinary deferral, where the next replay takes the server's 200.
      }
      // Re-read before the backoff write-back for the same reason as the CAS
      // above: never clobber newer turns written while the POST was in flight.
      const pending = readSpoolEntry(dir, meta.session_id) ?? meta;
      // #7708: both sides through the normaliser (the same class as the skip
      // clause and the CAS).
      if (entryFiled(pending)) {
        // A CONCURRENT flush already filed this exact content while our POST was
        // in flight. Re-arming the backoff here would attach a window to content
        // that was never refused — and since writeSpoolEntry now CARRIES the
        // window, the next turn's NEW content would inherit it and wait up to
        // RETRY_MAX_MS with no attempt behind it (#4714 cycle-7 review).
        summary.skipped += 1;
        // #14700: a conflict whose content a peer filed RESOLVED inside this pass.
        if (conflict) summary.conflictSkipped = (summary.conflictSkipped ?? 0) + 1;
        continue;
      }
      // #14700: decided HERE, not where the refusal was seen. The `entryFiled`
      // branch above returns through `summary.skipped` for a conflict whose content
      // a concurrent flush already filed — a condition that RESOLVED inside the
      // pass, and the same rule the capacity arm's `stopped` gate states. And the
      // CLASS test is `recordableConflict`, never the code alone (see its doc): an
      // untyped 409 is named `capture_state_conflict`, so a code-only gate promoted
      // a pre-#14704 in-flight race into `capture: BLOCKED`.
      if (conflict) {
        summary.conflictDeferred = (summary.conflictDeferred ?? 0) + 1;
        if (!summary.conflictRecord && recordableConflict(conflict)) {
          summary.conflictRecord = conflict;
        }
      }
      // #14700: NAME the deferral — total by construction (`refusalCode` has no
      // empty arm), so a deferral can never be counted without a label.
      countRefusal(summary, conflict?.code ?? refusalCode(res.status, res.detail));
      pending.attempts = clampAttempts(meta.attempts) + 1;
      pending.next_attempt_at_ms = nowMs + backoffDelay(pending.attempts);
      // The marker rides the SAME write as the backoff, so a stamped entry can
      // never be left with an unarmed window. The reverse — an armed window with
      // no marker — is the ordinary refusal and stays reachable by design.
      //
      // Both directions, on the SAME verdict: `"recorded"` CLEARS, because the
      // Python leg's `_refused` turns that same detail into `confirmed: filed`
      // and `capture_spool._flush_one` clears on it. Leaving the marker standing
      // here would make one shared meta hold two verdicts at once, and nothing
      // later would clear it (a stamped entry's eventual filing is a REPLAY,
      // which records nothing).
      if (verdict === "unrecorded") {
        pending[UNRECORDED_OUTCOME_KEY] = UNRECORDED_OUTCOME_VALUE;
      } else if (verdict === "recorded" || verdict === "extracted") {
        delete pending[UNRECORDED_OUTCOME_KEY];
        if (verdict === "extracted" && pending.capture_key === postedKey && sameSpoolRoute(meta, pending)) {
          rememberBacklogReceipt(pending, { confirmed: "filed" });
        }
      }
      writeMeta(dir, pending);
      summary.deferred += 1;
      // #2100: name the quota refusal (reporting only — the deferral above is
      // unchanged, so the capture is still retried on its backoff clock).
      const quota = quotaRefusal(res);
      if (quota) summary.quota = quota;
    } finally {
      busy?.delete(meta.session_id);
    }
  }
  // #14700 review (P2): A FILED CAPTURE RE-ARMS WHAT THE POLICY PARKED. `filed > 0`
  // is the server accepting a capture, so the recording policy has provably lifted
  // and these entries are filable — the self-healing the pre-#14700 arm had for free
  // (the `409` was only charged to `attempts` then). Without this the parked entries
  // waited on a human `--retry-terminal` AND the record flipped to `ok` on this very
  // pass, so the flush line and the health line both read healthy with the turns
  // still unfiled — the false PASS this whole arm exists to remove.
  // ⛔ AND THE COUNT IS PUBLISHED even when nothing filed, because the RE-ARM is
  // gated on it. ⛔ NOT the standing carry: `recordOutcome` asks its own question at
  // RECORD time (`countPolicyParked`), because the record is written at pass end
  // and a peer may park inside our window.
  summary.policyParked = policyParked.length;
  if (summary.filed > 0 && policyParked.length > 0) {
    rearmPolicyParkedEntries(dir, policyParked);
  }
  return summary;
}

/** Read every turn the spool holds for a session (for tests + diagnostics). */
export const PRIOR_META_OK = "ok";
export const PRIOR_META_ABSENT = "absent";
export const PRIOR_META_UNUSABLE = "unusable";

export function readSpoolEntry(dir: string, sessionId: string): SpoolMeta | undefined {
  return readSpoolEntryState(dir, sessionId).meta;
}

/** The three states of an entry's meta from a WRITER's seat (#12487).
 *  `ok` — read and usable. `absent` — nothing on disk for this session.
 *  `unusable` — SOMETHING IS ON DISK and it could not be read (EACCES/EIO/
 *  EISDIR) or could not be used as a meta (invalid JSON, no usable
 *  `session_id`).
 *
 *  `readSpoolEntry` answers `undefined` for BOTH non-ok states, which is right
 *  for a READER and wrong for the WRITER: `writeSpoolEntry` treated them alike
 *  by building the new entry over `stored = []`, so the log was REWRITTEN from
 *  the snapshot (destroying stored turns) and `filed_key` / `attempts` /
 *  `next_attempt_at_ms` were wiped. Measured on the Python twin, which is the
 *  same code: the log fell from 6 lines to 1 and an already-filed session read
 *  as undelivered. Mirrors `capture_spool._read_prior_meta`.
 */
export function readSpoolEntryState(
  dir: string,
  sessionId: string,
): { meta?: SpoolMeta; state: string } {
  let raw: string;
  try {
    raw = readFileSync(metaPathFor(dir, sessionId), "utf8");
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    return { state: code === "ENOENT" ? PRIOR_META_ABSENT : PRIOR_META_UNUSABLE };
  }
  let meta: unknown;
  try {
    meta = JSON.parse(raw);
  } catch {
    return { state: PRIOR_META_UNUSABLE };
  }
  if (
    !meta ||
    typeof meta !== "object" ||
    typeof (meta as SpoolMeta).session_id !== "string" ||
    !(meta as SpoolMeta).session_id
  ) {
    return { state: PRIOR_META_UNUSABLE };
  }
  return { meta: meta as SpoolMeta, state: PRIOR_META_OK };
}

/**
 * #2100: does this failed POST mean no further POST in this pass can succeed?
 *
 * `classifyFailure` deliberately keeps 402 TRANSIENT (the identical capture
 * succeeds once a node frees) — that verdict is unchanged. This is the other
 * question, asked for REPORTING: a 402 (or a body carrying one of the server's
 * 402 categories — `quota_exceeded` for the plan allowance, `cohort_cost_cap`
 * for the org's spend cap) means the refusal is the ORGANIZATION's, not this
 * payload's, so attempting the remaining entries only burns the budget and
 * deepens every entry's backoff. Naming it is what turns a silent backlog into
 * `capture: BLOCKED (n queued, 402 quota)`.
 */
export function quotaRefusal(res: {
  status?: number | null;
  detail?: string;
}): QuotaRefusal | undefined {
  const detail = typeof res.detail === "string" ? res.detail : "";
  const code = REFUSAL_CODES.find((c) => detail.includes(c));
  const status =
    typeof res.status === "number" && Number.isFinite(res.status) ? res.status : undefined;
  if (status !== 402 && code === undefined) return undefined;
  return {
    status: status ?? 402,
    ...(code ? { code } : {}),
    ...(detail ? { detail } : {}),
  };
}

/** The server's machine-readable `detail.code`, or `undefined` (total). */
function serverRefusalCode(detail: string): string | undefined {
  return serverRefusalField(detail, "code");
}

/**
 * The `message` of a typed refusal body, or `undefined` (#14700).
 *
 * The twin of `serverRefusalCode`, with the same two-hop tolerance and the same
 * `HTTP <status> — <body>` suffix handling. It exists because the policy `409`'s
 * SENTENCE is what a human has to read: a terminal record that named
 * `capture_recording_disabled` but dropped the sentence would tell an operator
 * that something is disabled without saying what to switch on — and the sentence
 * names the remedy.
 */
function serverRefusalMessage(detail: string): string | undefined {
  return serverRefusalField(detail, "message");
}

function serverRefusalField(detail: string, key: string): string | undefined {
  if (!detail) return undefined;
  // The transport detail is `HTTP <status> — <body>`, so the JSON is a SUFFIX.
  const start = detail.indexOf("{");
  if (start < 0) return undefined;
  let node: unknown;
  try {
    node = JSON.parse(detail.slice(start));
  } catch {
    // ⛔ A TRUNCATED body still yields its field (#14700). The Python transport caps
    // the response body, and the GRAPH-layer `409` sentence interpolates the graph
    // id, so the typed envelope can be cut MID-JSON — and both legs must name the
    // SAME refusal from the SAME bytes. Without this the field read as absent, the
    // refusal was labelled `capture_state_conflict` and retried on the capacity
    // cadence: #14700's defect, on the arm a per-graph override actually produces.
    //
    // ⛔ ANCHORED to the envelope `JSON.parse` accepts (`{…}` or `{"detail": {…}}`,
    // with an optional leading `code` field), NOT an unanchored `"code"` search: an
    // unanchored read is a WIDER reader than the parser it stands in for — it
    // matches at a depth the parser refuses, and inside a `message` that quotes
    // JSON, which is how a body truncated at `{"detail": {"error": {"code": …` came
    // back `capture_capacity_saturated` while the same body whole came back
    // `undefined`. A repair that widens what counts as the envelope is not a repair.
    const head = detail.slice(start);
    // ⛔ ESCAPE-AWARE AND CLOSING-QUOTE-STRICT (#14700 review). `[^"]*` treats an
    // ESCAPED quote as the end of the value, so a cut inside a message that quotes
    // JSON returned half a sentence with a dangling backslash — e.g. the REAL
    // team-layer body, whose remedy text is `tortoise_manage_sources(action="enable"…)`,
    // came back as `…tortoise_manage_sources(action=\`. The Python twin's
    // `(?:[^"\\]|\\.)*` plus its closing-quote check answers `None` for those same
    // bytes, so the `[^"]*` form made the two legs disagree about one body — the
    // invariant the comment above asserts.
    const anchored = key === "code"
      ? /^\s*\{\s*(?:"detail"\s*:\s*\{\s*)?"code"\s*:\s*"((?:[^"\\]|\\.)*)"/u
      : /^\s*\{\s*(?:"detail"\s*:\s*\{\s*)?(?:"code"\s*:\s*"(?:[^"\\]|\\.)*"\s*,\s*)?"message"\s*:\s*"((?:[^"\\]|\\.)*)"/u;
    const match = anchored.exec(head);
    return match && match[1] !== "" ? match[1] : undefined;
  }
  for (let depth = 0; depth < 2; depth += 1) {
    if (!node || typeof node !== "object" || Array.isArray(node)) return undefined;
    const rec = node as Record<string, unknown>;
    const value = rec[key];
    if (typeof value === "string" && value !== "") return value;
    node = rec.detail;
  }
  return undefined;
}

function statusPathFor(dir: string): string {
  return join(dir, SPOOL_STATUS_FILE);
}

/**
 * #14350 (D1): the CAPACITY refusal this failed POST represents, if any.
 *
 * The sibling of `quotaRefusal`, and typed for the same reason: the server
 * publishes `detail.code = "capture_capacity_saturated"` precisely so a capture
 * client — which ships independently of the server's prose — can name the
 * condition without matching a message.
 *
 * ⛔ What `flushSpool` does with this is the whole point of D1, and it is NOT
 * what it does with a quota refusal: a quota refusal is REPORTED and the entry
 * deferred on its backoff clock (unchanged); a CAPACITY refusal is evidence
 * about nothing on the spool, so the entry is not charged, and the pass stops.
 * `attempts` then measures what it is for — the entry's own refusals — which is
 * what makes the epic's `attempts <= 3` falsifiable at all.
 */
export function capacityRefusal(res: {
  status?: number | null;
  detail?: string;
}): CapacityRefusal | undefined {
  const detail = typeof res.detail === "string" ? res.detail : "";
  const status =
    typeof res.status === "number" && Number.isFinite(res.status) ? res.status : undefined;
  const typed = detail.includes(CAPTURE_CAPACITY_CODE);
  // ⛔ THE STATUS IS THE TRIGGER, THE CODE IS THE NAME (the Python leg's rule,
  // verbatim). Requiring the typed category would leave the measured defect
  // alive on every deployment that does not send one — the entry would be
  // charged for a condition that says nothing about it. A 429 IS a saturation
  // signal by construction.
  if (status !== 429 && !typed) return undefined;
  const retryAfter = retryAfterSeconds(detail);
  return {
    status: status ?? 429,
    // ⛔ THE SERVER'S OWN CATEGORY WINS WHEN IT SENT ONE (mirrors
    // `capture_spool._parsed_refusal_code`). The capture lane has a SECOND 429 —
    // `ingest_rate_limited`, the per-ORG window — and relabelling it
    // `capture_capacity_saturated` wrote a cause the server never sent into the
    // SHARED `status.json`, overwriting the accurate record the Python leg had
    // just written and telling the operator "wait for a slot" when the answer is
    // "wait for the org's ingest window". The status still makes it BOX-level for
    // the charging rule; the code only NAMES it.
    code: serverRefusalCode(detail) ?? CAPTURE_CAPACITY_CODE,
    ...(retryAfter !== undefined ? { retry_after: retryAfter } : {}),
    ...(detail ? { detail } : {}),
  };
}

/**
 * The STATE-CONFLICT refusal (`409`) this failed POST represents, if any (#14700).
 *
 * The third sibling of `quotaRefusal` and `capacityRefusal`, and typed for the
 * same reason: a refusal an operator must be able to TRIAGE from one log line.
 * Before this, a `409` was classified `retryable` by status alone and fell
 * through to the generic deferral, so the pass reported the same anonymous
 * `deferred` count for a full box (`429`) and for a session two producers were
 * racing (`409`), and the measured line carried no `code` at all (#14700,
 * 2026-11-25: `HTTP 409 retry_after=30s`).
 *
 * ⛔ WHAT DOES **NOT** CHANGE: the retry. A `409` here is #3713's in-flight
 * duplicate — the SAME session_id captured by a concurrent writer (measured: two
 * capture producers installed on one box, both filing on shutdown), which the
 * server answers with `Retry-After: 30`. The winner finishes and the retry
 * replays. Treating the conflict as SUCCESS would be wrong (#3129: an admission
 * inside that window reads `capture_ok=NULL` and can still fail) and
 * terminalising it would strand a capture on a condition that clears itself, so
 * the entry keeps its backoff and only the NAMING changes.
 *
 * ⛔ The BOUNDARY, stated because the trigger is the status: on a TYPED body the
 * label is decidable (the server's own category is copied through, so the two
 * conflicts read differently). On an UNTYPED `409` (a pre-#14704 server, an
 * upstream proxy, any future arm) this leg can only name the class it observed —
 * prose-matching the message is forbidden (#4614) — so both conflicts read
 * `capture_state_conflict` with the server's bytes in `detail`. That is still
 * strictly more than the old behaviour, which gave neither a code nor a body on
 * the line; it is just not a decision the client can make for the server.
 */
export function conflictRefusal(res: {
  status?: number | null;
  detail?: string;
  retry_after_s?: number;
}): ConflictRefusal | undefined {
  const detail = typeof res.detail === "string" ? res.detail : "";
  const status =
    typeof res.status === "number" && Number.isFinite(res.status) ? res.status : undefined;
  // ⛔ THE STATUS IS THE TRIGGER — not "verbatim the capacity arm's rule": that
  // arm triggers on a disjunction (`429` OR a body naming
  // `capture_capacity_saturated`), while this one triggers on the status alone.
  // Narrowing it to a typed body would leave every deployment that does not send
  // the category unlabelled — the defect this exists to close.
  if (status !== 409) return undefined;
  // The WAIT is the discriminator: the body's when the server typed it (#14704
  // repeats it there), else the header — the only place a pre-#14704 server puts
  // it, and without this fallback the normal race on such a deployment was
  // recorded as a standing block (review finding).
  const retryAfter = retryAfterSeconds(detail) ?? res.retry_after_s;
  const code = serverRefusalCode(detail) ?? CAPTURE_STATE_CONFLICT_CODE;
  return {
    status: 409,
    code,
    // #14700: the split BETWEEN the two arms of this route, on the machine-readable
    // code and NOT on the status — `captureOutcome` says every 409 is retryable,
    // and it is right to: an untyped 409 may be the in-flight race, and destroying
    // a capture on that guess would lose a turn (#7708). Only the server can say
    // which 409 this is, so only a typed POLICY refusal goes terminal.
    // ⛔ `terminal` never means `deleted`: `quarantineEntry` records the refusal
    // and KEEPS the turn log, and `--retry-terminal` re-arms it.
    terminal: code === CAPTURE_RECORDING_DISABLED_CODE,
    ...(retryAfter !== undefined ? { retry_after: retryAfter } : {}),
    ...(detail ? { detail } : {}),
  };
}

/**
 * Is this `409` the BOX's standing state, or the entry's own race? (#14700)
 *
 * ONE predicate (the twin of `capture_spool._is_recordable_conflict`), so the
 * box-vs-entry rule is stated once. On this route the two members are decidable
 * WITHOUT prose-matching the body (#4614 forbids that):
 *
 *   - `capture_session_in_flight` — the server typed it: two producers raced one
 *     session and the winner finishes in ~30 s. NOT the box's state.
 *   - a `409` whose BODY advertises a wait (`retry_after`) with no `code` — a proxy
 *     that drops the code, a partially-typed build. NOT recorded: a wait in the
 *     body is the race's signature.
 *   - a `409` with NO wait — the org-policy refusal ("session recording is
 *     disabled"). `blocked`. On a current server it arrives TYPED as
 *     `capture_recording_disabled`; on a pre-#14700 one it carries no `code` at
 *     all. Either way the ABSENCE of a wait is what decides, which is why this
 *     predicate is not a code check. (Mirrors the Python twin's bullet.)
 *
 * Keying on the code alone was the review finding that made this a function: an
 * untyped 409 is named `capture_state_conflict`, so a code-only gate promoted a
 * pre-#14704 in-flight race — the normal, ~35%-of-sessions case — into
 * `capture: BLOCKED`.
 *
 * ⛔ THE WAIT IS READ FROM BOTH PLACES, which is why `PostResult` carries
 * `retry_after_s`: the body's when the server typed it (#14704 repeats it there),
 * else the `Retry-After` HEADER — the only place a pre-#14704 server puts it, over a
 * bare prose body. Reading the header keeps the normal race on such a deployment out
 * of the record WITHOUT prose-matching (#4614): the header is machine-readable, the
 * sentence is not.
 *
 * ⚠️ THE ONE RESIDUAL: a `409` with NEITHER a `code` NOR a wait anywhere (a proxy
 * that rewrites the body AND strips the header). It is recorded, because it is
 * indistinguishable from the policy refusal — and a policy block that no retry
 * clears is the error that matters. The false-warning direction is bounded: a
 * conflict-derived record supersedes itself as soon as a pass FILES something.
 */
export function recordableConflict(refusal: ConflictRefusal): boolean {
  if (refusal.code === CAPTURE_IN_FLIGHT_CODE) return false;
  return refusal.retry_after === undefined;
}

/** Every refusal status this leg can see, mapped to a CLIENT code (#14700).
 *
 * The server's own `detail.code` always wins; this is the FALLBACK, and it
 * exists so no retry line can be emitted without a label — the same table the
 * Python leg carries (`capture_spool._REFUSAL_CODE_BY_STATUS`). */
const REFUSAL_CODE_BY_STATUS: Readonly<Record<number, string>> = {
  400: "capture_bad_request",
  401: "capture_unauthorized",
  402: QUOTA_EXCEEDED_CODE,
  403: "capture_forbidden",
  404: "capture_not_found",
  405: "capture_method_not_allowed",
  406: "capture_not_acceptable",
  407: "capture_proxy_auth_required",
  408: "capture_request_timeout",
  413: "capture_payload_too_large",
  415: "capture_unsupported_media",
  422: "capture_unprocessable",
  425: "capture_too_early",
  429: CAPTURE_CAPACITY_CODE,
};

/** The out-of-range status bound, in ONE place (#14700): `refusalCode` and
 *  `refusalCodeLine` must never disagree about the same input, and the value is
 *  bounded BEFORE truncation so this leg matches the Python leg's `abs(status)`.
 *  A real HTTP status is three digits; anything past 1e9 is a corrupt or hostile
 *  value, read as "no usable answer" (the same verdict both legs give `None`). */
function statusWithinBounds(status: number | null | undefined): status is number {
  return typeof status === "number" && Number.isFinite(status) && Math.abs(status) <= 1e9;
}

/**
 * The `code` a refusal LINE must print for this status (#14700).
 *
 * TOTAL, and never empty: a server-sent `detail.code` wins, else the class
 * supplies one. That is the property #14700 asks for — "if a status has no code
 * today, give it one" — because a reader must never infer a cause from a bare
 * number, and an OPTIONAL label is exactly how the 409 came to be unlabelled.
 *
 * ⛔ It is a NAMING function. The retry/keep decision stays with
 * `captureOutcome`/`mayKeepEntry`; a caller that used this to decide what to DO
 * would be re-deriving the status table the receipt contract exists to own.
 */
export function refusalCode(status?: number | null, detail = ""): string {
  const sent = serverRefusalCode(detail);
  if (sent) return sent;
  if (typeof status !== "number" || !Number.isFinite(status)) return "capture_no_response";
  // ⛔ THE BOUND IS ON THE RAW VALUE, exactly as the Python leg writes it
  // (`abs(status) > 1e9`): bounding the TRUNCATED integer first made the two legs
  // disagree for `1e9 + 0.5` (Python `no response`, this leg
  // `HTTP 1000000000`) — the same one-input-two-renderings class this change
  // exists to close (review finding).
  if (!statusWithinBounds(status)) return "capture_no_response";
  const code = Math.trunc(status);
  if (code >= 200 && code < 300) return "capture_landed";
  if (code >= 300 && code < 400) return "capture_redirect";
  // The conflict the issue is about: `conflictRefusal` already names it, and the
  // SAME name is used here so the two surfaces cannot diverge.
  if (code === 409) return conflictRefusal({ status: 409, detail })?.code ?? CAPTURE_STATE_CONFLICT_CODE;
  if (code >= 500) return "capture_server_error";
  return REFUSAL_CODE_BY_STATUS[code] ?? "capture_client_error";
}

/**
 * The ONE rendering a retry/refusal LINE uses (#14700).
 *
 * `HTTP <status> code=<code>[ retry_after=<n>s]`, or `no response
 * code=<code>` — the shape the typed capacity refusal already prints, so a
 * reader who learned that line reads every other one the same way. Mirrors
 * `capture_spool.refusal_label`.
 */
export function refusalCodeLine(status?: number | null, detail = ""): string {
  const code = refusalCode(status, detail);
  const head = statusWithinBounds(status) ? `HTTP ${Math.trunc(status as number)}` : "no response";
  const wait = retryAfterSeconds(detail);
  return `${head} code=${code}${wait === undefined ? "" : ` retry_after=${wait}s`}`;
}

/** Charge ONE deferred attempt to its `code=` bucket (#14700). */
function countRefusal(summary: FlushSummary, code: string): void {
  summary.refusalCodes ??= {};
  summary.refusalCodes[code] = (summary.refusalCodes[code] ?? 0) + 1;
}

/**
 * The `code=` labels of a pass, as the operator line renders them (#14700).
 *
 * `code=<name> ×N` when an attempt count is worth seeing, the bare `code=<name>`
 * for a single one, and — for a pass that deferred nothing — the literal
 * `no deferrals`, so the parenthetical never renders as `()`. Never empty for a
 * deferral: `flushSpool` buckets every deferred attempt through `refusalCode`,
 * which is total. ⛔ Byte-identical grammar to the PYTHON leg's
 * `capture_spool.refusal_code_list` (same `×`), because the two legs print the
 * same operator line and a divergence renders one box two ways.
 *
 * ⛔ It says `no deferrals`, NOT `no refusals` (review finding): a quarantined
 * entry (the #14700 terminal policy arm) is a refusal that produced no deferral,
 * and the old wording printed "no refusals" on the very line whose neighbouring
 * `discarded 1` records one.
 */
export function refusalCodeList(codes?: Record<string, number>): string {
  const rows = Object.entries(codes ?? {}).filter(([, n]) => n > 0);
  if (rows.length === 0) return "no deferrals";
  return rows.map(([code, n]) => (n > 1 ? `code=${code} ×${n}` : `code=${code}`)).join(", ");
}

/** Seconds from a `Retry-After` HEADER, or `undefined` (#14700). TOTAL: an absent
 *  header, a response object with no `headers` (every test double), a non-string, a
 *  negative or non-finite value all answer `undefined`; only delta-seconds is read
 *  (the form the server sends — an HTTP-date falls back to this leg's own bounded
 *  backoff rather than inventing a wait). Mirrors `capture_spool.header_retry_after`. */
function headerRetryAfter(headers: unknown): number | undefined {
  const get = (headers as { get?: (name: string) => unknown } | null | undefined)?.get;
  if (typeof get !== "function") return undefined;
  let raw: unknown;
  try {
    raw = get.call(headers, "retry-after");
  } catch {
    return undefined;
  }
  if (typeof raw !== "string" || raw.trim() === "") return undefined;
  const value = Number(raw.trim());
  if (!Number.isFinite(value) || value < 0) return undefined;
  return value;
}

/**
 * The server's `retry_after` out of a refusal body, or `undefined`.
 *
 * TOTAL over every shape — an unparseable body, a scalar, a nested `detail`
 * object, a string, a negative or non-finite number each answer `undefined` — so
 * a corrupt body can never throw inside the per-entry loop.
 */
function retryAfterSeconds(detail: string): number | undefined {
  if (!detail) return undefined;
  // ⚠️ THIS LEG'S `detail` IS NOT ALWAYS A BARE JSON BODY: `post()` composes
  // `HTTP <status> — <json>` for a non-2xx (see `post`), while the Python drain
  // carries the raw body. So the parse is attempted on the whole string and,
  // failing that, from the first `{` — otherwise every refusal this leg reports
  // would silently lose the server's own `retry_after` and the two legs would
  // disagree about one refusal body.
  let body: unknown;
  const candidates = [detail];
  const brace = detail.indexOf("{");
  if (brace > 0) candidates.push(detail.slice(brace));
  for (const candidate of candidates) {
    try {
      body = JSON.parse(candidate);
    } catch {
      continue;
    }
    const found = retryAfterFrom(body);
    if (found !== undefined) return found;
  }
  return undefined;
}

function retryAfterFrom(body: unknown): number | undefined {
  const candidates: unknown[] = [body];
  if (body && typeof body === "object" && !Array.isArray(body)) {
    const nested = (body as Record<string, unknown>).detail;
    if (nested && typeof nested === "object" && !Array.isArray(nested)) candidates.push(nested);
  }
  for (const candidate of candidates) {
    if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) continue;
    const raw = (candidate as Record<string, unknown>).retry_after;
    let value: number | undefined;
    if (typeof raw === "number" && Number.isFinite(raw)) value = raw;
    else if (typeof raw === "string" && raw.trim() !== "") {
      const parsed = Number(raw);
      if (Number.isFinite(parsed)) value = parsed;
    }
    if (value !== undefined && value >= 0) return value;
  }
  return undefined;
}

// ── #14350 (D1): the cross-process drain claim ────────────────────────

export function drainClaimPathFor(dir: string): string {
  return join(dir, DRAIN_CLAIM_FILE);
}

/**
 * The operator sentence naming WHO holds the drain claim, until WHEN, and WHERE
 * the claim file is. Mirrors `drain_claim.DrainClaimHeld.line(root)` byte for
 * byte — both legs share one spool and one claim file, and a divergence is the
 * defect #14508 names: the Pi leg used to omit the lease deadline and the path
 * (the only parts that say when the spool frees and where the claim lives) and
 * rendered an empty `leg` as " ( leg)" where Python renders nothing.
 *
 * Absurd-but-finite timestamps omit the lease rather than throw, matching the
 * Python guard around `time.gmtime` (the record is honoured by the staleness
 * rules, so the line is built on every pass over such a claim).
 */
export function drainClaimHolderLine(
  record: Partial<DrainClaimRecord>, dir: string,
): string {
  const pid = record.pid;
  const who = typeof pid === "number" && Number.isInteger(pid) &&
      Math.abs(pid) <= MAX_SAFE_PID
    ? `pid ${pid}` : "an unnamed process";
  const legValue = record.leg;
  const leg = typeof legValue === "string" && legValue ? ` (${legValue} leg)` : "";
  let until = "";
  const expires = record.expires_at;
  // ⛔ THE SAME NUMERIC BOUNDS AS THE PYTHON LEG: `Date` is invalid outside
  // |ms| <= 8.64e15 (Python's gmtime happily formats years up to ~1e19), so
  // without the bound the two legs print/omit the lease differently for the same
  // corrupt record (#14508 follow-up).
  if (typeof expires === "number" && Number.isFinite(expires) &&
      Math.abs(expires) <= MAX_JS_DATE_MS) {
    const date = new Date(expires);
    if (!Number.isNaN(date.getTime())) {
      const clock = /T(\d{2}:\d{2}:\d{2})/.exec(date.toISOString());
      if (clock) until = `, lease to ${clock[1]}Z`;
    }
  }
  return `another drainer holds this spool${leg}: ${who}${until} — nothing attempted ` +
    `(${drainClaimPathFor(dir)})`;
}

/** Classify the record at `path` after a failed refresh restore (mirror of Python
 *  `drain_claim._restored_lease_state`): `held` only when it is OURS and its lease
 *  has NOT expired at `at`; `write_failed` when it is ours but expired; `takeover`
 *  when the path is missing, unreadable or not ours. */
function restoredLeaseState(path: string, token: string, at: number): ReclaimOutcome {
  const restored = readClaimRecordAt(path);
  if (!restored || restored.token !== token) return "takeover";
  const expires = restored.expires_at;
  if (typeof expires === "number" && Number.isFinite(expires) && at < expires) {
    return "held";
  }
  return "write_failed";
}

/** The token on the claim record at `path`, or `undefined` when unreadable.
 *
 * Mirrors Python `drain_claim._claim_still_ours`: a failed refresh WRITE is not
 * evidence that a peer took the claim over, so the caller re-reads the record
 * instead of blaming a takeover (#14518). Deliberately does NOT require a
 * finite `expires_at` (the Python reader does not either) — `readDrainClaim`
 * does, so using it here made `renew` stricter than its Python twin for a
 * corrupt record.
 */
function claimRecordToken(path: string): string | undefined {
  const token = readClaimRecordAt(path)?.token;
  return typeof token === "string" ? token : undefined;
}

/** The parsed claim object at `path`, or `undefined` when unreadable/non-regular.
 *
 * Mirrors Python `drain_claim._read_raw` + JSON decode: the lstat gate keeps a FIFO
 * from blocking, and the parse requires a non-array object. Used by the failed-
 * refresh accounting (ours? still unexpired?) — deliberately does NOT require a
 * finite `expires_at` (the caller applies its own clock test).
 */
function readClaimRecordAt(path: string): Record<string, unknown> | undefined {
  try {
    if (!lstatSync(path).isFile()) return undefined;
    const parsed: unknown = JSON.parse(readFileSync(path, "utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return undefined;
    return parsed as Record<string, unknown>;
  } catch {
    return undefined;
  }
}

/** Whether `path` is a REGULAR file: `true`, `false`, or `undefined` when UNKNOWN.
 *
 * ⛔ THREE ANSWERS, NOT A BOOLEAN (mirror of Python `drain_claim._object_is_regular`,
 * #14508 follow-up): an `lstat` that fails with a metadata error
 * (EIO/EMFILE/EACCES) is NOT evidence of the object's type, and a boolean answered
 * `false` for it — so a read error followed by a transient metadata error read as
 * "not a claim record" and `unlinkSync`ed the only copy of a regular claim.
 * `false` is returned ONLY for a positive lstat answer that the object is not
 * regular, or for ENOENT (nothing left to preserve); `undefined` is UNKNOWN and is
 * handled like a possible regular claim (honoured, never unlinked).
 */
function objectIsRegular(
  path: string,
  stat: (p: string) => ReturnType<typeof lstatSync> = lstatSync,
): boolean | undefined {
  try {
    return stat(path).isFile();
  } catch (err) {
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return false;
    return undefined;
  }
}

/** Non-throwing lexists (lstat, so a symlink counts as present — no follow). */
function pathPresent(path: string): boolean {
  try {
    lstatSync(path);
    return true;
  } catch {
    return false;
  }
}

/** The protocol-owned quarantine entry a marker payload names, or `undefined`.
 *
 * ⛔ A MARKER'S PAYLOAD IS UNTRUSTED INPUT (review): age-cleanup must never unlink
 * a path it merely READ from a corrupt marker (an unrelated file the drain process
 * can write, or a path outside the spool). Only a DIRECT child of the spool root
 * carrying one of this module's own quarantine prefixes is accepted; anything else
 * is ignored — never deleted — and the marker itself stays bounded by its age. */
function ownedQuarantine(dir: string, raw: string): string | undefined {
  if (!raw) return undefined;
  // Compare against the JOIN-NORMALISED root so a trailing-slash `dir` still
  // accepts its own quarry (review).
  if (dirname(raw) !== dirname(drainClaimPathFor(dir))) return undefined;
  const name = basename(raw);
  if (!name.startsWith(`${DRAIN_CLAIM_FILE}.tmp-take-`) &&
      !name.startsWith(`${DRAIN_CLAIM_FILE}.tmp-clear-`)) return undefined;
  return raw;
}

const DRAIN_CLAIM_TMP_PREFIX = `${DRAIN_CLAIM_FILE}.tmp-`;

/** The owning pid encoded in a claim protocol `.tmp-` name, or `undefined`.
 *
 * Mirrors Python `drain_claim._claim_temp_owner_pid`: acquire scratch
 * `tmp-<pid>-<token>`, quarantine `tmp-(take|clear)-<pid>-<token>`, markers
 * `tmp-unresolved-(<pid>|moving-(take|clear)-<pid>)-<token>`. A name without a
 * usable pid answers `undefined` (the existing age bound still applies). */
function claimTempOwnerPid(name: string): number | undefined {
  if (!name.startsWith(DRAIN_CLAIM_TMP_PREFIX)) return undefined;
  let rest = name.slice(DRAIN_CLAIM_TMP_PREFIX.length);
  for (const lead of ["unresolved-moving-take-", "unresolved-moving-clear-",
                      "unresolved-", "take-", "clear-"]) {
    if (rest.startsWith(lead)) {
      rest = rest.slice(lead.length);
      break;
    }
  }
  const head = rest.split("-", 1)[0].split(".", 1)[0];
  if (!/^\d+$/.test(head)) return undefined;
  const pid = Number(head);
  return Number.isSafeInteger(pid) && pid > 0 ? pid : undefined;
}

/** Whether a claim protocol `.tmp-` path belongs to a LIVE process.
 *
 * Mirrors Python `claim_temp_owner_alive`; used by the scratch sweeper so a
 * suspended live mover's marker/quarantine is never swept (#14508 follow-up). */
function claimTempOwnerAlive(name: string): boolean {
  const pid = claimTempOwnerPid(name);
  return pid !== undefined && pidAlive(pid);
}

/** Block acquisition when a quarantine may hold a live claim. */
function unresolvedQuarantinePresent(dir: string): boolean | undefined {
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch {
    return undefined;
  }
  const now = Date.now();
  for (const name of names) {
    if (!name.startsWith(`${DRAIN_CLAIM_FILE}.tmp-unresolved-`)) continue;
    const marker = join(dir, name);
    let lst: ReturnType<typeof lstatSync>;
    try {
      lst = lstatSync(marker);
    } catch (err) {
      if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") continue;
      return true;  // cannot age it: keep honouring it (fail closed)
    }
    // ⛔ A MARKER MUST BE A REGULAR FILE (review): a FIFO at a marker name would
    // block any read forever and a dangling symlink would otherwise hold the drain
    // indefinitely on the lstat error. Non-regular objects in the marker namespace
    // are removed as OBJECTS (unlink, never following a link) and skipped — the
    // same rule the claim path's clear applies.
    if (!lst.isFile()) {
      try { unlinkSync(marker); } catch { /* best effort */ }
      continue;
    }
    let quarantine: string | undefined;
    let moving = false;
    try {
      const payload = readFileSync(marker, "utf8").trim();
      const prefix = "moving\n";
      moving = payload.startsWith(prefix);
      quarantine = ownedQuarantine(dir, moving ? payload.slice(prefix.length) : payload);
    } catch {
      quarantine = undefined;
    }
    // A MOVING marker is an in-progress exclusion: its age must not hand the
    // claim path to a contender while its owner is alive and may resume between
    // the marker and the rename (#14508 follow-up). A dead owner (or an
    // unparseable name) still expires on the age bound.
    const fresh = now - lst.mtimeMs <= UNRESOLVED_MARKER_MAX_AGE_MS ||
      (moving && claimTempOwnerAlive(name));
    const gone = !moving && quarantine !== undefined && !pathPresent(quarantine);
    if (!fresh || gone) {
      try { unlinkSync(marker); } catch { /* best effort */ }
      if (quarantine !== undefined && !fresh) {
        try { unlinkSync(quarantine); } catch { /* best effort */ }
      }
      continue;
    }
    return true;
  }
  return false;
}

function moveMarker(path: string, quarantine: string): string {
  return `${path}.tmp-unresolved-moving-${quarantine.slice(path.length + ".tmp-".length)}`;
}

function markUnresolved(path: string, quarantine: string, moving = false): string | undefined {
  const marker = moving ? moveMarker(path, quarantine)
    : `${path}.tmp-unresolved-${process.pid}-${randomToken()}`;
  try {
    writeFileSync(marker, `${moving ? "moving\n" : ""}${quarantine}\n`, { flag: "wx", mode: 0o600 });
  } catch {
    /* best effort */
    return undefined;
  }
  return marker;
}

function clearMarker(marker: string | undefined): void {
  if (marker !== undefined) {
    try { unlinkSync(marker); } catch { /* best effort */ }
  }
}

function preserveUnresolved(quarantine: string, moving: string): void {
  const staged = `${quarantine}.tmp-marker-${randomToken()}`;
  try {
    writeFileSync(staged, `${quarantine}\n`, { flag: "wx", mode: 0o600 });
    renameSync(staged, moving);
  } catch {
    // The moving marker still blocks acquisition until it ages out.
  } finally {
    clearMarker(staged);
  }
}

/** Read the parsed claim, or `undefined`. The SURFACE (drain line, tests).
 *
 * ⛔ THE TOLERANCE HERE IS A SAFETY PROPERTY, not convenience (review finding).
 * `acquireDrainClaim` refuses to take a claim `claimIsStale` judges LIVE; the
 * caller then asks this function whether the refusal was "somebody holds it" or
 * "the spool cannot hold a claim". A reader STRICTER than the staleness
 * predicate answers `undefined` for a record that is live — and the caller then
 * runs UNCLAIMED beside that holder, which is the two-drainer defect this whole
 * mechanism removes. So the contract is: **whatever `claimIsStale` can judge is
 * readable here.** Token-ness is the surface's business, not this reader's.
 */
export function readDrainClaim(dir: string): DrainClaimRecord | undefined {
  const claimPath = drainClaimPathFor(dir);
  let text: string;
  try {
    // ⛔ `lstatSync` FIRST: reading a FIFO or a socket BLOCKS until a writer
    // appears, so a corrupt object at the claim path used to hang the drain,
    // `renew`, the holder line and every health surface forever (measured on the
    // Python twin; review finding). Only a REGULAR file is read.
    if (!lstatSync(claimPath).isFile()) return undefined;
    text = readFileSync(claimPath, "utf8");
  } catch {
    return undefined;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return undefined;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return undefined;
  const record = parsed as Record<string, unknown>;
  return typeof record.expires_at === "number" && Number.isFinite(record.expires_at)
    ? (record as unknown as DrainClaimRecord)
    : undefined;
}

/**
 * Is this process alive on THIS box? Unprovable reads as ALIVE (#14350).
 *
 * ERROR is "exists, not ours". Every other failure leaves the question
 * unanswered, and the answer that cannot create a SECOND drainer is "alive":
 * honouring a dead claim costs one skipped pass (the next one takes it), while
 * stealing a live one is the defect the claim exists to remove.
 */
export function pidAlive(pid: unknown): boolean {
  if (typeof pid !== "number" || !Number.isInteger(pid) || pid <= 0) return true;
  try {
    process.kill(pid, 0);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException)?.code;
    if (code === "ESRCH") return false;
    return true;
  }
  return true;
}

function readBootId(): string | undefined {
  // Linux only. Absent (macOS, a container without /proc), the pid rule is
  // skipped and only the lease governs — the safe degradation: the lease still
  // bounds a dead holder's claim, and the pid rule can never fire on a pid it
  // cannot disambiguate across reboots.
  try {
    return readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim() || undefined;
  } catch {
    return undefined;
  }
}

function thisHost(): string {
  try {
    return hostname() || "unknown";
  } catch {
    return "unknown";
  }
}

/**
 * The three staleness rules, as one TOTAL predicate (#14350).
 *
 * 1. UNATTRIBUTABLE — unreadable, not an object, no usable `expires_at`.
 * 2. EXPIRED — `now >= expires_at`. The only rule that applies to a claim from
 *    another host (a copied spool): this box cannot check that host's pids.
 * 3. DEAD HOLDER — same `host` AND same `boot_id` (a rebooted box can reuse a
 *    pid) and `process.kill(pid, 0)` says it is gone.
 *
 * Pure, so every staleness test pins it directly.
 */
export function claimIsStale(
  record: unknown,
  opts: {
    nowMs: number;
    host?: string;
    bootId?: string;
    alive?: (pid: unknown) => boolean;
  },
): boolean {
  if (!record || typeof record !== "object" || Array.isArray(record)) return true;
  const rec = record as Record<string, unknown>;
  // Rule 1 also covers a record whose VERSION this build does not know: a future
  // format must never be interpreted by today's semantics — the version field
  // exists to say so, and reading it nowhere made it decoration (review finding).
  if (rec.version !== DRAIN_CLAIM_VERSION) return true;
  const expires = rec.expires_at;
  if (typeof expires !== "number" || !Number.isFinite(expires)) return true;
  if (opts.nowMs >= expires) return true;
  if (opts.host === undefined) return false;
  if (rec.host !== opts.host) return false;
  if (
    typeof rec.boot_id === "string" && rec.boot_id !== "" &&
    typeof opts.bootId === "string" && opts.bootId !== "" &&
    rec.boot_id !== opts.bootId
  ) {
    return true;
  }
  const pid = rec.pid;
  if (typeof pid === "number" && Number.isInteger(pid) && pid > 0) {
    const alive = opts.alive ?? pidAlive;
    if (!alive(pid)) return true;
  }
  return false;
}

export interface DrainClaim {
  token: string;
  /** Refresh the lease. `false` means the claim is no longer ours. */
  renew(nowMs?: number): boolean;
  /** Refresh only when a third of the TTL has gone (the per-entry call). */
  renewIfDue(nowMs?: number): boolean;
  /** Re-arm a lease that lapsed while WE were still the holder (mirror of the
   *  Python `DrainClaim.reclaim`). `renew` refuses an EXPIRED record on purpose, and
   *  the pass's one unbounded step — the whole-spool scan — runs inside the lease, so
   *  a scan longer than the TTL expired our OWN claim and every later pass attempted
   *  nothing, forever (#14423 merge-gate review). Ownership, not the clock, decides:
   *  the record on disk must still carry OUR token, and the re-arm is the same
   *  compare-and-swap `renew` uses, so a real takeover still wins. Returns one of
   *  four `ReclaimOutcome`s; only `reclaimSucceeded` ones let the caller continue. */
  reclaim(nowMs?: number): ReclaimOutcome;
  /** Give the claim up. `false` means we no longer held it. */
  release(): boolean;
}

/**
 * Atomically MOVE the claim aside, so the comparison can be trusted.
 *
 * ⛔ THE READ-COMPARE-UNLINK SEQUENCE THIS REPLACES WAS RACY, and the race
 * restored the exact defect the claim exists to remove (review finding, both
 * legs): two processes that both judged the same claim stale both pass a
 * compare, then one installs its own claim while the other is between its read
 * and its unlink — and the second unlink removes the NEW, LIVE claim. Both then
 * hold it, and the loser only finds out at its next refresh.
 *
 * `rename` is the arbiter: exactly one contender can move the file away, and the
 * CONTENT THAT WAS THERE lands in the quarantine — so the caller compares bytes
 * it provably owns the moment of. Returns `[quarantine, raw]`, or `undefined`
 * when the claim was already gone (a peer moved it first; not a failure).
 *
 * ⚠️ EXPORTED AS THE TEST SEAM, mirroring the Python twin, which drives
 * `drain_claim._takedown` directly: the restore branch this pairs with is a
 * two-writer interleaving that a single-threaded caller can never reach through
 * `acquireDrainClaim`, so exporting is the only way to test the real bytes
 * rather than an asserted-away claim.
 */
export const TAKEDOWN_UNRESOLVED = Symbol("tortoise.drain.takedown-unresolved");

/** `takedownClaim`'s answer when an unreadable possible-live claim was RESTORED.
 *  Distinct from `undefined` (gone / positively non-regular removed) so `reclaim`
 *  can classify the RESTORED record instead of blaming a peer takeover for a
 *  read-back failure whose restore SUCCEEDED (#14508 follow-up). Mirrors Python
 *  `drain_claim._TAKEDOWN_RESTORED`. */
export const TAKEDOWN_RESTORED = Symbol("tortoise.drain.takedown-restored");

/** `takedownClaim`'s answer when the claim could not be MOVED aside (a rename
 *  error other than ENOENT): the record is still at `path` untouched, so a caller
 *  that classifies ownership (`reclaim`) must read it rather than report a peer
 *  takeover (#14508 follow-up). Mirrors Python `drain_claim._TAKEDOWN_UNMOVED`. */
export const TAKEDOWN_UNMOVED = Symbol("tortoise.drain.takedown-unmoved");

/** `takedownClaim`'s answers: the moved (quarantine, bytes) pair, `undefined` (the
 *  claim was gone / an unreadable NON-regular object was removed), `TAKEDOWN_RESTORED`
 *  (an unreadable regular claim was put back), `TAKEDOWN_UNMOVED` (the move itself
 *  failed with a non-ENOENT error; the record is still at the path), or
 *  `TAKEDOWN_UNRESOLVED` — a possible live claim that could not be put back and is
 *  preserved in the quarantine. A caller must not read the last one as "a peer moved
 *  it first": `acquireDrainClaim` would retry into the vacant name and win it
 *  (mirror of Python `drain_claim._TakedownUnresolved`, #14508 follow-up). */
export type TakedownResult =
  | { quarantine: string; raw: string }
  | typeof TAKEDOWN_RESTORED
  | typeof TAKEDOWN_UNMOVED
  | typeof TAKEDOWN_UNRESOLVED
  | undefined;

export function takedownClaim(
  path: string, token: string,
  //: TEST seams with the module defaults, for the same reason `restoreQuarantine`
  //: takes them: the unreadable/metadata-error arms cannot be built portably from
  //: the filesystem alone (the metadata error in particular).
  seams: {
    readRaw?: (p: string) => string;
    objectType?: (p: string) => boolean | undefined;
    /** Injected metadata reader for `objectIsRegular` (below the production error
     *  classifier), so a regression test can exercise its OSError -> UNKNOWN
     *  mapping instead of replacing the classifier itself. */
    lstat?: (p: string) => ReturnType<typeof lstatSync>;
    link?: (from: string, to: string) => void;
    move?: (from: string, to: string) => void;
    /** TEST seam for the move itself, so a test can pause between the moving
     *  marker publication and the rename (the aged-marker race, #14508 follow-up). */
    rename?: (from: string, to: string) => void;
  } = {},
): TakedownResult {
  // ⚠️ The `.tmp-` INFIX is load-bearing: `sweepStaleTempFiles` collects
  // abandoned `*.tmp-*` files by mtime, and a taker killed between the rename and
  // the disposal would otherwise leave a file in the spool root nothing ever
  // collects. The quarantine lives for microseconds; the sweep bound is minutes.
  const quarantine = `${path}.tmp-take-${process.pid}-${token}`;
  const marker = markUnresolved(path, quarantine, true);
  if (marker === undefined) return TAKEDOWN_UNMOVED;
  try {
    (seams.rename ?? renameSync)(path, quarantine);
  } catch (err) {
    clearMarker(marker);
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return undefined;
    // A metadata/IO error while moving is NOT "a peer moved it first": the record
    // is still at `path` untouched, so a caller must not blame a takeover for it.
    return TAKEDOWN_UNMOVED;
  }
  let raw: string;
  try {
    raw = (seams.readRaw ?? ((p: string) => readFileSync(p, "utf8")))(quarantine);
  } catch {
    // ⛔ The rename already vacated `path`, so the quarantined object is the
    // ONLY copy of whatever was there. A REGULAR file whose read failed
    // (EMFILE/EIO/EACCES after a mode drift) may be a LIVE holder's claim:
    // deleting it destroys that claim and hands the path to the next contender
    // (two holders for up to ttl/3, silently — #14508). Put a regular file back
    // and fail closed; only an object POSITIVELY identified as non-regular
    // (directory/FIFO/socket/symlink) is removed. A metadata error is NOT proof
    // of type: `objectIsRegular` is tri-state and `undefined` (unknown) is
    // honoured like a possible regular claim — never unlinked.
    const kind = seams.objectType
      ? seams.objectType(quarantine)
      : objectIsRegular(quarantine, seams.lstat ?? lstatSync);
    if (kind === false) {
      try { unlinkSync(quarantine); } catch { /* best effort */ }
      clearMarker(marker);
      return undefined;
    }
    if (restoreQuarantine(quarantine, path, seams.link, seams.move, marker)) {
      return TAKEDOWN_RESTORED;
    }
    // The restore did not happen: the copy is preserved in the quarantine and the
    // claim path may be VACANT. A caller must not retry into that name.
    return TAKEDOWN_UNRESOLVED;
  }
  return { quarantine, raw };
}

/**
 * Drop a quarantined claim, or PUT IT BACK if it was not the one we judged.
 *
 * `true` means the bytes really were `expected` and the claim is gone. `false`
 * means we displaced somebody else's NEW claim — a third process installed it
 * between our rename and our write — so it is restored by `linkSync`, which
 * cannot replace a claim a FOURTH process has since installed.
 *
 * ⛔ WHAT HAPPENS WHEN EVEN THE RESTORE LOST — stated accurately, because the
 * earlier version of this sentence ("the displaced holder … stops at its next
 * refresh — the safe direction") was FALSE, and a false sentence is worse than no
 * sentence: the displaced holder's claim file is GONE, so it keeps draining until
 * its next `renew` tells it the claim is not ours — up to `ttlMs / 3` away. Two
 * drainers can coexist for that window, and it is BOUNDED BY THE LEASE rather than
 * unbounded, which is the only claim this code makes. The failure is therefore
 * WARNED rather than swallowed: a silently deleted live claim is exactly the class
 * this module exists to make visible. Mirrors `drain_claim._dispose_quarantine`.
 *
 * ⚠️ EXPORTED AS THE TEST SEAM — see `takedownClaim`.
 */
export function disposeQuarantine(
  quarantine: string, raw: string, path: string, expected: string,
  //: TEST seams with the module defaults, for the same reason `restoreQuarantine`
  //: takes them: the failure arms cannot be built portably otherwise.
  link: (from: string, to: string) => void = linkSync,
  move: (from: string, to: string) => void = renameSync,
): boolean {
  const moving = moveMarker(path, quarantine);
  if (pathPresent(moving)) {
    if (raw !== expected) {
      restoreQuarantine(quarantine, path, link, move, moving);
      return false;
    }
    clearMarker(moving);
  }
  if (raw !== expected) {
    const marker = pathPresent(path) ? undefined : markUnresolved(path, quarantine);
    try {
      link(quarantine, path);
    } catch (err) {
      const code = (err as NodeJS.ErrnoException)?.code;
      if (code === "EEXIST") {
        clearMarker(marker);
        warn(
          `a displaced drain claim could not be restored at ${path} ` +
            `(${code}); its holder keeps draining until its next refresh (up to ttl/3)`,
        );
      } else {
        // ⛔ THE ONLY OTHER COPY (review, cycle 16, P1): the rename vacated `path`, so on a
        // non-EEXIST failure this quarantined file is all that is left of a live
        // holder's claim. Deleting it turns "restore failed" into "claim destroyed"
        // and frees the path for the next `linkSync`. It is not merely spared: while
        // the path is still FREE the object is renamed BACK (`renameSync` needs no
        // hard link — `tox-dev/filelock#843`), and only when that also fails is the
        // copy left in place (BOUNDED — the `*.tmp-*` shape is swept by mtime).
        let pathFree = false;
        try { lstatSync(path); } catch { pathFree = true; }
        if (pathFree) {
          try {
            move(quarantine, path);
            clearMarker(marker);
            return false;
          } catch (renameErr) {
            // Both restores failed with the path VACANT: the displaced (possibly
            // live) claim is only in the quarantine and a later acquire must not
            // win the vacancy beside it. The marker was published BEFORE the
            // restore attempt (review).
            if (marker === undefined) markUnresolved(path, quarantine);
            warn(
              `a displaced drain claim could not be restored at ${path} ` +
                `(${code ?? String(err)}; rename: ${
                  (renameErr as NodeJS.ErrnoException)?.code ?? String(renameErr)
                }) and is PRESERVED at ${quarantine}; its holder keeps draining ` +
                "until its next refresh (up to ttl/3)",
            );
            return false;
          }
        }
        clearMarker(marker);
        warn(
          `a displaced drain claim could not be restored at ${path} ` +
            `(${code ?? String(err)}) — the path is OCCUPIED, so the copy is ` +
            `PRESERVED at ${quarantine}; its holder keeps draining until its next ` +
            "refresh (up to ttl/3)",
        );
        // ⛔ AND THE WARNING MUST BE TRUE: this arm used to warn `PRESERVED` and then
        // FALL THROUGH to the `unlinkSync` below, destroying the only copy of the
        // displaced holder's claim — the code contradicting its own sentence, which is
        // this PR's subject. The Python twin returns inside the same arm
        // (`_dispose_quarantine`), so the fall-through was also a leg divergence
        // (review, cycle 16, P1).
        return false;
      }
    }
    clearMarker(marker);
    // ⛔ FALLING THROUGH IS REACHABLE TWO WAYS, AND ONLY ONE IS A SUCCESSFUL LINK.
    // ⚠️ Dated rather than round-cited on purpose: the finding was raised by the
    // confirmation review at `08fd0891`, and a `(review, cycle N, Pn)` tag that names no
    // row of this record is exactly the dead citation the record itself polices:
    //   • `linkSync` SUCCEEDED — the displaced claim is back at the path, so this copy
    //     is a duplicate and is swept;
    //   • `linkSync` failed EEXIST — a newer claim already holds the path, so this copy
    //     of a SUPERSEDED claim is swept. The Python twin's `except FileExistsError`
    //     arm does the same ("the displaced record's bytes are gone, and the only
    //     honest thing left is to say so"), and its warning never says PRESERVED.
    // The two PRESERVED arms above both RETURN, which is what keeps THAT warning true.
    try { unlinkSync(quarantine); } catch { /* best effort */ }
    return false;
  }
  try { unlinkSync(quarantine); } catch { /* best effort */ }
  return true;
}

/**
 * Put a quarantined object BACK, never replacing a newer one.
 *
 * `linkSync` is the create-if-absent arbiter, so a claim a peer installs while this
 * object sits in quarantine SURVIVES at the path and only the quarantined copy is
 * dropped; `renameSync` would replace it, the "both processes win" hazard
 * `takedownClaim` exists to avoid.
 *
 * This is the disposal for the one object neither leg can judge: a REGULAR file at
 * the claim path whose bytes could not be read. It is a possible holder (the
 * doctrine is "an unprovable read is ALIVE"), so it is honoured rather than
 * deleted — see the call site in `clearUnusableClaimPath` (#14480 review, F3).
 *
 * ⛔ THE FAILURE PATH MUST NOT DELETE THE OBJECT EITHER. The first cut unlinked the
 * quarantine on ANY `linkSync` failure but `EEXIST`, and the claim path had already
 * been VACATED by the caller's `rename` — so the peer's record existed nowhere
 * while the peer still believed it held, and this process won the next `linkSync`:
 * the two-holder window this mechanism exists to close, with the only copy of the
 * evidence destroyed and the warning on a stderr a session discards (#14480
 * cycle-17 review, P3).
 *
 * A filesystem that refuses hard links (`EPERM`/`EXDEV`/`EMLINK`/`ENOSYS`) is the
 * reachable case, and it has a restore that needs no link: `rename` the object back
 * **while the claim path is still free** — the fallback `filelock`'s stale break
 * takes for exactly this reason (`tox-dev/filelock#843`). `rename` replaces, so it
 * is used ONLY after `lstat` says the path is empty.
 *
 * Returns `true` when the object is back at `path` or a NEWER object holds it, and
 * `false` when it could not be put back — in which case the quarantined copy is
 * LEFT IN PLACE, never unlinked. Mirrors `drain_claim._restore_quarantine`.
 * ⛔ The `link` and `move` parameters are TEST seams with the module defaults: a
 * filesystem that refuses hard links cannot be built portably in a test, and the
 * arm that matters is what happens when it does. `move` is the same seam the
 * caller already takes for its own `rename`, so a test can stand inside the
 * restore's fallback too.
 */
export function restoreQuarantine(
  quarantine: string,
  path: string,
  link: (from: string, to: string) => void = linkSync,
  move: (from: string, to: string) => void = renameSync,
  marker?: string,
): boolean {
  const moving = moveMarker(path, quarantine);
  const guarded = pathPresent(moving);
  if (guarded) marker = moving;
  try {
    link(quarantine, path);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException)?.code;
    // EEXIST is the normal case: a newer object already holds the path, and that is
    // a holder either way. ANY other errno means the object we could not read could
    // NOT be put back — and since the rename already vacated `path`, the quarantined
    // file is then the ONLY copy of a live holder's claim.
    //
    // ⛔ SO IT IS NOT DELETED (review, cycle 16, P1). This used to warn and then `unlinkSync`
    // unconditionally, which destroyed that only copy and answered `held` over an
    // EMPTY path: the next `linkSync` wins and two holders coexist for up to
    // `ttl/3`, silently — the window the quarantine rule exists to close, with the
    // moved-aside evidence gone too. `link(2)` lists
    // EACCES/EDQUOT/EIO/EMLINK/ENOSPC/EPERM/EROFS/EXDEV beside EEXIST, and
    // ENOSPC/EDQUOT on a spool directory is the ordinary case, not the exotic one.
    if (code === "EEXIST") {
      if (guarded) {
        preserveUnresolved(quarantine, moving);
        return false;
      }
      clearMarker(marker);
      try { unlinkSync(quarantine); } catch { /* best effort */ }
      return true;
    }
    let pathFree = false;
    try { lstatSync(path); } catch { pathFree = true; }
    if (pathFree) {
      // No hard link on this filesystem, and the path is still free: put the
      // object BACK rather than strand a live holder's record.
      try {
        move(quarantine, path);
        clearMarker(marker);
        return true;
      } catch (renameErr) {
        warn(
          `an unreadable drain claim could not be restored at ${path} ` +
            `(${code ?? String(err)}; rename: ${
              (renameErr as NodeJS.ErrnoException)?.code ?? String(renameErr)
            }) and is PRESERVED at ${quarantine}; it is honoured as a holder, so ` +
            "this pass must not run beside it",
        );
        if (guarded) preserveUnresolved(quarantine, moving);
        return false;
      }
    }
    if (guarded) preserveUnresolved(quarantine, moving);
    else clearMarker(marker);
    warn(
      `an unreadable drain claim could not be restored at ${path} ` +
        `(${code ?? String(err)}) — the path is OCCUPIED, so it is not replaced — ` +
        "and the " +
        `copy is PRESERVED at ${quarantine}; it is honoured as a holder, so this ` +
        "pass must not run beside it",
    );
    return false;
  }
  clearMarker(marker);
  try { unlinkSync(quarantine); } catch { /* best effort */ }
  return true;
}

/**
 * Remove something at the claim path that is not a readable claim.
 *
 * A DIRECTORY, a socket or a dangling symlink there is corruption, not a holder:
 * `linkSync` fails `EEXIST` at it, nothing reads it as a claim, and leaving it
 * blocks every future drain forever — the "a stale claim is re-verifiable, not a
 * permanent block" rule, failing in its worst direction.
 *
 * A symlink is removed WITHOUT following it, so this cannot reach outside the
 * spool. A non-empty directory is left alone (`ENOTEMPTY`): deleting unknown
 * content is the worse error, and the caller's answer is to report the spool HELD
 * with no holder named — `flushSpool`'s `existsSync` arm, not `claimUnavailable` —
 * and retry on the next pass, so the corruption is surfaced once per pass rather
 * than silently drained beside. (An earlier version of this comment said "run
 * unclaimed and say so", which is the arm for a root that cannot hold a claim at
 * all — the opposite direction; corrected in the #14423 cycle-7 review, and the
 * Python twin `drain_claim._clear_unusable_claim_path` has the same polarity.)
 * Mirrors that function, which discriminates on `S_ISDIR` and `unlink`s EVERYTHING
 * else.
 *
 * ⛔ THE OBJECT IS MOVED ASIDE ATOMICALLY, AND THE OBJECT THAT LANDED IN THE
 * QUARANTINE IS WHAT THIS CALL JUDGES. The `lstat` → re-read `(dev, ino)` → `unlink`
 * version this replaces NARROWED the check-then-unlink window without closing it:
 * between the re-read and the `unlink` a peer can replace the object with its own
 * VALID claim, and the `unlink` — which is by NAME, not by inode — deletes that
 * claim, after which this process wins the next `link` and two holders coexist for
 * up to `ttl/3`, silently (#14423 cycle-9 review, P2). An inode compare is not sound
 * evidence on its own either: ext4/xfs hand a freed inode straight to the next file,
 * so "same dev+ino" can be a DIFFERENT live lockfile — the `filelock` advisory
 * GHSA-fq56-3cx3-fjxp admits two holders exactly that way. `rename` has neither
 * problem: exactly one contender can move the file, the CONTENT THAT WAS THERE is
 * what lands in the quarantine, and the judgement is over bytes this call provably
 * owns the moment of. Same arbiter as `takedownClaim` (and the Python twin
 * `drain_claim._clear_unusable_claim_path`), and the consensus outside this repo:
 * `flufl.lock`, git's lockfile API, and the eviction protocol that renames a stale
 * lock to a unique path and reports a race rather than unlinking.
 */
//: The answers `clearUnusableClaimPath` must be able to give — a BOOLEAN could
//: not, and collapsing two of them into `false` was a live two-drainer hole
//: (#14423 cycle-8 review, P1): `GONE` (the object vanished under us — a peer
//: released or replaced it) must make the caller RETRY, never answer "cannot be
//: cleared", because that sent `flushSpool` down the unclaimed-pass arm while the
//: peer's claim sat on disk. `REFUSED` is what "unclearable" actually means.
//: `HELD` is the fourth: the object moved aside turned out to be a REGULAR file, so
//: a peer's claim appeared in the window and was put back — there IS a holder to
//: honour, which is CONTENTION, not "unavailable" (#14480 review, F2: reporting it
//: as unavailable named an unwritable root that was perfectly writable).
export type ClaimPathClear = "gone" | "refused" | "done" | "held";

/**
 * Exported for its own unit tests, which drive the `rename` seam below: the
 * judged-object-property and the `ENOENT`-means-`gone` answer are the two
 * properties this function exists for, and neither can be observed without
 * interleaving.
 * ⛔ The `rename` parameter is a TEST seam with the module default — the same
 * interleave the Python leg's tests drive by monkeypatching `os.rename`.
 */
export function clearUnusableClaimPath(
  path: string,
  rename: (from: string, to: string) => void = renameSync,
  //: The restore's `link` seam, for the same reason `rename` is a seam: a
  //: filesystem that refuses hard links cannot be built in a test, and the arm
  //: that matters is what the restore does when the link is refused.
  link: (from: string, to: string) => void = linkSync,
  //: The junk-disposal seam, for the same reason `rename` and `link` are seams: a
  //: filesystem whose `unlink` refuses (`EIO`/`EACCES`/`EROFS`) cannot be built in
  //: a test, and the arm that matters is what the clear answers when only the
  //: ASIDE copy cannot be deleted (#14480 review at `1a0c29c3`, P2).
  unlink: (target: string) => void = unlinkSync,
  //: The landing reader, for the same reason: the UNREADABLE-regular and
  //: METADATA-error arms (tri-state `objectType`) cannot be built from the real
  //: filesystem as root. `stat` is the injected metadata reader BELOW the
  //: classifier so a test exercises `objectIsRegular`'s OSError mapping.
  readRaw?: (p: string) => string | undefined,
  objectType?: (p: string) => boolean | undefined,
  stat: (p: string) => ReturnType<typeof lstatSync> = lstatSync,
): ClaimPathClear {
  const readLanded = readRaw ?? ((p: string) => {
    try {
      if (!stat(p).isFile()) return undefined;
      return readFileSync(p, "utf8");
    } catch {
      return undefined;
    }
  });
  const classify = objectType ?? ((p: string) => objectIsRegular(p, stat));
  let before: ReturnType<typeof lstatSync>;
  try {
    before = lstatSync(path);
  } catch (err) {
    return (err as NodeJS.ErrnoException)?.code === "ENOENT" ? "gone" : "refused";
  }
  if (before.isFile()) return "refused";  // a possible holder: never remove one here
  if (before.isDirectory()) {
    try {
      rmdirSync(path);  // an EMPTY directory; refuses ENOTEMPTY otherwise
      return "done";
    } catch (err) {
      return (err as NodeJS.ErrnoException)?.code === "ENOENT" ? "gone" : "refused";
    }
  }
  // Everything else — a symlink, a FIFO, a socket, a device — is MOVED ASIDE
  // first. `rename` is the CAS: after it, whatever this call is about to drop is
  // whatever it can see, and no peer can swap it out from under the decision.
  // ⚠️ The `.tmp-` infix is load-bearing: the scratch sweeper collects abandoned
  // `*.tmp-*` files under the spool root by mtime.
  const quarantine = `${path}.tmp-clear-${process.pid}-${randomToken()}`;
  const marker = markUnresolved(path, quarantine, true);
  if (marker === undefined) return "held";
  try {
    rename(path, quarantine);
  } catch (err) {
    clearMarker(marker);
    return (err as NodeJS.ErrnoException)?.code === "ENOENT" ? "gone" : "refused";
  }
  // The metadata read is the authority for "may I delete this?": an error there
  // is UNKNOWN (tri-state), never proof of a non-regular object (#14508 follow-up).
  // Only a positive non-regular answer (or ENOENT) may unlink.
  const landedRaw = readLanded(quarantine);
  const landedKind: boolean | undefined =
    landedRaw !== undefined ? true : classify(quarantine);
  if (landedRaw !== undefined) {
    // ⛔ A PEER'S CLAIM LANDED IN THE WINDOW. It was not a claim when we looked and
    // it is one now, so it is put BACK (`linkSync` cannot replace a newer object)
    // and the answer is `held`: there is a holder to honour, which is not the same
    // thing as an unclearable path.
    disposeQuarantine(quarantine, landedRaw, path, "<not a claim we judged>");
    return "held";
  }
  if (landedKind !== false) {
    // ⛔ A REGULAR FILE WE COULD NOT READ IS A POSSIBLE HOLDER, NOT JUNK — and so
    // is one whose metadata could not be read (`undefined`/unknown is NOT proof of
    // type). `landedRaw` is `undefined` for TWO different facts and only one of
    // them says "drop it": *not a regular file* (a symlink/FIFO/socket/device —
    // corruption) and *a regular file whose bytes could not be had* (`EMFILE`,
    // `EIO`, `EACCES` after a mode drift). The second is a PEER'S CLAIM that
    // arrived in the window; `unlink`ing it lets this process win the next
    // `linkSync`, so two holders coexist for up to `ttlMs / 3` — silently. That is
    // the class the `filelock` advisory GHSA-fq56-3cx3-fjxp describes, and it
    // inverts the doctrine `acquireDrainClaim` states below: a regular claim we
    // could not read is HONOURED (`undefined` = somebody holds it) and never
    // unlinked (#14480 review, F3). The Python twin carries the same branch, and
    // the restore itself never deletes the object it promised to honour: a refused
    // `linkSync` renames it back while the path is free, and preserves it
    // otherwise. If even that fails with the path vacant, leave the fail-closed
    // marker so a later acquire cannot win the vacancy (review follow-up).
    restoreQuarantine(quarantine, path, link, rename, marker);
    return "held";
  }
  try {
    unlink(quarantine);
  } catch (error) {
    // ⛔ `refused` here would be a lie, and an expensive one (review at
    // `1a0c29c3`, P2 — reproduced on the Python twin: `refused` while the claim
    // path was already free). The `rename` above VACATED the claim path; the only
    // thing this `unlinkSync` was for is the aside copy of junk nobody could ever
    // hold. `refused` makes `acquireDrainClaim` record an obstruction, and
    // `flushSpool` then runs the WHOLE PASS UNCLAIMED — the two-drainer window this
    // module exists to close — over a spool root that is perfectly writable, with a
    // durable reason that is not true. `done` is the measured answer, and the
    // leftover is collected by the same `*.tmp-*` mtime sweep the comment above the
    // rename names, so it is bounded.
    warn(`the cleared obstruction at ${path} could not be deleted from the ` +
      `quarantine (${(error as Error)?.message ?? error}); the claim path is FREE ` +
      `and the leftover is left to the scratch sweeper`);
  }
  clearMarker(marker);
  return "done";
}

/**
 * Take the spool's drain claim, or `undefined` when another holder has it.
 *
 * `undefined` is NOT an error: it is the correct answer for the second of two
 * concurrent drains, and the caller must treat it as "do nothing this pass".
 *
 * The create is `linkSync` — atomic create-if-absent, and the target becomes
 * visible WITH ITS FULL CONTENT because the content is written to a temp file
 * first. `rename` would REPLACE an existing target (both processes "win"), and
 * plain `wx` gives a window where a reader sees a zero-length claim and reads it
 * as corrupt while the holder is mid-write. Renewal uses `rename` (atomic
 * replace) for the mirror-image reason: a reader must never see a torn record.
 */
export function acquireDrainClaim(
  dir: string,
  opts: {
    leg: string;
    ttlMs?: number;
    nowMs?: number;
    host?: string;
    bootId?: string;
    alive?: (pid: unknown) => boolean;
    /** ⛔ Set to `{ raced: true }` when the two attempts were lost to a PEER's
     *  takeover rather than to an environment that cannot hold a claim. The
     *  caller must then fail CLOSED (treat it as held): the path is momentarily
     *  empty because the winner is installing, not because nothing can be written
     *  (#14423 review, P2). Mirrors the Python leg, where any `None` from
     *  `acquire` is `held_by_claim`. */
    state?: {
      raced: boolean;
      /** ⛔ Set when an UNRESOLVED takedown claims path is empty because a possible
       *  live claim could not be restored and is preserved in the quarantine (or a
       *  like marker is already present). The caller must fail CLOSED: a contender
       *  must not win the vacant name beside that claim (#14508 follow-up). */
      unresolved?: boolean;
      /** ⛔ Set when SOMETHING sits at the claim path that is not a claim record and
       *  cannot be cleared (a non-empty directory, a FIFO, a device). `undefined`
       *  cannot carry this: the caller must answer it DIFFERENTLY from both "a
       *  regular claim we could not read" (fail CLOSED — it may be a live holder)
       *  and "a lost race, the path is momentarily empty" (fail CLOSED — a peer is
       *  installing). This one is the opposite: there is no holder to honour, and
       *  reporting contention would name a process that does not exist and wedge
       *  the spool FOREVER, which #14350 forbids. Mirrors `capture_spool.py`'s
       *  `S_ISREG` branch, which discriminates the same three causes
       *  (#14423 cycle-7 review, P1: the Pi leg collapsed them into `heldByClaim`). */
      obstruction?: string;
    };
    /** ⛔ TEST SEAM for the ORDER of the dispose paths (`release`, and `renew`'s
     *  compare-and-swap). The not-ours
     *  release must take NO destructive step, and that is a fact about which
     *  function was CALLED — not about the bytes afterwards: a rename + restore
     *  preserves the inode, the mtime and the content, so the pre-fix order is
     *  byte-indistinguishable from the fixed one whenever no third process fills
     *  the gap (#14423 review, cycle 7: reverting `release` to takedown-first left
     *  the whole suite green, including two release tests). The Python leg asserts
     *  the same fact by monkeypatching `_takedown`; this is the Pi equivalent.
     *  `renew` uses it too, so the CAS's window (peer claims between our takedown
     *  and our install) can be driven from this leg instead of only inferred. */
    takedown?: (
      path: string, token: string,
    ) => TakedownResult;
    /** ⛔ TEST SEAM for the ACQUIRE LOOP's own takedown — distinct from `takedown`
     *  above, which the not-ours-release test expects NOT to fire while acquiring a
     *  stale claim. The in-loop UNRESOLVED arm (a takedown whose restore fails must
     *  not retry into the now-vacant name) cannot be driven from the real filesystem
     *  without injecting the restore refusal. */
    acquireTakedown?: (
      path: string, token: string,
    ) => TakedownResult;
    /** ⛔ TEST SEAM for `reclaim`'s takedown: the attribution arms (path occupied
     *  by a peer vs vacant with a preserved quarantine) cannot be reached from the
     *  real filesystem — an occupied path makes the real restore answer `true`. */
    /** ⛔ TEST SEAM for the post-publication marker re-check: runs immediately
     *  after a successful `linkSync(tmp, path)` and before the post-link re-check,
     *  so a test can publish an unresolved marker inside the scan→link window. */
    afterLink?: () => void;
    reclaimTakedown?: (
      path: string, token: string,
    ) => TakedownResult;
    /** ⛔ TEST SEAM for the OBSTRUCTION CLEAR's window — the same reason `takedown`
     *  exists above. `clearUnusableClaimPath` takes a `rename` seam already, and a
     *  test can only stand inside the window that opens between the caller's look
     *  and the removal by SUPPLYING that seam through `acquireDrainClaim`'s call.
     *  Without it the primitive can be pinned but the DISPOSITION cannot: the
     *  `held` arm is the whole difference between "somebody holds it, do nothing"
     *  and "run the pass UNCLAIMED beside a live claim", and the Python twin's
     *  end-to-end test (`test_a_peer_claim_landing_in_the_clear_window_is_NOT_an
     *  _unclaimed_pass`) had no Pi counterpart (#14480 review, F2). */
    clearClaimPath?: (path: string) => ClaimPathClear;
  },
): DrainClaim | undefined {
  const ttlMs = opts.ttlMs ?? DRAIN_CLAIM_TTL_MS;
  const host = opts.host ?? thisHost();
  const bootId = opts.bootId ?? readBootId();
  const alive = opts.alive ?? pidAlive;
  const path = drainClaimPathFor(dir);
  const markRaced = (): void => {
    if (opts.state) opts.state.raced = true;
  };
  try {
    mkdirSync(dir, { recursive: true, mode: 0o700 });
  } catch {
    // An unmakeable spool root cannot hold a spool entry either, so the pass
    // about to run can only report the broken spool. Run UNCLAIMED rather than
    // hide that report (the false-PASS direction is the worse error) — and say
    // so on the summary.
    return undefined;
  }
  // An UNRESOLVED takedown marker with the path vacant may still have a LIVE
  // holder behind it: fail closed so no contender wins the vacant name beside it.
  // ⛔ Re-checked on EVERY attempt (not just once before the loop): a marker
  // written between attempts must not let the next `linkSync` install into the
  // now-vacant path.
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const scan = unresolvedQuarantinePresent(dir);
    if (scan !== false) {
      if (scan === undefined) {
        try { accessSync(dir, fsConstants.X_OK); } catch { return undefined; }
      }
      if (opts.state) opts.state.unresolved = true;
      return undefined;
    }
    const nowMs = opts.nowMs ?? Date.now();
    const token = randomToken();
    const record: DrainClaimRecord = {
      version: DRAIN_CLAIM_VERSION,
      token,
      leg: opts.leg,
      pid: process.pid,
      host,
      ...(bootId ? { boot_id: bootId } : {}),
      started_at: nowMs,
      expires_at: nowMs + ttlMs,
    };
    const tmp = join(dir, `${DRAIN_CLAIM_FILE}.tmp-${process.pid}-${token}`);
    try {
      writeFileSync(tmp, `${JSON.stringify(record)}\n`, { mode: 0o600 });
      linkSync(tmp, path);
      if (opts.afterLink) opts.afterLink();
    } catch (err) {
      const code = (err as NodeJS.ErrnoException)?.code;
      if (code !== "EEXIST") {
        try { unlinkSync(tmp); } catch { /* best effort */ }
        return undefined;
      }
      try { unlinkSync(tmp); } catch { /* best effort */ }
      let raw: string | undefined;
      try {
        // Same `lstat` gate as `readDrainClaim` (a FIFO would block here too).
        raw = lstatSync(path).isFile() ? readFileSync(path, "utf8") : undefined;
      } catch {
        raw = undefined;
      }
      let parsed: unknown;
      try {
        parsed = raw === undefined ? undefined : JSON.parse(raw);
      } catch {
        parsed = undefined;
      }
      if (!claimIsStale(parsed, { nowMs, host, bootId, alive })) return undefined;
      if (raw === undefined) {
        // The read failed. ⛔ WHAT KIND OF OBJECT IS THERE decides whether we may
        // delete it: a transient local error (EMFILE, EIO, EACCES after a mode
        // drift) on a perfectly good REGULAR file is NOT evidence that the file is
        // junk. The doctrine everywhere else here is "unprovable reads as ALIVE",
        // so a regular claim we could not read is HONOURED (`undefined` = somebody
        // holds it) and never unlinked — routing it to the clear path deleted a
        // LIVE claim (review P0).
        let mode: ReturnType<typeof lstatSync> | undefined;
        try {
          mode = lstatSync(path);
        } catch {
          mode = undefined;  // it vanished (a peer released); retry the link
        }
        if (!mode) { markRaced(); continue; }
        if (mode.isFile()) return undefined;
        // A directory, symlink, FIFO/socket or device: corruption, not a holder.
        // Leaving it would `EEXIST` every future attempt — a permanent block.
        const cleared = (opts.clearClaimPath ?? clearUnusableClaimPath)(path);
        if (cleared === "refused") {
          if (opts.state) opts.state.obstruction = path;
          return undefined;
        }
        if (cleared === "held") {
          // A peer's claim appeared in the window and was put back: there IS a
          // holder, so answer CONTENTION (no obstruction marker). Reporting it as
          // an obstruction ran the pass UNCLAIMED beside a live claim.
          //
          // ⛔ "HELD" WITH NOTHING AT THE PATH IS A FAILED RESTORE (review, cycle 16,
          // P1): the object is the only copy and now sits in the quarantine, so the
          // caller's `readDrainClaim` arm finds no record and would fall through to
          // its UNCLAIMED arm. Mark the lost race instead, so the caller fails CLOSED
          // and does not name a holder it cannot see.
          if (!pathPresent(path)) {
            if (unresolvedQuarantinePresent(dir) !== false) {
              if (opts.state) opts.state.unresolved = true;
            } else {
              markRaced();
            }
          }
          return undefined;
        }
        // `gone` / `done`: the path changed, so RETRY — the next tick either installs
        // our claim or judges whatever a peer put there.
        // ⛔ AND IT IS A LOST RACE, so it is MARKED like every other one. This was
        // the only lost-race arm that did not: two exhausted attempts that way left
        // `state` empty and the path empty, so `flushSpool` read it as "this root
        // cannot hold a claim", ran the whole pass UNCLAIMED, and stamped
        // `claimUnavailable` with the default reason — "the spool root cannot hold
        // a claim" — which is FALSE (the root is fine; the object moved). The
        // Python twin fails closed in the same state (`acquire` → `None` →
        // `held_by_claim`). Reachability is narrow (two consecutive vanishes), which
        // is why this stayed a P3 rather than a P1 (#14480 review, F4).
        markRaced();
        continue;
      }
      // ATOMIC TAKEDOWN, then verify in quarantine — see `takedownClaim`.
      const moved = (opts.acquireTakedown ?? takedownClaim)(path, token);
      if (moved === TAKEDOWN_UNRESOLVED) {
        // A possible live claim is preserved in the quarantine and could not be
        // restored: fail CLOSED rather than retry into the vacant name.
        if (opts.state) opts.state.unresolved = true;
        return undefined;
      }
      if (!moved || moved === TAKEDOWN_RESTORED || moved === TAKEDOWN_UNMOVED) {
        markRaced();
        continue;  // peer moved it / claim restored or unmoved; next attempt decides
      }
      if (!disposeQuarantine(moved.quarantine, moved.raw, path, raw)) {
        // We displaced a NEWER claim than the one we judged stale. It is
        // restored; give up this tick — and this is a LOST RACE, so the path may
        // be momentarily empty while the winner installs (see `state.raced`).
        // ⛔ UNLESS both restores failed with the path vacant: then
        // `disposeQuarantine` wrote the unresolved marker and the honest state is
        // unresolved (mirroring Python's report-time check), not a lost race.
        if (!pathPresent(path) && unresolvedQuarantinePresent(dir) !== false) {
          if (opts.state) opts.state.unresolved = true;
        } else {
          markRaced();
        }
        return undefined;
      }
      // The stale claim IS gone and our own `linkSync` never landed, so the path is
      // empty for the same reason as every other lost takeover: a peer is
      // installing. ⛔ THIS ARM WAS MISSED by the first cut of `state.raced`
      // (#14423 cycle-6 review, P2) — it fell through to the loop-end `undefined`,
      // which `flushSpool` read as "the root cannot hold a claim" and ran the pass
      // UNCLAIMED beside that peer.
      markRaced();
      continue;
    }
    try { unlinkSync(tmp); } catch { /* best effort */ }
    if (unresolvedQuarantinePresent(dir) !== false) {
      // ⛔ POST-PUBLICATION RE-CHECK (review): the marker scan before `linkSync`
      // and the `linkSync` itself are separate syscalls, so an unresolved
      // publication landing between them must not leave OUR fresh claim standing
      // beside the preserved quarantine. Withdraw OUR OWN claim through the SAME
      // CAS `release()` uses (read token, take aside, byte-compare, restore on
      // mismatch) — never a bare `unlinkSync` that could delete a peer's
      // replacement claim — and mark the unresolved state for the caller.
      try {
        if (lstatSync(path).isFile()) {
          const rawNow = readFileSync(path, "utf8");
          const parsed = JSON.parse(rawNow) as unknown;
          if (parsed && typeof parsed === "object" &&
              (parsed as Record<string, unknown>).token === token) {
            const moved = takedownClaim(path, token);
            if (moved && moved !== TAKEDOWN_UNRESOLVED && moved !== TAKEDOWN_RESTORED &&
                moved !== TAKEDOWN_UNMOVED) {
              disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
            }
          }
        }
      } catch {
        /* best effort; fail closed below */
      }
      if (opts.state) opts.state.unresolved = true;
      return undefined;
    }
    if (claimRecordToken(path) !== token) {
      markRaced();
      return undefined;
    }
    let renewedAt = nowMs;
    return {
      token,
      renew(nowMsArg?: number): boolean {
        const at = nowMsArg ?? Date.now();
        // Read the RAW record first: the CAS below compares BYTES, and a
        // re-serialised object is not proof of what was on disk. lstat-gated, so a
        // FIFO at the claim path cannot hang the refresh (the Python twin's
        // `read_claim` had that bug; see `readDrainClaim`).
        let rawNow: string;
        try {
          if (!lstatSync(path).isFile()) return false;
          rawNow = readFileSync(path, "utf8");
        } catch {
          return false;
        }
        let current: unknown;
        try {
          current = JSON.parse(rawNow);
        } catch {
          return false;
        }
        if (!current || typeof current !== "object" || Array.isArray(current)) return false;
        if ((current as Record<string, unknown>).token !== token) return false;
        // ⛔ An ALREADY-EXPIRED claim is never resurrected (review finding): a
        // holder that overran its lease is still the token owner on disk and must
        // not overwrite the successor a peer legitimately installed.
        const expires = (current as Record<string, unknown>).expires_at;
        if (typeof expires === "number" && at >= expires) return false;
        // ⛔ THE REFRESH IS A COMPARE-AND-SWAP ON THE INODE, not a read followed by
        // a `rename`. The earlier version read, renamed, and then READ BACK to
        // verify — which reads the bytes this process just wrote, so it always
        // matched and the guard was vacuous. The race it claimed to cover is real
        // (a peer whose takeover lands between our read and our rename has its
        // fresh claim clobbered, and both processes then hold the spool for up to
        // `ttl/3`), and the trigger is a renewal landing at the deadline. Reusing
        // `takedownClaim` (the same arbiter `acquire` uses) and installing the
        // refresh with `linkSync` makes the window a real CAS: `EEXIST` means a
        // peer claimed in it and THEIR claim stands, which is the safe direction.
        // The Python twin states the same reasoning; this is one protocol (R6).
        // ⛔ THE SAME SEAM `release` USES, for the same reason: the CAS's window
        // (between our takedown and our install) is a fact about ORDER, and without
        // a way to stand inside it a test can only pin the primitive. The Python
        // twin's window test monkeypatches `_takedown`; this is the Pi equivalent
        // (#14423 cycle-7 review, P2 — the earlier Pi test called `linkSync`
        // directly, so reverting this line to `renameSync` left it green).
        const moved = (opts.takedown ?? takedownClaim)(path, token);
        if (!moved || moved === TAKEDOWN_UNRESOLVED || moved === TAKEDOWN_RESTORED ||
            moved === TAKEDOWN_UNMOVED) {
          return false;
        }
        if (moved.raw !== rawNow) {
          // We displaced a NEWER record than the one we judged — dispose puts it
          // back, and we are no longer the holder.
          disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
          return false;
        }
        const next: DrainClaimRecord = {
          ...record,
          started_at: record.started_at,
          expires_at: at + ttlMs,
        };
        const tmpPath = join(dir, `${DRAIN_CLAIM_FILE}.tmp-${process.pid}-${token}`);
        try {
          writeFileSync(tmpPath, `${JSON.stringify(next)}\n`, { mode: 0o600 });
          try {
            linkSync(tmpPath, path);  // create-if-absent: a peer's claim is never clobbered
          } finally {
            try { unlinkSync(tmpPath); } catch { /* best effort */ }
          }
        } catch (err) {
          if ((err as NodeJS.ErrnoException).code === "EEXIST") {
            // A peer holds the claim now. Their record STANDS; ours is obsolete.
            disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
            return false;
          }
          // A failed WRITE is not "not ours" (review finding): reporting it as a
          // lost claim aborts a pass that still owns the spool AND parks the claim
          // with a live pid, so every later pass reads `heldByClaim` for up to the
          // full lease while the operator is told a peer took it. Put ours BACK
          // through the one restore that never deletes the only copy; the marker is
          // published BEFORE the restore attempt and removed on success.
          restoreQuarantine(moved.quarantine, path);
          return claimRecordToken(path) === token;
        }
        disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
        renewedAt = at;
        return true;
      },
      renewIfDue(nowMsArg?: number): boolean {
        const at = nowMsArg ?? Date.now();
        if (at - renewedAt < ttlMs / 3) return true;
        return this.renew(at);
      },
      reclaim(nowMsArg?: number): ReclaimOutcome {
        const at = nowMsArg ?? Date.now();
        let rawNow: string;
        try {
          if (!lstatSync(path).isFile()) return "takeover";
          rawNow = readFileSync(path, "utf8");
        } catch {
          // A vacant path with an ACTIVE unresolved marker is the failed-restore
          // state, not a peer takeover: keep the cause truthful.
          return unresolvedQuarantinePresent(dir) !== false ? "write_failed" : "takeover";
        }
        let parsed: unknown;
        try {
          parsed = JSON.parse(rawNow);
        } catch {
          return "takeover";
        }
        if (!parsed || typeof parsed !== "object"
            || (parsed as Record<string, unknown>).token !== token) {
          return "takeover";  // a peer's record: their claim stands
        }
        // The same CAS `renew` uses: move aside, compare the bytes we judged,
        // install with `link` so a peer that claimed in the window is never clobbered.
        const moved = (opts.reclaimTakedown ?? takedownClaim)(path, token);
        if (moved === TAKEDOWN_RESTORED || moved === TAKEDOWN_UNMOVED) {
          // The unreadable regular claim was PUT BACK, or it could not be moved
          // aside at all: classify the record at the path rather than blaming a
          // peer that does not exist.
          return restoredLeaseState(path, token, at);
        }
        if (moved === TAKEDOWN_UNRESOLVED) {
          // Path vacant -> the unresolved claim is preserved in quarantine; path
          // OCCUPIED -> someone else's record stands there (classify it, don't
          // blanket-blame the write).
          return pathPresent(path) ? restoredLeaseState(path, token, at) : "write_failed";
        }
        if (!moved) return "takeover";
        if (moved.raw !== rawNow) {
          disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
          return "takeover";
        }
        const fresh: DrainClaimRecord = {
          ...record,
          started_at: record.started_at,
          expires_at: at + ttlMs,
        };
        try {
          // ⛔ The quarantined bytes are the CAS evidence and the RESTORE source: they
          // are never rewritten. The fresh record goes to a scratch name and is
          // installed with `linkSync` (create-if-absent), so a peer that claimed in the
          // window keeps its claim.
          const tmpPath = join(dir, `${DRAIN_CLAIM_FILE}.tmp-${process.pid}-${token}`);
          writeFileSync(tmpPath, `${JSON.stringify(fresh)}\n`, { mode: 0o600 });
          try {
            linkSync(tmpPath, path);
          } finally {
            try { unlinkSync(tmpPath); } catch { /* best effort */ }
          }
        } catch {
          // Put back the record we moved aside: never lose a lease to a failed
          // refresh, through the one restore that never deletes the only copy. The
          // marker is published BEFORE the restore attempt.
          const restoredOk = restoreQuarantine(moved.quarantine, path);
          if (!restoredOk && !pathPresent(path)) {
            return "write_failed";
          }
          // ⛔ A FAILED WRITE IS NOT "NOT OURS" (#14518), AND IT IS NOT A
          // TAKEOVER EITHER (#14518 follow-up). The restore puts the OLD record
          // back — ours, but with its OLD `expires_at`. If that lease has already
          // expired, a contender at this clock can take it over while this pass
          // drains beside it, so the pass may proceed ONLY when the restored
          // lease is still OURS and UNEXPIRED. Keep the write failure distinct
          // so the operator is not told a peer took it over.
          return restoredLeaseState(path, token, at);
        }
        disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
        renewedAt = at;
        return "rearmed";
      },
      release(): boolean {
        // ⛔ A NOT-OURS RELEASE TOUCHES NOTHING — it reads and compares BEFORE it
        // moves anything (mirror of `tortoise/drain_claim.py`'s `release`, added in
        // the same review cycle: the two legs must not diverge on the property the
        // module docstring states). Taking the successor's claim aside first made
        // this promise false in a THREE-process interleaving: a third process
        // installing into the momentarily-empty path made the restore `linkSync`
        // fail `EEXIST`, and the successor's quarantined bytes were then unlinked —
        // a live claim destroyed by a release that was trying to be polite
        // (#14423 cycle-6 review, P2; reproduced with these seams).
        let rawNow: string;
        try {
          if (!lstatSync(path).isFile()) return false;
          rawNow = readFileSync(path, "utf8");
        } catch {
          return false;  // gone, unreadable, or not a regular file: nothing to release
        }
        let parsed: unknown;
        try {
          parsed = JSON.parse(rawNow);
        } catch {
          return false;
        }
        if (!parsed || typeof parsed !== "object"
            || (parsed as Record<string, unknown>).token !== token) {
          return false;  // not ours: leave it exactly where it is
        }
        // Ours. The takedown's quarantine compare is what makes the disposal safe
        // against a peer that replaces the record between the read above and the
        // rename below.
        const moved = (opts.takedown ?? takedownClaim)(path, token);
        if (!moved || moved === TAKEDOWN_UNRESOLVED || moved === TAKEDOWN_RESTORED ||
            moved === TAKEDOWN_UNMOVED) {
          return false;
        }
        if (moved.raw !== rawNow) {
          disposeQuarantine(moved.quarantine, moved.raw, path, "\u0000<not-ours>");
          return false;
        }
        disposeQuarantine(moved.quarantine, moved.raw, path, rawNow);
        return true;
      },
    };
  }
  return undefined;
}

function randomToken(): string {
  // 16 hex chars, the same width the Python leg mints — an OWNERSHIP value, not
  // a secret, so `Math.random` would do, but a per-leg-predictable token makes a
  // confused-deputy delete conceivable for no gain.
  let out = "";
  for (let i = 0; i < 16; i += 1) {
    out += Math.floor(Math.random() * 16).toString(16);
  }
  return out;
}

/**
 * #2100: how many entries are PENDING — a READ-ONLY count for the health line.
 *
 * "Pending" is what the drain would still try: an entry that is neither
 * TERMINAL (kept forever, never retried — #7708) nor FILED (the server already
 * accepted exactly this content; the entry is kept, not unlinked). Counting raw
 * meta files counts OCCUPANCY, and on a normal box every filed session stays in
 * `entries/` until the count ceiling evicts it — so an occupancy count reads
 * `DRAINING (n)` on a perfectly healthy box, makes `OK (0 queued)`
 * unreachable, and can never self-clear a stale `BLOCKED` marker.
 *
 * Deliberately NOT `listSpoolEntries`: that one is the drain's scanner, and it
 * REPAIRS as it reads (it records `corrupt_entry` discards and quarantines the
 * metas it cannot parse). A status line printed on every `session_start` must
 * not mutate the spool it is describing — a health check that deletes things is
 * its own defect — and it must not append a ledger line per session to a spool
 * it cannot read.
 * @returns the pending count, or `undefined` when the spool cannot be LISTED
 *   (any error other than ENOENT). An unreadable directory is NOT an empty one
 *   — the same rule `listSpoolEntries` follows with `DISCARD_SPOOL_UNREADABLE`,
 *   and the reason it matters here is that a transient EACCES/EMFILE read as
 *   "nothing pending" would both print `OK` and let the self-heal OVERWRITE the
 *   durable block marker with `ok` (found in review cycle 2).
 */
export function countPendingEntries(dir: string): number | undefined {
  let names: string[];
  try {
    names = readdirSync(entriesDir(dir));
  } catch (err) {
    // ENOENT is an absent spool: nothing has been captured, which IS empty.
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return 0;
    return undefined; // unreadable is not empty
  }
  let pending = 0;
  for (const name of names) {
    if (!name.endsWith(".meta.json")) continue;
    let meta: SpoolMeta | undefined;
    try {
      meta = JSON.parse(readFileSync(join(entriesDir(dir), name), "utf8")) as SpoolMeta;
    } catch {
      meta = undefined;
    }
    // A meta we cannot read is UNKNOWABLE, not absent: count it conservatively
    // (it may be waiting) and leave the repair to the drain's own scan.
    if (!meta || typeof meta !== "object") {
      pending += 1;
      continue;
    }
    if (
      typeof meta.session_id !== "string" ||
      !meta.session_id ||
      name !== `${entryKey(meta.session_id)}.meta.json`
    ) {
      // A meta whose file name disagrees with its `session_id` is the same
      // unknowable/corrupt class `listSpoolEntries` collects as pending (#14359).
      pending += 1;
      continue;
    }
    if (terminalMarker(meta) !== undefined) continue;
    if (entryFiled(meta)) continue;
    pending += 1;
  }
  return pending;
}

/** Read the recorded per-box status. Absent/corrupt reads as `undefined` (the
 *  health line then falls back to what the spool itself proves).
 *
 *  ⛔ `lstatSync` FIRST, AND ONLY A REGULAR FILE IS READ — the Python twin
 *  (`capture_spool.read_capture_status`) carries the same gate for the same
 *  reason. This read sits on the DRAIN path: `recordOutcome` calls it while the
 *  one-drainer claim is HELD, and `flushSpool` releases the claim only after
 *  the pass returns, so a FIFO (or a socket) at `status.json` used to block
 *  `open(2)` FOREVER *inside the claimed section* — the spool stayed claimed
 *  until its lease was judged stale, and `captureHealthLine` blocked on the same
 *  path, so the health line hung instead of reporting the box. It is the object
 *  class `readDrainClaim` already gates on the CLAIM file (cycle-5 P1), applied
 *  to the status file this PR is what put on the drain path (#14480 review, P1).
 *
 *  ⚠️ STATED RESIDUAL: `lstatSync` → `readFileSync` is a REPLACE WINDOW, and CERT C
 *  `FIO32` ("Prevent Blocking on Special Files") names it — the check and the open
 *  are two syscalls, so an object swapped for a FIFO between them still blocks. The
 *  race-free form is `open(O_RDONLY|O_NONBLOCK)` then `fstat` the FD (what `xz`'s
 *  `file_io.c` does). Not adopted HERE deliberately: `readDrainClaim` gates the CLAIM
 *  file the same way and the two legs of this feature must be one mechanism. The
 *  exposure is a local writer replacing the box's own `status.json` with a FIFO,
 *  which is already a box-takeover primitive. `fifo(7)` and CERT `FIO32` are the
 *  sources.
 */
export function readCaptureStatus(dir: string): CaptureStatus | undefined {
  const path = statusPathFor(dir);
  try {
    if (!lstatSync(path).isFile()) return undefined;
    const parsed = JSON.parse(readFileSync(path, "utf8")) as CaptureStatus;
    return parsed && typeof parsed === "object" ? parsed : undefined;
  } catch {
    return undefined;
  }
}

/** Record the per-box status. Best-effort: local bookkeeping must never fail a
 *  capture path (the same contract as `recordDiscard`). */
export function writeCaptureStatus(dir: string, status: CaptureStatus): void {
  try {
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    atomicWrite(statusPathFor(dir), `${JSON.stringify(status, null, 2)}\n`);
  } catch {
    // a health line that cannot be persisted is not a capture failure
  }
}

/**
 * #2100: the ONE per-box health line.
 *
 * An operator (or `pr-doctor`, or whoever reads the lane log after it produced
 * 259 B) must be able to tell a BLOCKED box from an idle one. The line is
 * printed once per `session_start` and again whenever a drain discovers a new
 * quota refusal.
 *
 * `queued` is the number of PENDING entries (see `countPendingEntries`) —
 * recomputed from the spool on every call — and the recorded marker is only
 * trusted while entries are still waiting, so a marker left behind by a quota
 * that has since lifted, or by the Python leg draining the same directory,
 * cannot keep claiming a block. Nothing pending is always `ok` (nothing is
 * blocked), and the marker is cleared when that is observed — including when
 * every remaining entry turned TERMINAL, which is a refusal with no quota
 * behind it. A spool that cannot be LISTED is `unreadable` and is never
 * reported as empty, nor healed.
 */
export interface CaptureHealth {
  state: CaptureState;
  queued: number;
  status?: number;
  line: string;
}

/** Rows in the store-sync backstop's dead-letter substrate. A missing file is
 *  0 (no drops), never an error: the health line must not fail because a
 *  bookkeeping file is absent. */
export function countStoreSyncDeadLetters(dir: string): number {
  try {
    const path = join(dir, "dead-letter.jsonl");
    if (!existsSync(path)) return 0;
    return readFileSync(path, "utf8").split("\n").filter((l) => l.trim()).length;
  } catch {
    return 0;
  }
}

/**
 * The per-box capture health line.
 *
 * `storeSyncDir` names the store-sync cursor store, whose DEAD LETTERS are
 * included in the line: a permanent refusal there crosses a per-file cursor, so
 * those turns can never re-ship — and the count otherwise exists only in the
 * worker's receipt, which the extension throws away (`stdio: "ignore"`). A
 * count nothing reads is a silent drop; this is the one line a user sees.
 */
export interface SweepStatus {
  ok: boolean;
  reason?: string;
  /** When the record was written (unix seconds). Consumed for PRECEDENCE: a
   *  record at or after this sweep's spawn time is the CLI's own name for the
   *  failure, and the extension must not replace it with its exit code. */
  at?: number;
}

/**
 * The last sweep's outcome, as the CLI persisted it.
 *
 * The extension spawns the worker with `stdio: "ignore"`, so the CLI's stderr —
 * where every post-spawn failure is named (`worker_status`, `no_receipt`, a
 * non-zero exit) — is discarded. Without this the box reports `capture: OK`
 * while the crash/kill recovery is inert: a dead backstop indistinguishable
 * from a working one. `undefined` means "no sweep has reported yet", which is
 * NOT a failure and must never be rendered as one.
 */
export function readSweepStatus(dir: string): SweepStatus | undefined {
  try {
    const path = join(dir, "sweep-status.json");
    if (!existsSync(path)) return undefined;
    const parsed: unknown = JSON.parse(readFileSync(path, "utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return undefined;
    const rec = parsed as Record<string, unknown>;
    const ok = rec.ok === true;
    const reason = typeof rec.reason === "string" && rec.reason ? rec.reason : undefined;
    const at = typeof rec.at === "number" && Number.isFinite(rec.at) ? rec.at : undefined;
    return { ok, reason, at };
  } catch {
    return undefined;
  }
}

/**
 * Record a sweep failure the CLI could not record itself.
 *
 * `sweep-status.json` is written by the CLI's own `main`, so a failure that
 * happens BEFORE it runs — `node` too old to parse the shipped worker, `node`
 * removed, a truncated artifact — writes NOTHING, and whatever an earlier
 * healthy sweep left stays on disk. That stale `ok: true` would render
 * `capture: OK` over a backstop that just died, which is the exact silent death
 * this seam exists to end. The extension is the only observer of the exit code,
 * so it records the failure rather than merely warning about it.
 *
 * Best-effort by contract: bookkeeping must never fail a sweep.
 */
export function recordSweepFailure(storeDir: string, reason: string): void {
  try {
    // 0o700/0o600 like every other `~/.tortoise` writer: the directory is
    // created here on the primary path (the CLI never ran, so it does not exist
    // yet), and a umask-derived 0755 would be the one place in the tree that is
    // world-readable.
    mkdirSync(storeDir, { recursive: true, mode: 0o700 });
    // `mkdirSync`'s `mode` applies ONLY when it creates the directory. The other
    // way this directory comes to exist is an EARLIER generation of this
    // extension, which created it with no mode at all (0755) — so on every
    // upgraded box the 0700 intent was silently unmet, permanently. Narrow the
    // existing one too; best-effort, inside the same try.
    try {
      chmodSync(storeDir, 0o700);
    } catch {
      // Windows / a directory we do not own: the write below still decides.
    }
    const payload = { version: 1, ok: false, reason, shipped: 0, at: Date.now() / 1000 };
    const tmp = join(storeDir, "sweep-status.json.tmp");
    writeFileSync(tmp, JSON.stringify(payload), { mode: 0o600 });
    renameSync(tmp, join(storeDir, "sweep-status.json"));
  } catch {
    // Nothing else to do: the health line simply keeps its previous reading.
  }
}

export function captureHealthLine(
  dir: string,
  opts: { apiKey?: string; storeSyncDir?: string; bounds?: SpoolBounds } = {},
): CaptureHealth {
  const base = spoolHealthLine(dir, opts);
  // The store is DERIVED from the spool root (both live under `~/.tortoise/`)
  // rather than from `homedir()`: a caller that hands in a temp spool — every
  // test does — must not read the machine's real cursor store (#3721).
  const storeDir = opts.storeSyncDir ?? join(dirname(dir), "store-sync");
  const deadLettered = countStoreSyncDeadLetters(storeDir);
  const sweep = readSweepStatus(storeDir);
  const parts: string[] = [];
  if (deadLettered > 0) parts.push(`${deadLettered} store-sync dead-lettered`);
  // A sweep that RAN and failed is strictly worse than a dead-letter count: the
  // backstop is inert. Absence of the file is "not yet reported", never a fault.
  if (sweep && !sweep.ok) {
    parts.push(`store-sync FAILED${sweep.reason ? ` (${sweep.reason})` : ""}`);
  }
  if (!parts.length) return base;
  return { ...base, line: `${base.line}, ${parts.join(", ")}` };
}

/** ONE read-only pass over `entries/`: the pending count AND the metas.
 *
 *  A health line needs two answers from the same directory — "how many captures
 *  would a drain still try?" (`countPendingEntries`) and "is the spool at a
 *  ceiling with nothing evictable?" (`spoolSaturated`) — and asking each with its
 *  own walk parsed every meta twice at the population the cap raise took
 *  1000 → 20 000. One scan, both answers. The Python leg's `_health_scan` is the
 *  twin.
 *
 *  `undefined` means the spool could not be LISTED (the same contract as
 *  `countPendingEntries`): an unreadable directory is not an empty one. A meta we
 *  cannot read still counts as PENDING (it may be waiting) and is EXCLUDED from
 *  the saturation metas — the same asymmetry the two separate walks had.
 */
function healthScan(
  dir: string,
): {
  pending: number;
  metas: SpoolMeta[];
  unreadableBytes: number;
  unreadableCount: number;
} | undefined {
  const { metas, discards, unreadable } = listSpoolEntries(dir, { repair: false });
  if (discards.some((d) => d.reason === DISCARD_SPOOL_UNREADABLE)) return undefined;
  let onDisk = 0;
  try {
    onDisk = readdirSync(entriesDir(dir)).filter((name) => name.endsWith(".meta.json")).length;
  } catch (err) {
    // ENOENT is an absent spool (0 files); anything else is unreadable.
    if ((err as NodeJS.ErrnoException | undefined)?.code !== "ENOENT") return undefined;
  }
  const pending =
    Math.max(0, onDisk - metas.length) +
    metas.filter((m) => terminalMarker(m) === undefined && !entryFiled(m)).length;
  // #12483: the third element is WHY the metas/ceiling asymmetry is no longer a
  // hole. A meta this leg cannot READ is retained and never evicted, so its
  // BYTES still count against the byte ceiling — returned here so the health line
  // reaches the same SATURATED verdict the write path reaches, without a second
  // walk. A meta it can read but not USE (invalid JSON, no `session_id`) is
  // COUNTED too (#14347 review F3): `listSpoolEntries` collects those stems
  // BEFORE its `repair` gate, so a read-only probe still sees the class it would
  // otherwise drop — and this scan passes `repair: false`, so it quarantines
  // nothing; the repairing scan (the drain) is what moves such an entry.
  // Mirrors `capture_spool._health_scan`.
  //
  // ⛔ THE COUNT ELEMENT IS THE OTHER HALF (#12483's "both ceilings"):
  // `metas.length` cannot see either unreadable class, so a health line that
  // counted only parsed metas described a spool of three entries as having none —
  // and the write path, which counts them, disagreed with it about one directory.
  return {
    pending,
    metas,
    unreadableBytes: unreadableEntryBytes(dir, unreadable),
    unreadableCount: unreadable.length,
  };
}

/**
 * ⛔ ONLY A PASS THAT **HELD** THE CLAIM MAY **CLEAR** THE DURABLE EXCLUSION FACT —
 * every other write CARRIES IT FORWARD. One function, because the rule is one rule.
 *
 * The rule was written as "a pass that holds the claim self-heals it", but the code
 * cleared it on ANY `attempted > 0` write, and the pass that writes most often never
 * asks for the claim at all: a TARGETED (live) pass takes no claim by design, so it
 * reports neither `claimUnavailable` nor `claimHeld`, and its fresh `ok` record — a
 * record with no claim field — DELETED the fact. The record is the SHARED
 * `<spool>/status.json`, so a targeted pass on this leg erased the warning the Python
 * leg's reader renders, reproducing exactly the false PASS the durable field exists to
 * remove (#14480 review, F1).
 *
 * @param next      the record this pass EARNED (quota/capacity/`ok`), or null when it
 *                  earned none — an empty or backoff-only spool writes nothing.
 * @param previous  what is on disk now.
 * @param summary   the pass's own claim observations.
 * @returns the record to write, or null for "write nothing".
 */
export function applyClaimPolicy(
  next: CaptureStatus | null,
  previous: CaptureStatus | undefined,
  summary: Pick<FlushSummary, "claimUnavailable" | "claimUnavailableReason" | "claimHeld">,
): CaptureStatus | null {
  const hadFact = Boolean(
    previous?.claim_unavailable || previous?.claim_unavailable_reason);
  if (summary.claimUnavailable) {
    // ⛔ THE EXCLUSION BEING OFF IS A DURABLE FACT, not a console line — a pass that
    // ran WITHOUT the one-drainer claim may have filed nothing, so every rule above
    // can write nothing, and the reason reached only stderr, which the firing path
    // DISCARDS (`session-start.sh`: `nohup … >/dev/null 2>&1 &`). The box then
    // reports `capture: OK`/`DRAINING` while N drainers POST into the same ceiling
    // (#14423 cycle-7 review, P1). Decorated rather than replacing, so a
    // quota-blocked box with a broken claim path keeps BOTH facts.
    return {
      ...(next ?? previous ?? { version: 1, state: "ok" }),
      claim_unavailable: true,
      claim_unavailable_reason: (summary.claimUnavailableReason
        || "the spool root cannot hold a claim").slice(0, 300),
      updated_at: new Date().toISOString(),
    } as CaptureStatus;
  }
  if (summary.claimHeld) {
    // ⛔ A PASS THAT HELD THE CLAIM CLEARS THE FACT EVEN IF IT ATTEMPTED NOTHING.
    // `attempted > 0` gates the `ok` record (an empty spool must not erase a recorded
    // refusal), which left the claim fields STRANDED: a pass holding the claim over an
    // empty/backoff-only spool wrote nothing, so the operator kept reading
    // `NO drain exclusion (<path>)` for an obstruction already removed (#14423
    // cycle-8 review, P2 — reproduced). One write, and only when there is something to
    // clear; `state`/`reason`/`status` are untouched, so quota-survives-an-empty-pass
    // still holds.
    if (next === null && hadFact) next = { ...previous } as CaptureStatus;
    if (hadFact && next) {
      delete next.claim_unavailable;
      delete next.claim_unavailable_reason;
      next.updated_at = new Date().toISOString();
    }
    return next;
  }
  if (next && hadFact) {
    // The pass did not ask for the claim (the targeted/live pass) and did not report
    // the exclusion as unavailable, so it has NO standing to clear the fact: carry it
    // onto the record it earned. `updated_at` stays this pass's, because the state
    // half of the record IS this pass's observation.
    next.claim_unavailable = true;
    // ⛔ `null` IS CARRIED BY NEITHER LEG: the Python twin tests `is not None`, so a
    // JSON `null` there is "no reason" — testing `!== undefined` here carried it and
    // made the same shared record render differently on the two legs (#14480 review,
    // P3).
    if (previous?.claim_unavailable_reason !== undefined
      && previous?.claim_unavailable_reason !== null) {
      next.claim_unavailable_reason = previous.claim_unavailable_reason;
    }
  }
  return next;
}

/** The operator-line term for the one claim arm that blocks PERMANENTLY — the
 *  Python twin's `_UNREADABLE_CLAIM_TEXT`, byte for byte, because the cross-leg
 *  parity test compares the FULL rendered line. */
const UNREADABLE_CLAIM_TEXT = "a regular file exists but could not be read";

/** Whether a REGULAR file sits at the claim path that this process cannot READ.
 *
 *  This is the one arm that blocks the drain PERMANENTLY. A regular claim file we
 *  cannot read is HONOURED, never taken over (`acquireDrainClaim`): a transient
 *  local error and a mode-`000` file are indistinguishable, so "unprovable reads as
 *  ALIVE" is the fail-closed answer. The consequence is that every pass returns
 *  `heldByClaim` with NO holder identity, nothing is attempted, and the spool stops
 *  moving until a human looks — and until now nothing told the human: the line read
 *  `capture: DRAINING (n queued)`, which describes a WORKING drain (#14480 review,
 *  P2; the Python twin is `drain_claim.claim_path_unreadable`).
 *
 *  ⛔ A LIVE PROBE, NOT A DURABLE FACT. The other claim-axis fact
 *  (`claim_unavailable`) is about a PAST pass, so it has to be recorded; this one is
 *  a property of the spool root at READ time, so the health line can simply ask. A
 *  probe cannot go stale: the term disappears the moment the file is cleaned up or
 *  its mode is fixed, and a dead lock (pid recycled, lease long expired) can never
 *  keep the warning alive.
 *
 *  Only a REGULAR file is opened (`lstatSync` first — opening a FIFO or a socket is
 *  the block this module already removed from the claim read), and `ENOENT` is
 *  answered `false`: a claim released between the two syscalls is not a stall.
 *
 *  ⛔ AND THAT IS A REPLACE WINDOW, NOT AN ABSOLUTE — stated rather than implied,
 *  because the sibling status gate (`readCaptureStatus`) carries the identical
 *  `lstat` → open exposure and states it: an object swapped for a FIFO between the
 *  two syscalls IS opened and this call then blocks. CERT C `FIO32` names exactly
 *  this TOCTOU and prescribes `O_RDONLY|O_NONBLOCK` then `fstat`/`S_ISREG` on the
 *  FD; deliberately not adopted here, so this probe and the status gate stay ONE
 *  mechanism with one stated residual, and because the box owner is by definition
 *  the only writer that could perform the swap (the confirmation review AT `bcb52e1d` —
 *  dated rather than round-cited, because the over-claiming sentence did not exist at any
 *  head cycle 19 reviewed; the earlier wording promised more than two syscalls can).
 */
export function claimPathUnreadable(dir: string): boolean {
  const claimPath = drainClaimPathFor(dir);
  try {
    if (!lstatSync(claimPath).isFile()) return false;
  } catch {
    return false;
  }
  let fd: number;
  try {
    fd = openSync(claimPath, "r");
  } catch (err) {
    return (err as NodeJS.ErrnoException | undefined)?.code !== "ENOENT";
  }
  try {
    closeSync(fd);
  } catch {
    /* the answer is already known */
  }
  return false;
}

/**
 * Append the claim-axis facts to WHICHEVER verdict was chosen.
 *
 * ⛔ A TERM ON EVERY LINE, NOT A SIXTH PRECEDENCE STATE (#14480 review, F1). The
 * claim axis is a fact about the SPOOL ROOT — true whatever the queue is doing — so
 * a `SATURATED` box whose claim path is broken must read BOTH, exactly as a
 * quota-blocked one must. Applying it only to the final `DRAINING`/`OK` verdict
 * dropped it on the four early returns, and the case the durable fact exists for (a
 * capacity 429 with a backlog: `state: blocked` AND a broken claim path) is one of
 * those early returns. Mirrors `capture_spool._with_claim_term` byte for byte — the
 * cross-leg parity test compares the FULL rendered line.
 *
 * ⛔ TWO TERMS, TWO DIFFERENT KINDS OF FACT, and they must not be merged:
 *
 *  * `NO drain exclusion` — DURABLE and about a PAST pass: a pass ran without the
 *    one-drainer claim, and the reason reaches no one unless it is recorded (the
 *    firing hook discards stderr).
 *  * `drain claim UNREADABLE` — LIVE and about the PRESENT state: every pass honours
 *    a holder it cannot name and attempts nothing, so the spool stops moving until a
 *    human looks. That residual had no surface at all (#14480 review, P2), and it is
 *    probed rather than recorded because a recorded copy could outlive the
 *    condition.
 *
 * Order is fixed so the rendered line is byte-identical on both legs.
 */
function withClaimTerm(
  health: CaptureHealth,
  recorded: CaptureStatus | undefined,
  dir: string,
): CaptureHealth {
  const terms: string[] = [];
  if (recorded?.claim_unavailable) {
    const reason = recorded.claim_unavailable_reason;
    // ⛔ BYTE-IDENTICAL TO THE PYTHON LEG'S TERM, for EVERY value the record can
    // hold — not only for the shapes this leg happens to write. The Python twin
    // gates on `isinstance(reason, str) and reason`, so a non-string reason (a
    // hand-edited or foreign `status.json` — the two legs share this file) renders
    // `…, NO drain exclusion` there and used to render `…, NO drain exclusion (5)` /
    // `([object Object])` here. This PR's own claim is byte-identical words on both
    // legs for every verdict (#14480 review, P3).
    const suffix = typeof reason === "string" && reason ? ` (${reason})` : "";
    terms.push(`NO drain exclusion${suffix}`);
  }
  if (claimPathUnreadable(dir)) {
    terms.push(`drain claim UNREADABLE (${UNREADABLE_CLAIM_TEXT})`);
  }
  if (!terms.length) return health;
  return { ...health, line: `${health.line}, ${terms.join(", ")}` };
}

function spoolHealthLine(
  dir: string,
  opts: { apiKey?: string; bounds?: SpoolBounds } = {},
): CaptureHealth {
  // ⛔ THE RECORD IS READ BEFORE THE SCAN, so the durable claim fact reaches the
  // `UNREADABLE` return too: `status.json` sits in the spool ROOT, not in
  // `entries/`, so a spool whose entries cannot be listed still has a readable
  // record — and dropping the fact on the one verdict that says "I cannot even
  // look" is the wrong way round (#14480 review, F1).
  let recorded = readCaptureStatus(dir);
  const previous = recorded;
  const scan = healthScan(dir);
  if (scan === undefined) {
    // A spool we cannot list is UNKNOWN, not empty. Reporting `OK` here would be
    // a false pass on the acceptance's own surface, and it would also let the
    // self-heal below destroy a durable block marker that a later, readable
    // process still needs.
    return withClaimTerm({
      state: "unreadable",
      queued: 0,
      line: `capture: UNREADABLE (cannot list ${entriesDir(dir)})`,
    }, recorded, dir);
  }
  const queued = scan.pending;
  // #14700: does this record name a STANDING state rather than a moment? Read by
  // BOTH the self-heal below and the BLOCKED branch, exactly like the Python
  // twin's `_STANDING_REFUSAL_REASONS`. Declared HERE because the self-heal needs
  // it first — a `const` read before its declaration is a TDZ ReferenceError, not
  // a false negative, and it took two green-looking rows down in review.
  const standingRefusal =
    recorded !== undefined && STANDING_REFUSAL_REASONS.has(recorded.reason ?? "");
  if (queued === 0 && recorded && recorded.state !== "ok" && !standingRefusal) {
    // Self-healing: the block is over (or another leg filed everything). Never
    // keep a stale verdict on disk that no evidence supports.
    //
    // ⛔ EXCEPT a STANDING refusal (#14700, `STANDING_REFUSAL_REASONS`): the policy
    // `409` made its entry TERMINAL, so an empty queue is the CONSEQUENCE of the
    // refusal — not evidence it lifted. Clearing it here is how a never-retried
    // capture came to read `capture: OK` (measured in review: the record went
    // `blocked`/409 and the very next health read overwrote it with `ok`).
    // ⛔ EXCEPT the claim axis: it is a fact about the SPOOL ROOT, not about the
    // queue, so an empty spool does not make it untrue — erasing it here would make
    // the next capture on a broken box report a healthy drain.
    // ⛔ KEY-EXISTENCE, NOT TRUTHINESS — the Python twin's self-heal keeps every
    // claim-axis key the record CARRIES (`{k: v for k, v in previous.items() if k in
    // (…)`), whatever the value. Copying only the TRUTHY ones made this leg drop a
    // `claim_unavailable: false` and a JSON `null` reason that Python keeps, so the
    // ONE shared `status.json` came out different depending on which leg last ran a
    // health line (#14480 review, P3 — same class as `withClaimTerm`'s suffix).
    const keep: Partial<CaptureStatus> = {};
    if (previous && "claim_unavailable" in previous) {
      keep.claim_unavailable = previous.claim_unavailable;
    }
    if (previous && "claim_unavailable_reason" in previous) {
      keep.claim_unavailable_reason = previous.claim_unavailable_reason;
    }
    recorded = { version: 1, state: "ok", queued: 0, updated_at: new Date().toISOString(), ...keep };
    writeCaptureStatus(dir, recorded);
  }
  // A READ-ONLY question (`repair: false`): a health line must not quarantine,
  // record or unlink the spool it is describing.
  // The verdict over the metas this call ALREADY read — no second scan, and the
  // same arithmetic (`saturatedForMetas`) the write path runs. READ-ONLY by
  // construction: a health line must not quarantine, record or unlink the spool
  // it is describing. `bounds` are the ceilings the box actually runs with:
  // SATURATED is a statement ABOUT them, so a caller (a test, a fleet surface)
  // that knows the real pair passes it rather than inheriting the module
  // default. Mirrors the Python leg's `capture_health_line(..., bounds=...)`.
  const saturated = saturatedForMetas(
    dir,
    scan.metas,
    opts.bounds ?? DEFAULT_BOUNDS,
    {},
    scan.unreadableBytes,
    scan.unreadableCount,
  );
  // A marker we cannot UNDERSTAND is not a marker — the same rule this file
  // applies to `terminal_failure` and to a corrupt backoff window. A hand-edited
  // or foreign `status.json` carrying `{"state": "blocked"}` (or a status that
  // is a JSON string) must not be able to report a block that nothing observed:
  // the safe reading is "no recorded block", which the spool count still
  // governs. `recordOutcome` always writes a NUMBER, so nothing is lost.
  const blockedStatus =
    recorded !== undefined &&
    recorded.state === "blocked" &&
    typeof recorded.status === "number" &&
    Number.isFinite(recorded.status) &&
    recorded.status > 0
      ? recorded.status
      : undefined;
  // ⛔ PRECEDENCE — `UNREADABLE` > `BLOCKED` > `SATURATED` > `INACTIVE` >
  // `DRAINING` > `OK`, and the order of these branches IS the precedence. A
  // recorded refusal outranks INACTIVE because it names a CAUSE the operator can
  // act on; SATURATED outranks INACTIVE deliberately, so a keyless box —
  // precisely the one that saturates — keeps the keyless fact in the SATURATED
  // line instead of replacing it. Before this branch existed the five states
  // could not say "refusing every new capture": a working backlog read DRAINING,
  // and a ceiling filled by TERMINAL entries (never retried, never counted) read
  // `OK (0 queued)` — byte-identical to a healthy box.
  if (blockedStatus !== undefined && (queued > 0 || standingRefusal)) {
    // #14700: `queued > 0` is the ordinary condition (there is a backlog the
    // refusal is holding). A STANDING refusal renders at ZERO queued too, because
    // that zero is what the refusal produced — the entry is TERMINAL and KEPT, so
    // the line has to say `BLOCKED (0 queued, 409 recording disabled)` instead of
    // `OK`.
    return withClaimTerm({
      state: "blocked",
      queued,
      status: blockedStatus,
      // #2100: 402 has TWO categories on `/v1/sessions`, and the server says a
      // caller must not read the spend cap as "out of plan allowance"
      // (`tortoise/cohort_cost.py` — buying a bigger plan would not lift it).
      // `blocked` alone would name the status and lose the cause, so the
      // marker's own recorded category is reported when it has one.
      line: `capture: BLOCKED (${queued} queued, ${blockedStatus} ${refusalLabel(recorded.reason)})`,
    }, recorded, dir);
  }
  if (saturated) {
    // `queued` is the PENDING count, so a ceiling filled by terminal entries
    // reads `SATURATED (0 queued, …)` — true on both counts: nothing will be
    // retried, and nothing new will be admitted. `session drain` names the
    // terminal count and `--retry-terminal` re-arms them.
    return withClaimTerm(opts.apiKey === ""
      ? {
          state: "saturated",
          queued,
          line: `capture: SATURATED (no TORTOISE_API_KEY, ${queued} queued, refusing new captures)`,
        }
      : {
          state: "saturated",
          queued,
          line: `capture: SATURATED (${queued} queued, refusing new captures)`,
        }, recorded, dir);
  }
  if (opts.apiKey === "") {
    // The count is NOT dropped here: a keyless box is exactly the box whose
    // spool grows forever (nothing can file it), so the backlog must stay
    // visible on the line that explains why.
    return withClaimTerm({
      state: "inactive",
      queued,
      line: `capture: INACTIVE (no TORTOISE_API_KEY, ${queued} queued)`,
    }, recorded, dir);
  }
  const verdict = queued > 0
    ? { state: "draining" as const, queued, line: `capture: DRAINING (${queued} queued)` }
    : { state: "ok" as const, queued, line: "capture: OK (0 queued)" };
  // ⛔ AND THE LINE CARRIES IT, byte-identical to the Python leg's
  // (`_spool_health_line`): the record is the only place a pass that filed nothing
  // can be heard, so the one line every operator reads is where it must land. A
  // divergence here is invisible to everyone but a human who ran the other leg.
  // It goes through `withClaimTerm` like every earlier verdict: the term is an
  // ADDED FACT, not a precedence state.
  return withClaimTerm(verdict, recorded, dir);
}

/**
 * #2100: the cause word in the BLOCKED line.
 *
 * `quota` is the plain-plan-allowance reading and the string operator docs and
 * this issue's acceptance name, so an unlabelled 402 (or the org's points
 * allowance) stays exactly that. A DIFFERENT recorded category is named as
 * itself — a spend cap reported as "quota" sends the owner to buy a plan that
 * cannot lift it.
 *
 * ⛔ THE CAPACITY ARM IS THE PYTHON TWIN'S (`capture_spool._refusal_label`),
 * and its absence here was an R6 divergence over a file both legs write: both
 * legs persist `reason: "capture_capacity_saturated"` into the same
 * `<spool>/status.json`, so the health line read
 * `429 capture capacity` on the Python leg and `429 capture_capacity_saturated`
 * on this one — and the PR body's "Named, durably" row states the first as the
 * contract (review finding).
 */
function refusalLabel(reason: string | undefined): string {
  if (!reason || reason === QUOTA_EXCEEDED_CODE || reason === "402") return "quota";
  if (reason === CAPTURE_CAPACITY_CODE) return "capture capacity";
  // #14700: the two conflict codes get their own words, byte-identical to the
  // PYTHON leg's (`capture_spool._refusal_label`) — the two legs share one
  // `status.json`, so a word that differs here renders one box two ways. The
  // sameness is pinned by RUNTIME cross-leg rows — `tests/test_capture_spool.py`'s
  // `test_the_health_line_is_the_SAME_STRING_on_both_legs` family, which asks the
  // REAL function below about a `status.json` the Python leg wrote (the #14350
  // capacity pattern, extended with both conflict reasons under #14700).
  //
  // ⛔ The words name the CLASS, never a cause. `capture_session_in_flight` is a
  // race with another writer (clears in ~30 s); `capture_state_conflict` is a 409
  // the server did not type, which MAY be the recording-disabled policy and may be
  // a proxy or a pre-#14704 server — this leg cannot tell them apart without
  // prose-matching (#4614), so it must not send the operator to reverse a policy
  // that was never involved. Neither is "wait for a slot" (capacity) or "buy a
  // plan" (quota).
  if (reason === CAPTURE_IN_FLIGHT_CODE) return "capture in flight";
  if (reason === CAPTURE_RECORDING_DISABLED_CODE) return "recording disabled";
  if (reason === CAPTURE_STATE_CONFLICT_CODE) return "capture state conflict";
  return reason;
}

/** Read the discard ledger (observable, append-only). */
export function readDiscards(dir: string): DiscardRecord[] {
  const path = discardPath(dir);
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8")
    .split("\n")
    .filter((l) => l.trim())
    .flatMap((l) => {
      try {
        return [JSON.parse(l) as DiscardRecord];
      } catch {
        // a torn/partial ledger line must not take down the reader
        return [];
      }
    });
}

// ── Extension wiring ──────────────────────────────────────────────────────

export interface CaptureDeps {
  fetchImpl?: FetchLike;
  /**
   * Test seam for `resolveConfig`, mirroring `fetchImpl`: the environment and
   * the config path the resolver reads. Omitted in production (the installer
   * passes no deps), where `undefined` triggers `resolveConfig`'s own
   * defaults — `process.env` and `CONFIG_PATH`.
   *
   * The behavioral suite MUST inject both (#3721): the extension resolves its
   * credential from the ambient env / `~/.pi/agent/tortoise-config.json`, so
   * a developer machine that has either made the suite pass while asserting
   * the MACHINE, not the extension — and fail on a clean CI runner, where the
   * empty key short-circuits `post()` before the injected fetch is ever
   * called. Injecting the resolver's two INPUTS (never a stubbed config) keeps
   * the real co-source chain in the tested path.
   */
  env?: Env;
  configPath?: string;
  /** #17320: directory used to locate `.tortoise.json` (test seam). */
  cwd?: string;
  /**
   * Spool directory + ceilings. Injected by the behavioral suite so a test can
   * never touch (or file) the developer machine's real
   * `~/.tortoise/capture-spool` — the same ambient-state trap as #3721.
   */
  spoolDir?: string;
  bounds?: SpoolBounds;
  /** Clock seam for backoff-window tests. */
  now?: () => number;
  /**
   * #3515 piece 5: the recovery SWEEP seam. On `session_start` the extension
   * asks the store-sync backstop to drain Pi's own `.jsonl` files (the death
   * modes the in-process hook cannot see: SIGKILL, crash, closed terminal).
   *
   * Injected so the behavioral suite never spawns a real `tortoise` process,
   * and so a machine with no Python install reports the skip instead of
   * pretending the sweep ran. `undefined` in production means the real
   * detached spawn.
   */
  sweepImpl?: (excludeSessionId?: string) => void;
  /** Home directory the CLI resolver reads `<home>/.tortoise/hook-src-dir` from.
   *  Omitted in production (`homedir()`); injected by the behavioral suite so a
   *  resolver test never reads the developer machine's install record. */
  home?: string;
  /** `process.platform` for the CLI resolver, so the Windows shape of the seam is
   *  exercisable end-to-end on a POSIX box (the resolver decision AND the spawn
   *  branch it drives). Omitted in production. */
  platform?: NodeJS.Platform;
}

// ── Where this extension's own words go (#15002) ──────────────────────────
//
// A capture STATUS line belongs in the footer or a log file — never in the pane
// the user is typing into. `console.log` is not inert here: in an INTERACTIVE
// session nothing redirects it — `dist/main.js` calls `takeOverStdout()` only
// when `appMode !== "interactive"` — so the write lands on the terminal the TUI
// is drawing on, which is the interleave the owner saw. The output guard
// (`dist/core/output-guard.js::takeOverStdout()`, which rewrites
// `process.stdout.write` onto **stderr**) governs the OTHER mode, and is why a
// headless run's console output reaches a lane log at all. The comment this
// block replaced claimed stdout was "surfaced in Pi's session log"; nothing in
// Pi patches `console`, and the owner's pane is the proof.
//
// The contract: when an interactive UI is bound, every status/diagnostic line
// goes to `ctx.ui.setStatus` (the footer) AND to a log file beside the spool,
// and the console is not touched. Headless runs (`pi -p`) bind no UI (`hasUI:
// false`), so they keep `console.*` — which in that mode is stderr, the stream a
// lane captures. That is also what keeps the behavioral suite's console
// assertions meaningful.
export const STATUS_KEY = "tortoise-capture";
/** Durable record of every line the interactive footer was shown. */
export const STATUS_LOG_NAME = "capture-status.log";
export const STATUS_LOG_MAX_BYTES = 1_000_000;
/** Minimum gap between two footer updates: a status bar is not a transcript. */
export const STATUS_MIN_INTERVAL_MS = 10_000;

export interface StatusUi {
  setStatus: (key: string, text?: string) => void;
}

let _statusUi: StatusUi | null = null;
let _statusLogPath: string | null = null;
/** The text the FOOTER currently shows (never a text that was only produced). */
let _lastShownText = "";
/** The last text produced at all — the CHANGE test, for both surfaces. */
let _lastProducedText = "";
/** Produced while the rate limit held it back, so it can still be shown. */
let _pendingText: string | null = null;
let _lastShownAt = 0;
/** Live value of `STATUS_MIN_INTERVAL_MS`; a test seam, so a row can prove the
 *  coalesced line is SHOWN later without waiting the production 10 s. */
let _minIntervalMs = STATUS_MIN_INTERVAL_MS;
/** The armed pending-flush timer, so a reset can cancel it. */
let _pendingTimer: ReturnType<typeof setTimeout> | null = null;
/** Lines produced before any `ctx` existed (the factory's own warnings).
 *  The KIND travels with the text: replaying a `warn` as an `info` line makes
 *  the durable record (the only surface a headless run leaves) claim a warning
 *  was informational. */
let _preBind: Array<{ text: string; kind: "info" | "warn" }> = [];
/** Whether a handler has bound a surface yet this instance. */
let _bindSeen = false;

/**
 * Bind the interactive surface for this session — `null` in a headless run.
 *
 * Also the point at which lines produced before a `ctx` existed are delivered:
 * the factory warns about a missing key (and about a readable credential store)
 * BEFORE any handler has run, and those warnings used to go straight to the
 * console — the very pane this fix exists to keep clear. They are recorded on
 * disk the moment they are produced, then replayed: to the footer when a UI
 * binds, to the console when it does not (so `pi -p` loses nothing).
 */
export function bindStatusUi(ui: StatusUi | null): void {
  _statusUi = ui;
  if (_bindSeen) return;
  _bindSeen = true;
  const buffered = _preBind;
  _preBind = [];
  if (ui) {
    // `alreadyLogged`: `deferToBind` filed each line when it was produced, so
    // the replay must deliver it without filing it a second time.
    for (const line of buffered) reportStatus(line.text, line.kind, true);
    return;
  }
  // No UI: this IS the log channel (`pi -p`; Pi routes the extension's stdout
  // onto stderr in every non-interactive mode, and stderr is that mode's log).
  for (const line of buffered) {
    if (line.kind === "warn") console.warn(`[tortoise-capture] ${line.text}`);
    else console.log(`[tortoise-capture] ${line.text}`);
  }
}
/** The file the interactive footer's lines are mirrored into. */
export function setStatusLogPath(path: string | null): void {
  _statusLogPath = path;
}
/** Test seam for the footer's rate limit (`STATUS_MIN_INTERVAL_MS`). */
export function _setStatusMinInterval(ms: number): void {
  _minIntervalMs = Math.max(0, ms);
}
/** Test seam: forget both bindings and the change/rate-limit memory. */
/**
 * Test-only: wait out a REAL sweep child, then reset the routing state.
 *
 * Rows that set `sweepImpl: undefined` spawn a real process. Its `close` handler
 * runs on a later tick and calls `warn(...)`, which lands in whatever row is
 * CURRENT by then — so without draining, a late line from row N appends to row
 * N+1's footer and the suite becomes order- and timing-dependent (measured: a
 * `store-sync sweep exited 0 but wrote no fresh status` warning overwriting the
 * held-back line in the next row). Nothing here is production behaviour: the
 * reset is the same one every row already does.
 */
export async function _drainRealSweep(): Promise<void> {
  // Await the child's OWN close rather than a fixed guess: a real `python -m
  // tortoise` takes far longer than a shell shim, and a fixed sleep either leaks
  // (too short) or slows every run (too long).
  for (let i = 0; i < 100 && _liveSweepChildren.size > 0; i += 1) {
    await new Promise((r) => setTimeout(r, 50));
  }
  // Their `close` handlers run in the same tick chain as the removal above, so let
  // one more macrotask pass before the state this drain resets can be re-dirtied.
  await new Promise((r) => setTimeout(r, 100));
  _SWEEP_UNAVAILABLE_WARNED = false;
  _liveSweepChildren.clear();
  _resetStatusRouting();
}

export function _resetStatusRouting(): void {
  if (_pendingTimer) {
    clearTimeout(_pendingTimer);
    _pendingTimer = null;
  }
  _minIntervalMs = STATUS_MIN_INTERVAL_MS;
  _statusUi = null;
  _statusLogPath = null;
  _lastShownText = "";
  _lastProducedText = "";
  _pendingText = null;
  _lastShownAt = 0;
  _preBind = [];
  _bindSeen = false;
}
/**
 * The status surface of a Pi handler, when it is genuinely interactive.
 *
 * ⛔ The test is `ctx.hasUI`, NOT `typeof ctx.ui.setStatus === "function"`: Pi
 * hands a headless run (`pi -p`, every orchestrator lane) a **no-op UI context**
 * whose `setStatus` is a function that discards its argument
 * (`dist/core/extensions/runner.js::noOpUIContext`), and `hasUI()` is the
 * discriminator Pi ships for exactly this question (`docs/extensions.md`).
 * Reading the shape instead of the flag turns every lane's log silently empty —
 * no error, nothing to see (review finding 1 on #15019).
 */
export function statusUiOf(ctx: unknown): StatusUi | null {
  const maybe = ctx as
    | { hasUI?: unknown; ui?: { setStatus?: unknown } }
    | undefined;
  if (maybe?.hasUI !== true) return null;
  const ui = maybe.ui;
  return ui && typeof ui.setStatus === "function" ? (ui as StatusUi) : null;
}

/** Append one line to the durable record. Best-effort: a log that cannot be
 *  written must never fail a capture — the same rule the spool's bookkeeping
 *  files follow. */
function appendStatusLog(line: string): void {
  if (!_statusLogPath) return;
  try {
    // The parent is the spool's, which a first-run install may not have created
    // yet — a factory-time warning must not be lost to ENOENT.
    mkdirSync(dirname(_statusLogPath), { recursive: true, mode: 0o700 });
    try {
      if (statSync(_statusLogPath).size >= STATUS_LOG_MAX_BYTES) {
        const rotated = `${_statusLogPath}.1`;
        renameSync(_statusLogPath, rotated);
        // The rotated file carries the session ids the 0o600 rule is about, so a
        // pre-fix 0644 log must not survive at its old mode under `.1` (review
        // suspicion 2 on cycle 3 of #15019).
        try {
          chmodSync(rotated, 0o600);
        } catch {
          // best-effort, like every other mode this tree pins
        }
      }
    } catch {
      // absent, or unusable for rotation — the append below decides
    }
    // `0o600`, like every other file this tree writes under `~/.tortoise` — the
    // record carries `spool DISCARD <session_id>` lines and session ids are
    // identifiers, so the umask must not decide their exposure (the 0700 parent
    // is a second layer, not the only one). `mode` applies on CREATION only, so
    // an already-existing file is pinned too, best-effort.
    appendFileSync(_statusLogPath, `${new Date().toISOString()} ${line}\n`, { mode: 0o600 });
    try {
      chmodSync(_statusLogPath, 0o600);
    } catch {
      // a mode we cannot pin is not a reason to lose the record
    }
  } catch {
    // never throw: the owner's capture outranks its own log
  }
}

/**
 * Route one line to the surfaces that are not the typing pane.
 *
 * Returns `true` when an interactive UI absorbed it (so the caller must NOT
 * fall through to the console), `false` when there is no UI and the caller's
 * normal console channel applies.
 *
 * Three distinct facts, deliberately kept apart (review finding 2 on #15019):
 *  - a REPEAT (`text === _lastProducedText`) is neither logged nor shown — and it
 *    does NOT disarm a held-back line: a repeat is not a change, so the footer
 *    still shows an OLDER text and the held line is still the current state;
 *  - every other CHANGE reaches the durable record, always;
 *  - the FOOTER is rate-limited, and a line held back is **pending**, not lost
 *    FROM THE DURABLE RECORD — it reaches the footer when the interval elapses
 *    UNLESS a later production made it stale: re-producing the text the footer
 *    already shows (`A` → `B` held → `A`) SUPERSEDES the held `B`, and a newer
 *    SHOWN line clears it (`showStatus`). Treating "not shown yet" as "shown" is
 *    how the footer ends up permanently displaying an unrelated one-off line
 *    while the box is DRAINING.
 */
function reportStatus(
  text: string,
  kind: "info" | "warn",
  /** `true` when the caller already wrote this line to the durable record (the
   *  pre-bind buffer does), so the replay must not file it a second time. */
  alreadyLogged = false,
): boolean {
  if (!_statusUi) return false;
  if (!alreadyLogged && text === _lastProducedText) return true; // a repeat: neither logged nor shown
  _lastProducedText = text;
  // The durable record takes EVERY change: a file cannot pollute a pane.
  if (!alreadyLogged) appendStatusLog(`[${kind}] ${text}`);
  if (text === _lastShownText) {
    // ⛔ THE FOOTER ALREADY HOLDS THE LATEST STATE, so anything held back is
    // SUPERSEDED: without clearing it here, `A` (shown) → `B` (held) → `A` leaves
    // `B` pending with its timer armed, and the timer fires LATER on top of the
    // newer `A` — the footer settling on a superseded line while the durable
    // record says `A, B, A`. The dedupe arm returns before `showStatus()`, so the
    // unconditional clear there never runs for this path (review finding on #15026).
    _pendingText = null;
    if (_pendingTimer) {
      clearTimeout(_pendingTimer);
      _pendingTimer = null;
    }
    return true; // already on the footer
  }
  const now = Date.now();
  // A failure is never held back: it is the one line worth interrupting for —
  // and it must not ARM the timer either, or the health line that follows it
  // would be swallowed on a box whose first word was a warning. `armTimer`
  // carries that: only an `info` line opens the window.
  if (kind === "info" && now - _lastShownAt < _minIntervalMs) {
    _pendingText = text;
    schedulePendingFlush(text, _minIntervalMs - (now - _lastShownAt));
    return true;
  }
  showStatus(text, now, kind === "info");
  return true;
}

/** Put `text` on the footer now. `at` is the wall clock the caller measured.
 *  `armTimer` is false for a `warn`: a failure is shown without claiming the
 *  rate-limit window, so the health line right after it is shown too. */
function showStatus(text: string, at: number, armTimer = true): void {
  _lastShownText = text;
  if (armTimer) _lastShownAt = at;
  // ⛔ CLEARED UNCONDITIONALLY. Starting a newer line means the held-back one is
  // superseded: leaving it pending let its timer fire LATER and overwrite the
  // newer footer text — including overwriting a `warn` failure with an older
  // `info` line (review finding 1 on cycle 2 of #15019).
  _pendingText = null;
  try {
    _statusUi?.setStatus(STATUS_KEY, text);
  } catch {
    // a footer write must never break capture
  }
}

/**
 * Show whatever the rate limit held back, once the interval has elapsed.
 *
 * The timer carries the text it was scheduled for, so it can only ever show
 * THAT line: if anything newer was shown in the meantime, this is a no-op.
 *
 * `unref()`d: a pending footer update must never keep a finished Pi process
 * alive — the same rule the spool's follow-up pass follows.
 */
function schedulePendingFlush(text: string, delayMs: number): void {
  if (_pendingTimer) clearTimeout(_pendingTimer);
  _pendingTimer = setTimeout(() => {
    _pendingTimer = null;
    if (_pendingText !== text || !_statusUi) return; // superseded, or unbound
    showStatus(text, Date.now());
  }, Math.max(delayMs, 0) + 10);
  _pendingTimer.unref?.();
}

/** A line for the durable record ONLY — never the footer, never the console. */
export function noteDiagnostic(text: string): void {
  appendStatusLog(`[diag] ${text}`);
}

/**
 * Before any handler has bound a surface there is nowhere inert to put a line
 * and no way to know whether this run is interactive — so buffer it (recorded
 * on disk immediately, WITH its kind) instead of writing to the console, which
 * in an interactive session IS the pane. `bindStatusUi` delivers the buffer and
 * does not file it again.
 */
function deferToBind(message: string, kind: "info" | "warn"): boolean {
  if (_bindSeen || !_statusLogPath) return false;
  _preBind.push({ text: message, kind });
  appendStatusLog(`[${kind}] ${message}`);
  return true;
}

export function log(message: string): void {
  if (deferToBind(message, "info")) return;
  if (reportStatus(message, "info")) return;
  console.log(`[tortoise-capture] ${message}`);
}

export function warn(message: string): void {
  if (deferToBind(message, "warn")) return;
  if (reportStatus(message, "warn")) return;
  console.warn(`[tortoise-capture] ${message}`);
}

/**
 * Report a flush outcome — success lines on 2xx, every discard named.
 *
 * `continuing` says whether a follow-up pass is actually scheduled. It is a
 * PARAMETER, not a guess: the line is the operator's only account of what the
 * drain will do next, and both `session_shutdown` (the process is exiting) and
 * the last pass of a spent chain schedule nothing — a claim that the drain
 * "continues in the background" there is a false statement on exactly the
 * surface #2100 is about.
 */
function reportFlush(
  summary: FlushSummary,
  where: string,
  opts: { continuing?: boolean } = {},
): void {
  // Deferrals are reported too: a quota-blocked spool is otherwise a steady
  // state that logs NOTHING while captures sit unfiled (#4714 review). A
  // terminal-only spool is the same shape (#7708).
  // ⛔ `discarded` is in the gate for the #14700 terminal policy arm: that pass
  // files nothing, defers nothing and leaves nothing pending (`deferred`,
  // `heldByBackoff`, `terminal`, `remaining` all 0) — its ONLY outcome is a
  // quarantine record — so without this term the whole summary was silent, which
  // is the silent refusal #14700 exists to remove. The Python gate already counts
  // it (`summary.discarded`), so this is also the cross-leg parity rule.
  if (summary.filed > 0 || summary.deferred > 0 || summary.heldByBackoff > 0 ||
      summary.heldBack > 0 || summary.terminal > 0 || summary.remaining > 0 ||
      summary.discarded.length > 0 ||
      (summary.heldUnresolvedDestination ?? 0) > 0 ||
      (summary.heldUnresolvedCredential ?? 0) > 0) {
    log(
      `spool flush (${where}): filed ${summary.filed}, deferred ${summary.deferred} ` +
        // #14700: WHICH refusal — `deferred N` alone counted refusals without
        // naming one, so a 409 (a policy no wait clears) and a 429 (the box at
        // its ceiling) read identically here. Total by construction, so no
        // deferral is ever counted without a label.
        `(${refusalCodeList(summary.refusalCodes)}), ` +
        `skipped ${summary.skipped} (${summary.heldByBackoff} waiting on backoff), ` +
        `held back ${summary.heldBack} (${summary.idleHeld} idle-debounced), ` +
        `terminal ${summary.terminal} (kept, not retried; re-file with ` +
        `'tortoise session drain --retry-terminal')` +
        // #2100: a bounded pass that left work queued says so, and names why.
        // A quota stop does NOT continue in the background (there is nothing to
        // gain from a second refusal), so the line must not claim it does — a
        // diagnostic that states the wrong next step is worse than a terse one.
        (summary.remaining > 0
          ? summary.stopped === "quota"
            ? `, paused ${summary.remaining} (quota refused; not retried in this pass)`
            // #14350: a CAPACITY stop is the box's, so a follow-up pass would
            // meet the same ceiling. Named as its own state — and never
            // described as "continues in the background" — for the same reason
            // as the quota arm.
            : summary.stopped === "capacity"
              ? `, paused ${summary.remaining} (server at capture capacity; nothing charged to any entry)`
              : opts.continuing
                ? `, paused ${summary.remaining} (${summary.stopped ?? "budget"}; continues in the background)`
                : `, paused ${summary.remaining} (${summary.stopped ?? "budget"}; left for the next opportunity)`
          : ""),
    );
  }
  // #14350: the two states that are NOT a failure of any entry, reported even
  // when nothing else happened — a pass that refused to run, and a pass that
  // could not take the exclusion, are exactly the cases where a silent drain
  // reads as "nothing to do".
  if (summary.heldByClaim) {
    log(
      `${summary.claimHolder ?? "another drainer holds this spool"} ` +
        `— serialized drain: one drainer per box (#14350)`,
    );
  }
  if (summary.claimUnavailable) {
    warn(
      summary.claimUnavailableReason
        ? `spool flush: ${summary.claimUnavailableReason}`
        : "spool flush: the drain claim is unavailable (the spool root is not writable) " +
          "— this pass ran WITHOUT the one-drainer exclusion",
    );
  }
  if (summary.lostClaim) {
    warn(
      summary.lostClaimReason === "write_failed"
        // A failed refresh WRITE is not a peer takeover: the restored record was
        // still ours, but its lease had expired, so resuming would let a
        // contender take it over beside this pass (#14518 follow-up).
        ? "spool flush: the drain claim lease expired and its refresh could not be " +
          "written — stopped rather than drain beside a peer"
        : "spool flush: this pass no longer held the drain claim (a peer took it over) " +
          "— stopped rather than drain twice",
    );
  }
  if ((summary.heldUnresolvedDestination ?? 0) > 0) {
    warn(
      `spool flush: held ${summary.heldUnresolvedDestination} legacy spool entr` +
        `${summary.heldUnresolvedDestination === 1 ? "y" : "ies"} with no frozen ` +
        "destination metadata — NOT replayed to the current repo's target",
    );
  }
  if ((summary.heldUnresolvedCredential ?? 0) > 0) {
    warn(
      `spool flush: held ${summary.heldUnresolvedCredential} destination-bound spool entr` +
        `${summary.heldUnresolvedCredential === 1 ? "y" : "ies"} whose destination ` +
        "does not match this repo's config/credential",
    );
  }
  for (const d of summary.discarded) {
    warn(`spool DISCARD ${d.session_id} — ${d.reason}${d.detail ? ` (${d.detail})` : ""}`);
  }
  // #14700: the CONFLICT is named apart from capacity, on its own line, with its
  // code. Before this a `409` reached this report as one more `deferred` — the
  // same shape a full box produces — so "we are over quota" and "two producers
  // raced this session" were one sentence, and the retry log carried no `code`.
  // The sentence says what a conflict is NOT, because the operator's next action
  // differs (wait for the racing writer / reverse the recording policy — never
  // buy a plan).
  if (summary.conflict) {
    // ⛔ The three counts are DIFFERENT and the line must not conflate them: a
    // refusal was SEEN (n), the entry went onto its backoff clock (deferred), or a
    // concurrent writer filed the same content first (skipped) — in which case
    // saying "deferred" would promise a retry that never happens (review finding).
    // Rendered through `refusalCodeLine`, the ONE code-bearing formatter both legs
    // own, so this line can never lose its `code=` (`HTTP 409
    // code=capture_session_in_flight retry_after=30s`).
    const n = summary.conflictRefusals ?? 1;
    // ⛔ CONFLICT-SCOPED counts, never derived from the pass totals: `deferred`
    // also counts 5xx/quota deferrals, so subtracting it here attributed another
    // entry's deferral to the conflict and suppressed the skipped clause.
    // ⛔ The CODE rendered is the RECORDABLE one, not the last entry the loop saw
    // (review finding, both legs) — and, only when nothing is recordable, the last
    // one seen. `summary.conflict` is last-wins, while
    // `conflictRecord` is the class no client-side wait clears — the one the box
    // is actually in. Rendering the last-observed conflict made a MIXED pass
    // name the benign in-flight race while `status.json` correctly said the
    // recording-disabled policy. ⛔ Both legs must NAME the same class — one
    // code-bearing formatter (`refusalCodeLine` / `refusal_label`) over the
    // RECORDABLE conflict (`summary.conflictRecord` /
    // `summary.conflict_record`) or, when NOTHING is recordable, the last-observed
    // `summary.conflict` (`?? summary.conflict` / `or summary.conflict`): a conflict
    // that is not recorded either clears itself (in-flight, or a wait) or RESOLVED
    // inside this pass through the skipped branch (a peer drainer filed the same
    // content), so last-wins is then the honest answer — and the same three
    // CONFLICT-SCOPED counts — so a RECORDED conflict can never be mislabelled,
    // and neither leg can name a class the other would not.
    //
    // ⚠️ SCOPE: this does NOT promise agreement with `status.json` for every
    // pass. `status.json`'s `reason` is decided by the ARM PRECEDENCE in
    // `recordOutcome` (quota > capacity > conflict), while this sentence names
    // the conflict whenever `summary.conflict` is set — so on a pass whose
    // quota arm wins, the record says `402 quota` and this line still names the
    // 409. That is intended (the operator is told about both), and it is the
    // very pass the `a mixed pass keeps the BOX cause` row constructs. The two
    // surfaces agree exactly when the conflict arm wins the record.
    //
    // The counts are THIS leg's own pass (two legs running different passes may
    // legitimately print different numbers), and so is the `spool flush
    // (<where>):` prefix; the byte-identical cross-leg surface is
    // `capture_health_line` (pinned by
    // `test_14350_drain_convergence.py::test_the_HEALTH_LINE_is_BYTE_IDENTICAL_on_both_legs`),
    // not this sentence.
    const shown = summary.conflictRecord ?? summary.conflict;
    // #14700: the POLICY arm is TERMINAL — the entry was recorded and KEPT, not
    // re-armed for a retry, so a line promising "deferred on their own backoff
    // clock" would be false for it. Named on the same line as the code that
    // decided it.
    const terminal = shown.terminal
      ? " — TERMINAL: kept on disk, not retried (re-arm with 'tortoise session drain --retry-terminal')"
      : "";
    log(
      `spool flush (${where}): capture conflict (${refusalCodeLine(
        shown.status,
        shown.detail,
      )}) — ${n} refusal${n === 1 ? "" : "s"}, ` +
        `${summary.conflictDeferred ?? 0} deferred on their own backoff clock` +
        ((summary.conflictSkipped ?? 0) > 0
          ? `, ${summary.conflictSkipped} already filed by a concurrent writer (skipped)`
          : "") +
        "; NOT a capacity refusal, nothing was dropped" +
        terminal,
    );
  }
}

export default function tortoiseCapture(pi: ExtensionAPI, deps: CaptureDeps = {}): void {
  const doFetch: FetchLike = deps.fetchImpl ?? (fetch as unknown as FetchLike);
  const spoolDir =
    deps.spoolDir ?? process.env.TORTOISE_CAPTURE_SPOOL_DIR ?? SPOOL_DIR;
  // #15002 (defect 1): every status/diagnostic line this instance emits goes to
  // the footer and to this file — never to the pane the user is typing into.
  // The routing is reset per instance so a `/reload` can never keep a dead
  // session's UI object OR its last-shown memo (an unreset memo swallowed the
  // new session's identical first health line), and the log path follows the
  // spool it describes. Installed before `resolveConfig`, because that call can
  // warn (a group/other-readable credential store) and the factory below warns
  // again (no API key) — both before any handler has a `ctx` to bind.
  _resetStatusRouting();
  // Fail-closed isolation guard (#3721 trap, one layer deeper): an extension
  // under `node --test` that reaches the DEFAULT spool would write — and FILE —
  // the developer machine's real captures. Tests must inject `spoolDir`.
  //
  // ⛔ The guard runs BEFORE the log path is installed, and that order is
  // load-bearing: `setStatusLogPath` is what lets `log()`/`warn()` file to disk,
  // and the path is derived from the SPOOL — so installing it first let the
  // `resolveConfig` warning below write into the developer machine's real
  // `~/.tortoise/capture-status.log` on the exact path this guard refuses
  // (review finding 4 on cycle 4 of #15019).
  if (
    !deps.spoolDir &&
    !process.env.TORTOISE_CAPTURE_SPOOL_DIR &&
    process.env.NODE_TEST_CONTEXT
  ) {
    throw new Error(
      "tortoise-capture: tests must inject `spoolDir` (or set " +
        "TORTOISE_CAPTURE_SPOOL_DIR) — refusing to touch the real capture spool",
    );
  }
  setStatusLogPath(join(dirname(spoolDir), STATUS_LOG_NAME));
  const cfg = resolveConfig(deps.env, deps.configPath ?? CONFIG_PATH, deps.cwd);
  const bounds = deps.bounds ?? DEFAULT_BOUNDS;
  const clock = (): number => (deps.now ? deps.now() : Date.now());
  const inFlight = new Set<string>();

  if (cfg.readOnly) {
    warn("capture skipped: .tortoise.json sets write_graph to null (read-only project)");
  } else if (!cfg.apiKey) {
    warn(
      "no TORTOISE_API_KEY — capture is INACTIVE. Add it to your shell profile " +
        "and restart Pi from a new terminal (a /reload keeps the old environment).",
    );
  }

  /**
   * The cheap, frequent half of the cadence (#3963): snapshot the session into
   * the durable spool. Synchronous by design — a `turn_end` handler that
   * returned before the write landed would lose the very turn it captured when
   * the process is killed next. Never touches the network.
   */
  const spoolSnapshot = (ctx: {
    sessionManager?: {
      getEntries?: () => Array<Record<string, unknown>>;
      getSessionId?: () => string;
      getSessionFile?: () => string | undefined;
    };
    model?: unknown;
  }): void => {
    try {
      if (cfg.readOnly) return;
      const manager = ctx?.sessionManager;
      const entries = (manager?.getEntries?.() ?? []) as Array<Record<string, unknown>>;
      const turns = extractTurns(entries);
      if (turns.length === 0) return;
      // #9599: the LOCAL spool key is an identity too. `getSessionId()` handing
      // back a whitespace-only id is truthy, so two different blank-id sessions
      // landed in ONE entry (keyed `sha256("   ")[:32]`) and the second REPLACED
      // the first's turns — measured, not theoretical. A blank therefore falls
      // through to the path-anchored id, exactly as an absent one does on the
      // Python leg. (The WIRE is normalised separately by `buildCapturePayload`:
      // it must name no session so the server mints one.)
      const sessionFile = manager?.getSessionFile?.();
      const sessionId = normaliseSessionId(manager?.getSessionId?.())
        ?? localSessionId(sessionFile);
      if (!sessionId) return;
      const { discards } = writeSpoolEntry(
        spoolDir,
        {
          sessionId,
          turns,
          source: sourceName(sessionFile),
          transcriptPath: sessionFile ? pythonResolve(sessionFile) : undefined,
          machineId: deriveMachineId(),
          model: modelLabel(ctx?.model),
          // #3516 §B: this IS the in-process hook, so the entry it spools
          // claims 'hook' — the drain later forwards it verbatim.
          captureLane: "hook",
          // #3516 §B / piece 12 row 1: the in-process recorder stamps its OWN
          // clock at turn observation, and carries NO source — piece 12's row
          // reads "none — the recorder always has a clock". Unix SECONDS, the
          // unit the floor compares in (`Date.now()` is ms; do not pass it raw).
          clientCapturedAt: Date.now() / 1000,
          ...(cfg.destination
            && ((cfg.destination.org_id ?? null) !== null || cfg.apiKey)
            ? { destination: cfg.destination } : {}),
          ...(cfg.apiKey ? { credentialFingerprint: keyFingerprint(cfg.apiKey) } : {}),
        },
        bounds,
      );
      for (const d of discards) {
        warn(`spool DISCARD ${d.session_id} — ${d.reason}${d.detail ? ` (${d.detail})` : ""}`);
      }
    } catch (err) {
      warn(`spool error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  // ── #2100: the bounded drain + the per-box health line ────────────────

  /**
   * Record what a pass observed, and say it out loud when it learned something
   * the operator needs: a quota refusal turns the box `BLOCKED` (durable, so the
   * NEXT process — every lane is one — does not have to re-POST to find out),
   * and any 2xx proves the quota is not refusing, so it clears the marker.
   *
   * A marker is only ever `blocked` or `ok`; `draining`/`inactive` are derived
   * from the spool and the credential on each health line, never stored.
   */
  const recordOutcome = (summary: FlushSummary): void => {
    try {
      const previous = readCaptureStatus(spoolDir);
      // ⛔ BUILT, THEN WRITTEN ONCE AT THE TAIL — the Python twin's shape, for the
      // Python twin's reason (#14480 review, F1). Every arm below used to write the
      // file immediately, so whether the durable claim fact survived depended on
      // which arm had run; one of them wrote a record with no claim field at all and
      // therefore deleted the fact. A single write point is what makes the claim
      // policy ONE rule instead of a property of four call sites.
      let next: CaptureStatus | null = null;
      // #14700: the conflict that is RECORDABLE — set by `flushSpool` only when an
      // entry was left PENDING and `recordableConflict` says the class has no wait
      // that clears it. Both decisions are the Python twin's
      // (`capture_spool.conflict_record` / `_is_recordable_conflict`), and they are
      // deliberately NOT re-derived here from `summary.conflict`: that field is
      // last-wins, so re-deriving made the record depend on queue order.
      const conflictToRecord = summary.conflictRecord;
      // One builder for BOTH conflict arms, so the recording-disabled record and
      // the ordinary recordable-conflict record cannot drift (#16006).
      const conflictStatusRecord = (c: ConflictRefusal): CaptureStatus => ({
        version: 1,
        state: "blocked",
        reason: c.code,
        status: c.status,
        ...(c.detail ? { detail: c.detail.slice(0, STATUS_DETAIL_CHARS) } : {}),
        updated_at: new Date().toISOString(),
      });
      // ⛔ A STANDING REFUSAL OBSERVED IN THIS PASS OUTRANKS A MOMENTARY ONE
      // (#16006, the reply-ordering fix). `capture_recording_disabled` parks
      // entries TERMINALLY, while a quota/capacity refusal is TRANSIENT. A pass
      // that sees BOTH must name the standing cause: recording the later quota
      // hides the "recording is off" state the operator can actually reverse.
      const recordingDisabledNow =
        conflictToRecord?.code === CAPTURE_RECORDING_DISABLED_CODE;
      // ⛔ ORDER IS STANDING (prior OR 409 capture_recording_disabled) > QUOTA > CAPACITY > CONFLICT > OK, and it is a single
      // `if/else if` CHAIN on purpose: the capacity and conflict arms used to be
      // two INDEPENDENT `if`s after the chain, which silently inverted the
      // precedence to conflict > capacity > quota — so one mixed pass (entry A
      // 409, entry B 402) wrote a different `reason` into the SHARED
      // `status.json` depending on which leg ran last (review finding). The Python
      // leg has always been a chain; this is that shape.
      //
      // ⛔ AND IT BEGINS WITH THE STANDING REFUSAL, never with a momentary one
      // (#15773 review of this fix). The carry was applied INSIDE the `attempted`
      // arm, which left the same false PASS reachable through the arms ABOVE it:
      // the standing fact and a momentary one share the single-valued `reason`
      // slot, so a pass whose only attempt was a 402 (or a 429, or a recordable
      // untyped 409) — nothing filed — REPLACED `capture_recording_disabled` with
      // its own cause, and the next pass that attempted anything and filed nothing
      // then saw a non-standing `reason` and wrote `ok` while the capture the
      // policy parked was still terminal and never retried. Three passes, no
      // human, `capture: OK`. So the standing record is CARRIED VERBATIM until a
      // pass PROVES it lifted.
      // ⛔ AND THE PROOF IS A FILING (`filed > 0`) — the server accepting a capture
      // — which is the same evidence `rearmPolicyParkedEntries` re-arms on, so the
      // record and the queue cannot disagree. A quota/capacity refusal met in the
      // same window is not lost: it is this PASS's observation, which is what the
      // flush line (`deferred N (code=…)`) and `summary.quota`/`capacity` are for;
      // the record is the box's END state and it is blocked either way. Mirrors
      // `capture_spool._record_capture_status`, on ONE shared `status.json`.
      const priorIsStanding =
        previous !== undefined && STANDING_REFUSAL_REASONS.has(previous.reason ?? "");
      // ⛔ AND THE CARRY IS GATED ON THE PARKED SET STILL BEING ON DISK, asked
      // AGAIN here rather than taken from the pass summary (review finding):
      // `summary.policyParked` is the PASS-START view the RE-ARM needs, while this
      // gate is about NOW — a peer that parks an entry inside our pass window (a
      // targeted pass takes no claim, so this needs no contention) would otherwise
      // make the carry conclude the evidence was gone, erase the record, and strand
      // the parked capture for good. Unconditional, the carry could also never be
      // released by anything but a filing: a human `--retry-terminal` followed by a
      // genuine `402` left the box reading `409 recording disabled` forever.
      // ⛔ `parkedNow === undefined` is UNKNOWN (a scan that could not run) and
      // must HOLD the carry, exactly like `> 0`. Only a POSITIVE zero releases it.
      const parkedNow = priorIsStanding ? countPolicyParked(spoolDir) : 0;
      if (
        priorIsStanding &&
        summary.filed === 0 &&
        (parkedNow === undefined || parkedNow > 0)
      ) {
        next = { ...previous, updated_at: new Date().toISOString() };
      } else if (recordingDisabledNow && conflictToRecord) {
        next = conflictStatusRecord(conflictToRecord);
      } else if (summary.quota) {
        next = {
          version: 1,
          state: "blocked",
          reason: summary.quota.code ?? `${summary.quota.status}`,
          status: summary.quota.status,
          ...(summary.quota.detail
            ? { detail: summary.quota.detail.slice(0, STATUS_DETAIL_CHARS) }
            : {}),
          updated_at: new Date().toISOString(),
        };
      } else if (summary.capacity) {
        next = {
          version: 1,
          state: "blocked",
          reason: summary.capacity.code ?? `${summary.capacity.status}`,
          status: summary.capacity.status,
          ...(summary.capacity.detail
            ? { detail: summary.capacity.detail.slice(0, STATUS_DETAIL_CHARS) }
            : {}),
          updated_at: new Date().toISOString(),
        };
      } else if (conflictToRecord) {
        // #14700: a STATE CONFLICT whose class NO WAIT CLEARS is named with the
        // server's `status` and its `code`, exactly like the two arms above.
        // Before this, a `409` wrote NOTHING here — it fell through to the `ok`
        // arm — so the only durable trace of a session the server kept refusing as
        // conflicting was a `deferred: 1` in a console line the firing hook throws
        // away.
        //
        // ⛔ WHICH conflicts are recorded is `recordableConflict`'s call (the
        // class: no wait is known to clear it — NOT the code alone, because an
        // untyped 409 is named `capture_state_conflict` and a pre-#14704 in-flight
        // race lands there too); WHEN is `flushSpool`'s (only on an entry the pass
        // left pending, or a conflict a peer resolved would be recorded — the
        // defect `#14350`'s `capacity_stopped` gate exists to prevent). And it
        // reads `conflictRecord`, a separate slot rather than last-wins
        // `summary.conflict`, so the record cannot depend on queue order. `code` is
        // ALWAYS set by `conflictRefusal`, so `reason` can never be a bare
        // `"undefined"` — the shape #14700 is about.
        next = conflictStatusRecord(conflictToRecord);
      } else if (summary.attempted > 0) {
        // Some POST was ATTEMPTED and none of them was refused for quota, so the
        // recorded cause is superseded: the marker is the LAST OBSERVED
        // 402, not a permanent verdict. Without this, a box that was
        // quota-blocked yesterday and is now `ECONNREFUSED`/500ing keeps
        // telling its operator to buy points — the same misdiagnosis as #2100
        // in mirror image (found in review cycle 2; `updated_at` was written
        // and never read).
        //
        // ⛔ A CONFLICT BLOCK IS NOT ERASED BY A PASS THAT FILED NOTHING — the
        // Python twin's arm verbatim (`capture_spool._record_capture_status`).
        // This arm also fires for a pass that merely ATTEMPTED an unrelated
        // entry and was refused (a 503, a transport error), so clearing a
        // standing policy block on that evidence made `tortoise doctor` pass
        // while recording was still switched off — newly reachable because a
        // 409 can now write `blocked` at all. The Python leg was given this
        // carry in #15765 and this leg was not, so the two disagreed on the
        // SAME box (review finding). Any other stale cause IS superseded here,
        // unchanged.
        //
        // Note what this does NOT claim: a REPLAY 2xx is accepted without the
        // points gate (`hosted_api`: `if (not session_existed or
        // retry_failed_capture) and not store_only`), so a 2xx is evidence the
        // server accepted a capture, not proof the allowance lifted. The window
        // is one pass wide: a still-exhausted quota refuses the NEXT attempt
        // and re-marks it in the same pass that attempted it.
        //
        // ⛔ EXCEPT A CONFLICT BLOCK, which a pass that filed nothing cannot clear:
        // this arm is broader than "the next pass that files anything", so a pass
        // that merely ATTEMPTED an unrelated entry and hit a 503 cleared a
        // recordable `409` (review finding). A STANDING refusal is handled ABOVE the
        // chain — this arm only sees one when `filed > 0`, which is exactly the
        // evidence that legitimately supersedes it.
        const priorIsConflict =
          previous?.reason === CAPTURE_STATE_CONFLICT_CODE ||
          previous?.reason === CAPTURE_IN_FLIGHT_CODE;
        // ⛔ AND `filed === 0` IS THE SUPERSEDE TEST, not a second chance: an
        // unrelated 503 in a pass that filed NOTHING must not clear a recordable
        // `409` (review finding).
        next =
          priorIsConflict && summary.filed === 0 && previous
            ? { ...previous, updated_at: new Date().toISOString() }
            : {
                version: 1,
                state: "ok",
                updated_at: new Date().toISOString(),
              };
      }
      // ⛔ A STANDING REFUSAL WITH NO EVIDENCE LEFT IS CLEARED, not carried (review
      // finding). The carry above is refused when the RECORD-TIME scan
      // (`countPolicyParked(spoolDir)`) positively found ZERO policy-parked entries
      // — they are gone (evicted by the spool ceiling, or re-armed and since refused
      // for a DIFFERENT, content-shaped reason). ⛔ Not `summary.policyParked` (the
      // pass-start RE-ARM view) and not an UNREADABLE scan (`undefined`, which HOLDS
      // the carry). If this pass then
      // earned NO record of its own (`attempted == 0`: nothing was pending), nothing
      // was written and the stale cause simply stayed, so
      // `capture: BLOCKED (0 queued, 409 recording disabled)` outlived the entries it
      // described for ever. Mirrors `capture_spool._record_capture_status`.
      if (next === null && priorIsStanding && parkedNow === 0) {
        next = { version: 1, state: "ok", updated_at: new Date().toISOString() };
      }
      // ⛔ THE CLAIM POLICY IS ONE EXPORTED FUNCTION, not four call sites: see
      // `applyClaimPolicy` for the rule and for the review finding (F1) that made it
      // a rule. The build above only decides which STATE the pass earned.
      next = applyClaimPolicy(next, previous, summary);
      if (next) writeCaptureStatus(spoolDir, next);
      // Say the state out loud whenever it MOVED: the start-of-session line was
      // printed from the marker this pass has just superseded, and leaving that
      // as the last thing the lane logged is the misdiagnosis the supersede
      // exists to prevent.
      if (
        summary.quota || summary.capacity || summary.conflict ||
        (previous?.state === "blocked" && summary.attempted > 0)
      ) {
        log(captureHealthLine(spoolDir, { apiKey: cfg.apiKey }).line);
      }
    } catch (err) {
      warn(`spool status error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  /**
   * #2100: dispatch ONE bounded drain pass and return immediately.
   *
   * NOT awaited by any handler that gates a turn. The pass itself is bounded
   * (`FLUSH_MAX_ATTEMPTS`, `FLUSH_BUDGET_MS`); what it could not reach stays in
   * the spool and is continued in the BACKGROUND, on an `unref()`d timer so a
   * pending continuation can never keep a finished Pi process alive (the
   * mirror image of the same bug: a capture that pins the event loop open).
   */
  const drain = (
    where: string,
    filter: { excludeSessionId?: string } = {},
    chain = 0,
  ): void => {
    if (cfg.readOnly) return;
    void flushSpool(cfg, {
      dir: spoolDir,
      fetchImpl: doFetch,
      now: clock(),
      bounds,
      inFlight,
      ...filter,
    })
      .then((summary) => {
        // The report is told whether a continuation is ACTUALLY scheduled — it
        // runs before the decision, so asking it to guess produced "continues in
        // the background" on the last pass of a spent chain (#2100 review 2).
        // #14350: a CAPACITY stop is the box's, like a quota stop — chaining
        // would spend the following passes meeting the same ceiling, so neither
        // continues in the background.
        const willChain =
          summary.remaining > 0 && !summary.quota && !summary.capacity &&
          chain + 1 < FLUSH_MAX_CHAIN;
        reportFlush(summary, where, { continuing: willChain });
        recordOutcome(summary);
        if (willChain) {
          const timer = setTimeout(
            () => drain(where, filter, chain + 1),
            FLUSH_FOLLOW_UP_DELAY_MS,
          );
          timer.unref?.();
        }
      })
      .catch((err) => warn(`spool flush error: ${err instanceof Error ? err.message : String(err)}`));
  };

  /**
   * #3515 piece 5 — invoke the store-sync backstop, DETACHED.
   *
   * Why a spawn and not an implementation here: the backstop already exists as
   * `tortoise/pi-hooks/store-sync.ts` (per-file cursor, branch window,
   * advance-on-2xx) and re-implementing it inside the extension would be the
   * second capture path this architecture exists to forbid. Why detached and
   * unref'd: `session_start` is AWAITED by Pi, so the sweep must not be on the
   * startup path — a network drain there is the #2100 failure (a lane that
   * looked dead while it drained).
   *
   * A machine with no `tortoise` CLI has nothing to sweep with, and says so
   * ONCE — never silently. (Pi itself always has `node`; a Python CLI is only
   * present on a machine that installed the package.)
   */
  const sweepStoreSync = (excludeSessionId?: string): void => {
    if (deps.sweepImpl) {
      try {
        deps.sweepImpl(excludeSessionId);
      } catch (err) {
        warn(`store-sync sweep (injected) failed: ${err instanceof Error ? err.message : String(err)}`);
      }
      return;
    }
    const storeDir = join(dirname(spoolDir), "store-sync");
    // ONE failure record per sweep, carrying the FIRST reason. A PATH-missing CLI
    // reports BOTH `error` (ENOENT) and `close` (code -2) and NO `exit` event at
    // all, so a recorder wired to `exit` alone never fires on the likeliest way
    // this backstop stops working. Record first, warn second: the warn is
    // deduplicated per process, the record must not be.
    const sweepStartedAt = Date.now() / 1000;
    // ONE tolerance for comparing a persisted `at` (whatever resolution its
    // writer had) with our millisecond spawn stamp, used by BOTH arms below.
    // `time.time()` is a float here, but Python documents one-second resolution
    // on some platforms, and a backwards clock step is possible — so an
    // exact-to-the-millisecond comparison can read a record THIS sweep wrote as
    // older. Deriving it once is the point: the two arms drifted apart once
    // already, and the arm that was left exact reintroduced the gen-11 defect it
    // was written to prevent.
    const CLOCK_SLACK_S = 1;
    let failureRecorded = false;
    const noteFailure = (reason: string): void => {
      if (failureRecorded) return;
      failureRecorded = true;
      // SUBORDINATE to the CLI's own diagnosis. The CLI writes its
      // `{ok: false, reason: "worker_missing"}` BEFORE it exits non-zero, and
      // `close` fires after that — so writing unconditionally replaced the one
      // thing this seam exists to name with an opaque `exit_1` on every GRACEFUL
      // failure. A record stamped at or after this spawn is this sweep's, and it
      // wins.
      const existing = readSweepStatus(storeDir);
      if (existing && !existing.ok && (existing.at ?? 0) >= sweepStartedAt - CLOCK_SLACK_S) return;
      recordSweepFailure(storeDir, reason);
    };
    try {
      // #15002: resolve the CLI through the chain the repo's shell hooks already
      // use, instead of a bare PATH lookup. A checkout whose CLI is only
      // `python -m tortoise` reported `cli_missing` forever and left the
      // crash/kill recovery backstop inert (see `resolveTortoiseCli`).
      const cli = resolveTortoiseCli({ ...process.env, ...(deps.env ?? {}) }, {
        home: deps.home,
        ...(deps.platform ? { platform: deps.platform } : {}),
        onReject: (key, value) => noteDiagnostic(
          `${key}=${value} is not executable — IGNORED; resolving the CLI without it`),
      });
      if (!cli) {
        noteFailure("cli_missing");
        if (!_SWEEP_UNAVAILABLE_WARNED) {
          _SWEEP_UNAVAILABLE_WARNED = true;
          warn("store-sync sweep: no `tortoise` CLI resolved (PATH, $TORTOISE_CLI, "
            + "$TORTOISE_SRC_DIR, or a checkout in ~/.tortoise/hook-src-dir) — "
            + "killed/crashed sessions are only caught when it is installed "
            + "(`tortoise store-sync`)");
        }
        return;
      }
      noteDiagnostic(`store-sync CLI resolved via ${cli.source} → ${cli.argv.join(" ")}`
        + (cli.cwd ? ` (cwd ${cli.cwd})` : ""));
      // `--cursor-dir` is EXPLICIT on purpose: the CLI otherwise defaults to
      // `$HOME/.tortoise/store-sync` while both legs of the line read
      // `<spool-parent>/store-sync`, so under the documented
      // `TORTOISE_CAPTURE_SPOOL_DIR` override the writer and the readers
      // silently disagreed (the dead-letter count read 0, the failure degraded
      // to `exit_N`). Naming it makes them agree by construction — and it is a
      // no-op under the default, where the two paths are the same.
      const tail = ["store-sync", "--no-spool", "--cursor-dir", storeDir];
      if (excludeSessionId) tail.push("--exclude-session-id", excludeSessionId);
      // A batch shim's `argv` is its ComSpec wrap, so the sweep's OWN arguments
      // belong INSIDE the single pre-quoted command line — passing them beside it
      // is what lets `cmd /s` strip a quote that closed something else (see
      // `_verbatimCmdLine`). `sweepSpawnArgs` is the ONE place that decides, so
      // the string asserted by the suite is the string spawned here.
      const spawnArgs = sweepSpawnArgs(cli, tail);
      if (spawnArgs === null) {
        // A batch token we cannot represent (a `"` or a newline). Fail CLOSED with a
        // reason the operator can act on, instead of spawning a line `cmd` would
        // parse differently — the injection shape this seam refuses everywhere else.
        noteFailure("unsafe_batch_arg");
        if (!_SWEEP_UNAVAILABLE_WARNED) {
          _SWEEP_UNAVAILABLE_WARNED = true;
          warn("store-sync sweep: the resolved CLI is a batch shim and an argument "
            + "cannot be passed through `cmd` safely — killed/crashed sessions are not "
            + "being recovered (install the console script, or clear the session id)");
        }
        return;
      }
      // A `python -m tortoise` fallback carries the checkout as `cli.cwd` only
      // so the PACKAGE can be imported; the sweep itself must still run from the
      // user's project so store_sync and the node worker read THAT project's
      // `.tortoise.json` routing, never the checkout's.
      const projectCwd = deps.cwd ?? process.cwd();
      const spawnCwd = cli.kind === "module" ? projectCwd : cli.cwd;
      const spawnEnv = cli.kind === "module" && cli.cwd
        ? {
            ...process.env,
            PYTHONPATH: [cli.cwd, process.env.PYTHONPATH].filter(Boolean).join(delimiter),
          }
        : undefined;
      const child = spawn(cli.argv[0], spawnArgs, {
        detached: true,
        stdio: "ignore",
        // Only the batch arm needs verbatim arguments: it is the one that hands
        // `cmd` a line this seam already quoted.
        ...(cli.batch ? { windowsVerbatimArguments: true } : {}),
        ...(spawnCwd ? { cwd: spawnCwd } : {}),
        ...(spawnEnv ? { env: spawnEnv } : {}),
      });
      _liveSweepChildren.add(child);
      child.on("close", () => { _liveSweepChildren.delete(child); });
      child.on("error", (err) => {
        // A CLI that RESOLVED and then could not be STARTED is not `cli_missing`.
        // That token tells the operator to install a console script, while the
        // real fault is the override they set, or an interpreter that cannot
        // exec. The reason token is what the health line renders, so it has to
        // name the right remedy (review finding 7 on #15019). `cli_missing` is
        // reserved for the case where NOTHING resolved, above.
        const e = err as NodeJS.ErrnoException;
        noteFailure("cli_unrunnable");
        if (_SWEEP_UNAVAILABLE_WARNED) return;
        _SWEEP_UNAVAILABLE_WARNED = true;
        warn(`store-sync sweep: the resolved CLI could not start (${cli.source} → `
          + `${cli.argv.join(" ")}: ${e?.code ?? String(err)}) — killed/crashed sessions `
          + "are not being recovered");
      });
      // `close` (not `exit`) is the listener that covers EVERY end: it fires for
      // a child that ran and failed (`node` too old for the shipped `.ts` worker,
      // missing artifact, no receipt) AND for one that never started. `signal` is
      // the only diagnosis for a swept that was KILLED (OOM, shutdown): `code` is
      // null there, and `exit_null` would throw the reason away exactly where it
      // matters.
      child.on("close", (code, signal) => {
        if (code === 0) {
          // EXIT 0 IS NOT PROOF THE SWEEP RAN. This seam's whole premise is that
          // the status file is the truth, and the CLI's own bookkeeping write is
          // best-effort (`except OSError: pass`) — so a healthy-looking exit can
          // leave NO record, and the line then renders the PREVIOUS verdict over
          // a backstop that never swept. A `tortoise` on PATH that is not the
          // shipped CLI does the same. Corroborate with data already in hand.
          const after = readSweepStatus(storeDir);
          // A coarse-but-FRESH record must not read as older, or this branch
          // OVERWRITES a healthy status and reports `exit_0_without_status` on a
          // box whose backstop works, every sweep. A record from the previous
          // sweep is far older than `CLOCK_SLACK_S`, so the tolerance cannot
          // mask a genuinely stale verdict.
          if (!after || (after.at ?? 0) < sweepStartedAt - CLOCK_SLACK_S) {
            noteFailure("exit_0_without_status");
            if (_SWEEP_UNAVAILABLE_WARNED) return;
            _SWEEP_UNAVAILABLE_WARNED = true;
            warn("store-sync sweep exited 0 but wrote no fresh status — killed/crashed "
              + "sessions may not be recovered; run `tortoise store-sync --json`");
          }
          return;
        }
        const why = code === null ? `signal_${String(signal)}` : `exit_${String(code)}`;
        noteFailure(why);
        if (_SWEEP_UNAVAILABLE_WARNED) return;
        _SWEEP_UNAVAILABLE_WARNED = true;
        warn("store-sync sweep FAILED (" + why.replace("_", " ") + ") — killed/crashed "
          + "sessions are not being recovered; run `tortoise store-sync --json`");
      });
      child.unref();
    } catch {
      noteFailure("spawn_failed");
      if (_SWEEP_UNAVAILABLE_WARNED) return;
      _SWEEP_UNAVAILABLE_WARNED = true;
      warn("store-sync sweep could not be started");
    }
  };

  /** The one health line. Cheap enough to print per session start (a spool scan,
   *  no network), and the only surface that distinguishes a BLOCKED box from an
   *  idle one in a lane log that otherwise produced 259 B. */
  const logHealth = (): void => {
    try {
      log(captureHealthLine(spoolDir, { apiKey: cfg.apiKey }).line);
    } catch (err) {
      warn(`spool health error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  // #1727 T2-P1: the SERVER-VISIBLE install signal — the extension-on-load
  // probe the server's install-probe route documents. Fired per session start
  // (startup/reload/new/resume/fork), matching Claude's SessionStart hook.
  //
  // #3963: `session_start` is also the REPLAY OPPORTUNITY. A prior session that
  // was interrupted (SIGINT, laptop closed, a cancelled shutdown hook) left its
  // turns in the spool; they are filed here — cleanly, before this session has
  // produced a turn of its own.
  //
  // FIRE-AND-FORGET: Pi AWAITS this handler (AgentSession.bindExtensions →
  // `await emit("session_start")`), so awaiting the network would stall startup
  // on a blackholed endpoint. Both the probe and the replay are dispatched with
  // bounded budgets and report when they land.
  //
  // #2100: and the REPLAY ITSELF MOVES OFF THIS TICK. An `async` function runs
  // its body synchronously up to its first `await`, and `flushSpool` scans the
  // spool and reads turn logs before that point — so `void flush(...)` was still
  // charging a 320-entry spool to the handler Pi awaits. `setImmediate` is what
  // makes "never blocks turn start" true for the SYNC half too, not just for
  // the network half.
  pi.on("session_start", (_event, ctx) => {
    bindStatusUi(statusUiOf(ctx));
    if (!cfg.readOnly) void postInstallProbe(cfg, doFetch)
      .then((res) => {
        if (res.ok) {
          // Telemetry, not a status the owner is waiting on: it goes to the log
          // file only. Emitting it to the footer spent the rate-limit window on
          // a one-off line, so the health line that follows milliseconds later
          // was held back — and the operator's first view of the box was a
          // probe receipt instead of `capture: DRAINING`.
          noteDiagnostic(`install probe recorded (harness=${HARNESS})`);
        } else if (res.detail === "no TORTOISE_API_KEY configured") {
          // Already warned at load; the probe is best-effort install telemetry.
        } else {
          warn(`install probe failed (${res.detail ?? res.status}) — capture status may stay "not yet observed"`);
        }
      })
      .catch((err) => {
        warn(`install probe error: ${err instanceof Error ? err.message : String(err)}`);
      });
    // EXCLUDE THE LIVE SESSION. On `/reload` Pi emits
    // `session_shutdown{reason:"reload"}` (skipped — see below) THEN
    // `session_start{reason:"reload"}` for the SAME session, which `turn_end`
    // has already spooled. Filing it here would make the server replay it
    // (`session_existed` → extraction skipped) and `filed_key` would mark it
    // done — so every post-reload decision is stored but NEVER extracted. The
    // replay opportunity is for sessions that are no longer live.
    const current = (ctx.sessionManager?.getSessionId?.() ?? "") as string;
    setImmediate(() => {
      logHealth();
      drain("session_start", { excludeSessionId: current || undefined });
      // #3515 piece 5: the recovery sweep over Pi's OWN session log. It runs
      // here because this is the one moment the product is guaranteed to be
      // alive and idle — and it is a SPAWN, not a scheduler: fires once per
      // start, detached, and never awaited (Pi awaits `session_start`, so a
      // sweep in the handler would put a network drain on the startup path).
      // `excludeSessionId` is load-bearing for the same reason the spool drain
      // excludes the live session: filing THIS session now would make the
      // server skip extraction for every turn after this point.
      // Even a read-only project sweeps: the Pi session log is global and
      // store-sync routes each file by its own header cwd.
      sweepStoreSync(current || undefined);
    });
  });

  // The cheap capture cadence (#3963): after EVERY turn, extend the spool. This
  // is what survives an interrupt — the turn is durable before the next one
  // starts, so a kill can lose at most the in-flight turn.
  pi.on("turn_end", (_event, ctx) => {
    bindStatusUi(statusUiOf(ctx));
    spoolSnapshot(ctx as never);
  });

  // An agent run ENDED: snapshot it, and drain any OTHER session still waiting
  // in the spool. The live session is deliberately excluded — the server
  // replays a succeeded `session_id` as a no-op, so filing a still-growing
  // conversation would freeze the capture at that snapshot and silently drop
  // every later turn.
  // #2100: `agent_end` is awaited by Pi too (`agent-session.js` → `await
  // emit('agent_end')`), and `flushSpool`'s body runs SYNCHRONOUSLY up to its
  // first `await` — the spool scan, the sort and the first turn read all happen
  // on the handler's own tick. `setImmediate` is what makes "this handler never
  // blocks a turn" true for that sync half as well (measured: ~23 ms for a
  // 320-entry spool). The snapshot above stays INLINE — that is the durability
  // guarantee this handler exists for.
  pi.on("agent_end", (_event, ctx) => {
    bindStatusUi(statusUiOf(ctx));
    spoolSnapshot(ctx as never);
    const current = (ctx.sessionManager?.getSessionId?.() ?? "") as string;
    setImmediate(() => drain("agent_end", { excludeSessionId: current || undefined }));
  });

  // The session is ending: snapshot the FINAL turns (durability even if Pi is
  // killed mid-handler), then — for a real end — attempt the filing as the
  // final flush. On `/reload` the SAME session stays alive, so we spool but do
  // not file: a premature file would freeze the capture (see `agent_end`).
  //
  // #2100: this one IS awaited (Pi runs shutdown handlers before exit), so it is
  // the pass where the bounds matter most — an unbounded drain here held a
  // finishing process open for one POST timeout per queued entry.
  pi.on("session_shutdown", async (event, ctx) => {
    bindStatusUi(statusUiOf(ctx));
    spoolSnapshot(ctx as never);
    if (event.reason === "reload") return;
    try {
      // #2100: THE LIVE SESSION GOES FIRST. `flushSpool` ranks oldest-first, so
      // a bounded pass over a spool holding >= FLUSH_MAX_ATTEMPTS older entries
      // never reaches the one session that ONLY shutdown can file — it stays
      // spooled, which is fine on a persistent box and a LOSS on an ephemeral
      // cell whose spool dies with it. One `onlySessionId` pass files it first;
      // the bounded pass then drains the rest as before.
      const live = (ctx.sessionManager?.getSessionId?.() ?? "") as string;
      const liveSummary = live
        ? await flushSpool(cfg, {
            dir: spoolDir,
            fetchImpl: doFetch,
            now: clock(),
            bounds,
            inFlight,
            onlySessionId: live,
          })
        : null;
      const summary = await flushSpool(cfg, {
        dir: spoolDir,
        fetchImpl: doFetch,
        now: clock(),
        bounds,
        inFlight,
      });
      const filedTotal = summary.filed + (liveSummary?.filed ?? 0);
      if (filedTotal > 0) {
        log(`captured session(s) → ${cfg.apiUrl} (filed ${filedTotal})`);
      }
      if (liveSummary) reportFlush(liveSummary, "session_shutdown (live session)", { continuing: false });
      // No continuation exists on this path — the process is exiting, so the
      // un-attempted entries are left for the NEXT session, and the line says so.
      reportFlush(summary, "session_shutdown", { continuing: false });
      // The general pass is the LATER evidence, so it writes last (a quota
      // refusal it saw must win over the live session's 2xx).
      // The targeted (live) pass takes NO claim by design, so it cannot CLEAR a
      // recorded exclusion — and that is now ENFORCED by `applyClaimPolicy` (the fact
      // is carried forward), not merely implied by this write ORDER: the general pass
      // below usually overwrites the record afterwards, but a claim-less leg with a
      // general pass that writes nothing would have left the erasure standing
      // (#14480 review, F1).
      if (liveSummary) recordOutcome(liveSummary);
      recordOutcome(summary);
    } catch (err) {
      warn(`capture error: ${err instanceof Error ? err.message : String(err)}`);
    }
  });
}
