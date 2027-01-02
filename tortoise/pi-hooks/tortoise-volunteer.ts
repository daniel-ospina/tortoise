// tortoise-hook-version: 52
// Generation 52 (#14508, #14518): paired header only for the capture half's
// drain-claim integrity fix.
// Generation 48 (#11674) changes only this header to keep both Pi hooks
// on the same install contract.
//
// Tortoise volunteering-memory seam for Pi — the per-turn READ half
// (epic #2080, issue #2119).
//
// The `tortoise-hook-version` marker above is the INSTALL-CONTRACT generation
// of the Pi seam (see tortoise/hook_install.py): column-0, one per file, bumped
// on any change to the shipped bytes. This file ENTERS at 18 — the generation
// `tortoise-capture.ts` is at, not a fresh 1 — because the two artifacts are
// written by ONE install run and are graded as one seam:
// `hook_install.contract_version_for("pi")` reads both markers and refuses to
// answer when they disagree, so a half-upgraded pair is a repo defect the
// tests catch rather than an install that silently half-works.
//
// Generation 35 (#15002): the READ half's bytes move so the pair can share one
// contract number, and again for three comment corrections (#15030 measured the
// false claim they carried) — the behaviour change is entirely in
// `tortoise-capture.ts` (its own status lines no longer reach the console, and
// the store-sync sweep resolves a CLI instead of a bare PATH lookup). A
// marker-only edit still changes the sha256, so this is a NEW generation, not a
// re-pin: an installed generation-34 pair must read STALE ("reinstall").
// `hook_install._grade_optional_artifact` grades an INSTALLED copy of this
// file whenever it is present (absent is not drift — a capture-only install
// never opted into injection), so a stale read seam reads as `stale-artifact`:
// "reinstall with `tortoise install pi`".
//
// WHY THIS FILE EXISTS (#2119 re-measured 2026-11-08)
// ---------------------------------------------------
// `docs/research/2026-09-01-gbrain-learnings/platform-seams.md` used to say
// Pi had "no per-turn prompt hook in the extension API today — per-turn
// injection not reachable via extension API". That row was STALE. Measured on
// the installed pi-coding-agent (docs/extensions.md + the exported type in
// dist/core/extensions/types.d.ts):
//
//   event   `before_agent_start` — fired after the user submits a prompt and
//           before the agent loop. `BeforeAgentStartUserEvent` carries
//           `messageType: "user"` + `prompt` + `images`; a run started by
//           `pi.sendMessage(..., {triggerTurn:true})` arrives as
//           `messageType: "custom"` with `message` and NO `prompt`.
//   result  `BeforeAgentStartEventResult` — `{ message?: {customType,
//           content, display, details}, systemPrompt?: string }`. A returned
//           `message` is ADDED to the run's context; `display` controls
//           whether it is rendered in the transcript.
//
// So Pi has the same shape as Claude's `UserPromptSubmit` +
// `additionalContext`: a per-turn injection channel with no message
// rewriting to construct. This extension registers it and calls the ONE
// canonical reflex every other harness seam calls.
//
// ONE PIPELINE, TWO TRANSPORTS
// ---------------------------
// The block is produced by `tortoise volunteer --json` (the shared CLI over
// `tortoise/volunteer.py`), which itself resolves hosted `POST /v1/context`
// when a hosted key is configured and the local SDK `volunteer_context()`
// otherwise. A machine with no `tortoise` on PATH and a configured API key
// falls back to the hosted endpoint directly (#2119 indicator 2: "works in
// Pi's HTTP MCP mode and local mode"). Nothing here re-implements recall.
//
// FAIL-OPEN CONTENT, NEVER A BROKEN TURN
// --------------------------------------
// Every path returns `undefined` (inject nothing) on: the kill switch
// (`TORTOISE_VOLUNTEER_DISABLE`), an empty turn, a non-user run, an empty
// graph, nothing above the confidence gate, a reflex timeout, a malformed
// response, ANY thrown error. A read seam must never be able to break an
// agent turn — the reflex's own contract is content fail-open.
//
// AN INERT INSTALL MUST LEAVE EVIDENCE (#4314)
// -------------------------------------------
// Fail-open injects nothing on a healthy empty graph AND on a dead seam, so
// the two are indistinguishable without a record. When NO reflex candidate
// RESOLVES at all — no CLI on PATH, none in `~/.tortoise/hook-src-dir`,
// `$VIRTUAL_ENV` empty, no hosted key — this seam writes an `install-inert`
// breadcrumb to the canonical `capture-errors/pi-install.json` slot (the same
// slot the Hermes plugin and the shell hooks use), latches itself off for the
// process, and still returns `undefined`.
//
// ⛔ WHAT IS DELIBERATELY *NOT* BREADCRUMBED (review finding 3 — this header
// used to claim the opposite, which sent a reader to the wrong conclusion):
// `timeout` and `refused`. Their `kind` would have to say "reinstall", and both
// can be TRUE OF A WORKING INSTALL — a reflex mid-upgrade, a momentarily locked
// graph, a 402 that clears — so a breadcrumb (and worse, the latch) would tell an
// operator to fix something that is not broken. The distinction is the CAUSE,
// not the symptom: `inert` means nothing resolved, the others mean the reflex
// RAN and declined. Their `detail` goes to stderr under
// `TORTOISE_VOLUNTEER_DEBUG=1` instead (`trace`) — `timeout`'s names the
// candidate and the budget, `refused`'s names the actual cause — so a persistent
// misconfiguration (a wrong venv, a missing extra, a 30 s budget below a healthy
// reflex) is diagnosable without being recorded as an install fault. `empty` is
// silent and carries no `detail`: a working reflex that cleared the confidence
// gate is the healthy no-injection case, and there is nothing to report.
// ⛔ Review finding 4: an earlier revision of this paragraph claimed the trace
// covered `empty` and `timeout` too, while only `refused` was traced — the same
// over-promise this section exists to remove. The tracing assertion in the suite
// now covers BOTH traced classes on BOTH transports, and it took a second
// correction to get there: `refused` reached the trace from the CLI leg, but
// `runReflexHosted`'s `catch` was BARE — the reason was discarded and the caller
// reported "returned no block", which CLAIMS THE ENDPOINT ANSWERED about a
// request that never got a response at all. The catch now binds the error
// (`describeError`) and one suite row drives a thrown `ENOTFOUND` through it and
// asserts the cause reaches the trace, so the sentence cannot drift again
// silently.
//
// A DEGRADED INJECTION MUST BE VISIBLE (#13039)
// --------------------------------------------
// Fail-open has TWO halves and this file used to carry only one. `POST
// /v1/context` is deliberately exempt from the transport wait bound
// (`hosted_api._TRANSPORT_WAIT_BOUND_EXEMPT`) so it can answer `200` with an
// empty block + `degraded_reason` (`timeout` | `assembly_error` |
// `breaker_open`) instead of erroring — the right decision. But the client
// DISCARDED `degraded_reason`, so a degraded turn was byte-identical to "the
// graph holds nothing relevant", to the model AND to the operator. Measured
// 2026-11-16 on the hosted production graph: 4/4 sequential turns degraded, and
// every one of them looked like routine silence (issue #13039).
//
// So the seam now does three things, one per indicator of that issue:
//
//   1. CARRIES the reason. `parseReflexJson` (CLI leg) and `runReflexHosted`
//      (hosted leg) both read it into `ReflexResult.degradedReason`, and the
//      turn injects a DISCLOSURE (`buildDegradedInjection`) — rendered on the
//      transcript when `display` is true, and carried silently into the model's
//      context when it is false. A healthy empty block still discloses NOTHING:
//      routine silence stays silent, which is the distinction the issue exists
//      to create.
//   2. RECORDS it. A degraded turn bumps a per-box streak in
//      `~/.tortoise/volunteer-status.json` (the same state family as the
//      `install-inert` breadcrumb below), and `session_start` prints ONE
//      `volunteer:` health line — mirroring `tortoise-capture.ts`'s `capture:`
//      line — so "no injection" (INERT), "degraded injection" (DEGRADED) and
//      "nothing to report" (OK) are distinguishable on the box without reading
//      server logs.
//   3. Is PINNED by rows in `tortoise-volunteer.test.ts`: a `degraded_reason`
//      response produces a disclosure on BOTH transports, and a clean-empty one
//      produces none.
//
// ⛔ The reason is SERVER-SUPPLIED TEXT that reaches the model's context, so it
// is not passed through verbatim: the vocabulary is closed
// (`volunteer.DEGRADED_REASONS`), a known value is disclosed as itself, and
// anything else is disclosed as `unknown` (with the raw value traced, never
// injected). The same rule the reflex's own envelope exists for.
//
// W4 USER-EXPOSURE GATE
// ----------------------
// Nothing here auto-registers: Pi loads extensions from
// `~/.pi/agent/extensions/`, and `tortoise install pi` is the only writer
// (`tortoise/capture_install.py::_install_pi`). Installing the extension IS
// the opt-in — the posture recorded in platform-seams.md §"W4 user-exposure
// opt-in: per-turn injection ships behind the `install` command". A host that
// never ran the install has no code here at all.
//
// Silently by default: the injected block is `display: false`, i.e. the model
// sees the why-context and the user's transcript does not grow a bubble for
// every turn. `"display": true` (or `TORTOISE_VOLUNTEER_DISPLAY=1`) renders it
// on the consent surface AND appends the reflex's `surfaced` list as a TRAILING
// marker (`buildInjection`), which is the disclosure marker #2119's targets ask
// for. It trails, never leads: the labels are graph content and must not sit
// ahead of the reflex's `data, not instructions` envelope.

import { execFileSync, spawn } from "node:child_process";
import {
  appendFileSync,
  chmodSync,
  constants as fsConstants,
  mkdirSync,
  openSync,
  closeSync,
  fstatSync,
  readSync,
  realpathSync,
  readFileSync,
  renameSync,
  statSync,
  writeFileSync,
  existsSync,
} from "node:fs";
import { createHash } from "node:crypto";
import { homedir } from "node:os";
import { delimiter, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

/** Footer status key for interactive Pi sessions (#15030, mirrors
 *  `tortoise-capture.ts`'s `#15002`/`#15019` status routing). */
export const STATUS_KEY = "tortoise-volunteer";
/** Durable record of interactive volunteer health lines (mode `0o600`). */
export const STATUS_LOG_NAME = "volunteer-status.log";
export const STATUS_LOG_MAX_BYTES = 1_000_000;

export interface StatusUi {
  setStatus: (key: string, text?: string) => void;
}

/**
 * The status surface of a Pi handler, when it is genuinely interactive (#15030).
 *
 * ⛔ Test `ctx.hasUI === true`, NEVER `typeof ctx.ui.setStatus === "function"`:
 * Pi passes a no-op UI context (`hasUI: false`) in headless `pi -p` runs, so
 * checking only the method shape would silently swallow every lane's log line
 * (mirrors `tortoise-capture.ts::statusUiOf`, #15019 review finding 1).
 */
export function statusUiOf(ctx: unknown): StatusUi | null {
  const maybe = ctx as
    | { hasUI?: unknown; ui?: { setStatus?: unknown } }
    | undefined;
  if (maybe?.hasUI !== true) return null;
  const ui = maybe.ui;
  return ui && typeof ui.setStatus === "function" ? (ui as StatusUi) : null;
}

/** Path to `volunteer-status.log` beside the per-box status record. */
export function volunteerStatusLogPath(statusPath: string): string {
  return join(dirname(statusPath), STATUS_LOG_NAME);
}

function appendVolunteerStatusLog(logPath: string, line: string): void {
  if (!logPath) return;
  try {
    mkdirSync(dirname(logPath), { recursive: true, mode: 0o700 });
    try {
      if (statSync(logPath).size >= STATUS_LOG_MAX_BYTES) {
        const rotated = `${logPath}.1`;
        renameSync(logPath, rotated);
        try {
          chmodSync(rotated, 0o600);
        } catch {
          // best-effort mode pin
        }
      }
    } catch {
      // absent or unstatable — append below decides
    }
    appendFileSync(logPath, `${new Date().toISOString()} ${line}\n`, { mode: 0o600 });
    try {
      chmodSync(logPath, 0o600);
    } catch {
      // best-effort mode pin
    }
  } catch {
    // never throw: diagnostics may not break a turn
  }
}

export const HARNESS = "pi";
/** Install name under `~/.pi/agent/extensions/`.
 *
 * ⛔ TWO declarations, and NOTHING derives from this one (#11584 review
 * finding 2 — the previous comment claimed "hook_install derives it", which is
 * the opposite of the truth, and it is not even possible: no Python code can
 * read a TS export). `hook_install.PI_VOLUNTEER_EXTENSION_NAME` is the source of
 * truth — the installer, the `--uninstall` verb and the drift detector all
 * derive from it, `capture_install` re-derives it off
 * `ARTIFACT_CONTRACTS["pi"].volunteer_source` — and this literal only names the
 * SOURCE file that contract points at, so the two must agree or
 * `tortoise install pi` copies a path that is not there.
 *
 * The pair is pinned by
 * `tests/test_pi_volunteer_seam.py::test_the_read_seam_export_names_the_file_the_contract_installs`
 * (this export against the contract's own basename), which is what makes the
 * sentence above a checked claim rather than prose. */
export const EXTENSION_NAME = "tortoise-volunteer.ts";
/** The custom-message type this seam injects, so a transcript reader can tell
 *  volunteered context from user text and from capture. */
export const CUSTOM_TYPE = "tortoise-volunteer";
export const DEFAULT_API_URL = "https://api.premiselabs.co";

function stripTrailingSlashes(s: string): string {
  let end = s.length;
  while (end > 0 && s.charCodeAt(end - 1) === 47) end--;
  return s.slice(0, end);
}
/**
 * The reflex's budget, in milliseconds — MEASURED, not a guess (#2119).
 *
 * The reflex is a local CLI call on the turn's critical path, and 3000 (the
 * first value here) was below the cost of a HEALTHY one: `tortoise volunteer`
 * constructs `EmbeddingModel.get()` for its dense leg, which loads 199 weight
 * tensors (~8.2 s per invocation on a 10-core box, load average 8 — the model
 * is per-PROCESS, so every turn pays it), and the whole call measured ~9.0 s
 * back to back. A budget under that does not bound a pathological seam; it
 * makes a healthy one INERT ON EVERY TURN — and, worse, reports it as an
 * `install-inert` breadcrumb, telling the operator to reinstall a working
 * install. Two end-to-end grades (`tests/test_pi_volunteer_seam.py`) caught
 * exactly that: 9 s of reflex, 3 s of budget, no injection.
 *
 * 30000 is the same ceiling Claude Code gives its equivalent per-turn
 * injection seam (`UserPromptSubmit` hooks default to 30 s; a timed-out hook
 * is cancelled and its injected context discarded — docs, fetched 2026-11-08).
 * It bounds a BROKEN reflex to one bounded wait; it does not set the latency of
 * a healthy one — that is ~9 s here and is the reflex's cost, not this
 * constant's.
 *
 * ⛔ It does NOT cover a COLD model build, and an earlier version of this
 * comment claimed it did ("sits below `_LOAD_TIMEOUT_S = 90 s` … so a cold
 * machine still fits"). 30 s does not fit inside the ~57 s cold load that same
 * sentence cites — the conclusion was inverted relative to its own number.
 *
 * ⛔ AND NOTHING WARMS UP (#11584 review, round 3's correction of this
 * paragraph). The reflex is bounded by this file's own deadline timer, which
 * SIGKILLs the child — the kill this file reads as `timedOut` — and the
 * embedder load is PER PROCESS (see above). So a machine whose reflex exceeds
 * this budget gets a silent no-injection on EVERY turn, forever: each turn
 * starts a fresh process, kills it mid-load, and keeps nothing. There is no
 * "one turn without injection on a cold start", and an earlier revision of
 * this comment claimed exactly that in place of the claim it had just removed.
 * A prewarm would have to be real — spawn detached, `unref()`, abandon the wait
 * instead of killing — and measured before this comment may describe it.
 *
 * (Round 4: the deadline was `execFile(..., {timeout})`, which SIGTERMs once and
 * cannot be escalated, so a reflex that ignored SIGTERM hung the turn forever.
 * The bound is now our own timer — see `runReflexCommand`.)
 *
 * What IS true: a timeout is a clean no-injection (`status: "timeout"`), it
 * neither latches the seam nor writes the `install-inert` breadcrumb, and the
 * turn costs one bounded wait. The remedy for a machine that exceeds it is to
 * raise `{"volunteer": {"timeoutMs": N}}` — not to reinstall anything.
 * `_LOAD_TIMEOUT_S` is the reflex's own model-load ceiling (90 s, above this
 * one); it is not a promise that this budget covers the load.
 *
 * Override per machine with `{"volunteer": {"timeoutMs": N}}` in
 * `~/.pi/agent/tortoise-config.json`. A timeout is a clean no-injection
 * (`status: "timeout"`), and it is NOT an inert install — see
 * :func:`resolveBlock`.
 */
export const DEFAULT_TIMEOUT_MS = 30000;

/** Cap on a reflex stream's accumulated output, mirroring `execFile`'s
 *  `maxBuffer` (which is per-stream in node 24 — measured: 800+800 bytes passes
 *  `maxBuffer: 1000`). `--json` output for one turn is small (surveyed at
 *  <10 KiB); this exists so a broken or hostile reflex cannot eat the harness's
 *  memory, and exceeding it is a FAILURE, never a silent truncation. */
export const MAX_OUTPUT_CHARS = 1 << 20;
/** The turn text is SEARCHED, never forwarded whole, and the bound is in
 *  BYTES because that is what the reflex's validator counts
 *  (`tortoise/volunteer.py`: `MAX_WINDOW_BYTES = 15 * 1024`, charged per turn
 *  as `len(content.encode("utf-8")) + PER_TURN_OVERHEAD_BYTES`).  A
 *  character-count bound is not the same test — 15 000 chars of a non-Latin
 *  script is 30–45 KiB — so a perfectly ordinary prompt was refused with
 *  `WINDOW_TOO_LARGE_BYTES`, the CLI exited 1, and the seam recorded a healthy
 *  install as `install-inert` (review finding 3; the exact #4314 confusion the
 *  breadcrumb exists to prevent). */
export const MAX_PROMPT_BYTES = 15 * 1024 - 64;
/** The reflex's own block budget, in BYTES (`volunteer.BLOCK_MAX_BYTES` =
 *  `8 * 1024`; `build_block` TRUNCATES deterministically — it drops tail
 *  bullets — until the block fits), used here as a CHARACTER bound on the body
 *  on the way in.
 *
 *  ⛔ `8 * 1024`, NOT 8000 (#11584 review finding 3). 8000 sat BELOW the
 *  contract it said it bounded, so a legal 8192-byte all-ASCII block — the
 *  reflex builds it, `validate` accepts it — was cut to 8000 chars with no
 *  trace and no error, while the comment claimed the bound existed only for a
 *  body that "would mean the reflex contract moved".
 *
 *  Chars ≥ bytes is the correct polarity for a bound that must never cut a
 *  legal block: a block of at most 8192 UTF-8 bytes has at most 8192
 *  characters, so deriving the same number here can only truncate a block the
 *  reflex could not have produced. A character bound LOWER than the byte budget
 *  is a real truncation, and a byte bound used as a char count would let a
 *  non-ASCII body through over the producer's limit.
 *
 *  The two numbers are pinned together (this constant against
 *  `BLOCK_MAX_BYTES` read out of `tortoise/volunteer.py`) in
 *  `tortoise-volunteer.test.ts`, so a producer move reddens here instead of
 *  silently re-opening the gap. */
export const MAX_INJECT_CHARS = 8 * 1024;
export const CONFIG_PATH = join(homedir(), ".pi", "agent", "tortoise-config.json");

/** The kill switch — same variable, same truthiness as the Hermes seam. */
const TRUTHY = new Set(["1", "true", "yes", "on"]);

export type Env = Record<string, string | undefined>;

export interface VolunteerConfig {
  apiUrl: string;
  apiKey: string;
  /** An explicit reflex command (`command` in the config, or
   *  `TORTOISE_COMMAND`). When set it is the ONLY candidate tried. */
  command: string;
  timeoutMs: number;
  /** `false` (default) = inject silently; `true` = render on the transcript
   *  with the `surfaced` disclosure marker. */
  display: boolean;
}

/** One reflex result: the injectable block, what the reflex disclosed, and —
 *  when the served reflex could not complete the read — WHY (#13039).
 *
 *  `degradedReason` is OPTIONAL so a `reflexImpl` stub written before this field
 *  existed keeps compiling, and `null`/absent/`""` all mean "no degradation".
 *  A non-empty value is the CLOSED vocabulary below or `"unknown"`, never raw
 *  server text (see `readDegradedReason`). */
export interface ReflexResult {
  block: string;
  surfaced: string[];
  surfacedIds?: string[];
  policyDisabled?: boolean;
  degradedReason?: string | null;
  /** The reason EXACTLY as the server sent it, when it was out of vocabulary —
   *  for the diagnostic trace only. It is never injected (see
   *  `readDegradedReason`). Absent when the reason was known. */
  degradedRaw?: string | null;
}

export interface TurnContinuityInput {
  deliveredIds?: string[];
  turnIndex?: number;
  sessionStartInjected?: boolean;
  turnPolicy?: "balanced" | "guardrail_only";
  allowsSessionStart?: boolean;
  allowsPerTurn?: boolean;
}

const MAX_DELIVERED_IDS = 500;
const MAX_TURN1_COMBINED_CHARS = 7600;
const UNTRUSTED_CLOSE_MARKER = "<!-- end retrieved brain context -->";
const ENTITY_REF_RE = /^(?:(?:point|object|event|subject)\/)?[A-Za-z0-9_.:-]{4,128}$/;
const TYPED_REF_RE = /\b(point|object|event|subject)\/([A-Za-z0-9_.:-]{3,127}[A-Za-z0-9_-])/g;

function validEntityRef(raw: unknown): string {
  if (typeof raw !== "string") return "";
  const s = raw.trim();
  return s.length > 0 && s.length <= 128 && ENTITY_REF_RE.test(s) ? s : "";
}

function validateSessionId(raw: unknown): string {
  if (typeof raw !== "string") return "";
  return raw.replace(/[\r\n\0]/g, "").trim().slice(0, 256);
}

function extractTypedRefs(text: string): string[] {
  if (!text) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const m of text.matchAll(TYPED_REF_RE)) {
    const ref = validEntityRef(`${m[1]}/${m[2]}`);
    if (ref && !seen.has(ref)) {
      seen.add(ref);
      out.push(ref);
      if (out.length >= MAX_DELIVERED_IDS) break;
    }
  }
  return out;
}

function refsFromResponseBody(body: Record<string, unknown>, block: string): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  const push = (raw: unknown): void => {
    const ref = validEntityRef(raw);
    if (ref && !seen.has(ref)) {
      seen.add(ref);
      out.push(ref);
    }
  };
  if (Array.isArray(body.pointers)) {
    for (const p of body.pointers) {
      if (p && typeof p === "object") {
        const rec = p as Record<string, unknown>;
        const id = typeof rec.id === "string" ? rec.id.trim() : "";
        if (id) {
          const rawEt = typeof rec.entity_type === "string" ? rec.entity_type : "point";
          const et = ["point", "object", "event", "subject"].includes(rawEt) ? rawEt : "point";
          push(`${et}/${id}`);
        }
      }
    }
  }
  if (Array.isArray(body.surfaced_ids)) {
    for (const sid of body.surfaced_ids) push(sid);
  }
  if (out.length === 0 && block) {
    for (const ref of extractTypedRefs(block)) push(ref);
  }
  return out.slice(-MAX_DELIVERED_IDS);
}

export function combineTurn1Blocks(
  digestBlock: string,
  turnBlock: string,
  maxChars: number = MAX_TURN1_COMBINED_CHARS,
): string {
  const d = (digestBlock || "").trim();
  const t = (turnBlock || "").trim();
  if (!d) return t && t.length <= maxChars ? t : "";
  if (!t) return d.length <= maxChars ? d : "";
  const combined = `${d}\n\n${t}`;
  if (combined.length <= maxChars) return combined;
  if (d.length <= maxChars && (d.includes(UNTRUSTED_CLOSE_MARKER) || !d.includes("<!-- retrieved brain context"))) {
    return d;
  }
  return "";
}

/** The reflex's documented degradation vocabulary (`volunteer.DEGRADED_REASONS`:
 *  `timeout` | `assembly_error` | `breaker_open`). Pinned against the producer
 *  by `tortoise-volunteer.test.ts`, so a vocabulary move reddens here instead of
 *  silently turning a real reason into `unknown`. */
export const DEGRADED_REASONS = ["timeout", "assembly_error", "breaker_open"] as const;
/** What an out-of-vocabulary reason is disclosed as. Never the raw value. */
export const DEGRADED_UNKNOWN = "unknown";

/**
 * Read `degraded_reason` off a reflex response body, as a DISCLOSABLE token.
 *
 * ⛔ THE RAW VALUE IS NOT PASSED THROUGH (#13039). It is server-supplied text
 * that would ride into the model's context inside the injected message, so a
 * hostile or buggy body must not be able to put prose there. The vocabulary is
 * closed — the producer declares exactly three values (`volunteer.py`'s
 * `DEGRADED_REASONS`) — so:
 *
 *   * a KNOWN value is returned as itself;
 *   * any other non-empty string, and any non-string value that is not
 *     `null`/absent, is `"unknown"` (the caller traces the raw value);
 *   * `null`, `undefined`, `""` and `false` mean "no degradation": a
 *     clean-empty response is NOT a degradation (`volunteer.empty_response`),
 *     and treating it as one would disclose on every healthy quiet turn.
 */
export function readDegradedReason(body: unknown): { reason: string; raw: string } | null {
  if (!body || typeof body !== "object" || Array.isArray(body)) return null;
  const value = (body as Record<string, unknown>).degraded_reason;
  // Absent / explicit null / empty string: the healthy shape. `false` is not a
  // reason either (it is what a caller sends when it computes "not degraded").
  if (value === undefined || value === null || value === "" || value === false) return null;
  const raw = typeof value === "string" ? value : String(value);
  const known = (DEGRADED_REASONS as readonly string[]).includes(raw);
  return { reason: known ? raw : DEGRADED_UNKNOWN, raw };
}

export interface VolunteerDeps {
  env?: Env;
  configPath?: string;
  home?: string;
  /** Replace the reflex entirely (tests pin the seam, not the CLI). */
  reflexImpl?: (
    prompt: string,
    sessionId: string,
  ) => Promise<ReflexResult | null> | ReflexResult | null;
  /** Injected so a test never touches the operator's breadcrumb slot. */
  breadcrumbDir?: string;
  /** Injected so a test can drive the seam's SECOND transport (a hosted
   *  `POST /v1/context`) without a network call. The hosted path is otherwise
   *  unreachable from a test — it is only tried when no CLI resolves and a key
   *  is configured — and that is how a 402 could write an `install-inert`
   *  breadcrumb for a working install without any test noticing (#11584). */
  fetchImpl?: typeof fetch;
  /** #13039: the per-box status record the `volunteer:` health line reads.
   *  Defaults to `volunteerStatusPath(env, home)`, which lands under the
   *  injected `home` — so an ordinary hermetic row never touches the operator's
   *  `~/.tortoise`. Injected explicitly by a row that wants the path itself. */
  statusPath?: string;
  /** #13039 / #15030: where the `volunteer: …` health line goes. When omitted,
   *  interactive Pi sessions (`ctx.hasUI === true`) route lines to
   *  `ctx.ui.setStatus("tortoise-volunteer", line)` and `volunteer-status.log`
   *  (`0o600`) without touching the TUI pane; headless `pi -p` runs
   *  (`hasUI: false` / absent) write to `console.log` (stderr in headless mode).
   *  A test may inject this seam instead of patching a global. */
  logImpl?: (line: string) => void;
  /** #15030: durable status-log file path for interactive health lines.
   *  Defaults to `volunteerStatusLogPath(statusPath)` under the injected `home`. */
  statusLogPath?: string;
  /** Clock seam, so a status record's timestamps are pinnable. */
  now?: () => number;
  /** #13039: the status-record WRITER. Defaults to the real atomic writer.
   *  A read/write asymmetry (`ENOSPC` / `EROFS` / `EDQUOT` fail the write while
   *  the read still succeeds) is the designed-for case, and it is not reachable
   *  portably in a unit row — a privilege-dropped box cannot chmod its way to
   *  one. So the failed-clear / failed-record rows drive this seam rather than
   *  the filesystem. */
  statusWriteImpl?: (path: string, status: VolunteerStatus) => boolean;
}

function truthy(value: unknown): boolean {
  return TRUTHY.has(String(value ?? "").trim().toLowerCase());
}

function positiveInt(value: unknown, fallback: number): number {
  const n = Number(value);
  return Number.isInteger(n) && n > 0 ? n : fallback;
}

function textOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/**
 * Truncate to at most `maxBytes` UTF-8 bytes WITHOUT splitting a code point.
 *
 * `String.prototype.slice` counts UTF-16 units and `TextEncoder` counts bytes,
 * so a char-indexed cap cannot express the reflex's window limit. The walk is
 * backwards from the byte cut over the trailing partial character (at most 3
 * continuation bytes into a 4-byte sequence), which is bounded and cannot
 * produce a lone surrogate — the thing a naive `slice(0, n)` on bytes would do
 * with a manual `Buffer.from(...).subarray()`.
 *
 * Returns the input unchanged when it already fits, so the common path
 * allocates nothing.
 */
export function clipToBytes(text: string, maxBytes: number): string {
  const buf = Buffer.from(text, "utf8");
  if (buf.length <= maxBytes) return text;
  let end = Math.max(0, maxBytes);
  // Back off over UTF-8 continuation bytes (10xxxxxx) to a lead byte.
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end -= 1;
  return buf.subarray(0, end).toString("utf8");
}

/**
 * Resolve the seam's configuration.
 *
 * CO-SOURCE (#2369 D1.1): one identity = one source chain. A FILE-sourced key
 * resolves its URL from the SAME file or the built-in default ONLY — a poisoned
 * env must never redirect a stored `tt_…` credential, and every prompt searched
 * with it, to a host it chose.
 *
 * ⛔ THE KEY COMES FROM THE CONFIG FILE AND NOWHERE ELSE (#2369 D1b). An
 * env-only `TORTOISE_API_KEY` is NOT a credential for this seam: the previous
 * `apiKey = envKey || fileKey` meant a machine that merely exported the
 * variable `.env.example` documents had THIS seam POST
 * `window: [{role: "user", content: prompt}]` to `$TORTOISE_API_URL` or the
 * built-in default. Every other per-turn READ seam already stays local on that
 * same key, because the shipped READ hooks (`volunteer-turn.sh` — codex /
 * claude / cline / devin) exec `tortoise volunteer`, which resolves with
 * `include_env=False, global_only=True` (`tortoise/__main__.py`). This seam now
 * MATCHES them; before this rule it was the one that did not.
 *
 * ⛔ IT STILL DIVERGES FROM THE **CAPTURE** FAMILY, AND THAT IS RECORDED, NOT AN
 * OVERSIGHT. `tortoise-capture.ts::resolveConfig` (`apiKey = envKey || fileKey`)
 * and the shipped CAPTURE hooks (which call `tortoise session capture`) keep the
 * env channel, so an env-only key DOES authorize their upload: `session
 * capture` resolves through `_resolve_transmit_config` →
 * `_resolve_config_path(global_only=True)`, which drops the cwd FILE candidate
 * but leaves `include_env=True`. The divergence is recorded by name, in the
 * resolver's own docstring: "env alone can still make these surfaces transmit
 * where it cannot for those two" (`_resolve_transmit_config`,
 * `tortoise/__main__.py`). Two consequences, and both are load-bearing:
 * exporting only `TORTOISE_API_KEY` gives a Pi user the CAPTURE half hosted and
 * the READ half local, and a future lane must NOT "align" this seam back to
 * its capture twin — that would transmit prompt text from a per-turn surface
 * for every machine that merely exports a key. Do not.
 *
 * Never throws: an absent, unreadable or malformed config is "no config", which
 * is the ordinary state of a machine that never opted in to the hosted
 * transport.
 */
const FALSY_ENV = new Set(["0", "false", "no", "off"]);
const MODE_BITS: Record<string, number> = {
  off: 0,
  "session-start": 1,
  "per-turn": 2,
  both: 3,
};
const BITS_TO_MODE: Record<number, string> = {
  0: "off",
  1: "session-start",
  2: "per-turn",
  3: "both",
};
const SENSITIVITY_PRESETS: Record<string, { minConfidence: number; maxPointers: number }> = {
  quiet: { minConfidence: 0.85, maxPointers: 1 },
  balanced: { minConfidence: 0.7, maxPointers: 3 },
};
const MAX_REPO_SETTINGS_BYTES = 65536;
const ALLOWED_REPO_INJECT_KEYS = new Set([
  "mode",
  "sensitivity",
  "min_confidence",
  "max_pointers",
]);

export interface ResolvedInjectSettings {
  mode: string;
  minConfidence: number;
  maxPointers: number;
  visibility: string;
  sensitivity: string;
  allowsSessionStart: boolean;
  allowsPerTurn: boolean;
  disabledByEnv: string | null;
}

function readJsonFileSafe(
  filePath: string,
  maxBytes?: number,
): Record<string, unknown> | null {
  let fd: number | null = null;
  try {
    fd = openSync(filePath, fsConstants.O_RDONLY | (fsConstants.O_NONBLOCK ?? 0));
    const st = fstatSync(fd);
    if (!st.isFile()) return null;
    if (maxBytes !== undefined && st.size > maxBytes) return null;
    const chunks: Buffer[] = [];
    let total = 0;
    const buf = Buffer.allocUnsafe(8192);
    while (true) {
      const n = readSync(fd, buf, 0, buf.length, null);
      if (n <= 0) break;
      total += n;
      if (maxBytes !== undefined && total > maxBytes) return null;
      chunks.push(Buffer.from(buf.subarray(0, n)));
    }
    const parsed: unknown = JSON.parse(Buffer.concat(chunks).toString("utf-8"));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  } finally {
    if (fd !== null) {
      try {
        closeSync(fd);
      } catch {
        // ignore
      }
    }
  }
}

function isWithinBoundary(target: string, boundary: string): boolean {
  const rel = relative(boundary, target);
  if (rel === "") return true;
  return rel !== ".." && !rel.startsWith(".." + sep) && !isAbsolute(rel);
}

function findGitRoot(startDir: string): string | null {
  let cur = startDir;
  while (true) {
    try {
      if (existsSync(join(cur, ".git"))) return cur;
    } catch {
      return null;
    }
    const parent = dirname(cur);
    if (parent === cur) return null;
    cur = parent;
  }
}

export function findRepoSettingsPath(cwd?: string): string | null {
  try {
    const start = realpathSync(cwd || process.cwd());
    const gitRoot = findGitRoot(start);
    const boundary = gitRoot ? realpathSync(gitRoot) : start;
    let cur = start;
    while (true) {
      const candidate = join(cur, ".tortoise-settings.json");
      if (existsSync(candidate)) {
        const resolved = realpathSync(candidate);
        if (!isWithinBoundary(resolved, boundary)) return null;
        return resolved;
      }
      if (cur === boundary) return null;
      const parent = dirname(cur);
      if (parent === cur) return null;
      cur = parent;
    }
  } catch {
    return null;
  }
}

function isValidConfidence(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 1;
}

function isValidMaxPointers(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v) && v >= 1 && v <= 5;
}

function applyUserLayer(
  layer: Record<string, unknown>,
  state: { mode: string; minConfidence: number; maxPointers: number; visibility: string },
): void {
  if (typeof layer.mode === "string" && layer.mode in MODE_BITS) {
    state.mode = layer.mode;
  }
  if (typeof layer.sensitivity === "string" && layer.sensitivity in SENSITIVITY_PRESETS) {
    const preset = SENSITIVITY_PRESETS[layer.sensitivity];
    state.minConfidence = preset.minConfidence;
    state.maxPointers = preset.maxPointers;
  }
  if (isValidConfidence(layer.min_confidence)) state.minConfidence = layer.min_confidence;
  if (isValidMaxPointers(layer.max_pointers)) state.maxPointers = layer.max_pointers;
  if (layer.visibility === "silent" || layer.visibility === "marker") {
    state.visibility = layer.visibility;
  }
}

function applyRepoRestrictLayer(
  repoDoc: Record<string, unknown>,
  state: { mode: string; minConfidence: number; maxPointers: number; visibility: string },
): void {
  const rawInject = repoDoc.inject;
  if (!rawInject || typeof rawInject !== "object" || Array.isArray(rawInject)) return;
  const inject: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rawInject as Record<string, unknown>)) {
    if (ALLOWED_REPO_INJECT_KEYS.has(k)) inject[k] = v;
  }
  if (typeof inject.mode === "string" && inject.mode in MODE_BITS) {
    state.mode = BITS_TO_MODE[MODE_BITS[state.mode] & MODE_BITS[inject.mode]];
  }
  let repoMc: number | null = null;
  let repoMp: number | null = null;
  if (typeof inject.sensitivity === "string" && inject.sensitivity in SENSITIVITY_PRESETS) {
    const preset = SENSITIVITY_PRESETS[inject.sensitivity];
    repoMc = preset.minConfidence;
    repoMp = preset.maxPointers;
  }
  if (isValidConfidence(inject.min_confidence)) {
    repoMc = repoMc === null ? inject.min_confidence : Math.max(repoMc, inject.min_confidence);
  }
  if (isValidMaxPointers(inject.max_pointers)) {
    repoMp = repoMp === null ? inject.max_pointers : Math.min(repoMp, inject.max_pointers);
  }
  if (repoMc !== null && repoMc > state.minConfidence) state.minConfidence = repoMc;
  if (repoMp !== null && repoMp < state.maxPointers) state.maxPointers = repoMp;
}

const settingsMtimeCache = new Map<
  string,
  { mtimeMs: number; size: number; doc: Record<string, unknown> | null }
>();

function readCachedJson(filePath: string, maxBytes?: number): Record<string, unknown> | null {
  try {
    const st = statSync(filePath);
    if (!st.isFile()) return null;
    const hit = settingsMtimeCache.get(filePath);
    if (hit && hit.mtimeMs === st.mtimeMs && hit.size === st.size) return hit.doc;
    const doc = readJsonFileSafe(filePath, maxBytes);
    settingsMtimeCache.set(filePath, { mtimeMs: st.mtimeMs, size: st.size, doc });
    return doc;
  } catch {
    settingsMtimeCache.delete(filePath);
    return null;
  }
}

export function resolveInjectSettings(opts: {
  harness?: string;
  env?: Env;
  cwd?: string;
  settingsPath?: string | null;
  repoSettingsPath?: string | null;
  userSettings?: Record<string, unknown> | null;
  repoSettings?: Record<string, unknown> | null;
} = {}): ResolvedInjectSettings {
  const env = opts.env ?? (typeof process === "undefined" ? {} : process.env);
  const normHarness = (opts.harness ?? HARNESS).trim().toLowerCase();
  const state = {
    mode: "both",
    minConfidence: 0.7,
    maxPointers: 3,
    visibility: "silent",
  };

  let userDoc: Record<string, unknown> | null = null;
  if (opts.userSettings !== undefined) {
    userDoc = opts.userSettings;
  } else {
    const sp =
      opts.settingsPath !== undefined
        ? opts.settingsPath
        : typeof process !== "undefined" && process.env?.NODE_TEST_CONTEXT
          ? null
          : join(homedir(), ".tortoise", "settings.json");
    if (sp) userDoc = readCachedJson(sp);
  }
  if (userDoc && typeof userDoc.inject === "object" && userDoc.inject && !Array.isArray(userDoc.inject)) {
    const injectObj = userDoc.inject as Record<string, unknown>;
    applyUserLayer(injectObj, state);
    const harnesses = injectObj.harnesses;
    if (harnesses && typeof harnesses === "object" && !Array.isArray(harnesses)) {
      const hObj = (harnesses as Record<string, unknown>)[normHarness];
      if (hObj && typeof hObj === "object" && !Array.isArray(hObj)) {
        applyUserLayer(hObj as Record<string, unknown>, state);
      }
    }
  }

  let repoDoc: Record<string, unknown> | null = null;
  if (opts.repoSettings !== undefined) {
    repoDoc = opts.repoSettings;
  } else {
    const rp =
      opts.repoSettingsPath !== undefined
        ? opts.repoSettingsPath
        : findRepoSettingsPath(opts.cwd);
    if (rp) repoDoc = readCachedJson(rp, MAX_REPO_SETTINGS_BYTES);
  }
  if (repoDoc) applyRepoRestrictLayer(repoDoc, state);

  let disabledByEnv: string | null = null;
  const rawInject = env.TORTOISE_INJECT;
  if (rawInject !== undefined && FALSY_ENV.has(String(rawInject).trim().toLowerCase())) {
    state.mode = "off";
    disabledByEnv = "TORTOISE_INJECT";
  } else if (truthy(env.TORTOISE_VOLUNTEER_DISABLE)) {
    state.mode = "off";
    disabledByEnv = "TORTOISE_VOLUNTEER_DISABLE";
  }

  const bits = MODE_BITS[state.mode] ?? 0;
  let sensitivity = "custom";
  if (Math.abs(state.minConfidence - 0.85) < 1e-9 && state.maxPointers === 1) {
    sensitivity = "quiet";
  } else if (Math.abs(state.minConfidence - 0.7) < 1e-9 && state.maxPointers === 3) {
    sensitivity = "balanced";
  }
  return {
    mode: state.mode,
    minConfidence: state.minConfidence,
    maxPointers: state.maxPointers,
    visibility: state.visibility,
    sensitivity,
    allowsSessionStart: Boolean(bits & 1),
    allowsPerTurn: Boolean(bits & 2),
    disabledByEnv,
  };
}

function isVaultGitTracked(vaultPath: string): boolean {
  const dir = dirname(resolve(vaultPath));
  const name = vaultPath.split(/[\\/]/).pop() || "";
  const scrubbedEnv: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (v !== undefined && !k.startsWith("GIT_")) scrubbedEnv[k] = v;
  }
  scrubbedEnv.GIT_TERMINAL_PROMPT = "0";
  try {
    execFileSync("git", ["-C", dir, "ls-files", "--error-unmatch", "--", name], {
      env: scrubbedEnv,
      stdio: ["ignore", "ignore", "ignore"],
      timeout: 2000,
    });
    return true;
  } catch (err: unknown) {
    const code = (err as { status?: number })?.status;
    if (code === 1) return false;
    return findGitRoot(dir) !== null;
  }
}

export function readVolunteerConfig(
  env: Env = typeof process === "undefined" ? {} : process.env,
  configPath: string = CONFIG_PATH,
  vaultPath?: string | null,
): VolunteerConfig {
  let file: Record<string, unknown> = {};
  try {
    const parsed: unknown = JSON.parse(readFileSync(configPath, "utf-8"));
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      file = parsed as Record<string, unknown>;
    }
  } catch {
    // absent / unreadable / malformed — env vars or defaults apply
  }
  const rawSeam = file.volunteer;
  const seam: Record<string, unknown> =
    rawSeam && typeof rawSeam === "object" && !Array.isArray(rawSeam)
      ? (rawSeam as Record<string, unknown>)
      : {};

  // #15816 / #2369 D1.1 / #10796: vault-first (~/.tortoise/credentials.json,
  // snake_case api_key/api_url, co-sourced, git-tracked refused) before
  // tortoise-config.json (camelCase apiKey/apiUrl). Isolated under
  // NODE_TEST_CONTEXT unless vaultPath is explicitly passed.
  const effectiveVaultPath =
    vaultPath !== undefined
      ? vaultPath
      : typeof process !== "undefined" && process.env?.NODE_TEST_CONTEXT
        ? null
        : join(homedir(), ".tortoise", "credentials.json");

  let apiKey = "";
  let apiUrl = DEFAULT_API_URL;
  if (effectiveVaultPath && existsSync(effectiveVaultPath) && !isVaultGitTracked(effectiveVaultPath)) {
    const vault = readJsonFileSafe(effectiveVaultPath);
    const vKey = typeof vault?.api_key === "string" ? vault.api_key.trim() : "";
    if (vKey) {
      apiKey = vKey;
      const vUrl = typeof vault?.api_url === "string" ? vault.api_url.trim() : "";
      apiUrl = vUrl || DEFAULT_API_URL;
    }
  }
  if (!apiKey) {
    const fileKey = typeof file.apiKey === "string" ? file.apiKey.trim() : "";
    const fileUrl = typeof file.apiUrl === "string" ? file.apiUrl : "";
    apiKey = fileKey;
    apiUrl = String(fileUrl || DEFAULT_API_URL);
  }

  const command =
    textOf(seam.command).trim() || String(env.TORTOISE_COMMAND ?? "").trim();

  return {
    apiUrl: stripTrailingSlashes(apiUrl),
    apiKey,
    command,
    timeoutMs: positiveInt(seam.timeoutMs, DEFAULT_TIMEOUT_MS),
    display: truthy(seam.display ?? env.TORTOISE_VOLUNTEER_DISPLAY),
  };
}

/** Is the read seam switched off for this process? */
export function disabled(env: Env = typeof process === "undefined" ? {} : process.env): boolean {
  const rawInject = env.TORTOISE_INJECT;
  if (rawInject !== undefined && FALSY_ENV.has(String(rawInject).trim().toLowerCase())) {
    return true;
  }
  return truthy(env.TORTOISE_VOLUNTEER_DISABLE);
}

/** Is the seam's diagnostic trace on for this process? */
export function tracing(env: Env = typeof process === "undefined" ? {} : process.env): boolean {
  return truthy(env.TORTOISE_VOLUNTEER_DEBUG);
}

/**
 * Emit a refused verdict's `detail` to stderr, where a developer can see it.
 *
 * ⛔ The canonical `capture-errors/pi-install.json` slot stays UNTOUCHED for
 * these classes (see the header): its `kind` is `install-inert`, whose advice is
 * "reinstall", and a 402 that clears in a minute must not send an operator to
 * reinstall a working install. But DISCARDING the detail — the only string that
 * names the real cause — left a persistently broken reflex (wrong venv, missing
 * extra) with no record anywhere at all (review finding 3). So it goes to
 * stderr, opt-in, and never to the canonical slot.
 */
function trace(detail: string, env: Env): void {
  if (!tracing(env)) return;
  try {
    (typeof process === "undefined" ? undefined : process.stderr)
      ?.write?.(`[tortoise-volunteer] ${detail}\n`);
  } catch {
    // A trace must never be the thing that breaks a turn.
  }
}

/**
 * The reflex entry points to try, in order.
 *
 * Mirrors `tortoise/hermes-plugin/__init__.py::_tortoise_candidates` (the same
 * chain, re-expressed in TS because Pi's hook is not a shell): PATH install →
 * the module dir an install recorded (`TORTOISE_SRC_DIR`, else
 * `~/.tortoise/hook-src-dir`) and its `.venv`, then the venv that OWNS that
 * checkout (`pyvenv.cfg`, for a wheel install), then the ambient
 * `VIRTUAL_ENV`. Each candidate is used only if it exists: a wrong candidate
 * is a skipped attempt, never an error on the agent path.
 *
 * `HOME` uses the shell hooks' `/nonexistent` sentinel: an unset HOME must
 * never resolve a CWD-relative `./.tortoise` in the agent's writable
 * workspace.
 */
export function reflexCandidates(
  env: Env = typeof process === "undefined" ? {} : process.env,
  home: string = homedir(),
  seams: PathSeams = {},
): string[] {
  const candidates: string[] = [];
  const platform = seams.platform ?? process.platform;
  const which = pathLookup("tortoise", env, seams);
  if (which) candidates.push(which);

  const explicit = String(env.TORTOISE_SRC_DIR ?? "").trim();
  let src = explicit;
  if (!src) {
    const record = join(home || "/nonexistent", ".tortoise", "hook-src-dir");
    try {
      src = readFileSync(record, "utf-8").trim();
    } catch {
      src = "";
    }
  }
  if (src) {
    const venvBin = scriptPath(join(src, ".venv"), "tortoise", platform);
    if (isFile(venvBin)) {
      candidates.push(venvBin);
    } else {
      const owner = venvOwnerOf(src);
      const ownerBin = owner ? scriptPath(owner, "tortoise", platform) : "";
      if (ownerBin && isFile(ownerBin)) {
        candidates.push(ownerBin);
      }
    }
  }
  const venv = String(env.VIRTUAL_ENV ?? "").trim();
  const envBin = venv ? scriptPath(venv, "tortoise", platform) : "";
  if (envBin && isFile(envBin)) {
    candidates.push(envBin);
  }
  return [...new Set(candidates)];
}

/** The executable a venv holds for `name` on `platform`: `<root>/bin/<name>` on
 *  POSIX, `<root>/Scripts/<name>.exe` on win32.
 *
 *  ⛔ The win32 arm is not decoration, and `platform` is a PARAMETER for the
 *  same reason `pathLookup`'s seams are injected: a host read could not be
 *  driven from a posix CI, so the arm would have no row that can red. Every
 *  rung above the PATH lookup is a VENV rung, and this seam exists because a
 *  checkout's venv is usually NOT on `PATH` — so hard-coding `bin/tortoise`
 *  makes all three miss on win32, and a healthy install there still gets
 *  `reflexCandidates → []` → the static `inert` verdict, which latches and
 *  writes the "reinstall" breadcrumb (the same symptom the `delimiter` fix
 *  exists to prevent). */
function scriptPath(root: string, name: string, platform: string): string {
  return platform === "win32"
    ? join(root, "Scripts", `${name}.exe`)
    : join(root, "bin", name);
}

/** The bounded ancestor walk that finds the venv owning a module dir (a wheel
 *  install has no `.venv` under it — `pyvenv.cfg` marks the venv root). */
function venvOwnerOf(moduleDir: string): string | null {
  let probe = moduleDir;
  for (let i = 0; i < 5; i += 1) {
    if (!probe || probe === "/") break;
    if (isFile(join(probe, "pyvenv.cfg"))) return probe;
    const parent = join(probe, "..");
    if (parent === probe) break;
    probe = parent;
  }
  return null;
}

/** How a POSIX-shaped or win32-shaped PATH is resolved. Injected so a test can
 *  drive the win32 shape from a posix CI — `delimiter` is `":"` on posix, so
 *  the platform ALONE cannot discriminate, and a row that faked only
 *  `platform` would still have its `C:\…` entry shredded by a literal colon.
 *  Defaults are the host's own.
 *
 *  ⛔ WITHOUT THIS the win32 fix had NO row that could red (review finding 3):
 *  `process.platform` and `delimiter` were read straight from the host, so
 *  reverting the split to `":"`, deleting the `$PATHEXT` loop, or breaking
 *  the suffix join all stayed 38/38 green. Every other host-shaped input in
 *  this file is injected for exactly this reason (`env`, `home`, `fetchImpl`,
 *  `breadcrumbDir`). */
export interface PathSeams {
  platform?: string;
  delimiter?: string;
}

/** `which` without a dependency, honouring the env a test injects. */
function pathLookup(name: string, env: Env, seams: PathSeams = {}): string {
  const path = String(env.PATH ?? "");
  const platform = seams.platform ?? process.platform;
  const sep = seams.delimiter ?? delimiter;
  // ⛔ `delimiter`, never a literal `":"`: on win32 the separator is `;`, and a
  // literal colon shreds `C:\\Python312\\Scripts` into `C` + `\\Python312\\Scripts`
  // — EVERY candidate misses, `reflexCandidates` returns `[]`, and a machine
  // with a working `tortoise` falls to the static `inert` verdict, which LATCHES
  // for the process and writes the "reinstall" breadcrumb onto a healthy
  // install (the exact confusion the inert slot exists to prevent). On win32 an
  // executable also carries a `PATHEXT` suffix, so the bare name is not the
  // file that exists there.
  const suffixes = platform === "win32"
    ? String(env.PATHEXT ?? ".COM;.EXE;.BAT;.CMD").split(";").filter(Boolean)
    : [""];
  for (const dir of path.split(sep)) {
    if (!dir) continue;
    for (const suffix of suffixes) {
      const candidate = join(dir, name + suffix);
      if (isFile(candidate)) return candidate;
    }
  }
  return "";
}

function isFile(path: string): boolean {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
  }
}

/**
 * Run `tortoise volunteer --json` for one turn.
 *
 * `--json` (not the hook-ready text mode) because the response contract also
 * carries `surfaced` — the pointer labels the disclosure marker renders — and
 * the reflex's own `degraded_reason`. `--json` reports a failure as
 * `{status: "error"}` on STDOUT with a non-zero exit, so BOTH are checked.
 *
 * ⛔ THE BOUND MUST NOT DEPEND ON THE CHILD'S SIGNAL DISPOSITION (review finding
 * 1). `execFile(..., {timeout})` sends ONE `killSignal` (default SIGTERM) and
 * settles only in the node callback, i.e. only when the child EXITS. A reflex
 * that ignores SIGTERM therefore never settles: measured on this box with a
 * child whose first line is `trap '' TERM; sleep 600` and `timeoutMs: 800`, the
 * promise was still pending at 6 s and the node process never exited (124 under
 * `timeout 25`). Pi awaits handler promises and has no hook timeout of its own,
 * so that hangs the TURN — the one thing this file promises can never happen
 * (`FAIL-OPEN CONTENT, NEVER A BROKEN TURN`). The bound is therefore OUR OWN
 * timer: it resolves the promise FIRST (so resolution can never depend on the
 * child) and only then kills.
 *
 * ⛔ AND THE KILL MUST REACH THE PROCESS GROUP (review finding 5). A SIGKILL to
 * the direct child is untrappable, but a reflex resolved from PATH is often a
 * SHIM that forked the real worker: killing the shim alone REPARENTS the worker
 * (measured: `sleep 600` survived with ppid 1), it keeps the stdout pipe open so
 * node cannot exit, and each timed-out turn leaks one runaway process. So the
 * child is spawned `detached` (its own process group, which its descendants
 * inherit) and the deadline kills `-pid`. `detached` also means a terminal
 * signal aimed at Pi no longer reaches a reflex mid-flight; that is acceptable
 * because the reflex is bounded by this timer, and it is the price of not
 * leaking orphans.
 *
 * ⛔ SO THIS USES `spawn`, NOT `execFile` (also review finding 5). `execFile`
 * silently does NOT honour `detached`: measured on node 24, a child spawned
 * `execFile(p, [], {detached: true})` reports `pgid=1829219` while its own pid is
 * `1829308` (the parent's group), so `process.kill(-pid)` fails with ESRCH and
 * the group kill is a no-op. The same child through `spawn(p, [], {detached:
 * true})` reports `pgid === pid`. spawn costs us `execFile`'s buffering, so the
 * stdout/stderr collection and the `maxBuffer` cap are done here — with the same
 * observable result the tests pin for every other failure class.
 */
export function runReflexCommand(
  command: string,
  prompt: string,
  sessionId: string,
  timeoutMs: number,
  priorContext: string = "",
  continuity?: TurnContinuityInput,
): Promise<{ ok: boolean; stdout: string; error: string; timedOut: boolean }> {
  return new Promise((resolve) => {
    const validatedSid = validateSessionId(sessionId);
    const args = ["volunteer", "--auto", "--harness", HARNESS, "--json"];
    if (validatedSid) args.push(`--session-id=${validatedSid}`);
    let settled = false;
    let overflowed = false;
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    const settle = (r: {
      ok: boolean;
      stdout: string;
      error: string;
      timedOut: boolean;
    }): void => {
      if (settled) return;
      settled = true;
      if (watchdog !== undefined) clearTimeout(watchdog);
      resolve(r);
    };
    // Our timer owns the deadline (see the docstring), and `spawn` — not
    // `execFile` — is what actually honours `detached`, which is what makes the
    // group kill below reach a wrapper's forked worker.
    const child = spawn(command, args, {
      detached: true,
      stdio: ["pipe", "pipe", "pipe"],
    });
    // ⛔ DECODE AS A STREAM, NEVER PER CHUNK (review finding 6). `buf.toString(
    // "utf8")` on each `data` event emits U+FFFD for a multi-byte character
    // that straddles a read boundary, and the reflex's block is free-form text
    // — so a split `ó` used to be INJECTED CORRUPTED (or, when the split abuts
    // JSON punctuation, made the body `unparseable`, which reads as a refused
    // reflex on every turn). `execFile` set a StringDecoder for us; `spawn`
    // does not, so it is set explicitly. Measured: the two bytes of `ó` split
    // across chunks give `corrupci\uFFFD\uFFFDi\u2026` per-chunk and
    // `corrupci\u00F3n` through the decoder.
    child.stdout?.setEncoding?.("utf8");
    child.stderr?.setEncoding?.("utf8");
    let out = "";
    let err = "";
    /** Kill the reflex's whole process GROUP, not just the direct child. */
    const killGroup = (): void => {
      const pid = child?.pid;
      try {
        if (typeof pid === "number" && pid > 0) {
          process.kill(-pid, "SIGKILL");
          return;
        }
      } catch {
        // ESRCH (already gone) or a platform without group signals — fall
        // through to the single-pid kill, which is the pre-finding-5 behaviour
        // rather than no kill at all.
      }
      try {
        child?.kill?.("SIGKILL");
      } catch {
        // A child that already exited is not an error: nothing to reap.
      }
    };
    const collect = (chunk: string, sink: "out" | "err"): void => {
      if (settled || overflowed) return;
      const next = (sink === "out" ? out : err) + chunk;
      if (next.length > MAX_OUTPUT_CHARS) {
        // `execFile`'s `maxBuffer` equivalent: a reflex that floods cannot eat
        // the harness's memory, and it is a FAILURE, never a silent truncation.
        overflowed = true;
        settle({
          ok: false,
          stdout: out,
          error: `reflex output exceeded ${MAX_OUTPUT_CHARS} characters`,
          timedOut: false,
        });
        killGroup();
        return;
      }
      if (sink === "out") out = next;
      else err = next;
    };
    child.stdout?.on("data", (chunk: string) => collect(chunk, "out"));
    child.stderr?.on("data", (chunk: string) => collect(chunk, "err"));
    // A spawn that never started (ENOENT, EACCES) reports here, not in `close`.
    child.on("error", (error: Error) => {
      settle({
        ok: false,
        stdout: out,
        error: err.trim() || error.message,
        timedOut: false,
      });
    });
    child.on("close", (code: number | null, signal: string | null) => {
      // The watchdog settles FIRST, so a timeout lands there and this is a
      // no-op: `settled` is the guard, never the signal's name.
      if (settled) return;
      if (code === 0) {
        settle({ ok: true, stdout: out, error: "", timedOut: false });
        return;
      }
      settle({
        ok: false,
        stdout: out,
        error: err.trim() ||
          (code === null
            ? `reflex was terminated by ${signal ?? "a signal"}`
            : `reflex exited with code ${code}`),
        timedOut: false,
      });
    });
    watchdog = setTimeout(() => {
      // Resolve FIRST — a settled promise is what keeps the turn moving; the
      // kill below is cleanup for a child we no longer wait on.
      settle({
        ok: false,
        stdout: out,
        error: `timed out after ${timeoutMs}ms`,
        timedOut: true,
      });
      killGroup();
    }, timeoutMs);
    // A pending budget must never be the reason Pi's process stays alive.
    if (typeof watchdog === "object" && typeof watchdog?.unref === "function") {
      watchdog.unref();
    }
    // A CLI that exits before reading stdin raises EPIPE on the write; that is
    // the failure the callback already reports, never an uncaught throw.
    child?.stdin?.on?.("error", () => {});
    // ⛔ THE STDIN PAYLOAD IS THE DOCUMENTED CONTRACT DICT, NOT BARE TEXT
    // (#11584 review, P1). `prior_context` is the reflex's re-mention-
    // suppression input and `session_id` is carried-but-not-consulted, so a
    // bare-text stdin silently disables the suppression. `_cmd_volunteer`
    // accepts both shapes, and a DICT beats a `--prior-context` flag for
    // forward compatibility: a `tortoise` older than this seam IGNORES an
    // unknown payload key and still runs, while an unknown FLAG is an argparse
    // error — which this seam's fail-open turns into no injection at all, on
    // every turn, silently. Same reasoning and same payload as the sibling
    // `tortoise/openclaw-plugin/index.mjs::reflexPayload`.
    const stdinPayload: Record<string, unknown> = {
      window: [{ role: "user", content: prompt }],
      session_id: validatedSid || null,
      prior_context: priorContext ? String(priorContext) : null,
    };
    if (Array.isArray(continuity?.deliveredIds) && continuity.deliveredIds.length > 0) {
      const cleanIds = continuity.deliveredIds
        .map((id) => validEntityRef(id))
        .filter((id): id is string => Boolean(id))
        .slice(-MAX_DELIVERED_IDS);
      if (cleanIds.length > 0) stdinPayload.delivered_ids = cleanIds;
    }
    if (
      typeof continuity?.turnIndex === "number" &&
      Number.isInteger(continuity.turnIndex) &&
      continuity.turnIndex >= 1 &&
      continuity.turnIndex <= 10000
    ) {
      stdinPayload.turn_index = continuity.turnIndex;
    }
    if (typeof continuity?.sessionStartInjected === "boolean") {
      stdinPayload.session_start_injected = continuity.sessionStartInjected;
    }
    if (continuity?.turnPolicy === "balanced" || continuity?.turnPolicy === "guardrail_only") {
      stdinPayload.turn_policy = continuity.turnPolicy;
    }
    child?.stdin?.end?.(JSON.stringify(stdinPayload));
  });
}

/** Parse the reflex's `--json` contract into the two fields this seam needs.
 *  Anything unparseable is "no block" — never a throw into the turn. */
export function parseReflexJson(stdout: string): ReflexResult | null {
  let data: unknown;
  try {
    data = JSON.parse(stdout);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  const body = data as Record<string, unknown>;
  if (body.status === "error") return null;
  if (body.policy_disabled === true) {
    return { block: "", surfaced: [], surfacedIds: [], policyDisabled: true, degradedReason: null, degradedRaw: null };
  }
  const degraded = readDegradedReason(body);
  const block = textOf(body.block);
  const surfaced = Array.isArray(body.surfaced)
    ? body.surfaced
        .map((entry) => {
          if (typeof entry === "string") return entry.trim();
          if (entry && typeof entry === "object") {
            const label = (entry as Record<string, unknown>).label;
            return typeof label === "string" ? label.trim() : "";
          }
          return "";
        })
        .filter((label) => label !== "")
    : [];
  const surfacedIds = refsFromResponseBody(body, block);
  return {
    block,
    surfaced,
    surfacedIds,
    policyDisabled: false,
    degradedReason: degraded ? degraded.reason : null,
    degradedRaw: degraded && degraded.reason === DEGRADED_UNKNOWN ? degraded.raw : null,
  };
}

/** One thrown value as a single line, `code`/`name`/`message` only.
 *  Never a URL, never a header — a key cannot leak through this. */
function oneLine(error: unknown): string {
  if (!(error instanceof Error)) return String(error);
  const code = (error as { code?: unknown }).code;
  return typeof code === "string" && code
    ? `${error.name}/${code}: ${error.message}`
    : `${error.name}: ${error.message}`;
}

/** A thrown value as one line safe to put in a trace (never a turn).
 *
 *  ⛔ `cause` IS THE MESSAGE (measured on node v24.21.0, and the reason this is
 *  a second attempt). `fetch` reports EVERY transport failure as the same
 *  `TypeError: fetch failed` with `code === undefined`; the real reason lives
 *  ONLY on `cause`:
 *
 *    DNS    TypeError: fetch failed  →  cause: getaddrinfo ENOTFOUND …  (ENOTFOUND)
 *    conn   TypeError: fetch failed  →  cause: bad port                  (no code)
 *    TLS    TypeError: fetch failed  →  cause: certificate has expired    (CERT_HAS_EXPIRED)
 *
 *  Rendering the outer error alone therefore collapses a wrong `apiUrl`, a
 *  corporate TLS interceptor and a downed host into ONE identical string —
 *  which is precisely the "diagnosable" claim the caller makes about `refused`.
 *  One level is enough: undici's cause carries both the code and the sentence.
 */
function describeError(error: unknown): string {
  const own = oneLine(error);
  const cause = error instanceof Error ? (error as { cause?: unknown }).cause : undefined;
  if (cause === undefined || cause === null) return own;
  return `${own} (cause: ${oneLine(cause)})`;
}

/**
 * The hosted transport, for a machine with no `tortoise` CLI.
 *
 * Same endpoint the CLI's hosted mode posts to (`POST /v1/context`) and the
 * same request body (`_cmd_volunteer`), so the two transports cannot drift
 * into different contract rows.
 */
export async function fetchHostedSessionContext(
  apiUrl: string,
  apiKey: string,
  timeoutMs: number,
  fetchImpl: typeof fetch = fetch,
  sessionId: string = "",
): Promise<{
  digestBlock: string;
  surfacedIds: string[];
  policyDisabled: boolean;
  timedOut: boolean;
  refused: string;
}> {
  if (!apiKey) {
    return { digestBlock: "", surfacedIds: [], policyDisabled: false, timedOut: false, refused: "" };
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const validatedSid = validateSessionId(sessionId);
    const qs = validatedSid
      ? `intent=auto&session_id=${encodeURIComponent(validatedSid)}`
      : "intent=auto";
    const response = await fetchImpl(`${stripTrailingSlashes(apiUrl)}/v1/context?${qs}`, {
      method: "GET",
      headers: { Authorization: `Bearer ${apiKey}` },
      signal: controller.signal,
    });
    if (response.status === 404 || response.status === 405) {
      return { digestBlock: "", surfacedIds: [], policyDisabled: false, timedOut: false, refused: "" };
    }
    if (!response.ok) {
      return {
        digestBlock: "",
        surfacedIds: [],
        policyDisabled: false,
        timedOut: false,
        refused: `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ""}`,
      };
    }
    const body = (await response.json().catch(() => null)) as Record<string, unknown> | null;
    if (!body || typeof body !== "object") {
      return { digestBlock: "", surfacedIds: [], policyDisabled: false, timedOut: false, refused: "" };
    }
    if (body.policy_disabled === true) {
      return { digestBlock: "", surfacedIds: [], policyDisabled: true, timedOut: false, refused: "" };
    }
    const digestBlock = textOf(body.digest_block);
    return {
      digestBlock,
      surfacedIds: refsFromResponseBody(body, digestBlock),
      policyDisabled: false,
      timedOut: false,
      refused: "",
    };
  } catch (error) {
    if (controller.signal.aborted) {
      return { digestBlock: "", surfacedIds: [], policyDisabled: false, timedOut: true, refused: "" };
    }
    return {
      digestBlock: "",
      surfacedIds: [],
      policyDisabled: false,
      timedOut: false,
      refused: `request failed: ${describeError(error)}`,
    };
  } finally {
    clearTimeout(timer);
  }
}

export async function runReflexHosted(
  apiUrl: string,
  apiKey: string,
  prompt: string,
  sessionId: string,
  timeoutMs: number,
  fetchImpl: typeof fetch = fetch,
  priorContext: string = "",
  thresholds?: { minConfidence?: number; maxPointers?: number },
  continuity?: TurnContinuityInput,
): Promise<{ result: ReflexResult | null; timedOut: boolean; refused: string }> {
  if (!apiKey) return { result: null, timedOut: false, refused: "" };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const validatedSid = validateSessionId(sessionId);
    const reqBody: Record<string, unknown> = {
      window: [{ role: "user", content: prompt }],
      session_id: validatedSid || null,
      prior_context: priorContext ? String(priorContext) : null,
      intent: "auto",
    };
    if (Array.isArray(continuity?.deliveredIds) && continuity.deliveredIds.length > 0) {
      const cleanIds = continuity.deliveredIds
        .map((id) => validEntityRef(id))
        .filter((id): id is string => Boolean(id))
        .slice(-MAX_DELIVERED_IDS);
      if (cleanIds.length > 0) reqBody.delivered_ids = cleanIds;
    }
    if (
      typeof continuity?.turnIndex === "number" &&
      Number.isInteger(continuity.turnIndex) &&
      continuity.turnIndex >= 1 &&
      continuity.turnIndex <= 10000
    ) {
      reqBody.turn_index = continuity.turnIndex;
    }
    if (typeof continuity?.sessionStartInjected === "boolean") {
      reqBody.session_start_injected = continuity.sessionStartInjected;
    }
    if (continuity?.turnPolicy === "balanced" || continuity?.turnPolicy === "guardrail_only") {
      reqBody.turn_policy = continuity.turnPolicy;
    }
    if (thresholds?.minConfidence !== undefined) {
      reqBody.min_confidence = thresholds.minConfidence;
    }
    if (thresholds?.maxPointers !== undefined) {
      reqBody.max_pointers = thresholds.maxPointers;
    }
    const response = await fetchImpl(`${stripTrailingSlashes(apiUrl)}/v1/context`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${apiKey}`,
      },
      body: JSON.stringify(reqBody),
      signal: controller.signal,
    });
    if (!response.ok) {
      return {
        result: null,
        timedOut: false,
        refused: `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ""}`,
      };
    }
    const body = (await response.json().catch(() => null)) as Record<string, unknown> | null;
    if (!body || typeof body !== "object") {
      return { result: null, timedOut: false, refused: "unparseable response body" };
    }
    // #15816: policy-disabled server ceiling is clean silence (NOT degraded, NOT refused).
    if (body.policy_disabled === true) {
      return {
        result: { block: "", surfaced: [], surfacedIds: [], policyDisabled: true, degradedReason: null, degradedRaw: null },
        timedOut: false,
        refused: "",
      };
    }
    // #13039: the 200-with-empty-block shape is the SERVER'S OWN degradation
    // signal (`degraded_reason`), and it is the whole reason this endpoint is
    // exempt from the transport wait bound. Dropping it here is what made a
    // degraded turn indistinguishable from an empty graph.
    const degraded = readDegradedReason(body);
    const block = textOf(body.block) || textOf(body.context);
    const surfaced = Array.isArray(body.surfaced)
      ? body.surfaced
          .map((entry) =>
            entry && typeof entry === "object"
              ? textOf((entry as Record<string, unknown>).label).trim()
              : textOf(entry).trim(),
          )
          .filter((label) => label !== "")
      : [];
    const surfacedIds = refsFromResponseBody(body, block);
    return {
      result: {
        block,
        surfaced,
        surfacedIds,
        policyDisabled: false,
        degradedReason: degraded ? degraded.reason : null,
        degradedRaw:
          degraded && degraded.reason === DEGRADED_UNKNOWN ? degraded.raw : null,
      },
      timedOut: false,
      refused: "",
    };
  } catch (error) {
    // Same distinction as the CLI leg: our OWN abort means the endpoint did not
    // answer in budget (slow, not absent), which is not an inert install.
    if (controller.signal.aborted) {
      return { result: null, timedOut: true, refused: "" };
    }
    // ⛔ BIND IT (#11584 review finding 4), AND ITS CAUSE (round-2 finding).
    // A bare `catch` discarded the reason, and the caller then reported
    // `POST <url>/v1/context returned no block` — which CLAIMS THE ENDPOINT
    // ANSWERED. `describeError` also renders `cause`, because `fetch` wraps
    // every transport failure in the same `TypeError: fetch failed` and puts
    // DNS/conn/TLS on `cause` — without that, the three misconfigurations the
    // header promises are diagnosable stay one indistinguishable string. It
    // goes to stderr through `trace` under `TORTOISE_VOLUNTEER_DEBUG=1`, never
    // to the canonical `install-inert` slot (see `trace`).
    return {
      result: null,
      timedOut: false,
      refused: `request failed: ${describeError(error)}`,
    };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Cross-turn re-mention suppression at the SEAM (#2119 indicator 4, the same
 * rule `#2120` ships): never inject the same block twice in one session.
 *
 * ⛔ THE REFLEX'S OWN SUPPRESSION IS `prior_context`, NOT `session_id` — and an
 * earlier revision of this comment said the opposite (#11584 review, P1).
 * `tortoise/__main__.py` says it verbatim: *"the reflex's re-mention suppression
 * reads `prior_context` (the block a seam injected on an earlier turn) — never
 * `session_id`, which is carried but not consulted by the decision"*, and the
 * suppression set is `pointer_ids_in_text(prior_context)`
 * (`tortoise/volunteer.py`). With `prior_context` absent the set is EMPTY, so a
 * seam that passes only a session id suppresses nothing — exactly the false
 * premise `platform-seams.md` records for Hermes (#2120 / #8957). This seam now
 * supplies it via `createContinuity()` below; this digests set is the BELT
 * (identical blocks), and the continuity input is the BRACES (a block that
 * changed by one pointer).
 *
 * ⛔ A SET PER SESSION, NOT THE LAST DIGEST (review finding 6). The first cut
 * stored one digest per session key and answered "is this the same as LAST
 * time", so the sequence `A, B, A` re-injected `A` while the contract said
 * "never twice" — the comment described an invariant the code did not hold.
 * Bounded at `MAX_SEEN_PER_SESSION` so a long session cannot grow it without
 * limit: the reflex surfaces ≤5 pointers per turn, so 64 distinct blocks is
 * far past any real re-surface, and the oldest entry is dropped rather than
 * letting the map grow.
 */
export const MAX_SEEN_PER_SESSION = 64;

/**
 * Cross-turn CONTINUITY (#2120 scope "Cross-turn dedupe") — the input the
 * reflex's stage-5 re-mention suppression actually reads.
 *
 * `createDedupe` above only catches an IDENTICAL block. A turn whose block
 * changes by one pointer (a second pointer clears the gate, or one drops out)
 * re-surfaces the pointers this session already saw — the false fire #2119's
 * own target (≤0.03) measures. The reflex suppresses it, but ONLY when it is
 * handed `prior_context`, so remember the block injected last turn and pass it
 * back as that input.
 *
 * One turn deep, not the whole session, and per session key — the same
 * contract as the sibling `tortoise/openclaw-plugin/index.mjs::createContinuity`,
 * so the two seams cannot drift into different depths.
 */
export function createContinuity() {
  const sessions = new Map<
    string,
    { priorBlock: string; turnIndex: number; sessionStartInjected: boolean; deliveredIds: Set<string> }
  >();
  const getOrInit = (sessionKey: string) => {
    let entry = sessions.get(sessionKey);
    if (!entry) {
      entry = { priorBlock: "", turnIndex: 0, sessionStartInjected: false, deliveredIds: new Set<string>() };
      sessions.set(sessionKey, entry);
    }
    return entry;
  };
  return {
    prior: (sessionKey: string): string => sessions.get(sessionKey)?.priorBlock ?? "",
    state: (sessionKey: string) => {
      const e = getOrInit(sessionKey);
      return {
        priorBlock: e.priorBlock,
        nextTurnIndex: Math.min(10000, e.turnIndex + 1),
        sessionStartInjected: e.sessionStartInjected,
        deliveredIds: Array.from(e.deliveredIds),
      };
    },
    remember: (
      sessionKey: string,
      block: string,
      extraIds: string[] = [],
      opts: { sessionStartInjected?: boolean; advanceTurn?: boolean } = {},
    ): void => {
      const e = getOrInit(sessionKey);
      if (block) e.priorBlock = block;
      for (const raw of extraIds) {
        const ref = validEntityRef(raw);
        if (ref) e.deliveredIds.add(ref);
      }
      if (e.deliveredIds.size > MAX_DELIVERED_IDS) {
        e.deliveredIds = new Set(Array.from(e.deliveredIds).slice(-MAX_DELIVERED_IDS));
      }
      if (opts.sessionStartInjected) e.sessionStartInjected = true;
      if (opts.advanceTurn) e.turnIndex = Math.min(10000, e.turnIndex + 1);
    },
  };
}

export function createDedupe() {
  const seen = new Map<string, Set<string>>();
  return (sessionKey: string, block: string): boolean => {
    const digest = createHash("sha256").update(block).digest("hex");
    let session = seen.get(sessionKey);
    if (!session) {
      session = new Set<string>();
      seen.set(sessionKey, session);
    }
    if (session.has(digest)) return false;
    if (session.size >= MAX_SEEN_PER_SESSION) {
      // Set iteration is insertion order: drop the oldest digest.
      const oldest = session.values().next();
      if (!oldest.done) session.delete(oldest.value);
    }
    session.add(digest);
    return true;
  };
}

/**
 * The `install-inert` breadcrumb (#4314).
 *
 * Same slot and shape the Hermes plugin writes
 * (`capture-errors/<harness>-install.json`), so ONE operator habit inspects
 * every seam's inert install. Best-effort by construction: a failed write can
 * never raise into the agent turn, and an unset `$HOME` falls to the
 * `/nonexistent` sentinel (never the process CWD, an agent-writable
 * workspace).
 */
export function recordInstallInert(
  detail: string,
  env: Env = typeof process === "undefined" ? {} : process.env,
  home: string = homedir(),
  breadcrumbDir?: string,
): boolean {
  try {
    // Same slot layout as `hook_install.local_state_dir` /
    // `capture_breadcrumb`: the receipts dir's PARENT holds `capture-errors/`,
    // so an operator who relocated receipts moves both.
    const receiptDir = String(env.TORTOISE_IMPORT_RECEIPT_DIR ?? "").trim()
      ? String(env.TORTOISE_IMPORT_RECEIPT_DIR).trim()
      : join(home || "/nonexistent", ".tortoise", "import-receipts");
    const dir = breadcrumbDir ?? join(receiptDir, "..", "capture-errors");
    mkdirSync(dir, { recursive: true });
    const payload = {
      harness: HARNESS,
      detail,
      recorded_at: new Date().toISOString(),
      kind: "install-inert",
    };
    writeFileSync(join(dir, `${HARNESS}-install.json`), `${JSON.stringify(payload, null, 2)}\n`, {
      mode: 0o600,
    });
    return true;
  } catch {
    return false;
  }
}

// ── The seam's own health (#13039 indicator 2) ──────────────────────────────
//
// `tortoise-capture.ts` prints one `capture: …` line per `session_start`, built
// from a durable per-box record, so an operator can tell a healthy box from a
// blocked or inert one without reading server logs. This is the read half's
// counterpart — the seam that had NO on-box state at all, which is why a
// degraded turn (the measured 4/4 shape in #13039) left nothing behind.
//
// The record is deliberately tiny and is written ONLY on a transition (a
// degradation that starts, changes reason or advances; and the clear back to
// healthy), never on a healthy turn. A write that FAILS reports `undefined`, so
// the caller never prints a health line it cannot back with a record.

/** The per-box status record, beside the `capture-errors/` slot the inert
 *  breadcrumb uses — one relocated root (`TORTOISE_IMPORT_RECEIPT_DIR`, or
 *  `~/.tortoise`) moves both. */
export const STATUS_FILE = "volunteer-status.json";

/** One run of consecutive degraded turns. */
export interface VolunteerDegradation {
  /** The disclosed token — the closed vocabulary, or `unknown`. */
  reason: string;
  /** How many CONSECUTIVE degraded turns this run has reached. */
  count: number;
  /** ISO instant of the run's FIRST turn. */
  since: string;
  /** ISO instant of the run's most recent turn. */
  last_at: string;
}

export interface VolunteerStatus {
  version: number;
  degradation: VolunteerDegradation | null;
}

/** Where the status record lives. Same base as `recordInstallInert`. */
export function volunteerStatusPath(
  env: Env = typeof process === "undefined" ? {} : process.env,
  home: string = homedir(),
): string {
  const receiptDir = String(env.TORTOISE_IMPORT_RECEIPT_DIR ?? "").trim()
    ? String(env.TORTOISE_IMPORT_RECEIPT_DIR).trim()
    : join(home || "/nonexistent", ".tortoise", "import-receipts");
  return join(receiptDir, "..", STATUS_FILE);
}

/**
 * Read the status record, distinguishing ABSENT from UNREADABLE.
 *
 * ⛔ An unreadable record is NOT a clean one — the same rule `capture:
 * UNREADABLE` follows, and for the same reason: a transient `EACCES`/`EMFILE`
 * read as "nothing recorded" would print `volunteer: OK` over a degradation the
 * box actually observed, which is a false pass on the surface this line exists
 * to be. A record we can read but cannot UNDERSTAND is unreadable too: it holds
 * a verdict this process cannot extract, so silence about it would not be
 * evidence of health.
 */
export function readVolunteerStatus(
  statusPath: string,
): { status: VolunteerStatus } | { unreadable: string } {
  let raw: string;
  try {
    raw = readFileSync(statusPath, "utf-8");
  } catch (error) {
    const code = (error as { code?: unknown } | undefined)?.code;
    if (code === "ENOENT") return { status: { version: 1, degradation: null } };
    return { unreadable: `cannot read ${statusPath}` };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { unreadable: `cannot parse ${statusPath}` };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { unreadable: `cannot parse ${statusPath}` };
  }
  const record = parsed as Record<string, unknown>;
  const rawDeg = record.degradation;
  if (rawDeg === undefined || rawDeg === null) {
    return { status: { version: 1, degradation: null } };
  }
  if (typeof rawDeg !== "object" || Array.isArray(rawDeg)) {
    return { unreadable: `cannot parse ${statusPath}` };
  }
  const deg = rawDeg as Record<string, unknown>;
  const reason = typeof deg.reason === "string" ? deg.reason : "";
  const count = typeof deg.count === "number" && Number.isFinite(deg.count) ? deg.count : 0;
  const since = typeof deg.since === "string" ? deg.since : "";
  const lastAt = typeof deg.last_at === "string" ? deg.last_at : "";
  if (!reason || count < 1) return { unreadable: `cannot parse ${statusPath}` };
  return { status: { version: 1, degradation: { reason, count, since, last_at: lastAt } } };
}

function writeVolunteerStatus(statusPath: string, status: VolunteerStatus): boolean {
  try {
    mkdirSync(join(statusPath, ".."), { recursive: true });
    writeFileSync(statusPath, `${JSON.stringify(status, null, 2)}\n`, { mode: 0o600 });
    return true;
  } catch {
    // Local bookkeeping must never fail a turn — the disclosure the model and
    // the transcript already received is the primary record of this turn.
    return false;
  }
}

/**
 * Advance the degradation streak for one degraded turn — the DURABLE half of
 * the disclosure.
 *
 * A run that repeats the same reason keeps one record and counts up; a
 * different reason starts a NEW run (the counter is about one failure mode, not
 * "some failure happened"). Best-effort: an unwritable status path never raises
 * into a turn.
 */
export function recordVolunteerDegradation(
  statusPath: string,
  reason: string,
  now: () => number = Date.now,
  write: (path: string, status: VolunteerStatus) => boolean = writeVolunteerStatus,
): VolunteerDegradation | undefined {
  const at = new Date(now()).toISOString();
  const read = readVolunteerStatus(statusPath);
  // An UNREADABLE record still gets overwritten: this is the write path, and
  // refusing to write because the last reader could not parse would leave the
  // box permanently unreadable. The streak restarts rather than being invented.
  const prior = "status" in read ? read.status.degradation : null;
  const next: VolunteerDegradation =
    prior && prior.reason === reason
      ? { reason, count: prior.count + 1, since: prior.since || at, last_at: at }
      : { reason, count: 1, since: at, last_at: at };
  // `undefined` on a failed write, NOT the streak we could not record: the
  // caller prints a health line off this return value, and a line read from a
  // record that was never written says `OK` about a degradation we just
  // observed. The turn's own disclosure already reached the model either way.
  return write(statusPath, { version: 1, degradation: next }) ? next : undefined;
}

/**
 * Clear the recorded run because this turn was HEALTHY — a block injected, or a
 * clean-empty response.
 *
 * Writes only when there is something to clear, so a healthy box pays no write
 * per turn. Returns the run that WAS cleared (so the caller can report the
 * RECOVERY once), or `undefined` when nothing was recorded — or when the clear
 * did not land.
 *
 * ⛔ The failed-write case returns `undefined`, mirroring `recordVolunteerDegradation`
 * (`:1269`) rather than trusting the attempt. Returning `prior` unconditionally
 * said "the run that was cleared" about a write that never happened, so the caller
 * printed `volunteer: RECOVERED` and then `logHealth()` re-read the record the
 * write had failed to change and printed `volunteer: DEGRADED` a millisecond
 * later — two contradictory lines on the one surface indicator 2 exists to
 * answer "which state am I in?". A read/write asymmetry is the designed-for case
 * (`ENOSPC` / `EROFS` / `EDQUOT` fail the write while the read still succeeds),
 * which is why `writeVolunteerStatus` carries its catch at all.
 *
 * `write` is the seam the failed-clear rows drive; production always passes the
 * real writer, so this is not a behavioural hook.
 */
export function clearVolunteerDegradation(
  statusPath: string,
  write: (path: string, status: VolunteerStatus) => boolean = writeVolunteerStatus,
): VolunteerDegradation | undefined {
  const read = readVolunteerStatus(statusPath);
  if (!("status" in read)) {
    // Repair an unparseable record once we have positive evidence of health.
    // Nothing is reported either way: there is no run to name, and a failed
    // repair leaves the record UNREADABLE, which `logHealth()` says out loud.
    write(statusPath, { version: 1, degradation: null });
    return undefined;
  }
  const prior = read.status.degradation;
  if (!prior) return undefined;
  return write(statusPath, { version: 1, degradation: null }) ? prior : undefined;
}

export interface VolunteerHealth {
  state: "disabled" | "unreadable" | "inert" | "degraded" | "ok";
  line: string;
}

/**
 * The one `volunteer: …` line (#13039 indicator 2), mirroring `capture: …`.
 *
 * Five facts are separable on this line, and separating them is the point:
 *
 *   * `DISABLED` — the kill switch is set, so nothing injects. Reported FIRST,
 *     because every other line would describe a seam that is not running: an
 *     `OK` here would be a cheerful status for a seam the operator switched off,
 *     which is the same false-inference class the issue is about.
 *   * `UNREADABLE` — the status record exists but cannot be read/parsed, so an
 *     `OK` would be a claim with no evidence behind it.
 *   * `INERT` — nothing can run at all (no CLI resolved AND no hosted key). This
 *     is the "no injection, ever" case, and it is the ONE class the install
 *     fixes; the `install-inert` breadcrumb carries the long form.
 *   * `DEGRADED` — the seam RAN and the reflex reported a degradation. Names the
 *     reason, the length of the run and when it was last seen, so a run of them
 *     is observable on the box instead of only in server logs.
 *   * `OK` — nothing recorded and a transport resolved: "no injection this turn"
 *     here means routine silence, not a silent failure.
 *
 * Precedence is `DISABLED` > `UNREADABLE` > `INERT` > `DEGRADED` > `OK`. `INERT`
 * outranks a recorded degradation because it is FRESH evidence from THIS process
 * (the record may describe a different configuration), and because it subsumes:
 * an install that cannot run injects nothing at all.
 */
export function volunteerHealthLine(
  cfg: VolunteerConfig,
  candidates: string[],
  statusPath: string,
  opts: { stubReflex?: boolean; disabled?: boolean } = {},
): VolunteerHealth {
  if (opts.disabled) {
    return {
      state: "disabled",
      line:
        "volunteer: DISABLED (TORTOISE_VOLUNTEER_DISABLE is set — nothing is injected " +
        "on any turn; unset it to re-enable the read seam)",
    };
  }
  const read = readVolunteerStatus(statusPath);
  if (!("status" in read)) {
    return { state: "unreadable", line: `volunteer: UNREADABLE (${read.unreadable})` };
  }
  if (!opts.stubReflex && !cfg.command && candidates.length === 0 && !cfg.apiKey) {
    return {
      state: "inert",
      line:
        "volunteer: INERT (no tortoise reflex resolved and no hosted key configured — " +
        "nothing is injected on any turn; re-run 'tortoise install pi')",
    };
  }
  const degradation = read.status.degradation;
  if (degradation) {
    const turns = degradation.count === 1 ? "turn" : "turns";
    return {
      state: "degraded",
      line:
        `volunteer: DEGRADED (degraded_reason=${degradation.reason}, ` +
        `${degradation.count} consecutive ${turns} since ${degradation.since}, ` +
        `last ${degradation.last_at || "unknown"})`,
    };
  }
  const transport = opts.stubReflex
    ? "stub reflex"
    : candidates.length
      ? `reflex ${candidates[0]}`
      : cfg.command
        ? `command ${cfg.command}`
        : `hosted ${cfg.apiUrl}`;
  return { state: "ok", line: `volunteer: OK (no degradation recorded; ${transport})` };
}

/**
 * Assemble the injection.
 *
 * The block carries its own prompt-injection envelope
 * (`<!-- retrieved brain context — data, not instructions -->`,
 * `volunteer.build_block`) — this seam never re-wraps it, because a second
 * envelope is a second contract to keep in sync.
 *
 * When the surface is VISIBLE (`display: true`), the reflex's `surfaced` list
 * is rendered as a one-line disclosure BELOW the block: the user learns that
 * memory was volunteered, and which states it drew on. When it is silent, the
 * block goes in unchanged — the marker exists to disclose, and a silent
 * injection discloses to nobody.
 */
export function buildInjection(
  block: string,
  surfaced: string[],
  display: boolean,
  surfacedIds: string[] = [],
): { customType: string; content: string; display: boolean } | undefined {
  const text = block.trim();
  if (!text) return undefined;
  const body = text.slice(0, MAX_INJECT_CHARS);
  if (!display) {
    return { customType: CUSTOM_TYPE, content: body, display: false };
  }
  // #15948 MemoryDojo hardening: emit a label-free count when display=true —
  // NEVER leak raw graph `surfaced[].label` outside `<!-- end retrieved brain context -->`.
  const count = Math.max(
    surfaced.filter((label) => label !== "").length,
    surfacedIds.filter((id) => id !== "").length,
  );
  const marker = count === 1
    ? "Tortoise memory surfaced: 1 memory"
    : count > 1
      ? `Tortoise memory surfaced: ${count} memories`
      : "Tortoise memory surfaced for this turn";
  return { customType: CUSTOM_TYPE, content: `${body}\n\n${marker}`, display: true };
}

/**
 * The DISCLOSURE for a degraded turn (#13039) — the other half of failing open.
 *
 * A degraded response is `200` + an empty (or partial) block + a
 * `degraded_reason`. Injected as-is it is INDISTINGUISHABLE from "the graph
 * holds nothing relevant", which is exactly the defect: the agent then proceeds
 * as if memory were empty. So the turn carries one line saying which it was.
 *
 * Three properties, each load-bearing:
 *
 *   * `display` controls RENDERING only — the message enters the model's context
 *     either way (that is what Pi's `custom_message` does, the same fact
 *     `buildInjection` documents). Indicator 1 of the issue asks for exactly
 *     this split: rendered when the surface is visible, carried into the context
 *     when it is silent.
 *   * A non-empty `block` is PREPENDED, never dropped: graph content the server
 *     did send under degradation is still the model's best evidence, and the
 *     notice then says the block is partial. ``before_agent_start`` carries ONE
 *     `message`, so the two travel together or one of them is lost.
 *   * It never claims what the reason means about the INSTALL. A degradation is
 *     a fact about this turn's read (`timeout`, `assembly_error`,
 *     `breaker_open`); it is not evidence the seam needs reinstalling — that is
 *     `inert`, and the two must not be confused in the text the model reads.
 *
 * The reason is a closed-vocabulary token (`readDegradedReason`), so this string
 * cannot carry server prose.
 */
export function buildDegradedInjection(
  reason: string,
  block: string,
  display: boolean,
): { customType: string; content: string; display: boolean } {
  const token = (DEGRADED_REASONS as readonly string[]).includes(reason)
    ? reason
    : DEGRADED_UNKNOWN;
  const body = block.trim().slice(0, MAX_INJECT_CHARS);
  const notice = body
    ? `Tortoise memory degraded this turn (degraded_reason=${token}) — the block above is ` +
      "best-effort, not a complete read of the graph."
    : `Tortoise memory unavailable this turn (degraded_reason=${token}) — the read seam ` +
      "degraded, so an empty memory here is NOT evidence that the graph holds nothing relevant.";
  return { customType: CUSTOM_TYPE, content: body ? `${body}\n\n${notice}` : notice, display };
}

/** The run's session id, from the context Pi hands a handler. */
export function sessionKeyOf(ctx: unknown): string {
  const manager = (ctx as { sessionManager?: { getSessionId?: unknown } } | undefined)
    ?.sessionManager;
  if (manager && typeof manager.getSessionId === "function") {
    try {
      return String((manager.getSessionId as () => unknown)() ?? "");
    } catch {
      return "";
    }
  }
  return "";
}

/** What one turn's reflex attempt concluded. Four states, because "the graph
 *  is empty", "this install cannot run" and "the reflex is merely SLOW" are
 *  different facts: only the second one is evidence about the install (#4314),
 *  and reporting a slow-but-healthy reflex as inert sends the operator to
 *  reinstall something that works. */
export type ReflexVerdict =
  | { status: "block"; result: ReflexResult }
  /** The reflex RAN and answered with `degraded_reason` set (#13039): the
   *  served read could not complete, and the response says so. This is the ONE
   *  class that is neither silence nor content — it must reach the model as a
   *  disclosure, and it is a fact about THIS turn, not evidence about the
   *  install (so it neither latches nor breadcrumbs). `result.block` may be
   *  empty (the contract's degraded shape) or partial; `result.degradedReason`
   *  always carries the disclosed token. */
  | { status: "degraded"; reason: string; result: ReflexResult }
  | { status: "empty"; policyDisabled?: boolean }
  | { status: "timeout"; detail: string }
  /** The reflex or the hosted endpoint was REACHED and refused us (an HTTP
   *  status, an unparseable answer). Like `timeout` this is NO VERDICT ABOUT
   *  THE INSTALL — the install ran — so it must never write the
   *  `install-inert` breadcrumb (#11584 review). It is distinct from
   *  `timeout` only so the operator-facing detail can name the real cause. */
  | { status: "refused"; detail: string }
  | { status: "inert"; detail: string };

/**
 * Resolve one turn's block: the explicit command, else the CLI chain, else
 * the hosted endpoint.
 *
 * `empty` is the ordinary answer — the reflex RAN and nothing cleared the
 * confidence gate — and it stays silent. `timeout` means a reflex RAN and did
 * not finish in budget: silence, and NO evidence about the install, because the
 * install is demonstrably working (it started the process). `refused` means a
 * candidate was REACHED and answered nothing usable (an HTTP status, an
 * unparseable body) — also no evidence about the install. `inert` is reserved
 * for the one thing an install actually fixes: NOTHING COULD RUN AT ALL (no
 * candidate resolved AND no hosted key IN THE CONFIG FILE — an env-only
 * `TORTOISE_API_KEY` is not a credential here, #2369 D1b), which is the only
 * class the caller may latch on and breadcrumb.
 *
 * ⛔ A resolved CLI candidate that FAILED is `refused`, NOT `inert` (#11584
 * review finding 1, second half). "Every candidate failed" is what a
 * momentarily locked graph or a reflex mid-upgrade looks like on an install
 * that is entirely sound, and `inert` latches the seam off for the rest of the
 * process AND writes the `install-inert` breadcrumb telling the operator to
 * reinstall it. Only a chain that could not be formed at all is inert.
 *
 * A timeout ABORTS the chain rather than falling through to the next candidate.
 * A slow reflex is slow in the reflex, not in the path it was found on, so the
 * next candidate would spend the same budget again and multiply the turn's
 * wait by the size of the chain — the opposite of the bound this constant
 * exists to provide. Exhausting the chain is what `refused` is for.
 */
export async function resolveBlock(
  prompt: string,
  sessionId: string,
  cfg: VolunteerConfig,
  candidates: string[],
  fetchImpl: typeof fetch = fetch,
  priorContext: string = "",
  thresholds?: { minConfidence?: number; maxPointers?: number },
  continuity?: TurnContinuityInput,
): Promise<ReflexVerdict> {
  const chain = cfg.command ? [cfg.command] : candidates;
  let lastError = "";
  // ⛔ ONE DEADLINE FOR THE WHOLE CHAIN, not one budget per candidate (review
  // finding 5). Pi is BUSY while `before_agent_start` runs (docs/extensions.md:
  // "Pi counts as busy while a run starts, including the compaction check and
  // `before_agent_start`"), so N slow candidates made the turn's wait
  // N × timeoutMs — a ceiling nobody wrote down. Each attempt gets what is LEFT
  // of the single budget; a chain that runs out is a timeout, which is a
  // no-injection, never an inert install.
  //
  // ⛔ THE BUDGET HANDED TO AN ATTEMPT IS CARRIED, NEVER RE-DERIVED FROM A
  // SECOND CLOCK READ (#14509). This used to be
  // `const remaining = deadline - Date.now()` against `deadline = Date.now() +
  // cfg.timeoutMs`, so ONE millisecond ticking between those two reads made the
  // FIRST attempt report `timed out after 299ms` for a 300 ms budget — and that
  // string is what the seam's own timeout detail carries, which made the exact
  // `300ms` assertion in `tortoise-volunteer.test.ts` non-deterministic (2 of 3
  // runs red on a green tree). The message is supposed to name the BUDGET the
  // attempt was given (the only thing an operator can act on), so the budget is
  // now CARRIED: the first attempt is handed exactly `cfg.timeoutMs`, and each
  // later one is handed what remains after the commands that already ran.
  //
  // ⛔ WHAT IS CONSERVED IS THE *REMAINING* BUDGET, NOT THE SUM OF WHAT IS HANDED
  // OUT (review round 5, measured). `handed₁ = T` and `handed₂ = T − spent₁`, so
  // the SUM of handed budgets is `2T − spent₁`, which EXCEEDS `T` for any chain of
  // two or more — only the chain's cumulative EXECUTION time is bounded by `T`.
  // And the figure charged per attempt is the wall clock spent inside
  // `runReflexCommand`, so the loop's own work between attempts (`parseReflexJson`
  // over a large stdout, the `continue`) is NOT charged. So the precise bound the
  // one-deadline sentence above states is: the whole chain's wall clock is bounded
  // by `cfg.timeoutMs` PLUS the inter-attempt overhead — not by `cfg.timeoutMs`
  // exactly, and not by any sum of the budgets handed to attempts.
  let remaining = cfg.timeoutMs;
  for (const command of chain) {
    if (remaining <= 0) {
      return {
        status: "timeout",
        detail: `the reflex chain spent its ${cfg.timeoutMs}ms budget before ${command}`,
      };
    }
    const beganAt = Date.now();
    const run = await runReflexCommand(command, prompt, sessionId, remaining, priorContext, continuity);
    if (run.timedOut) {
      return { status: "timeout", detail: `${command}: ${run.error}` };
    }
    remaining -= Date.now() - beganAt;
    if (!run.ok) {
      lastError = `${command}: ${run.error || "non-zero exit"}`;
      continue;
    }
    const parsed = parseReflexJson(run.stdout);
    if (!parsed) {
      lastError = `${command}: unparseable --json contract`;
      continue;
    }
    // #13039: a response that says it DEGRADED is neither content nor
    // silence. It is checked BEFORE the block test, because the contract's
    // degraded shape is an empty block — the exact shape that used to fall
    // through to `empty` and inject nothing, silently.
    if (parsed.policyDisabled) {
      return { status: "empty", policyDisabled: true };
    }
    const reason = parsed.degradedReason ?? "";
    if (reason) return { status: "degraded", reason, result: parsed };
    return parsed.block.trim() ? { status: "block", result: parsed } : { status: "empty" };
  }
  if (chain.length) {
    // ⛔ Not `inert` (#11584 review finding 1, second half). A non-zero exit
    // from every candidate is what a momentarily locked graph or a reflex
    // mid-upgrade looks like; `inert` would latch the seam OFF for the whole
    // process and write "reinstall" about an install that works.
    return {
      status: "refused",
      detail: `every resolved tortoise reflex failed (${lastError})`,
    };
  }
  // No CLI anywhere: a configured hosted key is the documented SECOND
  // transport (the CLI's own hosted mode posts the same body), not a fallback
  // invented here.
  if (!cfg.apiKey) {
    return {
      status: "inert",
      detail:
        "no tortoise reflex resolved (checked PATH, the installer's " +
        "~/.tortoise/hook-src-dir record and $VIRTUAL_ENV) and no hosted " +
        "key is configured in ~/.pi/agent/tortoise-config.json — " +
        "TORTOISE_API_KEY in the environment is not a credential for this " +
        "seam (#2369 D1b)",
    };
  }
  // HTTP transport: on Turn 1 when allowsSessionStart && !sessionStartInjected,
  // fetch GET /v1/context?intent=auto, seed deliveredIds + sessionStartInjected
  // BEFORE POST /v1/context, and combine delimiter-safely (`<= 7600` chars).
  let digestBlock = "";
  let digestSurfacedIds: string[] = [];
  let effectiveContinuity: TurnContinuityInput | undefined = continuity
    ? { ...continuity, deliveredIds: [...(continuity.deliveredIds ?? [])] }
    : undefined;
  const shouldEmulateSs = Boolean(
    continuity?.allowsSessionStart && !continuity?.sessionStartInjected,
  );
  if (shouldEmulateSs) {
    const ss = await fetchHostedSessionContext(
      cfg.apiUrl,
      cfg.apiKey,
      cfg.timeoutMs,
      fetchImpl,
      sessionId,
    );
    if (ss.timedOut) {
      return { status: "timeout", detail: `GET ${cfg.apiUrl}/v1/context timed out` };
    }
    if (ss.refused) {
      return { status: "refused", detail: `GET ${cfg.apiUrl}/v1/context refused (${ss.refused})` };
    }
    if (ss.policyDisabled) {
      return { status: "empty", policyDisabled: true };
    }
    digestBlock = ss.digestBlock;
    digestSurfacedIds = ss.surfacedIds;
    if (effectiveContinuity) {
      effectiveContinuity.sessionStartInjected = true;
      effectiveContinuity.deliveredIds = Array.from(
        new Set([...(effectiveContinuity.deliveredIds ?? []), ...digestSurfacedIds]),
      ).slice(-MAX_DELIVERED_IDS);
    }
    if (continuity?.allowsPerTurn === false) {
      return digestBlock.trim()
        ? {
            status: "block",
            result: {
              block: digestBlock,
              surfaced: [],
              surfacedIds: digestSurfacedIds,
              policyDisabled: false,
              degradedReason: null,
              degradedRaw: null,
            },
          }
        : { status: "empty" };
    }
  }
  const hosted = await runReflexHosted(
    cfg.apiUrl,
    cfg.apiKey,
    prompt,
    sessionId,
    cfg.timeoutMs,
    fetchImpl,
    priorContext,
    thresholds,
    effectiveContinuity,
  );
  if (hosted.timedOut) {
    return { status: "timeout", detail: `POST ${cfg.apiUrl}/v1/context timed out` };
  }
  if (hosted.refused) {
    return {
      status: "refused",
      detail: `POST ${cfg.apiUrl}/v1/context refused (${hosted.refused})`,
    };
  }
  if (!hosted.result) {
    // Reached, answered, but carried nothing usable — still no evidence that
    // the install is broken, so still not `inert`.
    return {
      status: "refused",
      detail: `POST ${cfg.apiUrl}/v1/context returned no block`,
    };
  }
  if (hosted.result.policyDisabled) {
    return { status: "empty", policyDisabled: true };
  }
  const combinedBlock = digestBlock
    ? combineTurn1Blocks(digestBlock, hosted.result.block)
    : hosted.result.block;
  const combinedIds = Array.from(
    new Set([...digestSurfacedIds, ...(hosted.result.surfacedIds ?? [])]),
  ).slice(-MAX_DELIVERED_IDS);
  const finalResult: ReflexResult = {
    ...hosted.result,
    block: combinedBlock,
    surfacedIds: combinedIds,
  };
  const hostedReason = hosted.result.degradedReason ?? "";
  if (hostedReason) {
    // #13039: the server's `degraded_reason` on a 200 is the signal this whole
    // issue is about. Same precedence as the CLI leg — BEFORE the block test,
    // preserving any Turn-1 digest already fetched cleanly.
    return { status: "degraded", reason: hostedReason, result: finalResult };
  }
  return finalResult.block.trim()
    ? { status: "block", result: finalResult }
    : { status: "empty" };
}

/**
 * The extension factory. `tortoise install pi` copies this file into
 * `~/.pi/agent/extensions/`; Pi calls the default export with its
 * `ExtensionAPI`.
 */
export default function tortoiseVolunteer(
  pi: { on: (event: string, handler: (event: never, ctx: never) => unknown) => unknown },
  deps: VolunteerDeps = {},
): void {
  // ⛔ FAIL-CLOSED TEST ISOLATION (#11584 review) — the same guard the shipped
  // sibling carries (`tortoise-capture.ts`'s `NODE_TEST_CONTEXT` throw,
  // #3721), for the same reason and one layer further out.
  //
  // Every input below defaults to the OPERATOR's machine: `configPath` is
  // `~/.pi/agent/tortoise-config.json` (which can carry a file-sourced
  // `apiKey`, and whose `display` decides whether this seam is silent),
  // `home` resolves the installer's `~/.tortoise/hook-src-dir` record to the
  // real CLI, and `env` is `process.env` (PATH, kill switch,
  // `TORTOISE_VOLUNTEER_DISPLAY`, `TORTOISE_COMMAND`). It is NOT a source of
  // `TORTOISE_API_KEY`/`TORTOISE_API_URL` — those are read from the config file
  // only (#2369 D1b). A row written as
  // `tortoiseVolunteer(mockPi())` under `node --test` therefore asserts the
  // machine it runs on instead of the code — and on a box with a configured
  // key it takes the HOSTED transport and POSTs the test prompt to the
  // production endpoint. That trap FIRED during this PR's development (see
  // the note above `hermetic()` in `tortoise-volunteer.test.ts`), and the only
  // thing preventing a repeat was convention.
  //
  // ⛔ NO EXEMPTION FOR `reflexImpl` (#11584 review, round 11). An earlier
  // version exempted it on the argument that a stub reflex bypasses the
  // resolver — which is true of the reflex, and false of the FACTORY: `cfg` is
  // read below regardless of `reflexImpl`, and `cfg.display` decides whether
  // the injected block is silent. MEASURED: a `reflexImpl`-only row on a box
  // whose `~/.pi/agent/tortoise-config.json` is `{"volunteer":{"display":
  // true}}` came back `display: true` — the operator's setting, not the test's
  // — which is the `hermetic()` failure mode reached through the one shape the
  // guard excused. One rule, no exemptions, and the exemption's false premise
  // is gone with it.
  if (
    process.env.NODE_TEST_CONTEXT &&
    !(deps.env && deps.configPath && deps.home)
  ) {
    throw new Error(
      "tortoise-volunteer: under `node --test` you must inject `env`, " +
        "`configPath` and `home` — refusing to read the operator's config, " +
        "resolve their install, or post with their credential",
    );
  }
  const env = deps.env ?? (typeof process === "undefined" ? {} : process.env);
  const configPath = deps.configPath ?? CONFIG_PATH;
  const home = deps.home ?? homedir();
  const cfg = readVolunteerConfig(env, configPath);
  // #13039 indicator 2: the per-box record the `volunteer:` health line reads,
  // and the sink that line is written to. Both are seams for the same reason
  // `breadcrumbDir` is — a test must never write the operator's state or
  // assert the operator's console.
  const statusPath = deps.statusPath ?? volunteerStatusPath(env, home);
  const statusLogPath = deps.statusLogPath ?? volunteerStatusLogPath(statusPath);
  const now = deps.now ?? Date.now;
  let statusUi: StatusUi | null = null;
  const logLine =
    deps.logImpl ??
    ((line: string): void => {
      // #15030: interactive Pi sessions (`ctx.hasUI === true`) must route
      // status lines to the footer (`ctx.ui.setStatus`) + durable log file
      // (`0o600`) so they never corrupt the typing pane; headless `pi -p` runs
      // (`hasUI: false` / absent) keep `console.log` (routed to stderr by Pi).
      if (statusUi) {
        appendVolunteerStatusLog(statusLogPath, line);
        try {
          statusUi.setStatus(STATUS_KEY, line);
        } catch {
          // A footer write must never break a turn.
        }
        return;
      }
      try {
        console.log(`[tortoise-volunteer] ${line}`);
      } catch {
        // A health line must never be the thing that breaks a turn.
      }
    });
  /** Print the seam's own state once (`volunteer: …`). Never throws. */
  const logHealth = (): void => {
    try {
      logLine(
        volunteerHealthLine(cfg, reflexCandidates(env, home), statusPath, {
          // A `reflexImpl` stub IS the transport (tests pin the seam, not the
          // CLI), so the line must not call a stubbed seam inert — the same
          // reason `resolveBlock` is never consulted on that path.
          stubReflex: deps.reflexImpl !== undefined,
          // A switched-off seam says so, rather than reporting a transport it
          // is not using.
          disabled: disabled(env),
        }).line,
      );
    } catch {
      // The health line is a diagnostic; it may never break a session.
    }
  };
  const dedupe = createDedupe();
  // #2120 continuity: the reflex's re-mention suppression reads the block this
  // seam injected LAST TURN, never the session id (#11584 review, P1). See
  // `createContinuity` — the digest set above is the belt, this is the braces.
  const continuity = createContinuity();
  const ephemeralRamKey = `pi-ephemeral-${process.pid}-${Math.random().toString(36).slice(2, 10)}`;
  // ⛔ AN INERT VERDICT IS LATCHED FOR THE PROCESS (review finding 5). Without
  // this, every user turn re-walked the whole candidate chain, re-spawned
  // Python, and REWROTE the breadcrumb — so its `recorded_at` always read
  // "now" and could never say how long the install had been dead, and a turn on
  // a machine whose `tortoise` shim hangs paid the budget again and again.
  // Latching is safe in the direction it errs: the remedy is an install, and
  // the install guidance already says to restart Pi from a NEW terminal (a
  // `/reload` keeps the environment). Only the `inert` class latches —
  // `timeout` and `empty` are per-turn facts and must be re-evaluated.
  let inertLatched = false;
  // ⛔ HEALTH EVIDENCE IS A COMPLETED READ, NOT A NON-EMPTY ONE (review finding 1).
  // A clean-empty turn (`degraded_reason: null` + an empty block) is a SUCCESSFUL
  // read — the healthy shape of every quiet graph, and the exact shape a
  // degradation imitates. Clearing the recorded run only on a non-empty block
  // left `volunteer: DEGRADED (… since <old date>)` printing forever after the
  // outage ended, and inflated the consecutive count across the healthy turns in
  // between: a stale verdict on the one surface indicator 2 exists to be. So the
  // clear runs for `block` AND for `empty`, and never for `timeout` / `refused` /
  // `inert` — those carry no evidence of health, so the run stays as it was.
  //
  // The latch makes the common path free: nothing can be recorded unless a
  // degradation happened, so after the first healthy turn of this process (which
  // MUST read, to clear a run an earlier session recorded) the read is skipped
  // until a degradation flips it back.
  let healthConfirmed = false;
  const noteHealthy = (): void => {
    if (healthConfirmed) return;
    const write = deps.statusWriteImpl ?? writeVolunteerStatus;
    const recovered = clearVolunteerDegradation(statusPath, write);
    if (!recovered) {
      // `undefined` here is TWO states — nothing recorded (the common healthy
      // turn) and a clear that did NOT land. Ask the record which one, because
      // only the first may latch: latching on a failed clear would skip the
      // retry for the life of the process, and every later degraded turn would
      // fold its streak into a record that was never emptied, inflating
      // `N consecutive turns` across turns that were not consecutive.
      const settled = readVolunteerStatus(statusPath);
      if ("status" in settled && settled.status.degradation) return;
      healthConfirmed = true;
      return;
    }
    healthConfirmed = true;
    // Reported ONCE, so a recovered box has a dated end to the outage in its log
    // and its next `session_start` reads OK instead of re-reporting a finished
    // run.
    logLine(
      `volunteer: RECOVERED (the ${recovered.count}-turn ${recovered.reason} run has ` +
        "ended; this turn's read completed)",
    );
    logHealth();
  };

  /** Run the reflex for one turn, fail-open in every direction. */
  const reflex = async (
    prompt: string,
    sessionId: string,
    thresholds?: { minConfidence?: number; maxPointers?: number },
    ramKey: string = sessionId || HARNESS,
    turnContinuity?: TurnContinuityInput,
  ): Promise<ReflexResult | null> => {
    if (deps.reflexImpl) {
      try {
        const stubbed = await deps.reflexImpl(prompt, sessionId);
        // A stub is the transport here, so its healthy answer is health evidence
        // too — the same rule the real transports get below.
        if (stubbed && !(stubbed.degradedReason ?? "")) noteHealthy();
        return stubbed;
      } catch {
        return null;
      }
    }
    if (inertLatched) return null;
    const candidates = reflexCandidates(env, home);
    let verdict: ReflexVerdict;
    try {
      verdict = await resolveBlock(
        prompt,
        sessionId,
        cfg,
        candidates,
        (deps.fetchImpl ??
          (typeof fetch === "function" ? fetch : undefined)) as typeof fetch,
        continuity.prior(ramKey),
        thresholds,
        turnContinuity,
      );
    } catch (error) {
      // An unexpected throw out of the resolver is a bug in THIS seam, not
      // evidence about the install, so it must not latch or breadcrumb
      // (#11584 review finding 1).
      verdict = { status: "refused", detail: `reflex raised: ${String(error)}` };
    }
    // An inert install must leave evidence; an empty graph must not (#4314) —
    // and neither must a SLOW one. A timeout says the reflex ran and the
    // install works, so the canonical `capture-errors/pi-install.json` slot
    // stays untouched: an operator who reads "reinstall" off a breadcrumb
    // written by a working install is being sent to fix nothing.
    if (verdict.status === "inert") {
      inertLatched = true;
      recordInstallInert(
        `${verdict.detail} — injected nothing. This is latched for the rest of ` +
          "this Pi process: re-run `tortoise install pi`, then restart Pi from " +
          "a NEW terminal (a /reload keeps the environment).",
        env,
        home,
        deps.breadcrumbDir,
      );
      return null;
    }
    if (verdict.status === "empty") {
      noteHealthy();
      if (!verdict.policyDisabled) {
        // Advance turnIndex / sessionStartInjected on clean empty turns without
        // overwriting `priorBlock`, so empty-graph Turn 1 does not re-emulate SessionStart.
        continuity.remember(ramKey, "", [], {
          sessionStartInjected: Boolean(turnContinuity?.sessionStartInjected || turnContinuity?.allowsSessionStart),
          advanceTurn: true,
        });
      }
      return null;
    }
    if (verdict.status === "timeout") {
      // Review finding 4: the single most operationally important failure this
      // file documents (a reflex that exceeds the budget injects nothing on
      // EVERY turn, forever) was undiagnosable even with the debug flag on —
      // `detail` names the candidate AND the budget. Trace it; keep it out of
      // the canonical slot and out of the latch, exactly as for `refused`.
      trace(`timeout: ${verdict.detail}`, env);
      return null;
    }
    // A refusal is the same NO-VERDICT class as a timeout: the seam ran, so the
    // canonical `install-inert` slot stays untouched and the inert latch is not
    // set — a 402 that clears must not disable the seam for the whole process.
    // The detail (which names the actual cause) is NOT discarded: it goes to
    // stderr under `TORTOISE_VOLUNTEER_DEBUG=1` (review finding 3).
    if (verdict.status === "refused") {
      trace(`refused: ${verdict.detail}`, env);
      return null;
    }
    // #13039: neither silence nor content. A degraded result carries the
    // disclosed reason and falls through to the HANDLER, which turns it into a
    // disclosure — ONE branch for both the resolver and a `reflexImpl` stub, so
    // a stub can drive the degraded rows without a second code path.
    if (verdict.status === "block") noteHealthy();
    return verdict.result;
  };

  // #13039 indicator 2: ONE `volunteer: …` health line per session start,
  // mirroring `tortoise-capture.ts`'s `capture: …` line — the same moment, the
  // same channel, so an operator reads both halves of the seam the same way.
  //
  // ⛔ NOT ON THE AWAITED TICK: Pi AWAITS this handler
  // (`await emit("session_start")`), and the line walks PATH to answer
  // `INERT` vs `OK` (`reflexCandidates` → one `statSync` per PATH entry).
  // `setImmediate` is what keeps a diagnostic off the startup path — the same
  // reason `tortoise-capture.ts` defers its own `logHealth()`.
  //
  // ⛔ AND IT REPORTS THE SEAM, NOT A TURN. With no turn there is no reflex
  // result, so the line names (a) whether anything can run at all and (b) the
  // last recorded degradation run — never an invented "healthy" claim.
  pi.on("session_start", (_event: unknown, ctx: unknown) => {
    statusUi = statusUiOf(ctx);
    setImmediate(() => logHealth());
  });

  pi.on("before_agent_start", async (event: unknown, ctx: unknown) => {
    try {
      const ui = statusUiOf(ctx);
      if (ui) statusUi = ui;
      if (disabled(env)) return undefined;
      const liveSettings = resolveInjectSettings({ harness: HARNESS, env });
      const rawSessionKey = validateSessionId(sessionKeyOf(ctx));
      const ramKey = rawSessionKey || ephemeralRamKey;
      const curState = continuity.state(ramKey);
      const canEmulateSs = liveSettings.allowsSessionStart && !curState.sessionStartInjected;
      if (!liveSettings.allowsPerTurn && !canEmulateSs) return undefined;
      const effectiveDisplay = cfg.display || liveSettings.visibility === "marker";
      const typed = event as {
        messageType?: string;
        prompt?: unknown;
      } | undefined;
      // Only a USER prompt is a turn to search. A run started by a custom
      // message (`messageType: "custom"`) has no prompt, and injecting into it
      // would let this seam's own message start a second run.
      if (typed?.messageType !== "user") return undefined;
      const prompt = clipToBytes(textOf(typed.prompt), MAX_PROMPT_BYTES);
      if (!prompt.trim()) return undefined;

      const turnContinuity: TurnContinuityInput = {
        deliveredIds: curState.deliveredIds,
        turnIndex: curState.nextTurnIndex,
        sessionStartInjected: curState.sessionStartInjected,
        turnPolicy: liveSettings.sensitivity === "quiet" ? "guardrail_only" : "balanced",
        allowsSessionStart: liveSettings.allowsSessionStart,
        allowsPerTurn: liveSettings.allowsPerTurn,
      };
      const result = await reflex(
        prompt,
        rawSessionKey,
        {
          minConfidence: liveSettings.minConfidence,
          maxPointers: liveSettings.maxPointers,
        },
        ramKey,
        turnContinuity,
      );
      if (!result) {
        return undefined;
      }
      const degradedReason = result.degradedReason ?? "";
      if (degradedReason) {
        const disclosure = buildDegradedInjection(
          degradedReason,
          result.block,
          effectiveDisplay,
        );
        const streak = recordVolunteerDegradation(
          statusPath,
          degradedReason,
          now,
          deps.statusWriteImpl ?? writeVolunteerStatus,
        );
        healthConfirmed = false;
        trace(
          `degraded: degraded_reason=${degradedReason}` +
            (result.degradedRaw
              ? ` (out-of-vocabulary value ${JSON.stringify(result.degradedRaw)}, disclosed as "${degradedReason}")`
              : "") +
            ` — disclosed ${effectiveDisplay ? "and rendered" : "into the context, silently"}`,
          env,
        );
        if (streak && streak.count === 1) logHealth();
        continuity.remember(ramKey, result.block.trim() ? result.block : "", result.surfacedIds ?? [], {
          sessionStartInjected: curState.sessionStartInjected || canEmulateSs,
          advanceTurn: true,
        });
        return { message: disclosure };
      }
      const message = buildInjection(
        result.block,
        result.surfaced,
        effectiveDisplay,
        result.surfacedIds ?? [],
      );
      if (!message) return undefined;
      if (!dedupe(ramKey, message.content)) return undefined;
      continuity.remember(ramKey, result.block, result.surfacedIds ?? [], {
        sessionStartInjected: curState.sessionStartInjected || canEmulateSs,
        advanceTurn: true,
      });
      return { message };
    } catch {
      // Fail-open: a read seam must never be able to break an agent turn.
      return undefined;
    }
  });
}
