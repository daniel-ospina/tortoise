// tortoise-capture.test.ts — behavioral tests for the in-repo Pi capture
// extension (#3575). Run with: node --test tortoise/pi-hooks/tortoise-capture.test.ts
// (Node 22.18+ strips TypeScript types natively — default-on type stripping;
// on 22.7-22.17 the `--experimental-strip-types` flag is required. No build
// step, no deps.)
//
// These tests pin the two claims the dashboard's `HARNESS_CAPTURE_SUPPORT.pi`
// makes: (1) the extension fires the install-probe on load, and (2) it files
// sessions to /v1/sessions on shutdown — with the full conversation turns and
// the harness/session_id idempotency key, and NOTHING conversation-shaped in
// the probe.
import { mock, test } from "node:test";
import assert from "node:assert/strict";
import { syncBuiltinESMExports } from "node:module";
import fs, {
  appendFileSync,
  chmodSync,
  existsSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmSync,
  symlinkSync,
  statSync,
  unlinkSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { homedir, tmpdir } from "node:os";
import { execFileSync } from "node:child_process";
import { join, dirname, delimiter } from "node:path";
import { createHash } from "node:crypto";
import {
  CAPTURE_LANES,
  CAPTURE_REFUSAL_STAMP_FILE,
  CAPTURE_REFUSAL_STAMP_MAX,
  COHORT_COST_CAP_CODE,
  CAPTURE_CAPACITY_CODE,
  DISCARD_COUNT_EXCEEDED,
  DISCARD_CORRUPT_IDENTITY,
  DISCARD_ENTRY_TOO_LARGE,
  DISCARD_HTTP_REJECTED,
  DISCARD_META_UNREADABLE,
  DISCARD_SPOOL_SATURATED,
  HARNESS,
  MAX_ATTEMPTS,
  MAX_TURNS,
  PROBE_TIMEOUT_MS,
  REQUEST_TIMEOUT_MS,
  RETRY_MAX_MS,
  FLUSH_MAX_ATTEMPTS,
  FLUSH_MAX_CHAIN,
  SPOOL_DIR,
  SPOOL_MAX_ENTRIES,
  SPOOL_MAX_TOTAL_BYTES,
  SPOOL_STATUS_FILE,
  TRUNCATION_SENTINEL,
  TURN_MAX_CHARS,
  _CREDENTIAL_MODE_WARNED,
  backoffDelay,
  buildCapturePayload,
  captureHealthLine,
  readSweepStatus,
  recordSweepFailure,
  countStoreSyncDeadLetters,
  captureKey,
  carriedWindow,
  clampAttempts,
  clampWindow,
  captureOutcome,
  classifyFailure,
  clipTurnContent,
  mayKeepEntry,
  contentDigest,
  countPendingEntries,
  deriveMachineId,
  discardEntry,
  entryKey,
  extractTurns,
  flushSpool,
  listSpoolEntries,
  localSessionId,
  modelLabel,
  normaliseLane,
  normaliseSessionId,
  postInstallProbe,
  bindStatusUi,
  _resetStatusRouting,
  _setStatusMinInterval,
  setStatusLogPath,
  log,
  resolveTortoiseCli,
  sweepSpawnArgs,
  _drainRealSweep,
  STATUS_LOG_MAX_BYTES,
  STATUS_LOG_NAME,
  warn,
  pruneSpool,
  acquireDrainClaim,
  capacityRefusal,
  conflictRefusal,
  recordableConflict,
  refusalCode,
  refusalCodeLine,
  CAPTURE_IN_FLIGHT_CODE,
  CAPTURE_RECORDING_DISABLED_CODE,
  CAPTURE_STATE_CONFLICT_CODE,
  drainClaimPathFor,
  drainClaimHolderLine,
  DRAIN_CLAIM_VERSION,
  claimIsStale,
  quarantineEntry,
  quarantineLog,
  readCaptureStatus,
  writeCaptureStatus,
  readDrainClaim,
  readDiscards,
  keyFingerprint,
  readSpoolEntry,
  readSpoolTurns,
  resolveConfig,
  loadProjectRouting,
  projectRoutingHeaders,
  normaliseDestination,
  sourceName,
  spoolEntryBytes,
  spoolSaturated,
  takedownClaim,
  TAKEDOWN_UNRESOLVED,
  TAKEDOWN_RESTORED,
  TAKEDOWN_UNMOVED,
  reclaimSucceeded,
  disposeQuarantine,
  truncationMarker,
  warnIfCredentialStoreIsReadable,
  writeSpoolEntry,
  admissionSaturated,
  cheapSpoolScan,
  clearUnusableClaimPath,
  applyClaimPolicy,
  restoreQuarantine,
} from "./tortoise-capture.ts";
import tortoiseCapture from "./tortoise-capture.ts";

interface Call {
  url: string;
  body: Record<string, unknown>;
}

function mockPi() {
  const handlers: Record<string, (event?: unknown, ctx?: unknown) => unknown> = {};
  return {
    handlers,
    on(event: string, fn: (e?: unknown, c?: unknown) => unknown) {
      handlers[event] = fn;
    },
  };
}

function mockCtx(opts: {
  entries?: Array<Record<string, unknown>>;
  sessionId?: string;
  sessionFile?: string;
  model?: unknown;
} = {}) {
  return {
    sessionManager: {
      getEntries: () => opts.entries ?? [],
      getSessionId: () => opts.sessionId ?? "sess-1",
      getSessionFile: () => opts.sessionFile ?? "/tmp/sessions/2026-01-01_abc.jsonl",
    },
    model: opts.model,
  };
}

function mockFetch(responses: Array<{ ok: boolean; status?: number }>): {
  fetchImpl: (url: string, init?: Record<string, unknown>) => Promise<unknown>;
  calls: Call[];
} {
  const calls: Call[] = [];
  let i = 0;
  const fetchImpl = async (url: string, init?: Record<string, unknown>) => {
    const r = responses[Math.min(i++, responses.length - 1)];
    calls.push({
      url,
      body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>,
    });
    return {
      ok: r.ok,
      status: r.status ?? (r.ok ? 200 : 500),
      json: async () => ({}),
    };
  };
  return { fetchImpl: fetchImpl as never, calls };
}

// A HERMETIC dependency set for every `tortoiseCapture(...)` under test.
// The extension resolves its credential through the REAL `resolveConfig`
// chain (env → `~/.pi/agent/tortoise-config.json`). That is ambient state: a
// machine with a key made these tests pass while asserting the machine — and
// on a clean CI runner, where neither source exists, `post()` short-circuited
// BEFORE the injected fetch was ever called, so `calls.length` read 0 and the
// "no capture happened" assertions passed VACUOUSLY (#3721). Inject the
// resolver's two INPUTS, never a stubbed config: the shipped co-source chain
// stays in the tested path (its own unit tests above pin its semantics).
//: ⛔ SEALED against the CLI resolver too (#15019 review, cycle 4). The sweep
//: resolves `{...process.env, ...deps.env}`, so an operator who exports the very
//: remedy this change documents — `TORTOISE_SRC_DIR`, `TORTOISE_CLI`,
//: `PYTHON_BIN` — would otherwise make the suite read the MACHINE and spawn a
//: real `tortoise store-sync`, which is the one thing `hermeticDeps` forbids. A
//: blank value is "unset" to `resolveTortoiseCli`, so these rows pin the
//: absent-candidate path; rows that want a candidate inject it themselves.
const TEST_ENV = {
  TORTOISE_API_KEY: "tt_test",
  TORTOISE_API_URL: "https://h",
  TORTOISE_CLI: "",
  TORTOISE_SRC_DIR: "",
  PYTHON_BIN: "",
};
const NO_CONFIG_PATH = "/nonexistent/tortoise-config.json";

/**
 * #3963: a FRESH spool directory per extension instance. The spool is now part
 * of the capture path, so leaving it at its default (`~/.tortoise/capture-spool`)
 * would make the suite read — and FILE — the developer machine's real captures.
 * Same ambient-state trap as #3721, one layer deeper.
 */
let spoolSeq = 0;
function tmpSpool(): string {
  // The PARENT is per-instance as well, not just the spool. The store-sync
  // store is DERIVED from the spool's parent (`join(dirname(spoolDir),
  // "store-sync")`), so a spool sitting directly in `$TMPDIR` makes every row
  // share `$TMPDIR/store-sync` — which is the machine's, not the test's, and is
  // exactly the #3721 read (a stale `$TMPDIR/store-sync/dead-letter.jsonl`
  // reds a row that asserts the clean shape).
  const parent = mkdtempSync(join(tmpdir(), `tortoise-capture-${process.pid}-${spoolSeq++}-`));
  const spool = join(parent, "spool");
  mkdirSync(spool, { recursive: true });
  return spool;
}

/**
 * #3963/#3721, one layer deeper: `session_start` now also invokes the
 * store-sync backstop, whose production branch is a DETACHED
 * `spawn("tortoise", ["store-sync", …], { stdio: "ignore" })`. That child
 * inherits `process.env` (so `TEST_ENV`/`NO_CONFIG_PATH` never reach it) and
 * `child.unref()` lets it outlive the test run, so an un-injected seam makes a
 * bare `node --test` read the developer's whole `~/.pi/agent/sessions`, write
 * the REAL `~/.tortoise/store-sync/cursor.json`, and — where a credential is
 * configured — POST real transcripts to the hosted API. Measured: 18 real
 * spawns per run of this file before the sweep was sealed here.
 *
 * Every row that asserts on the sweep passes its own `sweepImpl`; this default
 * is the seal that makes a row which does NOT care about the sweep unable to
 * reach the spawn path at all.
 */
function hermeticDeps(fetchImpl: unknown, spoolDir: string = tmpSpool()) {
  return {
    fetchImpl: fetchImpl as never,
    env: TEST_ENV,
    configPath: NO_CONFIG_PATH,
    spoolDir,
    // The developer's real `~/.tortoise/hook-src-dir` must never be an input, or
    // an installed checkout on this machine becomes a candidate the suite runs.
    home: mkdtempSync(join(tmpdir(), `captnoise-home-${process.pid}-${spoolSeq++}-`)),
    // Sealed, not merely quiet: no test may reach a real CLI process.
    sweepImpl: () => {},
  };
}

const PI_ENTRIES = [
  { type: "session", id: "h" },
  {
    type: "message",
    message: { role: "user", content: [{ type: "text", text: "Ship the capture seam." }] },
  },
  {
    type: "message",
    message: {
      role: "assistant",
      content: [
        { type: "thinking", thinking: "internal" },
        { type: "text", text: "On it." },
      ],
    },
  },
  { type: "message", message: { role: "toolResult", content: "noise" } },
  { type: "model_change", modelId: "x" },
  { type: "message", message: { role: "assistant", content: [] } },
];

test("extractTurns keeps user/assistant text only, in order", () => {
  assert.deepEqual(extractTurns(PI_ENTRIES), [
    { role: "user", content: "Ship the capture seam." },
    { role: "assistant", content: "On it." },
  ]);
});

test("extractTurns marks a turn cut at the hosted per-turn window (#4897)", () => {
  const long = "a".repeat(9000);
  const turns = extractTurns([
    { type: "message", message: { role: "user", content: long } },
  ]);
  // The cut fills the window exactly, and the marker lives INSIDE it so the
  // server's own cap re-application cannot remove it.
  assert.equal(Array.from(turns[0].content).length, TURN_MAX_CHARS);
  assert.ok(turns[0].content.includes(TRUNCATION_SENTINEL));
  assert.ok(turns[0].content.endsWith(truncationMarker(9000)));
  assert.ok(turns[0].content.includes("original length 9000"));
  // The body is the turn's own prefix — nothing synthetic was inserted.
  const body = turns[0].content.slice(0, turns[0].content.indexOf(TRUNCATION_SENTINEL) - 1);
  assert.ok(long.startsWith(body));
});

test("clipTurnContent marks only an actual cut (#4897)", () => {
  const cap = TURN_MAX_CHARS;
  for (const n of [0, 1, cap - 1, cap]) {
    const content = "a".repeat(n);
    assert.equal(clipTurnContent(content), content, `${n} chars fits`);
    assert.ok(!clipTurnContent(content).includes(TRUNCATION_SENTINEL));
  }
  const clipped = clipTurnContent("a".repeat(cap + 1));
  assert.equal(Array.from(clipped).length, cap);
  assert.ok(clipped.endsWith(truncationMarker(cap + 1)));
  // STABLE under re-application (the server re-applies the window).
  assert.equal(clipTurnContent(clipped), clipped);
});

test("clipTurnContent never splits a multi-byte character at the cut (#4897)", () => {
  const emoji = "\u{1F600}".repeat(6000);
  const clipped = clipTurnContent(emoji);
  assert.equal(Array.from(clipped).length, TURN_MAX_CHARS);
  assert.ok(clipped.includes(TRUNCATION_SENTINEL));
  assert.ok(clipped.includes("original length 6000"));
  // No lone surrogate anywhere in the result.
  for (let i = 0; i < clipped.length; i++) {
    const code = clipped.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = clipped.charCodeAt(i + 1);
      assert.ok(next >= 0xdc00 && next <= 0xdfff, "high surrogate not paired");
      i++;
    } else {
      assert.ok(!(code >= 0xdc00 && code <= 0xdfff), "lone low surrogate");
    }
  }
});

test("the marker records the true length and is code-point counted (#4897)", () => {
  assert.equal(truncationMarker(12000), ` ${TRUNCATION_SENTINEL} original length 12000 chars]`);
  const astr = "\u{1F600}".repeat(TURN_MAX_CHARS + 5);
  assert.ok(clipTurnContent(astr).includes(`original length ${TURN_MAX_CHARS + 5}`));
});

test("extractTurns keeps the MOST RECENT turns at the cap (matches the backfill leg)", () => {
  // #3707: an early `break` kept the OLDEST MAX_TURNS while the Python
  // backfill (`window_turns` = turns[-MAX_TURNS:]) kept the NEWEST — the two
  // legs of one seam filed opposite halves of a >MAX_TURNS session. Pin the
  // direction: the LAST turns must survive.
  const n = MAX_TURNS + 5;
  const entries = Array.from({ length: n }, (_, i) => ({
    type: "message",
    message: { role: i % 2 === 0 ? "user" : "assistant", content: `turn ${i}` },
  }));
  const turns = extractTurns(entries as never);
  assert.equal(turns.length, MAX_TURNS);
  assert.equal(turns[0].content, `turn ${n - MAX_TURNS}`,
    "the oldest turns must be dropped, not the newest");
  assert.equal(turns[turns.length - 1].content, `turn ${n - 1}`);
});

test("buildCapturePayload carries harness + session_id (the idempotency key)", () => {
  const payload = buildCapturePayload({
    sessionId: "sess-42",
    turns: [{ role: "user", content: "hi" }],
    source: "2026-01-01_abc",
    machineId: "deadbeef",
    model: "deepseek/deepseek-v4-flash",
    captureLane: "hook",
  });
  assert.equal(payload.harness, HARNESS);
  assert.equal(payload.session_id, "sess-42");
  assert.equal(payload.source, "2026-01-01_abc");
  assert.equal(payload.machine_id, "deadbeef");
  assert.deepEqual(payload.conversation, [{ role: "user", content: "hi" }]);
  // #3721 P2-2: the model arg must reach the payload. The #2599 client-claimed
  // Session property is what the dashboard renders; dropping this line shipped
  // silently because no assertion read it (mutation: delete it — suite green).
  assert.equal(payload.model, "deepseek/deepseek-v4-flash");
  // #3516 §B: the ENTRY's lane reaches the wire. The in-process hook spools
  // with 'hook'; dropping this stores no lane and the hook-liveness check
  // reports a WORKING hook as not-live (mutation: delete it — must go red).
  assert.equal(payload.capture_lane, "hook");
});

test("buildCapturePayload never puts a BLANK session id on the wire (#9599)", () => {
  // The server refuses a blank id with 422 and `classifyFailure` calls a 422
  // PERMANENT, so an un-normalised blank strands the capture in the spool
  // forever. Absent (the key dropped) is the "let the server mint" contract
  // the Python leg wires. MUTATION: revert `session_id` to `args.sessionId` —
  // the three blank cases below then carry "   "/"\t"/" " and red.
  const base = {
    turns: [{ role: "user" as const, content: "hi" }],
    source: "s",
    machineId: "m",
  };
  for (const blank of ["   ", "\t", " \t\n ", "",
    // ⛔ These five are the class Python's `str.strip` blanks and JS `trim`
    // does NOT — membership here is what makes the rule a twin rather than a
    // lookalike. Remove them from the regex and these cases red; replace the
    // regex with `value.trim() === ""` and they red too.
    "\u001c", "\u001d", "\u001e", "\u001f", "\u0085"]) {
    const payload = buildCapturePayload({ ...base, sessionId: blank });
    assert.equal(payload.session_id, undefined, `blank ${JSON.stringify(blank)}`);
    // ⛔ Assert the SERIALISED form, not just the property: `JSON.stringify`
    // drops an `undefined` value, and the serialised body is the actual wire
    // contract (`postJson` sends what `stringify` yields).
    assert.ok(
      !("session_id" in JSON.parse(JSON.stringify(payload))),
      "the key must leave the serialised body, not merely be undefined");
  }
  // A padded-but-REAL id is a legitimate identity (#9599) — it must reach the
  // wire BYTE-IDENTICAL, or the capture is filed under a session the client
  // never named.
  for (const real of ["s1", "  s1  ", "\ts2\t",
    // ⛔ U+FEFF is a BOM: JS `\s` calls it whitespace, Python does NOT. The
    // twin follows PYTHON (the server's side of the contract), so a
    // BOM-bearing id is forwarded rather than silently replaced by a minted
    // one — `[^\S\uFEFF]` is what makes this case pass.
    "\uFEFF"]) {
    assert.equal(buildCapturePayload({ ...base, sessionId: real }).session_id, real);
  }
});

test("buildCapturePayload forwards the ENTRY's lane, never a hardcoded one", () => {
  // #3516 §B: the lane describes the spool ENTRY's producer, not the process
  // doing the draining. flushSpool drains entries written by other legs, so a
  // hardcoded 'hook' would stamp a lane on a lane-less backfill/import entry —
  // the false-POSITIVE half of falsifiability.
  const base = {
    sessionId: "s",
    turns: [{ role: "user" as const, content: "x" }],
    source: "t",
    machineId: "m",
  };
  assert.equal(buildCapturePayload({ ...base, captureLane: "hook" }).capture_lane, "hook");
  assert.ok(
    !("capture_lane" in buildCapturePayload(base)),
    "a lane-less entry was stamped with a lane on the wire",
  );
});

test("buildCapturePayload forwards the ENTRY's client stamp, and omits it when absent", () => {
  // #3516 §B / #3515 piece 12: the stamp is the store-proven floor's INPUT.
  // Two opposite bugs, both fatal to falsifiability: inventing an instant on a
  // pre-#3516 entry makes the floor pass on nothing, and dropping one the entry
  // carries makes the floor read DISABLED for a session that WAS stamped.
  const base = {
    sessionId: "s",
    turns: [{ role: "user" as const, content: "x" }],
    source: "t",
    machineId: "m",
  };
  const withStamp = buildCapturePayload({
    ...base,
    clientCapturedAt: 1234.5,
    clientCapturedAtSource: "file_mtime",
  });
  assert.equal(withStamp.client_captured_at, 1234.5);
  assert.equal(withStamp.client_captured_at_source, "file_mtime");
  assert.ok(
    !("client_captured_at" in buildCapturePayload(base)),
    "a stamp-less entry was given an instant on the wire",
  );
  // A source must never ride the wire WITHOUT its instant — that is a
  // provenance recorded for a timestamp that does not exist.
  assert.ok(
    !("client_captured_at_source" in
      buildCapturePayload({ ...base, clientCapturedAtSource: "cli_observed" })),
    "a source rode the wire without its instant",
  );
});

test("the spooled stamp survives a drain, and a LATE stamp is re-delivered", async () => {
  // #3516 §B. The stamp is METADATA, not content — exactly like the lane — so
  // the filing marker must account for it. Otherwise a stamp that appears
  // after a filing is stranded on the spool forever and the floor reads
  // DISABLED for precisely the session the floor exists for. This mirrors
  // `fix(capture): the drain CAS must include the lane`, the same defect the
  // LANE field forced on this codebase.
  const spool = tmpSpool();
  const server = recordingServer();

  // (1) filed with a lane but NO stamp.
  writeSpoolEntry(spool, {
    ...snapshot("sess-stamp", [{ role: "user", content: "hi" }]),
    captureLane: "hook",
  });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  assert.ok(
    !("client_captured_at" in (server.sessions.get("sess-stamp") ?? {})),
    "a stamp-less entry was given an instant",
  );

  // (2) a byte-identical re-snapshot that DOES carry a stamp.
  writeSpoolEntry(spool, {
    ...snapshot("sess-stamp", [{ role: "user", content: "hi" }]),
    captureLane: "hook",
    clientCapturedAt: 1234.5,
    clientCapturedAtSource: "cli_observed",
  });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  assert.equal(
    server.posts(),
    2,
    "the stamped entry was SKIPPED — the stamp is stranded on the spool",
  );
  assert.equal(server.sessions.get("sess-stamp")?.client_captured_at, 1234.5);
  assert.equal(
    server.sessions.get("sess-stamp")?.client_captured_at_source,
    "cli_observed",
  );

  // (3) and now the marker covers the stamp: a third flush is a no-op.
  const third = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 3 });
  assert.equal(third.attempted, 0, "the stamped entry re-posted forever");
  assert.equal(server.posts(), 2);
});

test("the spool never relabels an instant with another writer's clock", () => {
  // #3516 §B: the instant and its source are ONE pair. A source names the clock
  // that PRODUCED the instant, so resolving them independently lets a later
  // writer hang its own clock on an earlier writer's reading. The victim is a
  // real observation: an absent source PASSES the floor, an explicit 'unknown'
  // DISABLES it — so the relabelling makes a verifiable session unverifiable.
  const spool = tmpSpool();
  const sid = "sess-pair";
  writeSpoolEntry(spool, {
    ...snapshot(sid, [{ role: "user", content: "hi" }]),
    captureLane: "hook",
    clientCapturedAt: 1000,
  });
  writeSpoolEntry(spool, {
    ...snapshot(sid, [
      { role: "user", content: "hi" },
      { role: "assistant", content: "hello" },
    ]),
    captureLane: "store_sync",
    clientCapturedAt: 2000,
    clientCapturedAtSource: "unknown",
  });

  const meta = readSpoolEntry(spool, sid);
  assert.equal(meta?.client_captured_at, 1000, "the hook's instant was replaced");
  assert.equal(
    meta?.client_captured_at_source,
    undefined,
    "the backfill's clock was attached to the hook's instant",
  );
});

test("an unrecognised clock is normalised to 'unknown', never forwarded", () => {
  // A source the server refuses is a 422, a 422 is classified PERMANENT, and the
  // drain then unlinks the entry's turn log — the only copy. Normalising at the
  // writer makes that refusal unreachable from this leg.
  const spool = tmpSpool();
  writeSpoolEntry(spool, {
    ...snapshot("sess-badclock", [{ role: "user", content: "hi" }]),
    clientCapturedAt: 1000,
    clientCapturedAtSource: "wall_clock",
  });
  assert.equal(
    readSpoolEntry(spool, "sess-badclock")?.client_captured_at_source,
    "unknown",
    "an unrecognised clock was forwarded to the server",
  );
});

test("a non-finite instant is never written into the shared spool", () => {
  // The two legs share one directory. `JSON.stringify` turns NaN/Infinity into
  // `null`, so this leg must refuse them at the source rather than emit a `null`
  // instant the Python leg would read as an absent stamp.
  const spool = tmpSpool();
  writeSpoolEntry(spool, {
    ...snapshot("sess-nonfinite", [{ role: "user", content: "hi" }]),
    clientCapturedAt: Number.NaN,
    clientCapturedAtSource: "cli_observed",
  });
  assert.equal(
    readSpoolEntry(spool, "sess-nonfinite")?.client_captured_at,
    undefined,
    "a NaN was stored as a clock reading",
  );
});

test("buildCapturePayload normalises a bad clock instead of forwarding it", () => {
  // The drain forwards whatever is on disk, and the two legs SHARE the spool
  // directory — so a meta the other leg (or a hand-edit) left with an
  // unrecognised token would otherwise be posted verbatim, and the server's 422
  // is classified PERMANENT, so `discardEntry` unlinks the only copy.
  const base = {
    sessionId: "s",
    turns: [{ role: "user" as const, content: "x" }],
    source: "t",
    machineId: "m",
  };
  assert.equal(
    buildCapturePayload({
      ...base,
      clientCapturedAt: 1000,
      clientCapturedAtSource: "wall_clock",
    }).client_captured_at_source,
    "unknown",
    "an unrecognised clock was forwarded to the server",
  );
  // A non-finite instant must not be posted as an instant either — `JSON.stringify`
  // would emit `null`, which the Python leg reads as an ABSENT stamp.
  assert.ok(
    !("client_captured_at" in buildCapturePayload({ ...base, clientCapturedAt: Number.NaN })),
    "a NaN reached the wire",
  );
});

test("a refused instant does not repost an already-filed entry", async () => {
  // #3516 §B: `stampUpgrade` is judged against `finiteInstant`, the SAME
  // authority the pair resolution uses. Judging it against a raw `!== undefined`
  // makes a REFUSED value look like a new stamp: the dedup is bypassed AND the
  // filing marker is dropped, so an already-filed, byte-identical entry is
  // re-POSTed while no stamp is written at all.
  const spool = tmpSpool();
  const sid = "sess-refused-upgrade";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  assert.ok(
    readSpoolEntry(spool, sid)?.filed_key,
    "the first filing did not stamp a marker — the test cannot prove anything",
  );

  const res = writeSpoolEntry(spool, {
    ...snapshot(sid, turns),
    clientCapturedAt: Number.NaN,
  });
  assert.equal(res.written, false, "a refused instant was treated as a stamp upgrade");
  assert.ok(
    readSpoolEntry(spool, sid)?.filed_key,
    "a refused instant dropped the filing marker",
  );

  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  assert.equal(server.posts(), 1, "an already-filed entry was re-POSTed");
});

test("the Python drain's unrecorded-outcome marker survives a Pi re-snapshot (#12379)", () => {
  // The two legs SHARE this directory, and this leg builds a FRESH meta literal
  // on every snapshot — so a marker the Python drain stamped
  // (`extraction_outcome: "unknown"`, #12379) is erased by the next Pi
  // `turn_end` unless it is carried. That would delete the only durable trace of
  // a session that can never gain memory points, on the most routine path there
  // is: the session simply took another turn.
  const spool = tmpSpool();
  const sid = "sess-cross-leg-unrecorded";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  // Simulate a stamp from the OTHER leg (`capture_spool._flush_one`) — since
  // #12460 this leg owns the stamp/clear too, so the fixture exists to model a
  // marker written by someone other than the code under test.
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const stamped = JSON.parse(readFileSync(metaPath, "utf8"));
  writeFileSync(
    metaPath,
    `${JSON.stringify({ ...stamped, extraction_outcome: "unknown" }, null, 2)}\n`,
  );

  // The session grows — the routine re-snapshot that rebuilds the meta.
  const res = writeSpoolEntry(spool, {
    ...snapshot(sid, [...turns, { role: "user" as const, content: "one more" }]),
  });
  assert.equal(res.written, true, "a grown session must rewrite the entry");

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "the unrecorded-outcome marker was DROPPED by a re-snapshot — the durable " +
      "trace now survives exactly one turn, and nothing else records the state",
  );
});

test("a session with no unrecorded outcome gains no marker on a re-snapshot (#12379)", () => {
  // The carry is preserve-only: this leg must never INVENT the marker, or
  // `session health` would name a healthy session as unrecorded.
  const spool = tmpSpool();
  const sid = "sess-no-marker";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  writeSpoolEntry(spool, snapshot(sid, [
    { role: "user" as const, content: "hi" },
    { role: "user" as const, content: "again" },
  ]));
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);
});

test("a Pi filing that reports a RECORDED outcome CLEARS the marker (#12460)", async () => {
  // The defect (#12460): this leg's filing path read NO response body
  // (`PostResult` carried none), so it could never clear the marker — a session
  // the server had RESOLVED stayed named as "filed with no recorded outcome at
  // the time" until its spool entry was evicted, while a Python-side filing of
  // the SAME verdict cleared it. Two legs, one shared directory, opposite
  // answers about one session.
  //
  // MUTATIONS THAT RED THIS: leave the marker standing on the success path
  // (the pre-fix shape); read `res.ok` alone as "outcome recorded" (that would
  // clear on a `replayed` body too — see the uninformative-body test below).
  const spool = tmpSpool();
  const sid = "sess-pi-clears-marker";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  stampUnrecordedMarker(spool, sid);
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, "unknown");

  // ⚠️ `confirmed: "filed"` ALONE — the synthesised body's exact shape
  // (`_refused` builds `{"confirmed": verdict}` and never `extracted`; the hosted
  // receipt is the mirror image and never carries `confirmed`). Pairing the two
  // vocabularies in one fixture would describe a body NEITHER leg can receive, and
  // would leave the `confirmed` and `extracted` clauses indistinguishable here.
  const server = recordingServer({ confirmed: "filed" });
  const summary = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: server.fetchImpl, now: 1,
  });

  assert.equal(summary.filed, 1, "the turns are durable — the entry must still file");
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "the body reports `filed`, so this trace is STALE — a " +
      "marker left standing is a permanent false alarm on `session health`",
  );
  assert.ok(
    readSpoolEntry(spool, sid)?.filed_key,
    "clearing the marker must not disturb the filing stamp written in the same CAS",
  );
});

test("a Pi filing that reports the UNEXTRACTED verdict also clears the marker (#12460)", async () => {
  // The other verdict in the allow-list: `confirmed: unextracted`. It rests on the
  // confirmation READ matching the posted turns, and that read DOES consult
  // `extraction.outcome_known` since #12374 (`session_confirm._extraction_verdict`
  // returns `PENDING` on an explicit `false`), so the verdict is as strong as the
  // read; the surviving residual is a served detail with NO `extraction` block at
  // all. It stays in the allow-list because #12379's accepted decision is that a
  // keyless session must stop being reported as unresolved forever, and Python's
  // `outcome_recorded` accepts it too — this leg must answer identically or one
  // shared meta flips against the other.
  //
  // MUTATIONS THAT RED THIS: narrow the allow-list to `filed` alone.
  const spool = tmpSpool();
  const sid = "sess-pi-clears-store-only";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  stampUnrecordedMarker(spool, sid);

  const server = recordingServer({ confirmed: "unextracted" });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);
});

test("a Pi filing that reports an UNRECORDED outcome STAMPS the marker (#12460)", async () => {
  // The stamp half, pinned on a **#12374-shaped** body: `{"confirmed": "pending",
  // "extraction_outcome": "unknown"}`, the body `__main__._session_post._refused`
  // synthesises. That body reaches the PYTHON drain, not this leg (which posts to
  // `/v1/sessions` itself) — this leg's own producer of the marker is the
  // confirm-on-refusal READ, pinned by the `#12603` family below. Kept because it
  // pins the predicate pair as SYMMETRIC: the stamp branch cannot be dropped
  // without the clear being dropped with it (see the `SpoolMeta` note).
  //
  // MUTATIONS THAT RED THIS: port only the CLEAR (then the trace is written by
  // one leg and only when the other leg's POST happened to be the one that saw
  // the marker).
  const spool = tmpSpool();
  const sid = "sess-pi-stamps-marker";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);

  const server = recordingServer({
    confirmed: "pending", extraction_outcome: "unknown",
  });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "the body says the extraction outcome was never recorded — without the " +
      "durable marker this session leaves no trace at all",
  );
  assert.ok(readSpoolEntry(spool, sid)?.filed_key);
});

test("an UNINFORMATIVE 2xx body never clears the marker (#12460)", async () => {
  // Round 1's P1 in #12416's review, re-pinned on THIS leg now that it reads a
  // body: the clear must be a CLOSED allow-list, never "anything that is not
  // pending" and never "the POST succeeded". The routine resume / clear /
  // compact path re-captures a grown transcript and answers `replayed` — a
  // body that says "already stored", not "recorded how extraction ended" — and
  // a NULL-outcome session can never be re-extracted by a re-POST, so clearing
  // there deletes the only trace while the condition persists.
  //
  // MUTATIONS THAT RED THIS: `if (res.ok) onDisk.extraction_outcome = undefined`
  // (unconditional clear), or `confirmed !== "pending"`.
  const spool = tmpSpool();
  const sid = "sess-pi-uninformative-body";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  stampUnrecordedMarker(spool, sid);

  const junk: Record<string, unknown>[] = [
    {},
    { mode: "replayed" },
    { confirmed: "replayed" },
    { confirmed: "FLIED" },
    { confirmed: null },
    { confirmed: 1 },
    { confirmed: "pending" },
  ];
  for (const [i, body] of junk.entries()) {
    // New content, so the entry is unfiled again and the POST really happens.
    writeSpoolEntry(spool, snapshot(sid, [
      { role: "user" as const, content: `turn ${i}` },
    ]));
    const server = recordingServer(body);
    const summary = await flushSpool(TEST_CFG, {
      dir: spool, fetchImpl: server.fetchImpl, now: 10 + i,
    });
    assert.equal(summary.filed, 1);
    assert.equal(
      readSpoolEntry(spool, sid)?.extraction_outcome,
      "unknown",
      `${JSON.stringify(body)} does not report how the capture ended, so it is ` +
        "not evidence — the marker must stand",
    );
  }
});

test("a Pi filing whose RECEIPT reports extracted points clears the marker (#12460)", async () => {
  // ⛔ THE PRODUCTION SHAPE. The Pi leg posts to `/v1/sessions` directly, so the
  // body it receives is the capture RECEIPT (the `resp = {…}` dict in
  // `hosted_api._capture_session_impl`): `{session_id, turns, extracted, points,
  // extraction_mode, …}` — it carries NEITHER `confirmed` NOR
  // `extraction_outcome`. A predicate that only mirrors the Python drain's
  // `confirmed` vocabulary is inert on this leg: it would close #12460 without
  // changing a single user-visible outcome (measured in this lane's
  // verification). `extracted >= 1` is the SAME evidence
  // `session_confirm.confirm_capture` turns into its `FILED` verdict.
  //
  // MUTATIONS THAT RED THIS: drop the `extracted` clause and keep only the
  // mirrored `confirmed` allow-list (the dead-code shape).
  const spool = tmpSpool();
  const sid = "sess-receipt-extracted";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  stampUnrecordedMarker(spool, sid);

  // Server-shaped: `points` is `extracted` itself, so the two can never disagree
  // (`hosted_api` builds `"points": extracted, "extracted": len(extracted)`).
  const server = recordingServer({
    session_id: sid, turns: 1, extracted: 4,
    points: ["a", "b", "c", "d"],
    extraction_mode: "llm:openai", first_capture: false,
  });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "the receipt reports four extracted points — extraction RAN, so a marker " +
      "standing over it is a permanent false alarm",
  );
});

test("a STORE-ONLY receipt mode does NOT clear the marker (#12460)", async () => {
  // ⛔ A store-only `extraction_mode` is NOT evidence the outcome was recorded: it
  // says only that THIS REQUEST skipped extraction. The server gates its durable
  // outcome record on `not session_existed`
  // (`hosted_api`: `_record_session_state = (not session_existed) if store_only`),
  // so a keyless RE-capture of an existing session records NOTHING while still
  // reporting `extraction_mode: "no-provider"` with `extracted: 0`. Clearing on
  // that destroys the only trace of a session whose outcome was never recorded —
  // the false-PASS direction this trace exists to prevent (found in review of
  // PR #12507).
  //
  // This leg cannot resolve a store-only capture AT ALL: it sees only a receipt,
  // and the receipt's mode says what this request skipped, not what the server
  // recorded. (On the Python leg the confirmation read DOES consult
  // `extraction.outcome_known` since #12374; what no leg's `unextracted` verdict
  // distinguishes is a detail with no `extraction` block at all.)
  //
  // MUTATIONS THAT RED THIS: add a store-only `extraction_mode` clause to
  // `outcomeRecorded` (the shape PR #12507 first shipped).
  for (const mode of ["no-provider", "extraction-disabled"]) {
    const spool = tmpSpool();
    const sid = `sess-receipt-store-only-${mode}`;
    writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
    stampUnrecordedMarker(spool, sid);
    const server = recordingServer({
      session_id: sid, turns: 1, extracted: 0, extraction_mode: mode,
    });
    await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
    // ⚠️ The receipt must actually have been POSTed, or this pins nothing about a
    // store-only mode: an entry that was never filed also leaves the marker alone.
    assert.equal(server.posts(), 1, "the receipt must have been POSTed");
    assert.equal(
      readSpoolEntry(spool, sid)?.extraction_outcome,
      "unknown",
      `extraction_mode ${mode} says this REQUEST skipped extraction — it does ` +
        "not say the server recorded how it ended, and a keyless re-capture " +
        "records nothing at all",
    );
  }
});

test("an AMBIGUOUS receipt (extracted 0, normal mode) leaves the marker standing (#12460)", async () => {
  // ⛔ The load-bearing negative. `extracted: 0` in a normal mode is the server's
  // "no outcome yet" state — the capture handler the transport bound abandoned
  // may STILL be extracting (#12362's measurement: three captures printed
  // "nothing extracted" and read back holding 7, 2 and 5 points seconds later).
  // Treating a zero as evidence is the #12362 bug wearing the other mask, and a
  // NULL-outcome session can never be re-extracted by a re-POST.
  //
  // MUTATIONS THAT RED THIS: `extracted >= 0`, or any "not pending" reading of
  // the receipt.
  const spool = tmpSpool();
  const sid = "sess-receipt-ambiguous";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  stampUnrecordedMarker(spool, sid);

  const server = recordingServer({
    session_id: sid, turns: 1, extracted: 0, extraction_mode: "llm:openai",
  });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  // Same guard as its store-only sibling: "nothing was filed" must not be able to
  // satisfy a claim about what a received zero means.
  assert.equal(server.posts(), 1, "the receipt must have been POSTed");

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "a zero extraction count in a normal mode does not say whether the outcome " +
      "was ever recorded — it must never resolve the marker",
  );
});

// ── #12603: the confirm-on-refusal READ — the marker's only seller on this leg ──

/**
 * A server that REFUSES the capture POST and then answers the confirm-on-refusal
 * read (`GET /v1/sessions/<id>`) with `detail()` (#12603).
 *
 * `postStatus` absent models the #12374 shape exactly: an `AbortError` (the
 * `REQUEST_TIMEOUT_MS` bound), NOT an HTTP status — the transport bound ABANDONS
 * its handler rather than cancelling it, so the session may already be stored.
 * `postStatus` present models an HTTP refusal of the retryable class.
 *
 * The two methods are told apart on purpose: the assertion that matters is that
 * a PERMANENT refusal and a 2xx filing never issue the read at all.
 */
function refusedThenDetail(
  detail: () => Record<string, unknown>,
  opts: { postStatus?: number; getStatus?: number } = {},
) {
  const calls: Array<{ method: string; url: string }> = [];
  const fetchImpl = async (url: string, init?: Record<string, unknown>) => {
    const method = String(init?.method ?? "GET").toUpperCase();
    calls.push({ method, url });
    if (method === "POST" && /\/v1\/sessions$/.test(url)) {
      if (opts.postStatus !== undefined) {
        return {
          ok: false,
          status: opts.postStatus,
          json: async () => ({ detail: "refused" }),
        };
      }
      const err = new Error("This operation was aborted") as Error & {
        name: string;
      };
      err.name = "AbortError";
      throw err;
    }
    const getStatus = opts.getStatus ?? 200;
    return {
      ok: getStatus >= 200 && getStatus < 300,
      status: getStatus,
      json: async () => detail(),
    };
  };
  return {
    fetchImpl: fetchImpl as never,
    calls,
    posts: () => calls.filter((c) => c.method === "POST").length,
    gets: () => calls.filter((c) => c.method === "GET"),
  };
}

/** A `GET /v1/sessions/<id>` body in the shape `hosted_api.get_session_detail`
 * serves (`tortoise/hosted_api.py` — `turn_points` rows carry `id`, `role`, and
 * the content with the `[role] ` prefix STRIPPED). */
function servedDetail(
  sessionId: string,
  turns: Array<{ role: string; content: string }>,
  extra: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    id: sessionId,
    turns: turns.length,
    extracted: 0,
    extraction: { status: "stored", outcome_known: false },
    turn_points: turns.map((t, i) => ({
      id: `${sessionId}_t${i}`,
      role: t.role,
      content: t.content,
    })),
    ...extra,
  };
}

test("a RETRYABLE refusal reads the session back and STAMPS the marker (#12603)", async () => {
  // The defect this closes: the marker's only producer was Python-CLI's
  // `__main__._session_post._refused`. The Pi leg POSTs `/v1/sessions` itself and
  // read no session back on a refusal, so on a Pi box the stamp branch had NO
  // live input and `session health` reported nothing for a session in exactly
  // the #12374 state (504 after the server committed, `outcome_known: false`).
  //
  // MUTATIONS THAT RED THIS: delete the confirm-on-refusal read; read it but
  // only stamp when `res.ok`; drop the `outcome_known === false` clause; or read
  // the session WITHOUT matching the turns.
  const spool = tmpSpool();
  const sid = "sess-refused-unrecorded";
  const turns = [
    { role: "user" as const, content: "how do I rotate a key" },
    { role: "assistant" as const, content: "use the rotate command" },
  ];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = refusedThenDetail(() => servedDetail(sid, turns));
  const summary = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: server.fetchImpl, now: 1,
  });

  assert.equal(summary.attempted, 1, "the capture must still be POSTed");
  assert.equal(summary.deferred, 1, "a refusal still defers — nothing became filed");
  assert.deepEqual(
    server.gets().map((c) => c.url),
    [`https://h/v1/sessions/${sid}`],
    "the confirmation read must hit the detail route the server actually serves",
  );
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "the server read back with `outcome_known: false` — without the marker this " +
      "session leaves no trace on `session health`, which is the silence #12379 " +
      "exists to end",
  );
  assert.equal(
    readSpoolEntry(spool, sid)?.filed_key,
    undefined,
    "the read is EVIDENCE, not a filing: the entry keeps retrying",
  );
});

test("the confirm read must MATCH the posted turns — another transcript stamps nothing (#12603)", async () => {
  // `session_confirm.confirm_capture` requires the served turn ids AND their
  // stored text to be the ones just POSTed (`expected_turns`), because the id is
  // deterministic (`{session_id}_t{i}`) and only the TEXT distinguishes a
  // concurrent capture of a grown/re-windowed transcript. A stamped marker over
  // someone else's turns reports a state this session is not in.
  //
  // MUTATIONS THAT RED THIS: stamp on `turn_points` being merely PRESENT, or on a
  // turn-id set comparison alone.
  const spool = tmpSpool();
  const sid = "sess-refused-other-turns";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "mine" }]));

  const notMine = refusedThenDetail(() =>
    servedDetail(sid, [{ role: "user", content: "someone else's turn" }]),
  );
  const grown = refusedThenDetail(() =>
    servedDetail(sid, [
      { role: "user", content: "mine" },
      { role: "assistant", content: "a later capture appended this" },
    ]),
  );
  const shifted = refusedThenDetail(() =>
    servedDetail(sid, [
      { role: "user", content: "an earlier turn" },
      { role: "user", content: "mine" },
    ]),
  );

  for (const [label, server] of [
    ["different text", notMine],
    ["a grown turn set", grown],
    ["a re-indexed turn set", shifted],
  ] as const) {    const each = tmpSpool();
    writeSpoolEntry(each, snapshot(sid, [{ role: "user" as const, content: "mine" }]));
    const summary = await flushSpool(TEST_CFG, {
      dir: each, fetchImpl: server.fetchImpl, now: 1,
    });
    assert.equal(summary.deferred, 1, `${label}: still a deferral`);
    assert.equal(
      readSpoolEntry(each, sid)?.extraction_outcome,
      undefined,
      `${label}: the served session does not hold THIS transcript — the read is ` +
        "not evidence about this capture and must stamp nothing",
    );
  }
});

test("a confirm read showing a RECORDED outcome stamps nothing (#12603)", async () => {
  // Only an explicit `false` opens the marker: `extracted >= 1` means extraction
  // RAN, so "never recorded" is false and a stamp here would be a false alarm
  // rather than a duplicate verdict. The CLEAR those bodies trigger is a separate
  // test (`a confirm read showing outcome_known TRUE CLEARS a standing marker`),
  // because this one writes a FRESH entry per body and a clear is invisible on an
  // entry that carries nothing.
  //
  // MUTATIONS THAT RED THIS: read `outcome_known` for truthiness (`!outcome_known`
  // is true for `undefined`), or stamp whenever `extracted === 0`.
  const spool = tmpSpool();
  const sid = "sess-refused-recorded";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  for (const extra of [
    { extracted: 3, extraction: { status: "stored-and-processed", outcome_known: true } },
    { extracted: 0, extraction: { status: "stored-and-processed", outcome_known: true } },
    { extraction: { status: "stored" } },
    { extraction: null },
    { extraction: { status: "stored", outcome_known: "false" } },
  ]) {
    const each = tmpSpool();
    writeSpoolEntry(each, snapshot(sid, turns));
    const server = refusedThenDetail(() => servedDetail(sid, turns, extra));
    await flushSpool(TEST_CFG, { dir: each, fetchImpl: server.fetchImpl, now: 1 });
    assert.equal(
      readSpoolEntry(each, sid)?.extraction_outcome,
      undefined,
      `only an explicit boolean false opens the marker; got ${JSON.stringify(extra)}`,
    );
  }
});

test("a confirm read that cannot be completed stamps nothing (#12603)", async () => {
  // A read we could not complete, or a served body with no `turn_points` block,
  // is evidence in neither direction (`session_confirm.UNKNOWN`). The issue's
  // constraint: "an inconclusive read (transport error, mismatch, absent block)
  // stamps nothing".
  //
  // MUTATIONS THAT RED THIS: treat a failed/!ok read as `unrecorded`; or stamp on
  // the absence of a body.
  const spool = tmpSpool();
  const sid = "sess-refused-inconclusive";
  const turns = [{ role: "user" as const, content: "hi" }];

  const unreadable = refusedThenDetail(() => ({}), { getStatus: 503 });
  writeSpoolEntry(spool, snapshot(sid, turns));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: unreadable.fetchImpl, now: 1 });
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "a 503 on the read is a non-reading, never an `unrecorded` verdict",
  );

  for (const body of [{}, { turn_points: [] }, { turn_points: null }, { turns: 1 }]) {
    const each = tmpSpool();
    writeSpoolEntry(each, snapshot(sid, turns));
    const server = refusedThenDetail(() => body);
    await flushSpool(TEST_CFG, { dir: each, fetchImpl: server.fetchImpl, now: 1 });
    assert.equal(
      readSpoolEntry(each, sid)?.extraction_outcome,
      undefined,
      `a body with no usable turn set is inconclusive — got ${JSON.stringify(body)}`,
    );
  }

  const throwing = async (url: string, init?: Record<string, unknown>) => {
    if (String(init?.method ?? "GET").toUpperCase() === "POST") {
      const err = new Error("boom");
      throw err;
    }
    throw new Error("ECONNREFUSED");
  };
  const each = tmpSpool();
  writeSpoolEntry(each, snapshot(sid, turns));
  await flushSpool(TEST_CFG, { dir: each, fetchImpl: throwing as never, now: 1 });
  assert.equal(
    readSpoolEntry(each, sid)?.extraction_outcome,
    undefined,
    "a transport error on the read must never become a verdict",
  );
});

test("a refusal in the recorded refusal set never issues the confirm read (#12603)", async () => {
  // 402/403/503 are `capture_receipts.REFUSAL_STATUSES`: the Python leg's
  // `_refused` excludes them BY NAME before confirming, because the server has
  // said the SESSION is the problem (quota / credential / service), not that its
  // bytes were dropped. Reading there can only miss, and on a quota-blocked box
  // the read would be paid once per pass.
  //
  // MUTATIONS THAT RED THIS: drop the `NO_CONFIRM_READ_STATUSES` guard (the read
  // is then issued for a quota refusal), or replace it with a `>= 500` test
  // (which would read 5xx but not 402).
  const sid = "sess-recorded-refusal";
  const turns = [{ role: "user" as const, content: "hi" }];
  for (const status of [402, 403, 503]) {
    const spool = tmpSpool();
    writeSpoolEntry(spool, snapshot(sid, turns));
    const server = refusedThenDetail(() => servedDetail(sid, turns), { postStatus: status });
    const summary = await flushSpool(TEST_CFG, {
      dir: spool, fetchImpl: server.fetchImpl, now: 1,
    });
    assert.equal(summary.deferred, 1, `${status}: still retryable — kept`);
    assert.equal(
      server.gets().length,
      0,
      `${status} is in the recorded refusal set — the Python leg does not ` +
        "confirm it, so neither may this leg",
    );
    assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);
  }
});

test("a 5xx refusal IS confirmed — 504 is the #12374 shape (#12603)", async () => {
  // The other half of the same table: `capture_outcome` puts 503 in the refusal
  // set but 500/502/504 in plain `retryable`, and 504 is EXACTLY the measured
  // post-commit-timeout shape this issue exists for. A guard written as
  // "skip every 5xx" would keep the trace dark on the one status that matters.
  //
  // MUTATIONS THAT RED THIS: `if (status >= 500) return false`.
  const spool = tmpSpool();
  const sid = "sess-504-unrecorded";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = refusedThenDetail(() => servedDetail(sid, turns), { postStatus: 504 });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(server.gets().length, 1, "a 504 is confirmable — the abandon'd handler may have committed");
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, "unknown");
});

test("a turn whose ROLE differs is not our capture — no stamp (#12603)", async () => {
  // The role is part of the stored frame (`[<role>] <body>`) and part of what
  // `session_confirm.turn_points` compares. A body that matches with the wrong
  // speaker is the shape a re-windowed / regenerated transcript produces, and
  // the marker would then describe a turn sequence this capture never posted.
  //
  // MUTATION THAT REDS THIS: compare only `content` and skip the role check.
  const spool = tmpSpool();
  const sid = "sess-refused-role-mismatch";
  const turns = [
    { role: "user" as const, content: "hi" },
    { role: "assistant" as const, content: "hello" },
  ];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = refusedThenDetail(() =>
    servedDetail(sid, [
      { role: "assistant", content: "hi" },
      { role: "user", content: "hello" },
    ]),
  );
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "the speakers are swapped — this is not the transcript that was posted",
  );
});

test("a session id that needs escaping is read as ONE path segment (#12603)", async () => {
  // `localSessionId` (#9599) anchors an id to the transcript PATH, so a
  // slash-bearing id is reachable. Splicing it raw into the path (the Python
  // leg's `f"/v1/sessions/{session_id}"`) would let the route resolve to a
  // DIFFERENT, truncated id — i.e. read some other session's detail as if it were
  // ours. Encoding it makes the route a miss, which is the fail-safe direction.
  //
  // MUTATION THAT REDS THIS: interpolate the id raw.
  const spool = tmpSpool();
  const sid = "/tmp/sessions/weird#id?.jsonl";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = refusedThenDetail(() => servedDetail(sid, turns));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.deepEqual(
    server.gets().map((c) => c.url),
    [`https://h/v1/sessions/${encodeURIComponent(sid)}`],
    "an unescaped id would truncate the path at `#` and read the wrong thing",
  );
});

test("a read showing extracted points CLEARS the marker, even with outcome_known false (#12603)", async () => {
  // `session_confirm._extraction_verdict` has PRECEDENCE: `extracted >= 1` is
  // `FILED` **before** the `outcome_known` qualifier is consulted. Points already
  // stored prove extraction RAN — `outcome_known` is `capture_ok IS NOT NULL` and
  // the points are written BEFORE that SET (`sdk.py`), so `extracted > 0` with
  // `outcome_known: false` is a mid-extraction or failed-commit capture that DID
  // extract, not an unknown outcome.
  //
  // ⛔ AND IT CLEARS, not merely declines to stamp (round 4 of this change's
  // review measured both halves). Python turns that same detail into
  // `confirmed: filed`, and `capture_spool._flush_one` CLEARS on it, so if this
  // leg only declined to stamp, one shared meta would hold a marker the other leg
  // had already disproved — and nothing would ever clear it, because the eventual
  // filing of a stamped entry is a REPLAY (`extracted: 0`), which the clear
  // correctly refuses. That is a PERMANENT false alarm on the exact #12374 shape:
  // 504 → stamp on pass 1 → extraction finishes → pass 2's refusal read shows
  // points.
  //
  // MUTATIONS THAT RED THIS: drop the `extracted >= 1` arm (read only
  // `outcome_known`, which stamps here instead of clearing); or return a boolean
  // so `"recorded"` cannot be told from `"inconclusive"` and the clear is lost.
  const spool = tmpSpool();
  const sid = "sess-refused-extracted-but-unknown";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  // Pass 1: the #12374 shape — the refusal read shows no outcome recorded, so the
  // marker is stamped.
  const first = refusedThenDetail(() => servedDetail(sid, turns));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: first.fetchImpl, now: 1 });
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "pass 1 did not stamp — the rest of this test would prove nothing",
  );

  // Pass 2, past the backoff window: still refused, but the read now shows the
  // extraction this session eventually ran.
  const second = refusedThenDetail(() =>
    servedDetail(sid, turns, {
      extracted: 3,
      extraction: { status: "stored", outcome_known: false },
    }),
  );
  await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: second.fetchImpl, now: 1 + RETRY_MAX_MS,
  });

  assert.deepEqual(readSpoolEntry(spool, sid)?.backlog_receipt, { confirmed: "filed" });
  assert.equal(second.gets().length, 1, "the read must still have happened");
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "points exist on the server — extraction ran, so the standing marker is a " +
      "false alarm and the Python leg clears the SAME read",
  );
});

test("a confirm read showing outcome_known TRUE CLEARS a standing marker (#12603)", async () => {
  // The `UNEXTRACTED` half of the tri-state, and the one arm a `.ts` reviewer
  // cannot see without it: a turn-matched detail with `extracted: 0` and an
  // explicit `outcome_known: true` is Python's `UNEXTRACTED`, which `_refused`
  // turns into `{"confirmed": "unextracted"}` and `_flush_one` CLEARS on. It is
  // reachable in production in two shapes `sdk.py` writes: a keyed capture whose
  // extraction recorded `ok=True` with zero points, and the keyless
  // `capture_ok=False`+"none" shape (both serve `outcome_known: true,
  // extracted: 0`).
  //
  // MUTATION THAT REDS THIS: delete `if (known === true) return "recorded";` so
  // this detail falls through to `"inconclusive"` — measured: everything else in
  // this file stays green, so without this test the arm is unpinned.
  const spool = tmpSpool();
  const sid = "sess-refused-known-true";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  // Pass 1: the #12374 shape stamps the marker.
  const first = refusedThenDetail(() => servedDetail(sid, turns));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: first.fetchImpl, now: 1 });
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, "unknown");

  // Pass 2, past the backoff: the same session, now recording an outcome with no
  // points to show for it.
  const second = refusedThenDetail(() =>
    servedDetail(sid, turns, {
      extracted: 0,
      extraction: { status: "stored-and-processed", outcome_known: true },
    }),
  );
  await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: second.fetchImpl, now: 1 + RETRY_MAX_MS,
  });

  assert.deepEqual(readSpoolEntry(spool, sid)?.backlog_receipt, undefined);
  assert.equal(second.gets().length, 1, "the read must still have happened");
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "an explicit `outcome_known: true` IS a recorded outcome — Python's " +
      "`UNEXTRACTED` clears the same read, and leaving it standing is a " +
      "permanent false alarm",
  );
});

test("an INCONCLUSIVE read leaves a standing marker alone (#12603)", async () => {
  // The narrowing `refusalOutcomeVerdict` documents: a served body that says
  // nothing about extraction is evidence about NOTHING, so it neither stamps nor
  // clears. Python's `_extraction_verdict` reads such a body as `UNEXTRACTED` and
  // clears (that is #12379's recorded residual for the FILING legs); this leg does
  // not extend an accepted residual to a second write path, because the marker it
  // would delete was placed by an OBSERVED `false` and the condition may still
  // hold. The divergence is one-sided: a marker left standing where Python would
  // drop it — a false alarm, never a lost trace.
  //
  // MUTATION THAT REDS THIS: treat a missing block / non-boolean `outcome_known`
  // as `"recorded"` (clear), which silently deletes the trace on any malformed
  // detail a proxy or a downgrade serves.
  const spool = tmpSpool();
  const sid = "sess-refused-inconclusive";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const first = refusedThenDetail(() => servedDetail(sid, turns));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: first.fetchImpl, now: 1 });
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, "unknown");

  for (const extra of [
    { extracted: 0, extraction: { status: "stored" } },
    { extracted: 0, extraction: { status: "stored", outcome_known: "false" } },
    { extracted: 0, extraction: null },
  ]) {
    const each = tmpSpool();
    writeSpoolEntry(each, snapshot(sid, turns));
    await flushSpool(TEST_CFG, { dir: each, fetchImpl: first.fetchImpl, now: 1 });
    const next = refusedThenDetail(() => servedDetail(sid, turns, extra));
    await flushSpool(TEST_CFG, {
      dir: each, fetchImpl: next.fetchImpl, now: 1 + RETRY_MAX_MS,
    });
    assert.equal(
      readSpoolEntry(each, sid)?.extraction_outcome,
      "unknown",
      `an inconclusive read must not delete the trace; got ${JSON.stringify(extra)}`,
    );
  }
});

test("a ROLE longer than the window is capped in CODE POINTS, like Python (#12603)", async () => {
  // `sdk._capture_turn_window` caps the role with
  // `_normalize_turn_role(role)[:TURN_MAX_CHARS]` — CODE POINTS. A `.slice()`
  // counts UTF-16 units, so a role of astral characters would be capped at half
  // the length Python allows; this is an EQUALITY test, so the expectation comes
  // out short and the row never matches. Fail-safe (no stamp) — which is exactly
  // why it would never be noticed: no alarm, the trace just goes inert for that
  // capture.
  //
  // MUTATION THAT REDS THIS: `.slice(0, TURN_MAX_CHARS)` on the raw string (the
  // first cut of this change) instead of `Array.from(...).slice(...).join("")`.
  const spool = tmpSpool();
  const sid = "sess-astral-role";
  const role = "😀".repeat(6000);
  const turns = [{ role: role as never, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  // What the server stores: the POSTED role capped the way Python caps it — 5000
  // code points, i.e. 10 000 UTF-16 units.
  const servedRole = Array.from(role).slice(0, TURN_MAX_CHARS).join("");
  assert.equal(servedRole.length, TURN_MAX_CHARS * 2, "the fixture lost its width");
  const server = refusedThenDetail(() =>
    servedDetail(sid, [{ role: servedRole, content: "hi" }]),
  );
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(server.gets().length, 1, "the read must still have happened");
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "a code-point cap matches the server's own window; a UTF-16 cap silently " +
      "never matches, so this capture would leave no trace at all",
  );
});

test("a POLICY refusal (401/407) never issues the confirm read (#12603)", async () => {
  // The Python gate is `capture_receipts.may_mint_local_receipt`: the refusal must
  // be of the RETRYABLE **class** AND outside `REFUSAL_STATUSES`. A rotated key or
  // a suspended org (401/407 — `policy`) is not a post-commit timeout, so Python
  // does not confirm it; excluding only the three names would leave this leg
  // reading where the other never does, while the comment promises uniformity.
  //
  // MUTATION THAT REDS THIS: the name-list-only guard (the first cut).
  const sid = "sess-policy-refusal";
  const turns = [{ role: "user" as const, content: "hi" }];
  for (const status of [401, 407]) {
    const spool = tmpSpool();
    writeSpoolEntry(spool, snapshot(sid, turns));
    const server = refusedThenDetail(() => servedDetail(sid, turns), { postStatus: status });
    const summary = await flushSpool(TEST_CFG, {
      dir: spool, fetchImpl: server.fetchImpl, now: 1,
    });
    assert.equal(summary.deferred, 1, `${status}: a policy refusal is KEPT, not terminal`);
    assert.equal(
      server.gets().length,
      0,
      `${status} is \`policy\`, not \`retry\` — the Python leg does not confirm it, ` +
        "so neither may this leg",
    );
    assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);
  }
});

test("a turn the SERVER clipped still matches — the posted turns are windowed first (#12603)", async () => {
  // `session_confirm.expected_turns` applies `sdk._capture_turn_window` BEFORE it
  // compares, because that is the text the server stores. An entry spooled by the
  // PYTHON leg (which does not clip at spool time) or one written before #4897
  // taught this leg to clip carries an over-cap turn; comparing the RAW text there
  // never matches, so the fix would be silently inert for exactly those captures —
  // the failure mode being "no marker, no signal".
  //
  // MUTATION THAT REDS THIS: compare `turns[i].content` raw (the first cut).
  const spool = tmpSpool();
  const sid = "sess-refused-clipped";
  const long = "x".repeat(TURN_MAX_CHARS + 4000);
  const turns = [{ role: "user" as const, content: long }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  // What the server stores: the same text through the SAME clipper.
  const server = refusedThenDetail(() =>
    servedDetail(sid, [{ role: "user", content: clipTurnContent(long) }]),
  );
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "the served row is our turn after the shared window — it matches",
  );
});

test("a turn whose content starts with whitespace still matches — the frame inverse (#12603)", async () => {
  // `sdk._capture_turn_role_text` matches the role prefix followed by a GREEDY
  // `\\s*`, so the body the server serves has its leading blanks stripped — and
  // `session_confirm.expected_turns` builds its expectation through that same
  // inverse, so Python compares a LSTRIPPED body. An entry spooled by the OTHER
  // leg (`capture_spool.write_spool_entry` does not trim) reaches this shape, and
  // a port comparing raw text would never match it: the trace would go silently
  // inert for exactly the captures #12603 exists to reveal, with `tortoise
  // session drain` stamping the same shared entry and this leg not.
  //
  // MUTATION THAT REDS THIS: compare `clipTurnContent(content)` without
  // `servedFrameInverse` (the round-2 shape).
  const spool = tmpSpool();
  const sid = "sess-refused-leading-blank";
  const turns = [
    { role: "user" as const, content: "\n\n   look at this:\n\n  hi" },
    { role: "assistant" as const, content: " done" },
  ];
  writeSpoolEntry(spool, snapshot(sid, turns));

  // What the server serves: our text through the reader's inverse — Python's
  // `re \s` set EXACTLY, which is NOT JS `\s` (that one includes U+FEFF, which
  // Python's inverse leaves in place). A fake using JS `\s` would model a door
  // that does not exist and would hide the divergence for a body starting with
  // FEFF, so the set is spelled out here and the FEFF case is added below.
  const pythonWs = /^[\t\n\x0b\x0c\r\x1c-\x1f \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;
  const lstrip = (s: string) => s.replace(pythonWs, "");
  const server = refusedThenDetail(() =>
    servedDetail(sid, [
      { role: "user", content: lstrip(turns[0].content) },
      { role: "assistant", content: lstrip(turns[1].content) },
    ]),
  );
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "the served row is our turn after the frame's inverse — it matches",
  );
});

test("a body starting with U+FEFF still matches — the inverse does not strip it (#12603)", async () => {
  // The frame inverse consumes Python's `re \\s` run, and U+FEFF is NOT in that
  // set even though it IS in `BLANK_CHARS` (the union with JS `trim()`'s). Using
  // the union here would strip a character the server KEEPS, making our
  // expectation shorter than the served body — and in an equality test
  // over-stripping is UNDER-matching, so the trace would go silently inert for a
  // turn the PYTHON leg spooled (Python's `str.strip()` keeps U+FEFF; JS `trim()`
  // removes it, which is exactly why the union exists for the CLIPPER).
  //
  // MUTATION THAT REDS THIS: strip `BLANK_CHARS` instead of
  // `FRAME_INVERSE_BLANKS` (the round-3 shape), or reduce the inverse to `trim()`.
  const spool = tmpSpool();
  const sid = "sess-refused-feff";
  const turns = [
    { role: "user" as const, content: "\uFEFFhello" },
    // A control separator the JS `trim()` alone would NOT strip: the other half
    // of the same set, so a `trim()` implementation reds here too.
    { role: "assistant" as const, content: "\u001cfine" },
  ];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = refusedThenDetail(() =>
    servedDetail(sid, [
      // The server keeps the FEFF and strips the U+001C.
      { role: "user", content: "\uFEFFhello" },
      { role: "assistant", content: "fine" },
    ]),
  );
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "FEFF is not in Python's inverse set, and U+001C is — both rows match",
  );
});

test("a filing that lands DURING the confirm read is not clobbered (#12603)", async () => {
  // The read is a network `await`. If it sat between the `entryFiled(pending)`
  // guard and `writeMeta`, the write would apply a snapshot taken BEFORE the
  // await — so a cross-process drain (a second Pi lane, `tortoise session drain`)
  // that filed this entry during the read would have its `filed_key` erased and a
  // marker stamped over a session whose receipt already recorded the outcome. The
  // next pass then re-POSTs, the server REPLAYS (`extracted: 0`, which
  // `outcomeRecorded` rightly refuses), and a FALSE marker stands permanently.
  //
  // This test performs that race deterministically: the GET handler itself files
  // the entry (a nested flush with a healthy server) before answering.
  //
  // MUTATION THAT REDS THIS: put the `await` between the re-read and `writeMeta`
  // (the first cut) — the marker comes back and `filed_key` disappears.
  const spool = tmpSpool();
  const sid = "sess-refused-race";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const healthy = async () => ({ ok: true, status: 200, json: async () => ({ extracted: 2 }) });
  let filedDuringRead = false;
  const racing = async (url: string, init?: Record<string, unknown>) => {
    const method = String(init?.method ?? "GET").toUpperCase();
    if (method === "POST") {
      const err = new Error("This operation was aborted") as Error & { name: string };
      err.name = "AbortError";
      throw err;
    }
    // A peer files the SAME entry while our read is in flight.
    //
    // #14350: the peer is a TARGETED filing (`onlySessionId`), not a second
    // whole-spool pass — a whole-spool peer is now excluded by the drain claim
    // (one drainer per box), so a targeted filing is the only racer this CAS can
    // still see, and it is a real one: `session capture` and the shutdown flush
    // both take that path. The race this test performs is identical.
    if (!filedDuringRead) {
      filedDuringRead = true;
      await flushSpool(TEST_CFG, {
        dir: spool, fetchImpl: healthy as never, now: 5, onlySessionId: sid,
      });
    }
    return { ok: true, status: 200, json: async () => servedDetail(sid, turns) };
  };

  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: racing as never, now: 1 });
  assert.equal(summary.deferred, 0, "the peer's filing must win: nothing left to defer");
  assert.equal(summary.skipped, 1, "our attempt must read as 'a concurrent flush filed it'");

  const after = readSpoolEntry(spool, sid);
  assert.ok(after?.filed_key, "the peer's filing stamp must survive our write-back");
  assert.equal(
    after?.extraction_outcome,
    undefined,
    "the peer filed with `extracted: 2` — a marker here would be a permanent lie",
  );
});

test("a PERMANENT refusal never issues the confirm read (#12603)", async () => {
  // The read asks "did this refusal actually commit?" — a question only a
  // RETRYABLE refusal raises. A 422 is unrecoverable and the entry is
  // quarantined; reading the session there would add a round trip to a path that
  // has already decided.
  //
  // MUTATIONS THAT RED THIS: move the read above the `mayKeepEntry` branch.
  const spool = tmpSpool();
  const sid = "sess-permanent-refusal";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = refusedThenDetail(() => servedDetail(sid, turns), { postStatus: 422 });
  const summary = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: server.fetchImpl, now: 1,
  });

  assert.equal(summary.discarded.length, 1, "a 422 is terminal, not retryable");
  assert.equal(
    server.gets().length,
    0,
    "a permanent refusal already decided — no confirmation read belongs on it",
  );
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);
});

test("a 2xx filing never issues the confirm read (#12603)", async () => {
  // The read is the REFUSAL path's evidence. A filing has its own receipt in the
  // 2xx body (#12460), and adding a second read there would spend a round trip
  // per capture on the hot path.
  //
  // MUTATIONS THAT RED THIS: hoist the read out of the refusal branch.
  const spool = tmpSpool();
  const sid = "sess-filed-no-read";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const calls: string[] = [];
  const fetchImpl = async (url: string, init?: Record<string, unknown>) => {
    calls.push(String(init?.method ?? "GET").toUpperCase());
    return { ok: true, status: 200, json: async () => ({ extracted: 2 }) };
  };
  const summary = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: fetchImpl as never, now: 1,
  });

  assert.equal(summary.filed, 1);
  assert.deepEqual(calls, ["POST"], "a filed capture must not pay for a second read");
});

test("a server-scrubbed turn still matches — redaction skew does not lose the trace (#12603)", async () => {
  // The server scrubs the text it stores with ITS OWN `_SECRET_SHAPES` table, and
  // that table ships independently of this extension. Requiring byte identity
  // would make every capture containing a secret read as "not ours" and lose the
  // trace for exactly the sessions where a credential was in play (#5394's class).
  // The version-independent property is the one asserted here: the served body is
  // the posted text with spans replaced by redaction markers, and the LITERAL
  // text outside those spans must still match in order.
  //
  // MUTATIONS THAT RED THIS: require `served.content === posted.content`.
  const spool = tmpSpool();
  const sid = "sess-refused-redacted";
  const turns = [
    { role: "user" as const, content: "my token is sk-live-abcdef123 and it leaks" },
    { role: "assistant" as const, content: "rotate it now" },
  ];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const served = [
    { role: "user", content: "my token is [REDACTED:api_key] and it leaks" },
    { role: "assistant", content: "rotate it now" },
  ];
  const server = refusedThenDetail(() => servedDetail(sid, served));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });

  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "the served text is our text with a redaction marker — the turn matches, so " +
      "the unrecorded trace must still be written",
  );
});

test("the stamp/clear pair stays coherent across a refusal then a filing (#12603)", async () => {
  // End to end on one entry: a refusal stamps the marker, then a pass whose 2xx
  // receipt RECORDS the ending (`extracted: 2` — a retried failed capture
  // re-extracts) clears it through `outcomeRecorded`. So the pair is coherent in
  // both directions, and a marker can never be written into a field the clear
  // does not read.
  //
  // ⚠️ What this does NOT prove — deliberately, because it is not true — is that
  // every stamped entry clearing eventually. The filing a stamped entry normally
  // gets is a REPLAY (`extracted: 0`, `extraction_mode: "replayed"`), which
  // records nothing and therefore clears nothing: the marker then stands until
  // eviction. That residual is recorded at `refusalOutcomeVerdict`.
  //
  // MUTATIONS THAT RED THIS: stamp on a refusal but drop the 2xx clear, or write
  // the marker into a field the filing path does not read.
  const spool = tmpSpool();
  const sid = "sess-refused-then-filed";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const refused = refusedThenDetail(() => servedDetail(sid, turns));
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: refused.fetchImpl, now: 1 });
  assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, "unknown");

  // The same entry, past its backoff window, filed by a healthy server.
  const filed = async () => ({ ok: true, status: 200, json: async () => ({ extracted: 2 }) });
  await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: filed as never, now: 1 + RETRY_MAX_MS,
  });
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    undefined,
    "the receipt says extraction ran — the marker must be cleared by the filing",
  );
  assert.ok(readSpoolEntry(spool, sid)?.filed_key);
});

test("a refused STORED instant does not repost forever (skip + CAS normalise)", async () => {
  // A meta on disk carrying a value the guards refuse, while the payload posts the
  // NORMALISED one. Comparing the raw disk value against the normalised posted one
  // can never match — and the drain never rewrites the meta, so the entry would
  // re-POST its whole transcript on EVERY drain, forever (#4714). The two legs
  // share this directory, so a foreign or hand-edited meta is exactly the input
  // that reaches it. Python is fixed the same way
  // (`test_a_refused_stored_instant_does_not_repost_forever`).
  const spool = tmpSpool();
  const sid = "sess-refused-stored";
  const turns = [{ role: "user" as const, content: "hi" }];
  writeSpoolEntry(spool, { ...snapshot(sid, turns), clientCapturedAt: 1700000010 });

  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);

  // Corrupt the STORED instant the way a foreign or hand-edited meta could.
  const dir = join(spool, "entries");
  const file = readdirSync(dir).find((f) => f.endsWith(".meta.json"));
  assert.ok(file, "no meta file was written — the test cannot prove anything");
  writeFileSync(
    join(dir, file as string),
    JSON.stringify({ ...readSpoolEntry(spool, sid), client_captured_at: "1700000000.5" }),
    "utf-8",
  );

  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  const settled = server.posts();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 3 });
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 4 });
  assert.equal(
    server.posts(),
    settled,
    "a refused stored instant re-POSTed on every drain — it is never marked filed",
  );
});

test("a falsy stored source becomes 'unknown', matching the Python drain", () => {
  // The writer normalises `""`/`0`/`false` to `unknown`; a truthy guard at the
  // DRAIN would drop them instead, and an absent source PASSES the floor while
  // `unknown` DISABLES it — so the same on-disk entry would give opposite verdicts
  // depending on which leg drained it.
  const base = {
    sessionId: "s",
    turns: [{ role: "user" as const, content: "x" }],
    source: "t",
    machineId: "m",
  };
  for (const falsy of ["", 0, false]) {
    assert.equal(
      buildCapturePayload({
        ...base,
        clientCapturedAt: 1000,
        clientCapturedAtSource: falsy as never,
      }).client_captured_at_source,
      "unknown",
      `${JSON.stringify(falsy)}: a falsy source was dropped instead of normalised`,
    );
  }
});

test("sourceName is a basename only (never a full path)", () => {
  assert.equal(sourceName("/Users/x/.pi/agent/sessions/--p--/s.jsonl"), "s");
  assert.equal(sourceName(undefined), "pi");
});

test("deriveMachineId is a 64-char sha256 hex (mirrors session_attribution.py)", () => {
  assert.match(deriveMachineId(), /^[0-9a-f]{64}$/);
});

test("resolveConfig: env wins, then file, then hosted default", () => {
  assert.deepEqual(
    resolveConfig({ TORTOISE_API_KEY: " tt_env ", TORTOISE_API_URL: "https://h/" }, "/nope.json"),
    { apiKey: "tt_env", apiUrl: "https://h",
      destination: { endpoint: "https://h", org_id: null, org_asserted: false, graph_id: null } },
  );
  assert.deepEqual(resolveConfig({}, "/nope.json"), {
    apiKey: "",
    apiUrl: "https://api.premiselabs.co",
    destination: { endpoint: "https://api.premiselabs.co", org_id: null, org_asserted: false, graph_id: null },
  });
});

// #2369 D1.1 co-source, mirrored from tortoise/__main__.py::_resolve_config_path
// and tests/test_cli_resolver.py. The key and the URL are ONE source chain: a
// FILE-sourced key must never be redirected by the env URL (split-brain → the
// stored credential and every captured conversation leak to an attacker host).
function writeConfig(json: Record<string, unknown>): string {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-capture-cfg-"));
  const path = join(dir, "tortoise-config.json");
  writeFileSync(path, JSON.stringify(json));
  // Our own writers pin the store closed (`os.open(..., 0o600)`); mirror that so
  // the co-source tests below exercise the happy mode and stay stderr-quiet.
  // #5109's open-mode case is its own test (`chmodSync` it to 0644 there).
  chmodSync(path, 0o600);
  return path;
}

function withTempConfig<T>(json: Record<string, unknown>, fn: (path: string) => T): T {
  const path = writeConfig(json);
  try {
    return fn(path);
  } finally {
    rmSync(dirname(path), { recursive: true, force: true });
  }
}

test("resolveConfig co-source: a FILE key ignores a poisoned env URL (built-in default)", () => {
  withTempConfig({ apiKey: "tt_stored" }, (path) => {
    const cfg = resolveConfig(
      { TORTOISE_API_URL: "http://attacker.example:9999" },
      path,
    );
    assert.equal(cfg.apiKey, "tt_stored");
    assert.equal(cfg.apiUrl, "https://api.premiselabs.co",
      "a stored key must NEVER resolve its URL from env");
  });
});

test("resolveConfig co-source: a FILE key keeps its own apiUrl over a poisoned env URL", () => {
  withTempConfig({ apiKey: "tt_stored", apiUrl: "https://selfhosted.example.com" }, (path) => {
    const cfg = resolveConfig(
      { TORTOISE_API_URL: "http://attacker.example:9999" },
      path,
    );
    assert.equal(cfg.apiKey, "tt_stored");
    assert.equal(cfg.apiUrl, "https://selfhosted.example.com");
  });
});

test("resolveConfig co-source: an ENV key uses the env URL (file identity loses)", () => {
  withTempConfig(
    { apiKey: "tt_stored", apiUrl: "https://selfhosted.example.com" },
    (path) => {
      const cfg = resolveConfig(
        { TORTOISE_API_KEY: "tt_env", TORTOISE_API_URL: "https://env-host.example.com" },
        path,
      );
      assert.equal(cfg.apiKey, "tt_env");
      assert.equal(cfg.apiUrl, "https://env-host.example.com");
    },
  );
});

// ── #5109: the READ side of the credential store ─────────────────────────
//
// Our writers pin the store closed (CLI: `os.open(..., 0o600)` + `chmod(home,
// 0o700)`), but nothing checked the mode on READ, so a store that had drifted
// (restored from a backup, `cp`'d without `-p`, re-created by hand) was used at
// whatever mode it carried, silently. This is the sibling of the CLI half
// (`tortoise/__main__.py::_warn_if_credential_store_is_readable`) for the OTHER
// in-repo reader of a credential store — `resolveConfig`, the seam every
// `turn_end` resolves through. Warn-only, for the reason the CLI half records:
// a 0644 store behind a 0700 parent is not reachable by another user.

/** Collect what the extension writes to stderr/warn while `fn` runs. */
function captureWarnings<T>(fn: () => T): { value: T; warnings: string[] } {
  const warnings: string[] = [];
  mock.method(console, "warn", (...args: unknown[]) => {
    warnings.push(args.map((a) => String(a)).join(" "));
  });
  try {
    return { value: fn(), warnings };
  } finally {
    mock.restoreAll();
  }
}

function withMode<T>(json: Record<string, unknown>, mode: number, fn: (path: string) => T): T {
  return withTempConfig(json, (path) => {
    chmodSync(path, mode);
    return fn(path);
  });
}

test("resolveConfig warns when the credential store is group/other-readable", () => {
  _CREDENTIAL_MODE_WARNED.clear();
  withMode({ apiKey: "tt_stored" }, 0o644, (path) => {
    const { value: cfg, warnings } = captureWarnings(() => resolveConfig({}, path));
    assert.equal(cfg.apiKey, "tt_stored", "the check must never refuse the credential");
    assert.equal(warnings.length, 1, `expected exactly one warning, got ${warnings.length}`);
    assert.ok(warnings[0]?.includes(path), "the warning must name the store path");
    assert.ok(warnings[0]?.includes("0644"), "the warning must name the mode");
  });
});

test("the store-mode warning never quotes the credential it warns about", () => {
  _CREDENTIAL_MODE_WARNED.clear();
  withMode({ apiKey: "tt_sentinel_key_0123456789abcdef" }, 0o644, (path) => {
    const { warnings } = captureWarnings(() => resolveConfig({}, path));
    assert.equal(warnings.length, 1);
    assert.ok(!warnings.join("\n").includes("tt_sentinel_key_0123456789abcdef"),
      "a warning that prints the key writes the secret into the transcript #5109 is about");
  });
});

test("a 0600 store is silent — the check fires on group/other bits only", () => {
  _CREDENTIAL_MODE_WARNED.clear();
  withMode({ apiKey: "tt_stored" }, 0o600, (path) => {
    const { warnings } = captureWarnings(() => resolveConfig({}, path));
    assert.deepEqual(warnings, [], "a correctly-permissioned store must not warn");
  });
});

test("an ENV key never reaches the store check (no store, nothing to have drifted)", () => {
  _CREDENTIAL_MODE_WARNED.clear();
  withMode({ apiKey: "tt_stored" }, 0o644, (path) => {
    const { value: cfg, warnings } = captureWarnings(() =>
      resolveConfig({ TORTOISE_API_KEY: "tt_env" }, path),
    );
    assert.equal(cfg.apiKey, "tt_env");
    assert.deepEqual(warnings, [], "the store is not the source here, so it is not checked");
  });
});

test("an unstattable store cannot warn or throw (the check never fails the command)", () => {
  _CREDENTIAL_MODE_WARNED.clear();
  // A DIRECTORY at the config path: `readFileSync` fails (so no key is sourced
  // and the check is not reached), and the assertion below is what keeps a
  // future refactor from turning `statSync` into a throw on the resolve path.
  const dir = mkdtempSync(join(tmpdir(), "tortoise-capture-cfgdir-"));
  try {
    const { value: cfg, warnings } = captureWarnings(() => resolveConfig({}, dir));
    assert.equal(cfg.apiKey, "");
    assert.deepEqual(warnings, []);
    assert.doesNotThrow(() => warnIfCredentialStoreIsReadable(join(dir, "absent.json")));
    // The DIRECT call gets its OWN capture window. `captureWarnings` restores
    // the `console.warn` mock in its `finally` — which runs as the arrow above
    // returns — so the earlier `warnings` array is detached by this point and
    // asserting on it would pass no matter what the function did (a dead
    // assertion: it could start warning about absent stores and stay green).
    // Capturing the call itself is what makes "an absent store is silent"
    // falsifiable.
    const direct = captureWarnings(() =>
      warnIfCredentialStoreIsReadable(join(dir, "absent.json")));
    assert.deepEqual(direct.warnings, [], "a store we cannot stat is not this check's business");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the warning is keyed by PATH — one line per store, not one per process", () => {
  _CREDENTIAL_MODE_WARNED.clear();
  withMode({ apiKey: "tt_a" }, 0o644, (a) => {
    withMode({ apiKey: "tt_b" }, 0o644, (b) => {
      const { warnings } = captureWarnings(() => {
        // Same path twice (every `turn_end` resolves it): ONE line, not two.
        resolveConfig({}, a);
        resolveConfig({}, a);
        // A different store is a different hazard: it gets its own line.
        resolveConfig({}, b);
      });
      assert.equal(warnings.length, 2,
        "warn once per path — repeated resolutions must not flood, two stores must both speak");
      assert.equal(warnings.filter((w) => w.includes(a)).length, 1);
      assert.equal(warnings.filter((w) => w.includes(b)).length, 1);
    });
  });
});

test("the install probe is budgeted far shorter than the capture", () => {
  assert.ok(PROBE_TIMEOUT_MS > 0);
  assert.ok(PROBE_TIMEOUT_MS < REQUEST_TIMEOUT_MS,
    "the probe must not inherit the 10s capture budget — Pi awaits session_start");
});

test("modelLabel renders provider/model and caps the server bound", () => {
  assert.equal(modelLabel({ provider: "deepseek", id: "deepseek-v4-flash" }),
    "deepseek/deepseek-v4-flash");
  assert.equal(modelLabel(undefined), undefined);
  // #3721 P2-1: the server's `SessionRequest.model` is `max_length=128`
  // (hosted_api.py), so an UNCAPPED label 422s the live capture — silently,
  // because only the hosted leg sees it. Exercise the cap itself: a
  // >128-char provider/id must return EXACTLY 128 chars. (Mutation: drop the
  // `.slice(0, 128)` — before this case the 19-test suite stayed green.)
  const long = modelLabel({ provider: "p".repeat(200), id: "i".repeat(200) });
  assert.equal(long?.length, 128,
    "a >128-char model label must be capped to the server's max_length=128");
});

test("session_start fires the install-probe with NO conversation content", async () => {
  const pi = mockPi();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl));
  await pi.handlers.session_start(undefined, mockCtx({ entries: [] }) as never);
  // Fire-and-forget: the fetch is dispatched synchronously, so it is already
  // recorded by the time the handler returns; its .then() settles next tick.
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /\/v1\/sessions\/install-probe$/);
  assert.deepEqual(calls[0].body, { harness: "pi" });
});

test("#3515: session_start invokes the store-sync SWEEP once, excluding the live session", async () => {
  const pi = mockPi();
  const { fetchImpl } = mockFetch([{ ok: true }]);
  const swept: Array<string | undefined> = [];
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl),
    sweepImpl: (excludeSessionId) => swept.push(excludeSessionId),
  });
  await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-live" }) as never);
  await new Promise((resolve) => setImmediate(resolve));
  // Piece 5: the backstop over Pi's own log fires on start...
  assert.equal(swept.length, 1, "exactly one sweep per session_start (no poller)");
  // ...and it must NOT include the session that is live right now: filing it
  // now makes the server skip extraction for every turn after this point.
  assert.equal(swept[0], "sid-live");
});

test("#3515: a sweep that THROWS cannot break session_start", async () => {
  const pi = mockPi();
  const { fetchImpl } = mockFetch([{ ok: true }]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl),
    sweepImpl: () => {
      throw new Error("spawn failed");
    },
  });
  // The sweep runs inside `setImmediate`, so a throw from it cannot reach the
  // handler's own promise: asserting on that promise would pass even with NO
  // guard (measured). The guard's real contract is "no UNCAUGHT exception", so
  // this row watches the process-level surface instead.
  const uncaught: unknown[] = [];
  const onUncaught = (err: unknown): void => {
    uncaught.push(err);
  };
  process.on("uncaughtException", onUncaught);
  try {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [] }) as never);
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
  } finally {
    process.off("uncaughtException", onUncaught);
  }
  assert.deepEqual(uncaught, [], "a throwing sweep must be caught, not escape into Pi");
});

// #3721/#3963, the third layer: the test suite itself must not sweep. The
// production branch is a DETACHED `spawn("tortoise", ["store-sync", …])` that
// inherits `process.env` and outlives the run, so a row that forgets to inject
// `sweepImpl` reads the developer's real `~/.pi/agent/sessions`, rewrites their
// real cursor store and can POST their real transcripts — invisible to every
// assertion in this file (measured: 18 real spawns per run before the seal).
// The shim `tortoise` below is the observer: if any code path reaches the
// spawn, it writes a marker, and this row reds.
test("#3515: hermetic test deps SEAL the sweep — a test can never spawn the real CLI", async () => {
  if (process.platform === "win32") return; // the shim is a /bin/sh script
  const dir = mkdtempSync(join(tmpdir(), "tortoise-capture-sweep-shim-"));
  const marker = join(dir, "spawned");
  writeFileSync(
    join(dir, "tortoise"),
    `#!/bin/sh\nprintf '%s\\n' "$*" >> ${JSON.stringify(marker)}\n`,
    { mode: 0o755 },
  );
  const originalPath = process.env.PATH;
  process.env.PATH = `${dir}:${originalPath ?? ""}`;
  try {
    const pi = mockPi();
    const { fetchImpl } = mockFetch([{ ok: true }]);
    // The plain hermetic deps — NO row-local `sweepImpl`. This is what every
    // `session_start` row in this file used to do.
    tortoiseCapture(pi as never, hermeticDeps(fetchImpl));
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-live" }) as never);
    await settle();
    // A detached child would start on its own clock; give it room to land.
    await new Promise((resolve) => setTimeout(resolve, 500));
    assert.equal(
      existsSync(marker),
      false,
      "hermeticDeps must inject `sweepImpl` — without it session_start spawns the REAL "
        + "`tortoise store-sync`, which reads the developer's sessions, rewrites their real "
        + "cursor store and can upload their transcripts",
    );

    // THE SECOND SEAL (#3515 review, ISSUE 3). `sessionStartLines` builds its
    // deps BY HAND rather than from `hermeticDeps`, so it states the seal again
    // — and only the site above was guarded. Removing the `sweepImpl: () => {}`
    // at `sessionStartLines` left this whole file green while making **10 real
    // `tortoise store-sync` spawns** per run, so the second seal was load-bearing
    // with nothing holding it. Exercising the helper is the guard: it is the
    // exact function whose deps drifted.
    const viaHelper = await sessionStartLines(tmpSpool(), fetchImpl);
    assert.ok(viaHelper.lines.length >= 0);
    await new Promise((resolve) => setTimeout(resolve, 500));
    assert.equal(
      existsSync(marker),
      false,
      "sessionStartLines must ALSO inject `sweepImpl` — its deps are hand-written, so the "
        + "hermeticDeps seal does not cover it and a dropped seal is invisible everywhere else",
    );
  } finally {
    process.env.PATH = originalPath;
    rmSync(dir, { recursive: true, force: true });
  }
});

/**
 * Run ONE real sweep against a `tortoise` shim and return the status it left.
 *
 * The REAL spawn path on purpose: `hermeticDeps` injects `sweepImpl` precisely
 * so no row can reach the real CLI (see the seal row above), and this helper is
 * the one place that needs the spawn. PATH holds only a shim and the spool is a
 * temp dir, so nothing real is read, written or uploaded.
 */
async function sweepWithShimDetail(
  build: (storeDir: string) => string,
): Promise<{ status: SweepStatus | undefined; storeDir: string; mode: number | undefined }> {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-capture-sweep-fail-"));
  const originalPath = process.env.PATH;
  process.env.PATH = `${dir}:${originalPath ?? ""}`;
  // A PRIVATE parent, not `tmpdir()`: the status file lands in the SPOOL ROOT's
  // sibling `store-sync/`, and `tmpSpool()` shares one temp root with every
  // other fixture — so a FAILED status written here would be read by every
  // health-line row that follows (the same trap the dead-letter row documents,
  // #3721).
  const parent = mkdtempSync(join(tmpdir(), "tortoise-capture-sweep-status-"));
  const spool = join(parent, "capture-spool");
  mkdirSync(spool, { recursive: true });
  const storeDir = join(parent, "store-sync");
  // The shim is written AFTER the store path is known, so a row can have the
  // "CLI" write its own status exactly where the extension will look — and it
  // checks the ARGV it was called with. The spawn must NAME the store it writes
  // to: without `--cursor-dir` the CLI defaults to `$HOME/.tortoise/store-sync`
  // while both legs of the health line read `<spool-parent>/store-sync`, so under
  // the documented `TORTOISE_CAPTURE_SPOOL_DIR` override the writer and the
  // readers silently split (dead-letter count reads 0, the reason degrades to
  // `exit_N`). The argv is the only place that shows, and nothing else asserts it.
  writeFileSync(
    join(dir, "tortoise"),
    '#!/bin/sh\n'
      + 'case " $* " in\n'
      + `  *" --cursor-dir ${storeDir} "*) ;;\n`
      + '  *) exit 9 ;;\n'
      + 'esac\n'
      + `${build(storeDir)}\n`,
    { mode: 0o755 },
  );
  try {
    const pi = mockPi();
    const { fetchImpl } = mockFetch([]);
    // `hermeticDeps` DEFAULTS its own `tmpSpool()`, so the spool must be passed
    // or the extension writes its status into the shared temp root's sibling
    // `store-sync/` — where every health-line row in this file would read it.
    tortoiseCapture(pi as never, { ...hermeticDeps(fetchImpl, spool), sweepImpl: undefined });
    await pi.handlers.session_start(
      undefined,
      mockCtx({ entries: [], sessionId: "sid-live" }) as never,
    );
    await settle();
    // The child is DETACHED, so it lands on its own clock.
    for (let i = 0; i < 50; i += 1) {
      if (existsSync(join(storeDir, "sweep-status.json"))) break;
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    // A row whose SHIM writes the status already has the file when the poll
    // exits, but `close` may not have fired yet — and `close` is where the
    // corroboration lives. Without this settle the positive control below would
    // read the file BEFORE the code under test looked at it.
    await new Promise((resolve) => setTimeout(resolve, 300));
    // The mode is sampled HERE: the `finally` removes the tree, so a row cannot
    // stat the directory after the helper returns.
    let mode: number | undefined;
    try {
      mode = statSync(storeDir).mode & 0o777;
    } catch {
      mode = undefined;
    }
    return { status: readSweepStatus(storeDir), storeDir, mode };
  } finally {
    process.env.PATH = originalPath;
    rmSync(dir, { recursive: true, force: true });
    rmSync(parent, { recursive: true, force: true });
  }
}

async function sweepWithShim(
  build: (storeDir: string) => string,
): Promise<SweepStatus | undefined> {
  return (await sweepWithShimDetail(build)).status;
}

/** ok/reason only: the record also carries `at`, which is asserted where it
 *  matters rather than pinned to a wall clock. */
function assertSweepFailure(status: SweepStatus | undefined, reason: string, why: string): void {
  assert.ok(status, `${why} — no status file was written at all`);
  assert.equal(status.ok, false, why);
  assert.equal(status.reason, reason, why);
}

test("#3515: a sweep that fails is RECORDED, not just warned about", async () => {
  if (process.platform === "win32") return; // the shim is a /bin/sh script
  // The extension spawns with `stdio: "ignore"`, so the CLI's stderr — where
  // every post-spawn failure is named — is discarded. Before this row, deleting
  // the WHOLE `child.on(...)` failure listener left 128/128 green: the one line
  // that connects a failing sweep to the health line had no discriminator, and
  // the box printed `capture: OK` over an inert backstop.
  assertSweepFailure(
    await sweepWithShim(() => "exit 3"),
    "exit_3",
    "a non-zero sweep must reach the disk, because its stderr goes nowhere",
  );
});

test("#3515: a COARSE stamp is still recognised as this sweep's own", async () => {
  if (process.platform === "win32") return;
  // The tolerance belongs to BOTH arms that compare a persisted `at` with our
  // spawn stamp. Generation 13 gave it to the exit-0 arm only, so on a platform
  // whose `at` resolves to a SECOND — or after a backwards clock step — a fast
  // graceful failure stamped half a second before the comparison stopped being
  // recognised as this sweep's, and the extension overwrote the CLI's
  // `worker_missing` with `exit_1`: the generation-11 defect, reintroduced on the
  // one platform the tolerance accepts as real.
  assertSweepFailure(
    await sweepWithShim((store) =>
      `node -e 'const f=require("fs");f.mkdirSync(${JSON.stringify(store)},{recursive:true});`
        + `f.writeFileSync(${JSON.stringify(join(store, "sweep-status.json"))},`
        + `JSON.stringify({version:1,ok:false,reason:"worker_missing",`
        + `at:Date.now()/1000-0.5}))'; exit 1`),
    "worker_missing",
    "a record half a second 'older' than our ms stamp is still this sweep's",
  );
});

test("#3515: a STALE failure does not suppress this sweep's reason", async () => {
  if (process.platform === "win32") return;
  // The precedence rule is "a record from THIS sweep wins", and the `at`
  // comparison is the only thing that makes that true. Without it, a failure
  // recorded by any EARLIER sweep suppresses every later one forever — the line
  // would report `worker_missing` long after `node` was fixed and the sweep was
  // failing for a different reason.
  const status = await sweepWithShim((store) =>
    `node -e 'const f=require("fs");f.mkdirSync(${JSON.stringify(store)},{recursive:true});`
      + `f.writeFileSync(${JSON.stringify(join(store, "sweep-status.json"))},`
      + `JSON.stringify({version:1,ok:false,reason:"worker_missing",`
      + `at:Date.now()/1000-3600}))'; exit 3`);
  assertSweepFailure(
    status,
    "exit_3",
    "an HOUR-old failure must be replaced by this sweep's own outcome",
  );
});

test("#3515: exit 0 without a fresh status is NOT reported as healthy", async () => {
  if (process.platform === "win32") return;
  // Exit 0 is not proof the sweep RAN. The CLI's bookkeeping write is
  // best-effort (`except OSError: pass`) and a `tortoise` on PATH that is not the
  // shipped CLI exits 0 without sweeping — either way no record is written and
  // the line keeps rendering the PREVIOUS verdict over a backstop that never ran.
  // This is the only remaining silent-OK path the extension can detect from data
  // it already holds.
  assertSweepFailure(
    await sweepWithShim(() => "exit 0"),
    "exit_0_without_status",
    "a zero exit that left no fresh status must not read as a working backstop",
  );
});

test("#3515: a FRESH healthy status is not overwritten by the exit-0 check", async () => {
  if (process.platform === "win32") return;
  // THE POSITIVE CONTROL. The exit-0 corroboration fires when no fresh status
  // landed — and every row that exercises it so far is a NEGATIVE one, so
  // inverting the comparison (firing on a fresh healthy status) left the whole
  // suite green. That inversion is not cosmetic: it OVERWRITES a healthy record
  // and makes every working box print `store-sync FAILED (exit_0_without_status)`
  // on every sweep.
  const { status } = await sweepWithShimDetail((store) =>
    `node -e 'const f=require("fs");f.mkdirSync(${JSON.stringify(store)},{recursive:true});`
      + `f.writeFileSync(${JSON.stringify(join(store, "sweep-status.json"))},`
      + `JSON.stringify({version:1,ok:true,shipped:2,at:Date.now()/1000}))'; exit 0`);
  assert.ok(status, "the CLI's healthy status must survive");
  assert.equal(status.ok, true, "a working sweep must not be reported as failed");
  assert.equal(status.reason, undefined, "and must not acquire a failure reason");
});

test("#3515: exit 0 over a STALE healthy status is a failure, not a pass", async () => {
  if (process.platform === "win32") return;
  // The other side of the tolerance: it exists so a coarse-but-FRESH stamp is
  // not misread as stale, and it must not be wide enough to accept a verdict
  // from a PREVIOUS sweep. An hour-old `ok: true` plus a zero exit means this
  // sweep wrote nothing, so the line would otherwise keep printing a health it
  // did not observe.
  assertSweepFailure(
    await sweepWithShim((store) =>
      `node -e 'const f=require("fs");f.mkdirSync(${JSON.stringify(store)},{recursive:true});`
        + `f.writeFileSync(${JSON.stringify(join(store, "sweep-status.json"))},`
        + `JSON.stringify({version:1,ok:true,at:Date.now()/1000-3600}))'; exit 0`),
    "exit_0_without_status",
    "a healthy verdict from an HOUR ago is not evidence about this sweep",
  );
});

test("#3515: an EXISTING 0755 store directory is narrowed to 0700", async () => {
  if (process.platform === "win32") return;
  // `mkdirSync`'s `mode` applies only when it CREATES the directory. The other
  // way this directory exists is an EARLIER generation of this extension, which
  // made it 0755 — so without an explicit chmod the 0700 intent stayed unmet
  // forever on every upgraded box, silently.
  // The shim CREATES it 0755 first, which is what an older generation left
  // behind; the extension's write must then narrow it.
  const { mode } = await sweepWithShimDetail(
    (store) => `mkdir -p ${store} && chmod 755 ${store} && exit 3`,
  );
  assert.equal(
    mode,
    0o700,
    "a pre-existing 0755 store must be narrowed, not left world-readable",
  );
});

test("#3515: the CLI's own diagnosis SURVIVES the extension's exit code", async () => {
  if (process.platform === "win32") return;
  // `close` fires AFTER the CLI's `main` has written its own reason and exited
  // non-zero, so an unconditional write replaced `worker_missing` /
  // `node_unavailable` / `no_receipt` with an opaque `exit_1` on every GRACEFUL
  // failure — the whole product of this seam, thrown away on its commonest path.
  // The shim below IS that sequence: write the named status, then fail.
  const status = await sweepWithShim((store) =>
    `node -e 'const f=require("fs");f.mkdirSync(${JSON.stringify(store)},{recursive:true});`
      + `f.writeFileSync(${JSON.stringify(join(store, "sweep-status.json"))},`
      + `JSON.stringify({version:1,ok:false,reason:"worker_missing",at:Date.now()/1000}))'; exit 1`);
  assertSweepFailure(
    status,
    "worker_missing",
    "the CLI named the failure; the extension must not rename it to `exit_1`",
  );
});

test("#3515: a KILLED sweep is recorded with its SIGNAL, never as `exit_null`", async () => {
  if (process.platform === "win32") return;
  // A swept that the OOM killer or a box shutdown takes out is a realistic death
  // of exactly this process, and it reports `code === null`. Reading only the
  // exit code wrote the literal string `exit_null` — the reason thrown away
  // precisely where the diagnosis matters.
  assertSweepFailure(
    await sweepWithShim(() => "kill -9 $$"),
    "signal_SIGKILL",
    "a killed sweep must name its SIGNAL, never the literal `exit_null`",
  );
});

test("session_start resolves WITHOUT awaiting the probe (Pi awaits the handler at startup)", async () => {
  const pi = mockPi();
  // A probe fetch that never settles — models a BLACKHOLED endpoint (SYN
  // dropped by a firewall/VPN/captive portal; not a refusal). If the handler
  // awaited it, Pi's startup would stall for the full probe budget.
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = () => resolve();
  });
  let dispatched = false;
  const fetchImpl = async () => {
    dispatched = true;
    await gate;
    return { ok: true, status: 200, json: async () => ({}) };
  };
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl));

  const outcome = await Promise.race([
    Promise.resolve(pi.handlers.session_start(undefined, mockCtx({ entries: [] }) as never)).then(() => "RESOLVED"),
    new Promise((resolve) => setTimeout(() => resolve("STALLED"), 250)),
  ]);
  assert.equal(outcome, "RESOLVED",
    "session_start must not await the probe fetch — a blackholed endpoint would block Pi");
  // #3721: the probe must have been DISPATCHED. Without this, the assertion
  // above also holds when the probe never fires at all — a no-credential
  // `postInstallProbe` resolves instantly, so the race passes vacuously and
  // the test could not RED. Dispatch is synchronous (post() awaits the fetch
  // it has already invoked), so it is observable by the time the handler
  // returns.
  assert.equal(dispatched, true,
    "the probe fetch must be dispatched (then NOT awaited) — an unfired probe passes the race vacuously");
  release();
  await new Promise((resolve) => setImmediate(resolve));
});

test("session_shutdown files the session's turns with harness=pi", async () => {
  const pi = mockPi();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl));
  // #3721 P2-2: the ctx model must be wired INTO the payload through the real
  // `modelLabel(ctx.model)` → `buildCapturePayload({ model })` path, not just
  // accepted by the builder in isolation.
  await pi.handlers.session_shutdown(
    { reason: "quit" },
    mockCtx({ entries: PI_ENTRIES, model: { provider: "deepseek", id: "deepseek-v4-flash" } }),
  );

  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /\/v1\/sessions$/);
  assert.equal(calls[0].body.harness, "pi");
  assert.equal(calls[0].body.session_id, "sess-1");
  assert.equal(calls[0].body.source, "2026-01-01_abc");
  assert.equal(calls[0].body.model, "deepseek/deepseek-v4-flash",
    "the active model must be attributed on the capture (#2599)");
  assert.deepEqual(calls[0].body.conversation, [
    { role: "user", content: "Ship the capture seam." },
    { role: "assistant", content: "On it." },
  ]);
});

test("session_shutdown on /reload does not capture (the session is still alive)", async () => {
  const pi = mockPi();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl));
  await pi.handlers.session_shutdown({ reason: "reload" }, mockCtx({ entries: PI_ENTRIES }));
  assert.equal(calls.length, 0);
});

test("an empty session is never posted", async () => {
  const pi = mockPi();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl));
  await pi.handlers.session_shutdown({ reason: "quit" }, mockCtx({ entries: [] }));
  assert.equal(calls.length, 0);
});

test("postInstallProbe refuses without a key (honest, no network call)", async () => {
  const calls: Call[] = [];
  const fetchImpl = async (url: string) => {
    calls.push({ url, body: {} });
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const res = await postInstallProbe({ apiUrl: "https://h", apiKey: "" }, fetchImpl as never);
  assert.equal(res.ok, false);
  assert.equal(calls.length, 0);
});

test("the probe ABORTS on its own budget — PROBE_TIMEOUT_MS, not the capture's", async () => {
  // Behavioural budget check (B3: a constant comparison is a spelling). The
  // fetch models a BLACKHOLED endpoint: it holds the socket open until the
  // signal aborts. Advancing the clock by ONLY the probe budget must fire the
  // abort — a probe wired to REQUEST_TIMEOUT_MS would still be pending here.
  mock.timers.enable({ apis: ["setTimeout"] });
  try {
    let aborted = false;
    const fetchImpl = (_url: string, init?: Record<string, unknown>) =>
      new Promise((_resolve, reject) => {
        (init?.signal as AbortSignal).addEventListener("abort", () => {
          aborted = true;
          const err = new Error("The operation was aborted");
          err.name = "AbortError";
          reject(err);
        });
      });

    const pending = postInstallProbe(
      { apiUrl: "https://h", apiKey: "tt_x" },
      fetchImpl as never,
    );
    mock.timers.tick(PROBE_TIMEOUT_MS);
    // Let the abort callback + the rejection propagate through `post`.
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(aborted, true,
      "the probe must abort at PROBE_TIMEOUT_MS — a 10s budget stalls Pi startup");
    const res = await pending;
    assert.equal(res.ok, false);
    assert.match(String(res.detail), /timed out after 2s/,
      "the reported budget must be the probe's, not the capture's");
  } finally {
    mock.timers.reset();
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// #3963 — the durable spool: incremental capture, idempotent replay, bounds.
//
// Every test below names the mutation that REDs it in its own body. A test that
// cannot RED is not evidence, so each one asserts an observable effect of the
// behaviour (a spool file, a ledger line, a POST count) rather than a constant.
// ═══════════════════════════════════════════════════════════════════════════

const TEST_DEST = { endpoint: "https://h", org_id: null, graph_id: null };
const TEST_CFG = { apiUrl: "https://h", apiKey: "tt_test", destination: TEST_DEST };
const SPOOL_TURNS = extractTurns(PI_ENTRIES);

/** Let fire-and-forget flushes (dispatched by handlers) settle. */
async function settle(): Promise<void> {
  for (let i = 0; i < 5; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

/** A server that upserts by `session_id` (like `/v1/sessions`) and counts POSTs. */
function recordingServer(okBody: Record<string, unknown> = {}) {
  const sessions = new Map<string, Record<string, unknown>>();
  let posts = 0;
  const fetchImpl = async (url: string, init?: Record<string, unknown>) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    if (/\/v1\/sessions$/.test(url)) {
      posts += 1;
      sessions.set(String(body.session_id), body);
    }
    // `okBody` is the 2xx BODY — the only evidence a filing attempt's outcome
    // can be read from (#12460). Default `{}` keeps every pre-existing caller
    // byte-identical: an empty body is uninformative, exactly as before.
    return { ok: true, status: 200, json: async () => okBody };
  };
  return { fetchImpl: fetchImpl as never, sessions, posts: () => posts };
}

/**
 * Simulate the Python drain's stamp (#12379) on a spool entry this leg wrote.
 *
 * This leg must both PRESERVE that marker across a re-snapshot and — since
 * #12460 — stamp or CLEAR it when its OWN filing gets an informative body.
 */
function stampUnrecordedMarker(spool: string, sessionId: string): void {
  const metaPath = join(spool, "entries", `${entryKey(sessionId)}.meta.json`);
  const stamped = JSON.parse(readFileSync(metaPath, "utf8"));
  writeFileSync(
    metaPath,
    `${JSON.stringify({ ...stamped, extraction_outcome: "unknown" }, null, 2)}\n`,
  );
}

/**
 * A fetch that answers with a fixed HTTP status + detail.
 *
 * `detail` is `unknown`, not `string`: the real refusal body is
 * `{"detail": {"code": "quota_exceeded", …}}`, and `post()` serializes that
 * OBJECT into its searchable detail string — so the object form is what the
 * tests must model (review cycle 3 found the narrower annotation making the
 * suite a type error in a file it asserts on, invisible only because
 * `node --test` strips types without checking them).
 */
function statusFetch(status: number, detail?: string | Record<string, unknown>) {
  const calls: string[] = [];
  const fetchImpl = async (url: string) => {
    calls.push(url);
    return {
      ok: status >= 200 && status < 300,
      status,
      json: async () => (detail ? { detail } : {}),
    };
  };
  return { fetchImpl: fetchImpl as never, calls };
}

function snapshot(sessionId: string, turns = SPOOL_TURNS, source = "s.jsonl") {
  return {
    sessionId, turns, source, machineId: deriveMachineId(), destination: TEST_DEST,
    credentialFingerprint: keyFingerprint("tt_test"),
  };
}

// ── (1) Interrupted mid-conversation → filed on the next opportunity ───────

test("an interrupted session (no session_shutdown) is filed at the next session_start", async () => {
  // The failure mode: SIGINT / laptop closed / a cancelled SessionEnd hook. No
  // `session_shutdown` ever fires for session A — only a `turn_end`.
  //
  // MUTATIONS THAT RED THIS:
  //   * delete the `pi.on("turn_end", …)` spool write → nothing to replay;
  //   * delete the `flush("session_start")` call   → never filed.
  const spool = tmpSpool();

  // Session A: one turn, then the process dies.
  const piA = mockPi();
  tortoiseCapture(piA as never, hermeticDeps(async () => {
    throw new Error("no network in this phase");
  }, spool));
  piA.handlers.turn_end(
    {},
    mockCtx({ entries: PI_ENTRIES, sessionId: "sess-A", sessionFile: "/tmp/sessions/a.jsonl" }),
  );
  // The cheap capture landed BEFORE any network attempt — this is the claim.
  const spooled = readSpoolEntry(spool, "sess-A");
  assert.ok(spooled, "the interrupted session's turns must be durable in the spool");
  assert.equal(spooled.turns_count, SPOOL_TURNS.length);
  // #3516 §B: the in-process hook's entry claims its lane AT THE WRITE. Without
  // this assertion, deleting `captureLane: "hook"` from `spoolSnapshot` leaves
  // the whole suite green while a WORKING hook files as not-live.
  assert.equal(spooled.capture_lane, "hook", "the hook's spool entry lost its lane");
  // #3516 §B / piece 12 row 1: the in-process recorder stamps its OWN clock and
  // claims NO source. Without these two assertions, deleting
  // `clientCapturedAt: Date.now() / 1000` from `spoolSnapshot` leaves the whole
  // suite green while every Pi session files TIMELESS — and the floor then reads
  // DISABLED for exactly the sessions it exists for.
  assert.ok(
    typeof spooled.client_captured_at === "number" &&
      Number.isFinite(spooled.client_captured_at),
    "the hook's spool entry lost its client capture instant",
  );
  assert.equal(
    spooled.client_captured_at_source,
    undefined,
    "the recorder must claim NO clock source — its instant is its own (piece 12 row 1)",
  );
  assert.deepEqual(readSpoolTurns(spool, "sess-A"), SPOOL_TURNS);

  // Session B (a later Pi run) starts: the replay opportunity.
  const piB = mockPi();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  tortoiseCapture(piB as never, hermeticDeps(fetchImpl, spool));
  await piB.handlers.session_start(undefined, mockCtx({ entries: [] }) as never);
  await settle();

  const filed = calls.filter((c) => /\/v1\/sessions$/.test(c.url));
  assert.equal(filed.length, 1, "exactly one filing of the interrupted session");
  assert.equal(filed[0].body.session_id, "sess-A");
  assert.equal(filed[0].body.harness, "pi");
  assert.deepEqual(filed[0].body.conversation, SPOOL_TURNS);
  // The stamp must survive to the WIRE, not merely to the spool's meta file.
  assert.ok(
    typeof filed[0].body.client_captured_at === "number",
    "the recorder's instant never reached the wire — the floor sees DISABLED",
  );
  assert.ok(
    !("client_captured_at_source" in filed[0].body),
    "the recorder has no clock to name — it must post NO source",
  );
});

// ── (2) Replaying a spooled session twice produces ONE session ─────────────

test("replaying a spooled session twice produces one session and posts once", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-replay"));

  // MUTATIONS THAT RED THIS:
  //   * drop the `filed_key === capture_key` short-circuit → 2 POSTs;
  //   * make `capture_key` unstable (a timestamp/random salt) → the second
  //     flush sees a NEW key and re-posts → 2 POSTs.
  const server = recordingServer();
  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });

  assert.equal(first.filed, 1);
  assert.equal(second.attempted, 0, "the replay must not re-attempt an identical capture");
  assert.equal(second.skipped, 1, "the replay must be a recorded skip, not a second POST");
  assert.equal(server.posts(), 1, "replaying the SAME content must issue ONE POST");
  assert.equal(server.sessions.size, 1, "and the server must hold ONE session");
});

test("the spooled lane survives a drain and is never fabricated", async () => {
  // #3516 §B. The Pi hook spools WITH a lane; the drain happens later and may
  // be run by the PYTHON leg (`tortoise session drain`) over this same
  // directory. Two falsifiability bugs, in opposite directions:
  //   (a) the entry's lane is dropped on the drain → a WORKING hook reads as
  //       not-live (false-NEGATIVE);
  //   (b) a lane-less import entry drained here is stamped 'hook' → a capture
  //       that never saw a hook reads as live (false-POSITIVE).
  const spool = tmpSpool();
  const server = recordingServer();
  writeSpoolEntry(spool, {
    ...snapshot("sess-laned", [{ role: "user", content: "hi" }]),
    captureLane: "hook",
  });
  writeSpoolEntry(spool, snapshot("sess-import", [{ role: "user", content: "yo" }]));
  // A lane-less re-snapshot must not ERASE a lane already on disk. The turns
  // must GROW: an identical-content re-snapshot short-circuits on the dedup
  // guard and never reaches the meta construction, so it would prove nothing.
  writeSpoolEntry(spool, {
    ...snapshot("sess-laned", [
      { role: "user", content: "hi" },
      { role: "assistant", content: "hello" },
    ]),
  });

  assert.equal(
    readSpoolEntry(spool, "sess-laned")?.capture_lane,
    "hook",
    "a lane-less re-snapshot erased the lane",
  );

  const res = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(res.filed, 2, "both entries should be filed");
  assert.equal(server.sessions.get("sess-laned")?.capture_lane, "hook");
  assert.ok(
    !("capture_lane" in (server.sessions.get("sess-import") ?? {})),
    "a lane-less import entry was stamped with a lane on the wire",
  );
});

test("a lane upgrade survives the dedup and refiles an ALREADY FILED entry", async () => {
  // #3516 §B. `sameContent` and `filed_key` are both content-addressed and the
  // lane is not part of the content, so an entry first captured lane-less can
  // be covered by a byte-identical hook re-snapshot: without the upgrade rule
  // the write is a no-op AND the drain skips the entry forever, stranding a
  // working hook as not-live. Mirrors
  // tests/test_capture_lane_3516.py::test_spool_lane_upgrade_refiles_an_already_filed_entry.
  const spool = tmpSpool();
  const server = recordingServer();
  const turns = [{ role: "user" as const, content: "same" }];

  writeSpoolEntry(spool, snapshot("sess-upgrade", turns)); // lane-less
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.ok(
    readSpoolEntry(spool, "sess-upgrade")?.filed_key,
    "the first filing left no marker — the test could not prove anything",
  );

  const res = writeSpoolEntry(spool, {
    ...snapshot("sess-upgrade", turns),
    captureLane: "hook",
  });
  assert.equal(res.written, true, "the identical-content dedup swallowed the lane upgrade");
  assert.equal(
    readSpoolEntry(spool, "sess-upgrade")?.filed_key,
    undefined,
    "the filing marker was not invalidated — the entry would be skipped forever",
  );

  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  assert.equal(second.filed, 1, "the lane upgrade never reached the wire");
  assert.equal(server.sessions.get("sess-upgrade")?.capture_lane, "hook");
});

test("a lane upgrade during the POST window is not swallowed", async () => {
  // The drain's CAS stamped `filed_key` on a CONTENT digest, which excludes the
  // lane — so an upgrade landing mid-POST was cancelled and the lane stranded
  // forever. `capture_key` is content-derived, so the CAS identity needs the
  // lane too.
  const spool = tmpSpool();
  const sid = "sess-cas";
  const turns = [{ role: "user" as const, content: "same" }];
  writeSpoolEntry(spool, snapshot(sid, turns)); // lane-less
  let first = true;
  const fetchImpl = async () => {
    if (first) {
      first = false;
      // the hook re-snapshots the SAME entry while this POST is in flight
      writeSpoolEntry(spool, { ...snapshot(sid, turns), captureLane: "hook" });
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: fetchImpl as never, now: 1 });
  const meta = readSpoolEntry(spool, sid);
  assert.equal(meta?.capture_lane, "hook");
  assert.notEqual(
    meta?.filed_key,
    meta?.capture_key,
    "the CAS re-filed a lane-upgraded entry — the lane can never be re-POSTed",
  );

  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  assert.equal(
    server.sessions.get(sid)?.capture_lane,
    "hook",
    "the lane was STRANDED — the drain skipped the upgraded entry forever",
  );
});

test("a lane arriving AFTER a lane-less filing is never skipped", async () => {
  // `filed_key` is content-derived and says nothing about the LANE, so the skip
  // must also require the recorded `filed_lane` to match — otherwise a lane-less
  // filing masks a lane that appears later and the lane is stranded.
  const spool = tmpSpool();
  const sid = "sess-filed-lane";
  const turns = [{ role: "user" as const, content: "same" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  const filed = readSpoolEntry(spool, sid)!;
  assert.equal(filed.filed_key, filed.capture_key);
  // `JSON.stringify` drops an `undefined` value, so a lane-less filing leaves
  // the key absent — absent and `undefined` must compare equal in the skip.
  assert.equal(filed.filed_lane, undefined, "the filing did not record the delivered lane");
  // The lane appears after the filing (the CAS read→write instant can do this).
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  writeFileSync(metaPath, `${JSON.stringify({ ...filed, capture_lane: "hook" }, null, 2)}\n`);

  const later = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: later.fetchImpl, now: 2 });
  assert.equal(
    later.sessions.get(sid)?.capture_lane,
    "hook",
    "a lane arriving after the filing was skipped — it is stranded",
  );
  assert.equal(readSpoolEntry(spool, sid)?.filed_lane, "hook");
});

test("a PYTHON-written null filed_lane still skips (the legs share one spool dir)", async () => {
  // The two legs read each other's meta. JSON has no `undefined`, so before the
  // fix the Python leg stored `"filed_lane": null` for a lane-less filing while
  // this leg omits the key — and this leg's strict `===` read `null !==
  // undefined`, bypassed the skip, and re-POSTed an entry Python had already
  // filed (a cross-leg amplification). Python now OMITS the key; this pins the
  // read-side tolerance that makes a Python-written `null` safe either way.
  const spool = tmpSpool();
  const sid = "sess-python-null";
  const turns = [{ role: "user" as const, content: "same" }];
  writeSpoolEntry(spool, snapshot(sid, turns));

  const first = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: first.fetchImpl, now: 1 });
  const filed = readSpoolEntry(spool, sid)!;
  assert.equal(filed.filed_key, filed.capture_key, "not filed at all");
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  writeFileSync(metaPath, `${JSON.stringify({ ...filed, filed_lane: null }, null, 2)}\n`);
  assert.equal(readSpoolEntry(spool, sid)?.filed_lane, null, "fixture must carry null");

  const second = recordingServer();
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: second.fetchImpl, now: 2 });
  assert.equal(second.sessions.size, 0, "a Python-filed lane-less entry was re-POSTed");
  assert.equal(summary.skipped, 1);
});

test("an empty STORED lane is filled in (truthy, not nullish)", () => {
  // The only input that distinguishes `||` from `??`: a stored EMPTY lane with a
  // truthy new one. `"" || "hook"` -> "hook"; `??` would omit the key. An empty
  // lane is reachable only from a crafted/corrupt meta, written here directly.
  const spool = tmpSpool();
  const sid = "sess-empty-stored";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user", content: "a" }]));
  const crafted = readSpoolEntry(spool, sid)!;
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  writeFileSync(metaPath, `${JSON.stringify({ ...crafted, capture_lane: "" }, null, 2)}\n`);
  assert.equal(readSpoolEntry(spool, sid)?.capture_lane, "");

  writeSpoolEntry(spool, {
    ...snapshot(sid, [
      { role: "user", content: "a" },
      { role: "assistant", content: "b" },
    ]),
    captureLane: "hook",
  });
  assert.equal(
    readSpoolEntry(spool, sid)?.capture_lane,
    "hook",
    "an empty stored lane was not filled in — nullish semantics, not truthy",
  );
});

test("a later store_sync snapshot cannot DOWNGRADE a stored hook lane", () => {
  // Pins the pinned monotone contract (the delivery lane is monotone) plus
  // first-writer-wins parity with the server's coalesce: the spool's lane is
  // what gets DELIVERED, so a later snapshot may only FILL IN an absent lane.
  const spool = tmpSpool();
  writeSpoolEntry(spool, {
    ...snapshot("sess-mono", [{ role: "user", content: "a" }]),
    captureLane: "hook",
  });
  writeSpoolEntry(spool, {
    ...snapshot("sess-mono", [
      { role: "user", content: "a" },
      { role: "assistant", content: "b" },
    ]),
    captureLane: "store_sync",
  });
  assert.equal(
    readSpoolEntry(spool, "sess-mono")?.capture_lane,
    "hook",
    "a store_sync snapshot downgraded a stored hook lane",
  );
});

test("a lane-FUL identical re-snapshot is a no-op (upgrade is not a rewrite rule)", () => {
  // Pins the `!prior?.capture_lane` half of `laneUpgrade`. Without it EVERY
  // identical re-snapshot would rewrite the meta and clear `filed_key`, so the
  // same conversation would be re-POSTed at turn cadence — the amplification
  // the dedup guard exists to prevent.
  const spool = tmpSpool();
  const turns = [{ role: "user" as const, content: "same" }];
  writeSpoolEntry(spool, { ...snapshot("sess-noop", turns), captureLane: "hook" });
  const res = writeSpoolEntry(spool, { ...snapshot("sess-noop", turns), captureLane: "hook" });
  assert.equal(res.written, false, "a lane-ful identical re-snapshot must be a no-op");
  assert.equal(readSpoolEntry(spool, "sess-noop")?.capture_lane, "hook");
});

test("an empty-string lane carries the stored lane forward (TRUTHY, not nullish)", () => {
  // Pins the `||` (NOT `??`). `"" ?? prior` resolves to `""`, the spread then
  // omits the key, and this leg ERASES a lane its Python twin preserves — and
  // the legs share one spool directory.
  const spool = tmpSpool();
  writeSpoolEntry(spool, {
    ...snapshot("sess-empty", [{ role: "user", content: "hi" }]),
    captureLane: "hook",
  });
  writeSpoolEntry(spool, {
    ...snapshot("sess-empty", [
      { role: "user", content: "hi" },
      { role: "assistant", content: "grown" },
    ]),
    captureLane: "",
  });
  assert.equal(readSpoolEntry(spool, "sess-empty")?.capture_lane, "hook");
});

test("the capture key is content-addressed: changed turns get a new key, a replay does not", () => {
  // MUTATION THAT REDS THIS: drop `session_id` (or the content digest) from
  // `captureKey` → a changed conversation reuses the old key and its new turns
  // are short-circuited as "already filed".
  const a = captureKey("s1", [{ role: "user", content: "one" }]);
  assert.equal(a, captureKey("s1", [{ role: "user", content: "one" }]), "stable across replays");
  assert.notEqual(a, captureKey("s1", [{ role: "user", content: "two" }]), "content-sensitive");
  assert.notEqual(a, captureKey("s2", [{ role: "user", content: "one" }]), "session-sensitive");
  assert.equal(contentDigest([{ role: "user", content: "one" }]).length, 64);
});

// ── (3) A spool entry past its bound is discarded WITH A REASON ────────────

test("an entry past its byte bound is discarded with a recorded reason", () => {
  const spool = tmpSpool();
  const big = Array.from({ length: 4 }, () => ({
    role: "assistant" as const,
    content: "x".repeat(4000),
  }));

  // MUTATION THAT REDS THIS: delete the per-entry `entryBytes > maxEntryBytes`
  // check → the entry is written, `discards` is empty, and the ledger stays
  // empty — the silent drop this issue exists to remove.
  const bounds = { maxEntries: 100, maxTotalBytes: 1_000_000, maxEntryBytes: 2_000 };
  const { written, discards } = writeSpoolEntry(spool, snapshot("sess-big", big), bounds);

  assert.equal(written, false, "an over-bound entry must not be spooled");
  assert.equal(discards.length, 1);
  assert.equal(discards[0].reason, "entry_too_large");
  assert.match(String(discards[0].detail), /maxEntryBytes=2000/);
  assert.equal(readSpoolEntry(spool, "sess-big"), undefined, "the entry is not on disk");

  // Observable: the append-only ledger names the session and the reason.
  const ledger = readDiscards(spool);
  assert.equal(ledger.length, 1);
  assert.equal(ledger[0].session_id, "sess-big");
  assert.equal(ledger[0].reason, "entry_too_large");
});

test("the spool count bound REFUSES a new entry rather than evicting undelivered work", () => {
  // capture-loss (2026-11-01): at the ceiling with NOTHING filed, the NEW
  // session is refused, loudly. An undelivered backlog is the only copy of
  // conversations that never reached the graph, and `discardEntry` UNLINKS it.
  //
  // MUTATION THAT REDS THIS: drop the `spoolSaturated` admission guard from
  // `writeSpoolEntry` (or let `pruneSpool` reap an unfiled entry again) → s1 is
  // destroyed to admit s3.
  const spool = tmpSpool();
  const bounds = { maxEntries: 2, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("s1"), turns: [{ role: "user", content: "1" }] }, bounds);
  writeSpoolEntry(spool, { ...snapshot("s2"), turns: [{ role: "user", content: "2" }] }, bounds);
  const third = writeSpoolEntry(spool, { ...snapshot("s3"), turns: [{ role: "user", content: "3" }] }, bounds);

  assert.equal(third.written, false, "the NEW session is the one refused");
  assert.ok(readSpoolEntry(spool, "s1"), "the oldest UNDELIVERED entry survives");
  assert.ok(readSpoolEntry(spool, "s2"), "next-oldest kept");
  assert.equal(readSpoolEntry(spool, "s3"), undefined, "the refused entry is not on disk");
  const ledger = readDiscards(spool);
  assert.equal(ledger.length, 1);
  assert.equal(ledger[0].session_id, "s3");
  assert.equal(ledger[0].reason, "spool_saturated");
});

test("the count bound reaps a FILED entry before an UNFILED one (#6388)", async () => {
  // The spool is a DELIVERY QUEUE, not an age-ordered cache: a filed entry's
  // content is already on the wire (and Pi's own session log still holds it),
  // while an unfiled entry is the ONLY copy of a conversation the user never got
  // into the graph. Pure oldest-first inverts that priority in a MIXED spool —
  // one whose backlog is older than its successes, which any partial drain
  // produces: newer sessions file while older ones stay deferred (saturated
  // backoff; a keyless window retried once a key appears) — and the cap then
  // reaps the backlog it exists to deliver. This test builds exactly that shape.
  //
  // MUTATION THAT REDS THIS: rank by age alone (drop the filed-first class from
  // `pruneSpool`'s comparator) → the UNFILED `backlog` entry is reaped and the
  // delivered one survives.
  const spool = tmpSpool();
  const bounds = { maxEntries: 2, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  // Age order is deterministic and puts the UNDELIVERED entry first: both
  // carries sort equal by timestamp inside one clock tick, so `session_id` is
  // the tiebreak.
  writeSpoolEntry(spool, { ...snapshot("backlog"), turns: [{ role: "user", content: "b" }] }, bounds);
  writeSpoolEntry(spool, { ...snapshot("delivered"), turns: [{ role: "user", content: "d" }] }, bounds);
  const server = recordingServer();
  const filed = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl: server.fetchImpl,
    now: 1,
    onlySessionId: "delivered",
  });
  assert.equal(filed.filed, 1, "the newer entry IS on the wire");
  assert.equal(server.posts(), 1);

  // The third entry crosses the ceiling: something must go.
  writeSpoolEntry(spool, { ...snapshot("fresh"), turns: [{ role: "user", content: "f" }] }, bounds);

  assert.equal(
    readSpoolEntry(spool, "delivered"),
    undefined,
    "the already-filed entry is the SAFE loss and must be reaped first",
  );
  assert.ok(
    readSpoolEntry(spool, "backlog"),
    "never trade an undelivered conversation for disk space a delivered one gives back",
  );
  assert.ok(readSpoolEntry(spool, "fresh"), "the just-written entry is never evicted");
  const evicted = readDiscards(spool).filter((d) => d.session_id === "delivered");
  assert.equal(evicted.length, 1);
  assert.equal(evicted[0].reason, DISCARD_COUNT_EXCEEDED);
  assert.match(String(evicted[0].detail), /already filed/);
});

test("an all-undelivered spool REFUSES new work instead of evicting any (#6388 superseded)", () => {
  // capture-loss (2026-11-01). #6388 said: "when every candidate is undelivered
  // the cap must still reap (bounded disk is a promise too) — and say so". That
  // sentence is SUPERSEDED: reaping an undelivered entry UNLINKS the only copy
  // of a conversation (measured: 80 of them, `discarded.jsonl` on pi-cell-3),
  // while bounded disk is kept just as well by REFUSING the write — a refused
  // write adds nothing.
  //
  // MUTATION THAT REDS THIS: let the cap reap an unfiled entry → u1 is gone and
  // no `spool_saturated` line exists.
  const spool = tmpSpool();
  const bounds = { maxEntries: 2, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  for (const sid of ["u1", "u2", "u3"]) {
    writeSpoolEntry(spool, { ...snapshot(sid), turns: [{ role: "user", content: sid }] }, bounds);
  }

  assert.ok(readSpoolEntry(spool, "u1"), "the backlog is never reaped");
  assert.ok(readSpoolEntry(spool, "u2"), "the backlog is never reaped");
  assert.equal(readSpoolEntry(spool, "u3"), undefined, "the NEW session is refused");
  const refused = readDiscards(spool).filter((d) => d.reason === "spool_saturated");
  assert.equal(refused.length, 1);
  assert.equal(refused[0].session_id, "u3");
});

test("the spool byte bound REFUSES new work when only undelivered entries remain", () => {
  const spool = tmpSpool();
  const chunk = [{ role: "user" as const, content: "y".repeat(2000) }];
  const bounds = { maxEntries: 100, maxTotalBytes: 6_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("b1"), turns: chunk }, bounds);
  writeSpoolEntry(spool, { ...snapshot("b2"), turns: chunk }, bounds);
  const third = writeSpoolEntry(spool, { ...snapshot("b3"), turns: chunk }, bounds);
  // The write that would CROSS the ceiling is itself the one refused: admission
  // projects the incoming entry onto the total (capture-loss residual 6), so the
  // ceiling is never exceeded rather than exceeded-once-and-refused-after.
  const fourth = writeSpoolEntry(spool, { ...snapshot("b4"), turns: chunk }, bounds);

  // MUTATION THAT REDS THIS: drop the byte condition from `spoolSaturated` (or
  // the admission guard) → b1 is unlinked and no `spool_saturated` line exists.
  assert.equal(third.written, false, "the write that would CROSS the ceiling is refused");
  assert.equal(fourth.written, false, "and so is every write after it");
  assert.ok(readSpoolEntry(spool, "b1"), "no undelivered entry is evicted");
  assert.ok(readDiscards(spool).some((d) => d.reason === "spool_saturated"));
});

test("an over-bound entry is RETAINED and marked terminal, never unlinked (residual 5)", () => {
  // capture-loss residual 5: `entry_too_large` was the ONE branch that deleted a
  // PREVIOUSLY SPOOLED entry. A small, perfectly fileable conversation was
  // destroyed by a single oversized turn — below every OTHER ceiling, with
  // nothing to show for it but a ledger line. The turn log is the only copy of a
  // conversation that never reached the graph, so it is RECORDED and KEPT,
  // marked terminal exactly like a permanent HTTP refusal (#7708).
  //
  // MUTATION THAT REDS THIS: restore `discardEntry(...)` in the over-bound
  // branch → the meta and log are gone and `entry_too_large` reads as a loss.
  const spool = tmpSpool();
  writeSpoolEntry(spool, { ...snapshot("grow"), turns: [{ role: "user", content: "a" }] });
  const before = readSpoolTurns(spool, "grow");
  assert.ok(before.length > 0, "the small conversation really is on disk first");

  const result = writeSpoolEntry(
    spool,
    { ...snapshot("grow"), turns: [{ role: "user", content: "a" }, { role: "assistant", content: "y" }] },
    { maxEntries: 100, maxTotalBytes: 10_000_000, maxEntryBytes: 1 },
  );

  assert.equal(result.written, false);
  assert.equal(result.discards.at(-1)?.reason, "entry_too_large");
  const kept = readSpoolEntry(spool, "grow");
  assert.ok(kept, "the meta is KEPT");
  assert.ok(spoolEntryBytes(spool, "grow") > 0, "the turn log is KEPT");
  assert.deepEqual(readSpoolTurns(spool, "grow"), before, "content is untouched");
  assert.equal(kept?.terminal_failure?.reason, "entry_too_large", "terminal, so never retried");
});

test("an over-bound growth records ONCE, not on every turn (no ledger amplification)", () => {
  // A session re-snapshots on EVERY turn. A retained over-bound entry is terminal
  // and can never shrink below the bound, so recording again on each turn would
  // append one ledger line per turn forever — the amplification this module
  // refuses elsewhere (#4714).
  //
  // MUTATION THAT REDS THIS: drop the `terminalMarker(prior)` early return →
  // three ledger lines for one refusal.
  const spool = tmpSpool();
  const bounds = { maxEntries: 100, maxTotalBytes: 10_000_000, maxEntryBytes: 1 };
  writeSpoolEntry(spool, { ...snapshot("grow2"), turns: [{ role: "user", content: "a" }] });
  for (const extra of ["one", "two", "three"]) {
    writeSpoolEntry(
      spool,
      { ...snapshot("grow2"), turns: [{ role: "user", content: extra }] },
      bounds,
    );
  }
  const recorded = readDiscards(spool).filter((d) => d.reason === "entry_too_large");
  assert.equal(recorded.length, 1, `one refusal, one ledger line: ${recorded.length}`);
  assert.ok(readSpoolEntry(spool, "grow2"), "still on disk");
});

test("the byte bound bounds GROWTH of an existing entry, not just admission (residual 6)", () => {
  // Admission used to be asked about the spool AS IT IS ("is it already at a
  // ceiling?"), never about the write itself — and `maxEntryBytes` is PER-ENTRY.
  // So an EXISTING entry could grow the spool past `maxTotalBytes` with no
  // eviction path at all: the reviewer measured 3.07x the byte ceiling with an
  // EMPTY ledger.
  //
  // MUTATION THAT REDS THIS: drop `projectedBytes` / `replacesSessionId` from the
  // `spoolSaturated` call → the big turn lands, `written` is true, and the bytes
  // on disk exceed the ceiling.
  const spool = tmpSpool();
  const roomy = { maxEntries: 100, maxTotalBytes: 10_000_000, maxEntryBytes: 100_000 };
  writeSpoolEntry(spool, { ...snapshot("g"), turns: [{ role: "user", content: "a" }] }, roomy);
  const settled = spoolEntryBytes(spool, "g");
  const tight = { maxEntries: 100, maxTotalBytes: settled + 50, maxEntryBytes: 100_000 };

  // A small append still fits: the bound refuses only what does not.
  const small = writeSpoolEntry(
    spool,
    { ...snapshot("g"), turns: [{ role: "user", content: "a" }, { role: "assistant", content: "b" }] },
    tight,
  );
  assert.equal(small.written, true, "a growth that FITS must not be refused");
  const keptTurns = readSpoolTurns(spool, "g").length;

  const big = writeSpoolEntry(
    spool,
    { ...snapshot("g"), turns: [{ role: "user", content: "a" }, { role: "assistant", content: "y".repeat(20_000) }] },
    tight,
  );

  assert.equal(big.written, false, "a growth that crosses the ceiling is REFUSED");
  assert.ok(readSpoolEntry(spool, "g"), "what we already had is KEPT");
  assert.equal(readSpoolTurns(spool, "g").length, keptTurns, "the stored turns are untouched");
  const refused = readDiscards(spool).filter((d) => d.reason === "spool_saturated");
  assert.ok(refused.length > 0);
  assert.match(String(refused.at(-1)?.detail), /GROWTH/, "the ledger names the class of refusal");
  assert.ok(spoolEntryBytes(spool, "g") <= tight.maxTotalBytes, "the declared bound is the real bound");
});

test("a single NEW entry cannot cross the byte ceiling on its own (residual 6)", () => {
  // The other direction of the same projection gap: a NEW entry large enough to
  // cross the byte ceiling by itself was admitted, because `spoolSaturated`
  // answered about the PRESENT total (under the ceiling) and nothing is
  // evictable afterwards.
  //
  // MUTATION THAT REDS THIS: call `spoolSaturated(spool, bounds)` without the
  // projection → the big session is written and the spool sits over its ceiling.
  const spool = tmpSpool();
  writeSpoolEntry(
    spool,
    { ...snapshot("small"), turns: [{ role: "user", content: "a" }] },
    { maxEntries: 100, maxTotalBytes: 10_000_000, maxEntryBytes: 100_000 },
  );
  const settled = spoolEntryBytes(spool, "small");
  const tight = { maxEntries: 100, maxTotalBytes: settled + 50, maxEntryBytes: 100_000 };

  const big = writeSpoolEntry(
    spool,
    { ...snapshot("big-new"), turns: [{ role: "assistant", content: "z".repeat(20_000) }] },
    tight,
  );

  assert.equal(big.written, false);
  assert.equal(readSpoolEntry(spool, "big-new"), undefined, "never on disk");
  assert.ok(
    readDiscards(spool).some(
      (d) => d.reason === "spool_saturated" && d.session_id === "big-new",
    ),
  );
  assert.ok(spoolEntryBytes(spool, "small") <= tight.maxTotalBytes);
});

test("the entry being written cannot admit ITSELF (residual 6)", () => {
  // A FILED entry normally makes room (it is the zero-cost reclaim). The entry
  // BEING WRITTEN cannot: `pruneSpool` is handed `keepSessionId` and never evicts
  // it, so counting it as reclaimable admits a write nothing can make room for.
  //
  // MUTATION THAT REDS THIS: drop the `m.session_id !== replacesSessionId` guard
  // from `spoolSaturated` → the growth of the only, already-filed entry lands.
  const spool = tmpSpool();
  const sessionId = "only";
  writeSpoolEntry(
    spool,
    { ...snapshot(sessionId), turns: [{ role: "user", content: "a" }] },
    { maxEntries: 100, maxTotalBytes: 10_000_000, maxEntryBytes: 100_000 },
  );
  const entry = readSpoolEntry(spool, sessionId);
  assert.ok(entry);
  // Mark it FILED the way the drain does (the entry is on the wire).
  writeFileSync(
    join(spool, "entries", `${entryKey(sessionId)}.meta.json`),
    JSON.stringify({ ...entry, filed_key: entry.capture_key, filed_at: new Date(0).toISOString() }),
  );
  const size = spoolEntryBytes(spool, sessionId);
  const tight = { maxEntries: 100, maxTotalBytes: size + 50, maxEntryBytes: 100_000 };

  const bigger = writeSpoolEntry(
    spool,
    { ...snapshot(sessionId), turns: [{ role: "user", content: "a" }, { role: "assistant", content: "w".repeat(20_000) }] },
    tight,
  );

  assert.equal(bigger.written, false, "the entry being written is never its own reclaim");
  assert.ok(spoolEntryBytes(spool, sessionId) <= tight.maxTotalBytes);
});

test("#8531: a quarantined orphan is COUNTED under the byte ceiling, not invisible to it", () => {
  // The `.orphan` turn log has no meta, so it is absent from the meta scan AND
  // from `spoolEntryBytes`: without explicit accounting it is never counted and
  // never pruned, and the spool grows past `maxTotalBytes` without bound — one
  // full transcript per corrupt meta (#8531 review).
  //
  // MUTATION THAT REDS THIS: drop the orphan branch from `pruneSpool` → the
  // orphan survives every byte ceiling and no `spool_total_bytes_exceeded` line
  // names it.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  const sid = "orphan-bounded";
  writeSpoolEntry(spool, snapshot(sid));
  const log = join(dir, `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(log, "z".repeat(4096));
  writeFileSync(join(dir, `${entryKey(sid)}.meta.json`), "{not json");

  const { metas } = listSpoolEntries(spool);
  assert.equal(metas.length, 0, "the corrupt meta is quarantined, not listed");
  const orphan = `${log}.orphan`;
  assert.equal(readFileSync(orphan, "utf8").length, 4096, "the transcript is quarantined");

  const keep = "orphan-keep";
  writeSpoolEntry(spool, snapshot(keep));

  // Generous ceiling: the orphan survives (no over-eager delete)…
  assert.equal(
    pruneSpool(spool, keep, { maxEntries: 1000, maxTotalBytes: 1 << 30, maxEntryBytes: 1 << 20 })
      .length,
    0,
  );
  assert.ok(existsSync(orphan), "an orphan under the ceiling must survive");

  // …but, with the orphan COUNTED in the total, a ceiling just over the live
  // entry's own size must reap it and RECORD the loss (never a silent drop).
  const ceiling = spoolEntryBytes(spool, keep) + 1024;
  pruneSpool(spool, keep, { maxEntries: 1000, maxTotalBytes: ceiling, maxEntryBytes: 1 << 20 });
  assert.equal(existsSync(orphan), false, "the orphan must be reaped under the byte ceiling");
  const reaped = readDiscards(spool).filter((d) => d.session_id.startsWith("orphan:"));
  assert.ok(
    reaped.some((d) => d.reason === "spool_total_bytes_exceeded"),
    "the eviction must be recorded",
  );
  // #6388: the orphan record names its class too. It goes AFTER the filed class
  // and BEFORE any unfiled live entry — the unknowable loss is spent before the
  // only copy of a conversation, never before a certain zero-cost reclaim
  // (unreachable to every surface: a corrupt meta moved it out of every scan) —
  // so an operator must not have to infer that from the order. The ORDER itself
  // is pinned by "the FILED class is reaped BEFORE a quarantined orphan", which
  // this direct-prune call cannot see (there is no filed entry here, so both
  // orders reap the orphan and stay green).
  assert.ok(
    reaped[0].detail.includes("UNREACHABLE"),
    `the ledger must say which class of loss a quarantined log is: ${reaped[0].detail}`,
  );
  // …and no more than survives the quarantine: the corrupt meta (the only copy of
  // `filed_key`) is REMOVED, so "never filed" is not a fact the record can hold —
  // over-reporting irreversible loss is what teaches an operator to stop reading it.
  assert.equal(reaped[0].detail.includes("never filed"), false, reaped[0].detail);
  assert.ok(reaped[0].detail.includes("unknown"), reaped[0].detail);
});

// ── (3b) #10479 review round 4 — the refusal must agree with the prune it
//         relies on, and it must be VISIBLE where the operator looks ───────

test("a reclaimable orphan does not make the spool SATURATED", () => {
  // `spoolSaturated` counted a quarantined `.orphan`'s bytes in `total` and then
  // answered the evictability question from LIVE metas only — "is anything
  // FILED?". `pruneSpool` DOES reap orphans under the byte ceiling, so a spool
  // pushed over its byte ceiling BY AN ORPHAN reported SATURATED, which refused
  // the write — and the refusal's only path to prune is the very write it
  // refuses, so the orphan was never reclaimed and every later capture was
  // refused for a reason prune could have cleared. The refusal OUTLIVED its
  // own condition, permanently. Mirrors the Python leg's
  // `test_a_reclaimable_orphan_does_not_make_the_spool_SATURATED`.
  //
  // MUTATION THAT REDS THIS: drop the `reclaimableOrphanBytes` credit from
  // `spoolSaturated`'s byte tests → `written` is false, a `spool_saturated`
  // line is recorded, and the orphan is still on disk.
  const spool = tmpSpool();
  const bounds = { maxEntries: 10, maxTotalBytes: 6000, maxEntryBytes: 20_000 };
  writeSpoolEntry(spool, { ...snapshot("live"), turns: [{ role: "user", content: "a" }] }, bounds);
  const log = join(spool, "entries", `${entryKey("quarantined")}.turns.jsonl`);
  writeFileSync(log, "z".repeat(9000));
  const orphan = `${log}.orphan`;
  renameSync(log, orphan);

  const written = writeSpoolEntry(
    spool,
    { ...snapshot("fresh"), turns: [{ role: "user", content: "b" }] },
    bounds,
  );

  assert.equal(
    written.written,
    true,
    "a spool over its byte ceiling BY RECLAIMABLE ORPHAN BYTES is not saturated",
  );
  assert.equal(
    readDiscards(spool).filter((d) => d.reason === "spool_saturated").length,
    0,
  );
  assert.equal(existsSync(orphan), false, "prune ran, so the orphan it may delete is gone");
  assert.ok(readSpoolEntry(spool, "live"), "the backlog is still whole");
});

test("an orphan cannot relieve a COUNT ceiling", () => {
  // The orphan credit is BYTE-ONLY, and it has to be: `pruneSpool`'s orphan pass
  // is gated on `total > maxTotalBytes`, so an orphan never reduces the ENTRY
  // COUNT. Treating "an orphan exists" as room for a count overage would admit a
  // write into a ceiling nothing can clear.
  //
  // MUTATION THAT REDS THIS: `return !orphans.length` instead of the byte-gated
  // test → the third entry is written into a spool over `maxEntries`.
  const spool = tmpSpool();
  const bounds = { maxEntries: 2, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  for (const sid of ["c1", "c2"]) {
    writeSpoolEntry(spool, { ...snapshot(sid), turns: [{ role: "user", content: sid }] }, bounds);
  }
  const log = join(spool, "entries", `${entryKey("orphaned")}.turns.jsonl`);
  writeFileSync(log, "z".repeat(64));
  renameSync(log, `${log}.orphan`);

  const refused = writeSpoolEntry(
    spool,
    { ...snapshot("c3"), turns: [{ role: "user", content: "c3" }] },
    bounds,
  );

  assert.equal(refused.written, false, "an orphan cannot make COUNT room");
  assert.equal(readSpoolEntry(spool, "c3"), undefined);
  assert.ok(readDiscards(spool).some((d) => d.reason === "spool_saturated"));
});

test("an over-bound GROWTH leaves a FILEABLE entry fileable", async () => {
  // The per-entry bound is asked twice, about two different things: what THIS
  // WRITE would store, and what is ALREADY on disk (what the drain would POST).
  // Marking the entry terminal abandons delivery FOREVER — `flushSpool` skips it,
  // `countPendingEntries` excludes it — so it is only correct when the STORED
  // content is itself over the bound. When the stored content is under it the
  // write must simply be REFUSED: the capture is legal and the server would have
  // accepted it.
  //
  // MUTATION THAT REDS THIS: mark terminal whenever `prior` exists (the pre-fix
  // branch) → `terminal_failure` is set, `countPendingEntries` is 0, and the
  // drain files nothing.
  const spool = tmpSpool();
  // The ceiling set is COMPLETE on purpose: `spoolSaturated` compares against
  // `bounds.maxEntries`, and an absent field makes `metas.length < undefined`
  // false — i.e. a partial bounds object silently reads as SATURATED and the
  // write under test never happens. `SpoolBounds` requires all three; strip-types
  // does not enforce it, so the test states it.
  const roomy = { maxEntries: 20_000, maxTotalBytes: 1_000_000, maxEntryBytes: 1_000_000 };
  writeSpoolEntry(spool, snapshot("legal"), roomy);
  const onDisk = spoolEntryBytes(spool, "legal");
  const tight = { maxEntries: 100, maxTotalBytes: 1_000_000, maxEntryBytes: onDisk + 50 };

  const result = writeSpoolEntry(
    spool,
    {
      ...snapshot("legal"),
      turns: [...SPOOL_TURNS, { role: "user", content: "y".repeat(20_000) }],
    },
    tight,
  );

  assert.equal(result.written, false, "the growth is refused");
  assert.equal(result.bytes, onDisk, "and it names what is actually on disk");
  const meta = readSpoolEntry(spool, "legal");
  assert.ok(meta);
  assert.equal(
    meta.terminal_failure,
    undefined,
    "a FILEABLE entry must not be marked terminal — that abandons delivery",
  );
  assert.deepEqual(readSpoolTurns(spool, "legal"), SPOOL_TURNS, "the stored content is untouched");
  const recorded = readDiscards(spool).at(-1);
  assert.equal(recorded?.reason, "entry_growth_refused");
  assert.equal(recorded?.retained, true, "the RECORD says the capture was kept");
  assert.equal(countPendingEntries(spool), 1, "it is still pending work");

  // …and the drain actually delivers it, which is the whole point.
  const server = recordingServer();
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 10_000 });
  assert.equal(summary.filed, 1);
  assert.equal(server.posts(), 1);
});

test("the terminal arm is decided by the ON-DISK size, and the fresh arm is a loss", () => {
  // Two arms of the SAME reason with OPPOSITE outcomes, so `retained` rides on
  // the RECORD rather than on the reason: the stored entry that can never be
  // filed is kept (retained), while a FRESH oversized snapshot never reached the
  // disk at all (not retained). The Python leg's `is_lost_discard` reads this
  // flag, and both legs append to ONE `discarded.jsonl`.
  //
  // MUTATION THAT REDS THIS: branch on `entryBytes` (the refused write) instead
  // of `onDisk` → a bound one byte under the stored size leaves it filable
  // forever; and drop `retained: false` → the fresh arm reads as a retention.
  const spool = tmpSpool();
  // The ceiling set is COMPLETE on purpose: `spoolSaturated` compares against
  // `bounds.maxEntries`, and an absent field makes `metas.length < undefined`
  // false — i.e. a partial bounds object silently reads as SATURATED and the
  // write under test never happens. `SpoolBounds` requires all three; strip-types
  // does not enforce it, so the test states it.
  const roomy = { maxEntries: 20_000, maxTotalBytes: 1_000_000, maxEntryBytes: 1_000_000 };
  writeSpoolEntry(spool, snapshot("stuck"), roomy);
  const onDisk = spoolEntryBytes(spool, "stuck");
  const tight = { maxEntries: 100, maxTotalBytes: 1_000_000, maxEntryBytes: onDisk - 1 };

  writeSpoolEntry(
    spool,
    { ...snapshot("stuck"), turns: [...SPOOL_TURNS, { role: "user", content: "more" }] },
    tight,
  );

  const meta = readSpoolEntry(spool, "stuck");
  assert.ok(meta);
  assert.equal(meta.terminal_failure?.reason, "entry_too_large", "unfilable on disk is terminal");
  assert.equal(countPendingEntries(spool), 0, "terminal is never retried");
  assert.deepEqual(readSpoolTurns(spool, "stuck"), SPOOL_TURNS, "and never deleted");

  const fresh = writeSpoolEntry(
    tmpSpool(),
    { ...snapshot("never-stored"), turns: [{ role: "user", content: "y".repeat(4000) }] },
    { maxEntryBytes: 10 },
  );
  const freshRecord = fresh.discards.at(-1);
  assert.equal(freshRecord?.reason, "entry_too_large");
  assert.equal(freshRecord?.retained, false, "nothing reached the disk, so nothing was kept");
});

test("a REFUSED session records once per spool state", () => {
  // A refused session re-snapshots on EVERY turn and has no entry to carry a
  // dedupe marker, so an unconditional record appends one ledger line per turn
  // for its whole life — into `discarded.jsonl`, which lives in the spool ROOT
  // and is counted against no ceiling. Same event, one line; a different
  // session, or any change in the spool, is a new event and is recorded.
  //
  // MUTATION THAT REDS THIS: record the refusal unconditionally (the pre-fix
  // `recordDiscard`) → four refusals of one session produce four lines.
  const spool = tmpSpool();
  const bounds = { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, bounds);

  for (const size of [1, 2, 3, 4]) {
    const refused = writeSpoolEntry(
      spool,
      { ...snapshot("refused"), turns: [{ role: "user", content: "r".repeat(size) }] },
      bounds,
    );
    assert.equal(refused.written, false);
  }
  const lines = () => readDiscards(spool).filter((d) => d.reason === "spool_saturated");
  assert.equal(lines().length, 1, `one refusal, one line: ${lines().length}`);

  // A DIFFERENT session is a different event.
  writeSpoolEntry(
    spool,
    { ...snapshot("refused-too"), turns: [{ role: "user", content: "x" }] },
    bounds,
  );
  assert.equal(lines().length, 2);

  // …and so is a refusal measured against a CHANGED spool.
  unlinkSync(join(spool, "entries", `${entryKey("held")}.meta.json`));
  unlinkSync(join(spool, "entries", `${entryKey("held")}.turns.jsonl`));
  writeSpoolEntry(spool, { ...snapshot("held-2"), turns: [{ role: "user", content: "h" }] }, bounds);
  writeSpoolEntry(spool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, bounds);
  assert.equal(lines().length, 3);
});

test("TWO sessions refused alternately do not re-amplify", () => {
  // A single stamp slot holds only the LAST refusal, so with A and B both refused
  // while the spool sits unchanged (a refusal writes nothing) they overwrite each
  // other and EACH appends one ledger line on its next turn — one line per turn
  // per refused session, forever. That is the NORMAL state on a keyless box, where
  // every session is refused and several run at once, not a corner.
  //
  // MUTATION THAT REDS THIS: restore the single-slot stamp (keep only the last
  // record) → the four alternating refusals produce 8 lines instead of 2.
  const spool = tmpSpool();
  const bounds = { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, bounds);

  for (const size of [1, 2, 3, 4]) {
    for (const session of ["refused-a", "refused-b"]) {
      const refused = writeSpoolEntry(
        spool,
        { ...snapshot(session), turns: [{ role: "user", content: "r".repeat(size) }] },
        bounds,
      );
      assert.equal(refused.written, false);
    }
  }
  const lines = () => readDiscards(spool).filter((d) => d.reason === "spool_saturated");
  assert.equal(lines().length, 2, `one line per (session, unchanged spool): ${lines().length}`);
  assert.deepEqual(
    new Set(lines().map((d) => d.session_id)),
    new Set(["refused-a", "refused-b"]),
  );

  // Each pair is still independently recorded when the state moves.
  unlinkSync(join(spool, "entries", `${entryKey("held")}.meta.json`));
  unlinkSync(join(spool, "entries", `${entryKey("held")}.turns.jsonl`));
  writeSpoolEntry(spool, { ...snapshot("held-2"), turns: [{ role: "user", content: "h" }] }, bounds);
  writeSpoolEntry(spool, { ...snapshot("refused-a"), turns: [{ role: "user", content: "r" }] }, bounds);
  writeSpoolEntry(spool, { ...snapshot("refused-b"), turns: [{ role: "user", content: "r" }] }, bounds);
  assert.equal(lines().length, 4);
});

test("the refusal stamp is BOUNDED and evicts oldest first", () => {
  // Bounded on purpose: an unbounded map would just be the append-only file it
  // replaced. Oldest-written pair evicted first, so the only failure an eviction
  // can produce is a RE-record of a refusal that is still happening — never a
  // silent drop. The ledger is the record of truth and is not truncated.
  //
  // MUTATION THAT REDS THIS: write the history unbounded → the stamp file holds
  // MAX+3 entries; keep the OLDEST instead of the newest → the freshly-refused
  // session is forgotten and repeats.
  const spool = tmpSpool();
  const bounds = { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, bounds);
  assert.ok(CAPTURE_REFUSAL_STAMP_MAX >= 2, "a one-entry window is the single slot replaced");

  const sessions = Array.from(
    { length: CAPTURE_REFUSAL_STAMP_MAX + 3 },
    (_, i) => `s${i}`,
  );
  for (const session of sessions) {
    writeSpoolEntry(spool, { ...snapshot(session), turns: [{ role: "user", content: "r" }] }, bounds);
  }

  const stamps = JSON.parse(readFileSync(join(spool, CAPTURE_REFUSAL_STAMP_FILE), "utf8"))
    .refusals as { session_id?: string }[];
  assert.equal(stamps.length, CAPTURE_REFUSAL_STAMP_MAX, "bounded window");
  assert.deepEqual(
    stamps.map((s) => s.session_id),
    sessions.slice(-CAPTURE_REFUSAL_STAMP_MAX),
    "oldest-written evicted first; the newest refusals are remembered",
  );
  const lines = readDiscards(spool).filter((d) => d.reason === "spool_saturated");
  assert.equal(lines.length, sessions.length, "the ledger is not truncated by the window");
});

test("a refusal inside ONE coarse filesystem tick is still recorded", () => {
  // The stamp is `<name-digest>:<mtime>` because an mtime ALONE is not enough:
  // directory timestamps are coarse (tmpfs ticks at ~4 ms), so a removal and a
  // re-admission inside one tick look like the same state and the genuinely NEW
  // refusal is dropped from the ledger — the one surface a refusal has. This pins
  // the mtime to a fixed value on both sides, so ONLY the name digest can tell the
  // two states apart — deterministic, no dependence on the filesystem's clock.
  //
  // MUTATION THAT REDS THIS: return `statSync(entriesDir).mtimeMs` (mtime only,
  // the pre-fix shape) → the second refusal is suppressed and stays at 1 line.
  const spool = tmpSpool();
  const entriesPath = join(spool, "entries");
  const bounds = { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, bounds);

  const clock = new Date(1_700_000_000_000);
  utimesSync(entriesPath, clock, clock);
  writeSpoolEntry(spool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, bounds);
  const lines = () => readDiscards(spool).filter((d) => d.reason === "spool_saturated");
  assert.equal(lines().length, 1);

  // A DIFFERENT entry set, with `entries/`'s mtime pinned to the SAME tick.
  unlinkSync(join(entriesPath, `${entryKey("held")}.meta.json`));
  unlinkSync(join(entriesPath, `${entryKey("held")}.turns.jsonl`));
  writeSpoolEntry(spool, { ...snapshot("held-2"), turns: [{ role: "user", content: "h" }] }, bounds);
  utimesSync(entriesPath, clock, clock);
  writeSpoolEntry(spool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, bounds);
  assert.equal(lines().length, 2, "a changed entry set is a new observation, not a repeat");
});

test("the refusal stamp is READ CROSS-LEG (same file, same string key)", () => {
  // The two legs share ONE spool directory and ONE ledger, so a stamp written by
  // either leg must suppress a repeat the other observes for the same session (the
  // store-sync backstop re-offers `~/.pi/agent/sessions/**` after the hook leg).
  // That needs the SAME key on both: this leg used to store a NUMBER where Python
  // stores `<name-digest>:<mtime_ns>`, so neither leg could ever suppress the
  // other's repeat.
  //
  // MUTATION THAT REDS THIS: store/compare `entries_stamp` as a number → the
  // string-keyed record is not matched, and a fresh line is appended.
  const spool = tmpSpool();
  const entriesPath = join(spool, "entries");
  const bounds = { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, bounds);
  writeSpoolEntry(spool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, bounds);

  // The stamp the OTHER leg would write: the map shape, with the key string this
  // leg must be able to produce and compare. Assert the exact format so the two
  // legs cannot drift apart again.
  const names = readdirSync(entriesPath).filter((n) => n.endsWith(".meta.json")).sort();
  const digest = createHash("sha256").update(names.join("\n"), "utf8").digest("hex").slice(0, 16);
  const { mtimeNs } = statSync(entriesPath, { bigint: true });
  const expected = `${digest}:${mtimeNs}`;
  const written = JSON.parse(readFileSync(join(spool, CAPTURE_REFUSAL_STAMP_FILE), "utf8"))
    .refusals[0];
  assert.equal(written.entries_stamp, expected, "the cross-leg key string");
  assert.equal(typeof written.entries_stamp, "string");

  const prior = { session_id: "refused", reason: "spool_saturated", at: "the-other-leg" };
  writeFileSync(
    join(spool, CAPTURE_REFUSAL_STAMP_FILE),
    `${JSON.stringify({
      refusals: [{
        session_id: "refused",
        reason: "spool_saturated",
        entries_stamp: expected,
        record: prior,
      }],
    })}\n`,
  );
  const refused = writeSpoolEntry(
    spool,
    { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] },
    bounds,
  );
  assert.equal(refused.written, false);
  assert.equal(
    readDiscards(spool).filter((d) => d.reason === "spool_saturated").length,
    1,
    "the other leg's stamp suppresses this leg's repeat — no duplicate line",
  );
  assert.deepEqual(refused.discards.at(-1), prior, "the suppressed repeat returns the prior line");
});

test("the ONE health scan answers both questions the same way", async () => {
  // The Pi leg's health line used to answer "how many are pending?" and "is it
  // SATURATED?" with two separate full walks of `entries/`, parsing every meta
  // twice at the population the cap raise took 1000 → 20 000. It is one walk now
  // (`healthScan`), and the arithmetic that decides SATURATED lives in one place
  // (`saturatedForMetas`) so the write path and the health line cannot drift.
  //
  // This pin is the equivalence proof, over a spool holding one of EVERY shape
  // the two walks treat differently: a plain undelivered entry, a FILED entry, a
  // TERMINAL entry, and a corrupt meta (which counts as PENDING but is excluded
  // from the saturation metas).
  //
  // MUTATION THAT REDS THIS: drop the `onDisk - metas.length` term → the two
  // unreadable metas stop counting as pending and the box reads healthier than
  // it is. Mirrors the Python leg's
  // `test_the_ONE_health_scan_answers_both_questions_the_same_way`.
  const spool = tmpSpool();
  const roomy = { maxEntries: 1000, maxTotalBytes: 1_000_000, maxEntryBytes: 100_000 };
  writeSpoolEntry(spool, { ...snapshot("delivered"), turns: [{ role: "user", content: "d" }] }, roomy);
  const filed = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl: recordingServer().fetchImpl,
    now: 1000,
  });
  assert.equal(filed.filed, 1, "the premise: one entry is on the wire");
  writeSpoolEntry(spool, { ...snapshot("undelivered"), turns: [{ role: "user", content: "u" }] }, roomy);
  writeSpoolEntry(spool, { ...snapshot("terminal"), turns: [{ role: "user", content: "t" }] }, roomy);
  const meta = readSpoolEntry(spool, "terminal");
  assert.ok(meta);
  meta.terminal_failure = { reason: "http_rejected", detail: "422", at: "now" };
  writeFileSync(join(spool, "entries", `${entryKey("terminal")}.meta.json`), JSON.stringify(meta));
  writeFileSync(join(spool, "entries", `${entryKey("corrupt")}.meta.json`), "{not json");
  writeFileSync(join(spool, "entries", "nometa.meta.json"), JSON.stringify({ version: 1 }));

  assert.equal(
    countPendingEntries(spool),
    3,
    "the premise: `undelivered` plus the two metas neither walk can read — not " +
      "`delivered` or `terminal`, which a drain skips",
  );
  // The health line reports exactly that pending count...
  assert.equal(captureHealthLine(spool, { apiKey: "tt_x", bounds: roomy }).queued, 3);
  // ...and its own verdict must equal the public predicate's, on every ceiling
  // shape: count-bound, byte-bound, and roomy.
  for (const bounds of [
    roomy,
    { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 100_000 },
    { maxEntries: 1000, maxTotalBytes: 1, maxEntryBytes: 100_000 },
  ]) {
    assert.equal(
      captureHealthLine(spool, { apiKey: "tt_x", bounds }).state === "saturated",
      spoolSaturated(spool, bounds),
      `the health line and the public predicate must agree: ${JSON.stringify(bounds)}`,
    );
  }
});

test("the fast admission answer CANNOT outlive its condition", () => {
  // The stamp short-circuit is a CACHED VERDICT, and a cached verdict that cannot
  // be invalidated is the exact defect this PR exists to remove (a refusal that
  // outlives the condition prune is entitled to clear). Two ways it could go
  // stale, both pinned here:
  //
  //  - the spool CHANGES — a reaping frees room, so the next write must be ADMITTED;
  //  - the write SHRINKS below what was refused — saturation is monotone in the
  //    projection, so a smaller one is re-derived rather than guessed.
  //
  // MUTATION THAT REDS THIS: return the stamped verdict without comparing the
  // `entries_stamp` / `projected_bytes` → the freed (or smaller) write is refused
  // forever. Twin of the Python test of the same name.

  // --- (a) the state moves: a reaping makes room for the SAME session again.
  const countSpool = tmpSpool();
  const countBounds = { maxEntries: 1, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(countSpool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, countBounds);
  assert.equal(
    writeSpoolEntry(countSpool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, countBounds)
      .written,
    false,
  );

  unlinkSync(join(countSpool, "entries", `${entryKey("held")}.meta.json`));
  unlinkSync(join(countSpool, "entries", `${entryKey("held")}.turns.jsonl`));
  const afterReap = writeSpoolEntry(
    countSpool,
    { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] },
    countBounds,
  );
  assert.equal(afterReap.written, true, "the condition the refusal was measured against is gone");

  // --- (b) the projection shrinks. A 9 KB NEW session is refused on the BYTE
  // ceiling (nothing filed, nothing evictable); the next turn of a COMPACTED
  // transcript is 100 bytes and fits with room to spare.
  const shrinkSpool = tmpSpool();
  const byteBounds = { maxEntries: 100, maxTotalBytes: 6_000, maxEntryBytes: 100_000 };
  writeSpoolEntry(shrinkSpool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, byteBounds);
  const big = writeSpoolEntry(
    shrinkSpool,
    { ...snapshot("grew"), turns: [{ role: "user", content: "x".repeat(9000) }] },
    byteBounds,
  );
  assert.equal(big.written, false);
  assert.equal(big.discards[big.discards.length - 1].reason, "spool_saturated");
  const small = writeSpoolEntry(
    shrinkSpool,
    { ...snapshot("grew"), turns: [{ role: "user", content: "x".repeat(100) }] },
    byteBounds,
  );
  assert.equal(
    small.written,
    true,
    "a projection SMALLER than the refused one says nothing about this write",
  );
});

test("the fast admission answer honours the CEILINGS it was measured against", () => {
  // A stamp is a verdict about ONE set of ceilings. Reusing it under a larger
  // `bounds` would refuse a write that now has room — a refusal invented by the
  // optimisation rather than by the spool. It also records its inputs as ONE
  // string (`<maxEntries>:<maxTotalBytes>`), the same bytes the Python leg's
  // `_bounds_stamp` writes, because the two legs share one stamp file.
  //
  // MUTATION THAT REDS THIS: drop the `bounds` term from the stamp comparison →
  // the loose-bounds write is refused from the tight-bounds stamp.
  const spool = tmpSpool();
  const tight = { maxEntries: 1, maxTotalBytes: 10_000_000, maxEntryBytes: 10_000 };
  const loose = { maxEntries: 5, maxTotalBytes: 10_000_000, maxEntryBytes: 10_000 };
  writeSpoolEntry(spool, { ...snapshot("held"), turns: [{ role: "user", content: "h" }] }, tight);
  assert.equal(
    writeSpoolEntry(spool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, tight)
      .written,
    false,
  );
  assert.equal(
    writeSpoolEntry(spool, { ...snapshot("refused"), turns: [{ role: "user", content: "r" }] }, loose)
      .written,
    true,
    "the refusal was measured against maxEntries=1; this spool admits it at maxEntries=5",
  );

  const stamps = JSON.parse(
    readFileSync(join(spool, CAPTURE_REFUSAL_STAMP_FILE), "utf8"),
  ).refusals as Array<Record<string, unknown>>;
  const refusedStamp = stamps.find((s) => s.reason === "spool_saturated")!;
  assert.equal(refusedStamp.bounds, "1:10000000", JSON.stringify(refusedStamp));
  assert.equal(typeof refusedStamp.projected_bytes, "number", JSON.stringify(refusedStamp));
  assert.equal(refusedStamp.replaces_session_id, null, JSON.stringify(refusedStamp));
});

test("the cheap admission listing is an UPPER bound, and refuses to bound a symlink", () => {
  // The directory listing is an UPPER bound on the spool's real size, and the one
  // direction that could hurt is the other one: an UNDER-count would admit a
  // write the real predicate refuses. A symlinked entry is exactly that trap —
  // `spoolEntryBytes` follows the link and counts what `pruneSpool` would free,
  // while the link's OWN size is the length of a path.
  //
  // MUTATION THAT REDS THIS: sum `lstat` sizes without rejecting a non-regular
  // dirent → the cheap answer says `fits`, the guard admits, and the spool
  // settles over its ceiling.
  const spool = tmpSpool();
  assert.equal(cheapSpoolScan(spool), undefined, "a spool with no entries/ at all");

  const entriesPath = join(spool, "entries");
  mkdirSync(entriesPath, { recursive: true });
  const target = join(spool, "outside.jsonl");
  writeFileSync(target, "x".repeat(50_000));
  const key = entryKey("linked");
  symlinkSync(target, join(entriesPath, `${key}.turns.jsonl`));
  writeFileSync(
    join(entriesPath, `${key}.meta.json`),
    JSON.stringify({
      version: 1,
      session_id: "linked",
      capture_key: "k",
      attempts: 0,
      next_attempt_at_ms: 0,
    }),
  );

  assert.ok(spoolEntryBytes(spool, "linked") >= 50_000, "what prune counts is the link target");
  assert.equal(
    cheapSpoolScan(spool),
    undefined,
    "a non-regular dirent is not a shape this listing can bound",
  );

  const bounds = { maxEntries: 100, maxTotalBytes: 20_000, maxEntryBytes: 100_000 };
  const refused = writeSpoolEntry(
    spool,
    { ...snapshot("new"), turns: [{ role: "user", content: "n" }] },
    bounds,
  );
  assert.equal(refused.written, false, "the real predicate still sees the 50 KB behind the link");
  assert.equal(refused.discards[refused.discards.length - 1].reason, "spool_saturated");

  // …and on a spool it CAN bound, the listing really is an upper bound on the
  // arithmetic the verdict uses (never a lower one).
  const healthy = tmpSpool();
  for (const sid of ["a", "b"]) {
    writeSpoolEntry(healthy, { ...snapshot(sid), turns: [{ role: "user", content: sid }] }, bounds);
  }
  const listing = cheapSpoolScan(healthy)!;
  const { metas } = listSpoolEntries(healthy, { repair: false });
  const realBytes = metas.reduce((sum, m) => sum + spoolEntryBytes(healthy, m.session_id), 0);
  assert.ok(listing.names >= metas.length, `${listing.names} names vs ${metas.length} metas`);
  assert.ok(listing.total >= realBytes, `${listing.total} bytes vs ${realBytes} real`);
  assert.equal(admissionSaturated(healthy, bounds, { projectedBytes: 40, sessionId: "c" }), false);
});

test("the health line NAMES saturation", () => {
  // `spoolSaturated`'s own docstring calls the state "first-class, reported", but
  // none of the five health states could say it: a REFUSING box printed
  // `DRAINING (n queued)`, byte-identical to a healthy working backlog.
  //
  // MUTATION THAT REDS THIS: drop the SATURATED branch → `draining`.
  const spool = tmpSpool();
  const bounds = { maxEntries: 2, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  for (const sid of ["h1", "h2"]) {
    writeSpoolEntry(spool, { ...snapshot(sid), turns: [{ role: "user", content: sid }] }, bounds);
  }
  writeSpoolEntry(spool, { ...snapshot("h3"), turns: [{ role: "user", content: "h3" }] }, bounds);

  const full = captureHealthLine(spool, { apiKey: "tt_x", bounds });
  assert.equal(full.state, "saturated");
  assert.equal(full.line, "capture: SATURATED (2 queued, refusing new captures)");
  assert.equal(full.queued, 2);

  // A KEYLESS box is the one that saturates; the cause is kept, not replaced.
  const keyless = captureHealthLine(spool, { apiKey: "", bounds });
  assert.equal(keyless.state, "saturated");
  assert.equal(
    keyless.line,
    "capture: SATURATED (no TORTOISE_API_KEY, 2 queued, refusing new captures)",
  );

  // Under a roomier ceiling the SAME spool is merely draining: the state is the
  // CEILING's, not the backlog's.
  const roomy = captureHealthLine(spool, { apiKey: "tt_x" });
  assert.equal(roomy.state, "draining");
  assert.equal(roomy.line, "capture: DRAINING (2 queued)");
});

test("the health line is not OK while TERMINAL entries refuse everything", () => {
  // The silent-failure case, exactly as the reviewer reproduced it: terminal
  // entries are never retried AND never counted, so when they fill the ceiling
  // the box refuses every new capture while printing `capture: OK (0 queued)` —
  // byte-identical to a healthy box.
  //
  // MUTATION THAT REDS THIS: drop the SATURATED branch (or count only pending) →
  // the line reads `capture: OK (0 queued)`.
  const spool = tmpSpool();
  const bounds = { maxEntries: 2, maxTotalBytes: 1_000_000, maxEntryBytes: 10_000 };
  for (const sid of ["t1", "t2"]) {
    writeSpoolEntry(spool, { ...snapshot(sid), turns: [{ role: "user", content: sid }] }, bounds);
    const path = join(spool, "entries", `${entryKey(sid)}.meta.json`);
    const meta = JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>;
    meta.terminal_failure = { reason: "http_rejected", detail: "422", at: "now" };
    writeFileSync(path, JSON.stringify(meta));
  }

  const refused = writeSpoolEntry(
    spool,
    { ...snapshot("t3"), turns: [{ role: "user", content: "t3" }] },
    bounds,
  );
  assert.equal(refused.written, false, "the ceiling is full of terminal entries");
  assert.equal(countPendingEntries(spool), 0, "and none of them is pending");

  const line = captureHealthLine(spool, { apiKey: "tt_x", bounds });
  assert.equal(line.state, "saturated", "a box refusing every capture is not healthy");
  assert.equal(line.line, "capture: SATURATED (0 queued, refusing new captures)");
});

test("the FILED class is reaped BEFORE a quarantined orphan", async () => {
  // #6388 ranking, completed: a FILED entry's content is already on the wire, so
  // reclaiming it is a CERTAIN zero-cost choice; an orphan's delivered-ness is
  // unknowable (`quarantineLog` removed the corrupt meta, the only copy of
  // `filed_key`). The orphan pass therefore runs AFTER the filed pass — and this
  // test builds the one shape that can tell the two orders apart: a ceiling that
  // ONE eviction satisfies. Mirrors the Python leg's
  // `test_the_filed_class_is_reaped_BEFORE_a_quarantined_orphan`.
  //
  // MUTATION THAT REDS THIS: move the orphan pass above the filed pass → the
  // orphan is reaped and the filed entry survives.
  const spool = tmpSpool();
  const roomy = { maxEntries: 1000, maxTotalBytes: 1 << 30, maxEntryBytes: 1 << 20 };
  writeSpoolEntry(spool, snapshot("delivered"), roomy);
  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  const filed = readSpoolEntry(spool, "delivered");
  assert.ok(filed?.filed_key, "the premise: it is on the wire");
  const filedBytes = spoolEntryBytes(spool, "delivered");

  const log = join(spool, "entries", `${entryKey("quarantined")}.turns.jsonl`);
  writeFileSync(log, "z".repeat(4096));
  const orphan = `${log}.orphan`;
  renameSync(log, orphan);

  // Exactly one eviction is needed to get under the ceiling, and EITHER class
  // could supply it.
  const tight = { maxEntries: 1000, maxTotalBytes: 4096 + filedBytes - 1, maxEntryBytes: 1 << 20 };
  const reaped = pruneSpool(spool, null, tight);

  assert.equal(
    readSpoolEntry(spool, "delivered"),
    undefined,
    "the CERTAIN zero-cost reclaim goes first",
  );
  assert.ok(existsSync(orphan), "the unknowable one is spared while a filed entry remains");
  assert.deepEqual(
    reaped.map((d) => d.reason),
    ["spool_total_bytes_exceeded"],
  );
});

// ── (4) Endpoint unreachable → retry with backoff, never a loss ────────────

test("a network failure defers the entry (retry with backoff), it is never lost", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-net"));
  const networkDown = async () => {
    throw new Error("ECONNREFUSED");
  };

  // MUTATION THAT REDS THIS: on a transient failure, delete the entry (or mark
  // it filed) instead of deferring → `readSpoolEntry` is gone and the later
  // flush files nothing.
  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: networkDown as never, now: 1_000 });
  assert.equal(first.deferred, 1);
  assert.equal(first.filed, 0);
  assert.equal(first.discarded.length, 0);

  const meta = readSpoolEntry(spool, "sess-net");
  assert.ok(meta, "the entry survives a network failure");
  assert.equal(meta.attempts, 1);
  assert.equal(meta.next_attempt_at_ms, 1_000 + backoffDelay(1));
  assert.deepEqual(readSpoolTurns(spool, "sess-net"), SPOOL_TURNS, "the turns survive verbatim");

  // Inside the backoff window: skipped, NOT attempted (and NOT lost).
  const { fetchImpl: inWindowFetch, calls: inWindowCalls } = statusFetch(200);
  const insideWindow = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl: inWindowFetch,
    now: 1_000 + backoffDelay(1) - 1,
  });
  assert.equal(insideWindow.attempted, 0);
  assert.equal(insideWindow.skipped, 1);
  assert.equal(inWindowCalls.length, 0, "no POST inside the backoff window");

  // Next opportunity, after the window: the retry succeeds.
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const retry = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl,
    now: 1_000 + backoffDelay(1),
  });
  assert.equal(retry.filed, 1);
  assert.equal(calls.length, 1);
});

test("backoff grows exponentially and is capped", () => {
  // MUTATION THAT REDS THIS: return a constant (no growth) or drop the cap →
  // either the retry storm or an unbounded wait.
  assert.ok(backoffDelay(2) > backoffDelay(1));
  assert.ok(backoffDelay(3) > backoffDelay(2));
  assert.ok(backoffDelay(100) <= 6 * 60 * 60 * 1000);
});

// ── (5) Permanent 4xx → discard WITH a reason, never retried ───────────────

test("a permanent 4xx is recorded terminal and KEEPS the transcript (never unlinked)", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-400"));
  const { fetchImpl, calls } = statusFetch(400, "bad payload");

  // MUTATION THAT REDS THIS: route a permanent verdict to `discardEntry`
  // (record + UNLINK) → `readSpoolEntry` is undefined and the only copy is
  // GONE. `classifyFailure`'s verdict is deliberately unchanged (#7708).
  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1_000 });
  assert.equal(first.discarded.length, 1);
  assert.equal(first.discarded[0].reason, DISCARD_HTTP_REJECTED);
  const meta = readSpoolEntry(spool, "sess-400");
  assert.ok(meta, "a permanent refusal must NOT unlink the transcript");
  assert.ok(meta.terminal_failure, "the entry must be marked terminal");
  assert.deepEqual(readSpoolTurns(spool, "sess-400"), SPOOL_TURNS,
    "the turn log must survive verbatim");
  assert.equal(readDiscards(spool).length, 1, "the refusal is observable on disk");

  // A later opportunity must NOT retry what was permanently rejected.
  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 10 ** 12 });
  assert.equal(second.attempted, 0);
  assert.equal(second.terminal, 1, "a terminal entry must be counted, not silently skipped");
  assert.equal(calls.length, 1, "exactly one POST, never a retry loop");
  // ...and a byte-IDENTICAL re-snapshot must not resurrect the retry: the dedup
  // early-return does not rebuild the meta, so the marker survives.
  writeSpoolEntry(spool, snapshot("sess-400"));
  assert.ok(readSpoolEntry(spool, "sess-400")?.terminal_failure,
    "a byte-identical re-snapshot cleared the terminal marker");
  const third = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 10 ** 13 });
  assert.equal(third.attempted, 0);
  assert.equal(calls.length, 1);
});

test("#7708: a 422 does not unlink the only copy of the transcript", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-422"));
  const { fetchImpl, calls } = statusFetch(422, 'invalid capture_lane "bogus"');
  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1_000 });
  assert.equal(first.discarded.length, 1);
  assert.equal(first.discarded[0].reason, DISCARD_HTTP_REJECTED);
  assert.ok(readSpoolEntry(spool, "sess-422"), "a 422 UNLINKED the transcript");
  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 10 ** 12 });
  assert.equal(second.terminal, 1);
  assert.equal(calls.length, 1, "a terminal entry was re-POSTed");
});

test("a 403 policy refusal defers and KEEPS the entry (#5051, #4895)", async () => {
  // A suspended org answers 403. It is a refusal of the CALLER, not of the
  // bytes: the same turns land once the org is reinstated or the key rotated,
  // so the entry must be KEPT and retried — not quarantined behind a marker
  // nothing on this path reaches.
  //
  // MUTATION THAT REDS THIS: make `captureOutcome(403)` answer `permanent`
  // again → the entry is quarantined and the only copy of the session is
  // stranded. (Routing the drain on `classifyFailure(...) === "permanent"`
  // would NOT red this: the 2-class projection answers `"policy"` for 403, so
  // the two expressions are extensionally equal by construction.)
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-403"));
  const { fetchImpl } = statusFetch(403, '{"detail":"Organization is suspended"}');

  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1_000 });
  assert.equal(first.discarded.length, 0, "a policy refusal must never terminalise");
  assert.equal(first.deferred, 1, "a policy refusal is a deferral");
  const meta = readSpoolEntry(spool, "sess-403");
  assert.ok(meta, "the only copy of the session was lost");
  assert.equal(meta.terminal_failure, undefined, "a 403 marked the entry terminal");

  // ...and it re-files once the caller fixes the thing the server named.
  const ok = statusFetch(200);
  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: ok.fetchImpl, now: 10 ** 12 });
  assert.equal(second.filed, 1, "the kept capture must file once the org is reinstated");
  // Assert on the SECOND fetch's calls, not the 403 one: `calls` from the first
  // leg cannot vary under any mutation of this fix (a deferral already implies
  // it), so pinning it here would be dead weight. One POST on the re-file is
  // the load-bearing half — a kept entry that silently never re-files is the
  // same loss, one drain later.
  assert.equal(ok.calls.length, 1, "the kept capture was not actually re-POSTed");
});

test("#8531: a non-object terminal_failure marker does not strand the entry", async () => {
  // The marker is read by SHAPE, not truthiness: a hand-edited / foreign /
  // corrupt meta can carry `1`, `true`, `"yes"` or `[]`. Read by truthiness
  // alone such an entry is counted terminal on EVERY flush — never retried,
  // silent except in `summary.terminal` (#8531 review).
  //
  // MUTATION THAT REDS THIS: restore `if (meta.terminal_failure)` → terminal=1,
  // zero calls, the capture stranded.
  const spool = tmpSpool();
  const sid = "junk-marker";
  writeSpoolEntry(spool, snapshot(sid));
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const meta = JSON.parse(readFileSync(metaPath, "utf8")) as Record<string, unknown>;
  meta.terminal_failure = 1;
  writeFileSync(metaPath, JSON.stringify(meta));

  const { fetchImpl, calls } = statusFetch(200);
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1_000 });
  assert.equal(summary.terminal, 0, "a junk marker must not read as terminal");
  assert.equal(summary.attempted, 1);
  assert.equal(calls.length, 1, "the entry must be retried, not stranded");
});

test("a quota-refused 402 defers the capture instead of destroying it (#4714)", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-402"));
  // The hosted quota gate refuses a capture whose ESTIMATED point cost would
  // cross the org cap; that estimate comes from the INCOMING capture, so the
  // same capture succeeds once a node is freed.
  //
  // MUTATIONS THAT RED THIS:
  //   * drop 402 from the transient set → discarded, entry unlinked, capture GONE;
  //   * unlink the meta/log but still count it deferred → readSpoolEntry undefined.
  const quota = statusFetch(
    402,
    "Team points limit reached: 24956 in use + 48 estimated for this capture exceeds 25000. Upgrade your plan.",
  );
  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: quota.fetchImpl, now: 1_000 });
  assert.equal(first.deferred, 1, "a quota refusal must be retried, not dropped");
  assert.equal(first.discarded.length, 0, "a quota refusal must never discard");
  assert.ok(readSpoolEntry(spool, "sess-402"), "the spool's only copy of the session was destroyed");

  // And it is genuinely retryable: once the quota allows it, the SAME entry
  // files without a re-capture. The spool is shared with the Python leg
  // (~/.tortoise/capture-spool), which classifies 402 retryable too — the two
  // classifiers are a parity contract, not two independent policies.
  const ok = statusFetch(200);
  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: ok.fetchImpl, now: 10 ** 12 });
  assert.equal(second.filed, 1, "the deferred capture must file once the quota clears");
});

test("a new turn does not re-arm the retry window (#4714 review)", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-grow", SPOOL_TURNS.slice(0, 1)));
  // The backoff belongs to the ENTRY, not to one snapshot. `writeSpoolEntry`
  // used to hard-code attempts=0 / next_attempt_at_ms=0, so a growing session
  // re-armed its own window every turn and a deferred 402 was re-POSTed at turn
  // cadence. The spool is shared with the Python leg, so any other session's
  // drain fires it too.
  //
  // MUTATION THAT REDS THIS: reset attempts/next_attempt_at_ms in
  // `writeSpoolEntry` → the window collapses and the entry is POSTed again
  // 1 ms later.
  const refused = statusFetch(402, "quota");
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: refused.fetchImpl, now: 1_000 });
  const armed = readSpoolEntry(spool, "sess-grow");
  assert.equal(armed?.attempts, 1);
  assert.ok(
    (armed?.next_attempt_at_ms ?? 0) > 1_000,
    "the refusal must arm a backoff window",
  );

  // ONE new turn — the entry grows, and the window must survive it.
  writeSpoolEntry(spool, snapshot("sess-grow", [...SPOOL_TURNS, SPOOL_TURNS[0]]));
  const grown = readSpoolEntry(spool, "sess-grow");
  assert.equal(grown?.attempts, 1, "a new turn reset the attempt counter");
  assert.equal(
    grown?.next_attempt_at_ms,
    armed?.next_attempt_at_ms,
    "a new turn re-armed the backoff",
  );

  // A drain 1 ms later must SKIP it, not re-POST.
  const again = statusFetch(402, "quota");
  const summary = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl: again.fetchImpl,
    now: 1_001,
  });
  assert.equal(summary.attempted, 0, "an entry inside its backoff window was re-POSTed");
  assert.equal(summary.skipped, 1);
  assert.equal(again.calls.length, 0);
});

test("a non-finite backoff can never make an entry un-fileable (#4714 review)", async () => {
  // The backoff is CARRIED across turns now, so a stored Infinity would be
  // preserved on every write and the entry would be skipped forever while every
  // surface reports "will retry". And `backoffDelay` computes 2 ** (n - 1), so
  // an absurd attempt count must saturate rather than attempt a huge exponent.
  //
  // MUTATION THAT REDS THIS: return the raw value from clampWindow /
  // clampAttempts instead of clamping.
  assert.equal(clampWindow(Number.POSITIVE_INFINITY), 0);
  assert.equal(clampWindow(Number.NaN), 0);
  assert.equal(clampWindow(-5), 0);
  assert.equal(clampWindow(1_700_000_030_000), 1_700_000_030_000);
  assert.equal(clampAttempts(Number.POSITIVE_INFINITY), 0);
  assert.equal(clampAttempts(1e9), MAX_ATTEMPTS);
  assert.ok(Number.isFinite(backoffDelay(Number.POSITIVE_INFINITY)));
  assert.equal(backoffDelay(1e9), RETRY_MAX_MS);

  // End to end: a corrupt on-disk window must not stop the entry being POSTed.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-inf"));
  const metaPath = join(
    spool,
    "entries",
    `${entryKey("sess-inf")}.meta.json`,
  );
  const corrupt = JSON.parse(readFileSync(metaPath, "utf-8"));
  corrupt.next_attempt_at_ms = null;   // JSON has no Infinity — this is the shape
  corrupt.attempts = "lots";
  writeFileSync(metaPath, `${JSON.stringify(corrupt, null, 2)}\n`);

  const ok = statusFetch(200);
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: ok.fetchImpl, now: 1_000 });
  assert.equal(summary.attempted, 1, "a corrupt backoff made the entry un-fileable");
  assert.equal(summary.filed, 1);
});

test("a deferred-only flush is counted, not silent (#4714 review)", async () => {
  // Moving 402 from "discard" to "defer" removed the flush's only signal for a
  // quota-blocked spool: a window-held entry is neither attempted nor
  // discarded, so `reportFlush` logged NOTHING while captures sat unfiled.
  // `heldByBackoff` is that missing signal.
  //
  // MUTATION THAT REDS THIS: drop the `heldByBackoff` increment.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-wait"));
  const first = statusFetch(402, "quota");
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: first.fetchImpl, now: 1_000 });

  const again = statusFetch(402, "quota");
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: again.fetchImpl, now: 1_001 });
  assert.equal(summary.attempted, 0);
  assert.equal(summary.skipped, 1);
  assert.equal(summary.heldByBackoff, 1, "a window-held entry is invisible to the flush");
  assert.equal(again.calls.length, 0);
});

test("an absurd finite window is treated as corrupt, not honoured (#4714 review)", () => {
  // A legitimate window is at most `written_at + RETRY_MAX_MS`; anything
  // further out is corrupt, and because the write path CARRIES it, honouring it
  // would strand the entry on every turn.
  //
  // MUTATION THAT REDS THIS: return the raw value from `carriedWindow`.
  assert.equal(carriedWindow(9.9e15), 0);
  assert.equal(carriedWindow(31_000), 31_000);
  assert.equal(carriedWindow(Number.POSITIVE_INFINITY), 0);
});

test("a failure racing a successful filing does not re-arm the window (#4714 cycle-7 review)", async () => {
  // The failure write-back re-reads the meta but never checked whether the
  // content it failed to POST had since been FILED by a concurrent flush of the
  // same capture_key. Re-arming the backoff there attaches a window to content
  // that was never refused — and since writeSpoolEntry now CARRIES the window,
  // the next turn's NEW content inherits it and waits up to RETRY_MAX_MS with no
  // attempt behind it.
  //
  // MUTATION THAT REDS THIS: drop the filed_key guard in the write-back.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-race"));
  const metaPath = join(spool, "entries", `${entryKey("sess-race")}.meta.json`);

  const fetchImpl = async () => {
    // Simulate a CONCURRENT flush completing a 2xx while our POST is in flight.
    const onDisk = readSpoolEntry(spool, "sess-race")!;
    onDisk.filed_key = onDisk.capture_key;
    onDisk.attempts = 0;
    onDisk.next_attempt_at_ms = 0;
    writeFileSync(metaPath, `${JSON.stringify(onDisk, null, 2)}\n`);
    return { ok: false, status: 402, json: async () => ({ detail: "quota" }) };
  };

  const summary = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl: fetchImpl as never,
    now: 1_000,
  });
  assert.equal(summary.attempted, 1);
  assert.equal(summary.skipped, 1, "a failure for superseded content is not a retry");
  assert.equal(summary.deferred, 0);

  const after = readSpoolEntry(spool, "sess-race")!;
  assert.equal(after.attempts, 0, "the failure re-armed a window on filed content");
  assert.equal(after.next_attempt_at_ms, 0, "a resurrected window was attached");

  // And the NEXT turn must not inherit a window it never earned.
  writeSpoolEntry(spool, snapshot("sess-race", [...SPOOL_TURNS, SPOOL_TURNS[0]]));
  const grown = readSpoolEntry(spool, "sess-race")!;
  assert.equal(
    grown.next_attempt_at_ms,
    0,
    "new content inherited a backoff window it never earned",
  );
});

test("the server's in-flight 409 is retryable, not a lost write (#3713)", async () => {
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-409"));
  // MUTATION THAT REDS THIS: treat every 409 as permanent → the entry is
  // discarded and #3713's benign in-flight race becomes a lost capture.
  const { fetchImpl } = statusFetch(409, "a capture for this session_id is already in flight — retry shortly");
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1_000 });
  assert.equal(summary.deferred, 1);
  assert.equal(summary.discarded.length, 0);
  assert.ok(readSpoolEntry(spool, "sess-409"), "the entry is kept for the retry");
});

test("every 409 stays retryable — a policy-blocked session is never silently destroyed", () => {
  // A recording-disabled 409 is a REVERSIBLE policy state, and prose-matching
  // the server's in-flight message is fragile (the client ships independently).
  // MUTATION THAT REDS THIS: classify any 409 (or a non-matching 409) as
  // permanent → the capture is discarded and #3713's benign race loses a write.
  assert.equal(classifyFailure(409, "Session recording is disabled for this team."), "retry");
  assert.equal(classifyFailure(409, "already in flight"), "retry");
  assert.equal(classifyFailure(409), "retry");
  assert.equal(classifyFailure(undefined), "retry");
  assert.equal(classifyFailure(503), "retry");
  assert.equal(classifyFailure(429), "retry");
  // 402 is TRANSIENT (#4714, parity with the Python leg's classify_failure).
  // The quota estimate is computed from the INCOMING capture, so the identical
  // capture succeeds once a node is freed — permanent here unlinked the only
  // copy of a real 3-turn session, and both legs share one spool directory.
  assert.equal(
    classifyFailure(402, "Team points limit reached: 24956 in use + 48 estimated for this capture exceeds 25000."),
    "retry",
  );
  assert.equal(classifyFailure(402), "retry");
  // "No status" is TOTAL. JS's `null >= 300` and `null >= 500` are both false,
  // so `null` used to fall through to "permanent" -> discardEntry -> unlink,
  // while the Python leg returned "retry" for the same input. A missing status
  // is a network condition, never a server verdict.
  assert.equal(classifyFailure(null), "retry");
  assert.equal(classifyFailure(Number.NaN), "retry");
  // #5051 ANSWERED the 403 question this used to defer: 401/403/407 are
  // `policy` — a REVERSIBLE credential/entitlement refusal, KEPT and retried
  // once the caller fixes the org state or the key (#4895), never terminalised.
  // Pinned absolutely so a same-direction drift reds here as well as in the
  // Python↔Pi parity test.
  assert.equal(classifyFailure(403), "policy");
  assert.equal(classifyFailure(401), "policy");
  assert.equal(classifyFailure(407), "policy");
  // The 4-class contract the consequence sites read (Python mirror:
  // `capture_receipts.capture_outcome`, asserted equal by the parity test).
  assert.equal(captureOutcome(200), "landed");
  assert.equal(captureOutcome(503), "retryable");
  assert.equal(captureOutcome(504), "retryable");
  assert.equal(captureOutcome(403), "policy");
  assert.equal(captureOutcome(422), "permanent");
  assert.equal(mayKeepEntry(403), true, "a policy refusal must be KEPT");
  assert.equal(mayKeepEntry(422), false, "only a permanent refusal terminalises");
  // A 3xx (a redirect on a stored api_url) must never delete the capture.
  assert.equal(classifyFailure(301), "retry");
  assert.equal(classifyFailure(422), "permanent");
});

// ── (6) Dedup / consolidation — incremental capture must not accumulate ────

test("an unchanged snapshot is not rewritten (no identical-write amplification)", () => {
  const spool = tmpSpool();
  const first = writeSpoolEntry(spool, snapshot("sess-same"));
  assert.equal(first.written, true);
  // MUTATION THAT REDS THIS: delete the `sameContent` short-circuit → the
  // second identical snapshot rewrites the entry (`written: true`).
  const second = writeSpoolEntry(spool, snapshot("sess-same"));
  assert.equal(second.written, false, "identical content must not be rewritten");
});

test("a history rewrite (window shift) never leaves stale turns fused onto the log", () => {
  const spool = tmpSpool();
  const t = (n: number) => ({ role: "user" as const, content: `t${n}` });
  writeSpoolEntry(spool, { ...snapshot("sess-shift"), turns: [t(0), t(1), t(2)] });
  // The stored timeline was REPLACED (e.g. the MAX_TURNS window shifted, or a
  // branch/compaction rewrote history) — not extended.
  writeSpoolEntry(spool, { ...snapshot("sess-shift"), turns: [t(1), t(2), t(3), t(4)] });
  // MUTATION THAT REDS THIS: trust length alone (`turns.length > stored.length`)
  // instead of comparing the stored prefix → [t0,t1,t2,t4] is returned.
  assert.deepEqual(
    readSpoolTurns(spool, "sess-shift").map((x) => x.content),
    ["t1", "t2", "t3", "t4"],
  );
});

test("a growing session appends and reconstructs every turn in order", () => {
  // MUTATION THAT REDS THIS: always rewrite the log from the LATER snapshot
  // only (drop the append/prefix check) → the earlier turns are lost.
  const spool = tmpSpool();
  writeSpoolEntry(spool, { ...snapshot("sess-grow"), turns: [{ role: "user", content: "a" }] });
  writeSpoolEntry(spool, {
    ...snapshot("sess-grow"),
    turns: [
      { role: "user", content: "a" },
      { role: "assistant", content: "b" },
      { role: "user", content: "c" },
    ],
  });
  assert.deepEqual(
    readSpoolTurns(spool, "sess-grow").map((x) => x.content),
    ["a", "b", "c"],
  );
});

// ── (7) The live session is never filed mid-conversation ───────────────────

test("agent_end drains OTHER sessions but never the live one", async () => {
  // MUTATION THAT REDS THIS: drop `excludeSessionId` from the `agent_end`
  // flush → the live session is filed mid-conversation and the server replays
  // it, freezing extraction.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-old"));
  const pi = mockPi();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  // The CURRENT session ("sess-live") is spooled but must not be POSTed — the
  // server replays a succeeded session_id as a no-op, so filing it early would
  // freeze the capture and silently drop every later turn.
  await pi.handlers.agent_end(
    {},
    mockCtx({ entries: PI_ENTRIES, sessionId: "sess-live", sessionFile: "/tmp/sessions/live.jsonl" }),
  );
  await settle();

  const filed = calls.filter((c) => /\/v1\/sessions$/.test(c.url));
  assert.equal(filed.length, 1, "the stale session is drained");
  assert.equal(filed[0].body.session_id, "sess-old");
  assert.ok(readSpoolEntry(spool, "sess-live"), "the live session stays spooled, unfiled");
  assert.equal(readSpoolEntry(spool, "sess-live")?.filed_key, undefined);
});

// ── (8) The final flush still files, and the spool is written first ────────

test("session_shutdown spools BEFORE the network attempt (a cancelled flush loses nothing)", async () => {
  const spool = tmpSpool();
  const pi = mockPi();
  // A capture fetch that never settles — models the ~1.5s hook cancellation /
  // a blackholed endpoint. The snapshot must already be durable.
  const fetchImpl = () => new Promise(() => {});
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  void pi.handlers.session_shutdown(
    { reason: "quit" },
    mockCtx({ entries: PI_ENTRIES, sessionId: "sess-final", sessionFile: "/tmp/sessions/f.jsonl" }),
  );
  // MUTATION THAT REDS THIS: spool AFTER the POST, or not at all on the
  // shutdown path → no entry exists while the POST hangs.
  const spooled = readSpoolEntry(spool, "sess-final");
  assert.ok(spooled, "the final snapshot is durable before the network attempt");
  assert.deepEqual(readSpoolTurns(spool, "sess-final"), SPOOL_TURNS);
});

// ── (9) Review-hardening regressions (#3963 review P0/P1/P2) ──────────────

test("a turn written DURING the POST is not clobbered by the filed marker (CAS)", async () => {
  // The P0: the pre-POST meta was written back after a 2xx, stamping the NEWER
  // turns with the OLD capture key — so the very next flush skipped them
  // forever. A resumed session or a cross-process drain reproduces it.
  //
  // MUTATION THAT REDS THIS: drop the compare-and-swap (write `meta` directly)
  // → `filed_key` is set to the OLD key and `turns_count` on disk reverts to 1;
  // the second flush then skips (attempted === 0) and the new turn is lost.
  const spool = tmpSpool();
  writeSpoolEntry(spool, { ...snapshot("sess-race"), turns: [{ role: "user", content: "a" }] });

  const racingFetch = async (url: string) => {
    if (/\/v1\/sessions$/.test(url)) {
      // A concurrent `turn_end` appends while the POST is in flight.
      writeSpoolEntry(spool, {
        ...snapshot("sess-race"),
        turns: [
          { role: "user", content: "a" },
          { role: "assistant", content: "b" },
        ],
      });
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: racingFetch as never, now: 1 });
  assert.equal(first.filed, 1);
  const after = readSpoolEntry(spool, "sess-race");
  assert.equal(after?.filed_key, undefined, "the newer/on-disk content must stay UNFILED");
  assert.equal(after?.turns_count, 2, "the on-disk entry must still hold the new turn");

  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 2 });
  assert.equal(calls.length, 1, "the grown conversation is posted at the next opportunity");
  assert.deepEqual(calls[0].body.conversation, [
    { role: "user", content: "a" },
    { role: "assistant", content: "b" },
  ]);
});

test("a CAS miss leaves the marker in place for the next pass to decide (#12460)", async () => {
  // The marker describes the content that was ACTUALLY filed, so it lives in the
  // same compare-and-swap as `filed_key`: when a concurrent `turn_end` grows the
  // entry during the POST, the content this body describes is not the content on
  // disk, and the next pass re-posts and decides again. Clearing on the STALE
  // body would resolve a marker over turns the server never saw — and a
  // NULL-outcome session is never re-extracted by a re-POST, so the trace would
  // be gone for good.
  //
  // MUTATION THAT REDS THIS: hoist the stamp/clear ABOVE the CAS (apply it to
  // `meta` or write it unconditionally) — the marker disappears on a filing that
  // was never recorded as filed.
  const spool = tmpSpool();
  const sid = "sess-marker-cas-miss";
  writeSpoolEntry(spool, { ...snapshot(sid), turns: [{ role: "user", content: "a" }] });
  stampUnrecordedMarker(spool, sid);

  const racingFetch = async (url: string) => {
    if (/\/v1\/sessions$/.test(url)) {
      // A concurrent turn lands while the POST is in flight.
      writeSpoolEntry(spool, {
        ...snapshot(sid),
        turns: [
          { role: "user" as const, content: "a" },
          { role: "assistant" as const, content: "b" },
        ],
      });
    }
    return { ok: true, status: 200, json: async () => ({ extracted: 3 }) };
  };

  const first = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: racingFetch as never, now: 1,
  });
  assert.equal(first.filed, 1);
  assert.equal(readSpoolEntry(spool, sid)?.filed_key, undefined, "the grown content stays UNFILED");
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "a CAS miss means this body did not describe the content on disk — the " +
      "marker must survive for the pass that actually files it",
  );
});

test("a 2xx whose BODY cannot be read is still a successful filing (#12460)", async () => {
  // `post()` parses the body inside its OWN try/catch. Without that inner arm the
  // throw unwinds to the OUTER catch, which returns `{ ok: false, detail }` — so a
  // capture the server DID land is reported retryable, the entry defers, and the
  // same content is POSTed again (the #4675 class: a false failure is a
  // duplicate-capture invitation, and a NULL-outcome session is never
  // re-extracted, so the retry buys nothing but a second write).
  //
  // MUTATION THAT REDS THIS: delete the inner `try { parsed = await res.json() }`
  // arm (let the error reach the outer catch) — the summary reports 0 filed.
  const spool = tmpSpool();
  const sid = "sess-body-read-fails";
  writeSpoolEntry(spool, snapshot(sid, [{ role: "user" as const, content: "hi" }]));
  stampUnrecordedMarker(spool, sid);

  const brokenBody = async (url: string) => {
    if (!/\/v1\/sessions$/.test(url)) {
      return { ok: true, status: 200, json: async () => ({}) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => {
        throw new SyntaxError("Unexpected end of JSON input");
      },
    };
  };

  const summary = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl: brokenBody as never, now: 1,
  });

  assert.equal(summary.filed, 1, "the server accepted the capture — it must count as filed");
  assert.equal(summary.deferred, 0, "nothing about this filing failed — it must not defer");
  assert.equal(
    readSpoolEntry(spool, sid)?.filed_key !== undefined,
    true,
    "a filing whose body could not be read is still DURABLE — the stamp must be written",
  );
  assert.equal(
    readSpoolEntry(spool, sid)?.extraction_outcome,
    "unknown",
    "no readable body means no verdict — the marker must not be cleared on it",
  );
});

test("a server-legal maximum session is spooled, not discarded as oversized", () => {
  // The P1: 500 turns × 5000 chars of non-ASCII text is ~10 MB of JSON. A 4 MiB
  // cap silently discarded legal CJK sessions whole.
  //
  // MUTATION THAT REDS THIS: set SPOOL_MAX_ENTRY_BYTES back under ~8 MB.
  const spool = tmpSpool();
  const cjk = "漢".repeat(5000); // 3 UTF-8 bytes per char
  const turns = Array.from({ length: MAX_TURNS }, () => ({
    role: "assistant" as const,
    content: cjk,
  }));
  const res = writeSpoolEntry(spool, { ...snapshot("sess-max"), turns });
  assert.equal(res.written, true, "a legal server-max session must fit the per-entry cap");
  assert.equal(res.discards.length, 0);
});

test("a spool directory that cannot be created is discarded WITH a reason", () => {
  // The spool path's parent is a regular FILE, so `mkdir` fails with ENOTDIR.
  //
  // MUTATION THAT REDS THIS: swallow the mkdir error (no discard) → the capture
  // vanishes with no recorded reason — the one silent loss path left.
  const tmp = mkdtempSync(join(tmpdir(), "tortoise-capture-notdir-"));
  const asFile = join(tmp, "not-a-dir");
  writeFileSync(asFile, "x");
  const res = writeSpoolEntry(asFile, snapshot("sess-nowrite"));
  assert.equal(res.written, false);
  assert.equal(res.discards.length, 1);
  assert.equal(res.discards[0].reason, "spool_write_failed");
});

test("a corrupt meta QUARANTINES its intact turn log (never unlinks)", () => {
  // #7708: the transcript has nothing to do with a corrupt `meta.json` and is
  // the only copy, so deleting it turns a bad meta into permanent data loss.
  // The corrupt meta is removed (the ledger line is its evidence); the turn log
  // is moved aside as `*.orphan` — recoverable, not deleted.
  //
  // MUTATION THAT REDS THIS: unlink the turn log with the meta.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  writeFileSync(join(spool, "entries", "dead.meta.json"), "{not json");
  const turns = '{"role":"user","content":"keep me"}\n';
  writeFileSync(join(spool, "entries", "dead.turns.jsonl"), turns);

  const { metas, discards } = listSpoolEntries(spool);
  assert.equal(metas.length, 0);
  assert.equal(discards.length, 1);
  assert.equal(discards[0].reason, "corrupt_entry");
  assert.equal(existsSync(join(spool, "entries", "dead.turns.jsonl")), false,
    "the turn log must no longer be addressable as the live log");
  assert.equal(readFileSync(join(spool, "entries", "dead.turns.jsonl.orphan"), "utf8"), turns,
    "the intact transcript must be QUARANTINED, not deleted");
  assert.equal(
    readdirSync(join(spool, "entries")).filter((n) => n.includes(".retire.")).length,
    0,
    "the atomic retire probe is unlinked — no `.retire.` litter remains (#14374)",
  );
});

test("a meta with no usable session_id is corrupt, not a crash", () => {
  // MUTATION THAT REDS THIS: accept any parsable JSON → `sessionKey(undefined)`
  // throws / `meta.session_id` is undefined and the drain dies.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  writeFileSync(join(spool, "entries", "shape.meta.json"), JSON.stringify({ hello: "world" }));
  const { metas, discards } = listSpoolEntries(spool);
  assert.equal(metas.length, 0);
  assert.equal(discards[0].reason, "corrupt_entry");
});

// ── #11802: an entry we could not READ is not an entry we may DESTROY ────────
// The two directions are pinned separately on purpose: a change that stops
// destroying unreadable entries but also stops quarantining genuinely corrupt
// ones has not fixed this, it has just moved the loss.

test("an UNREADABLE meta is kept and retried, never quarantined or unlinked (#11802)", () => {
  // The measured defect: a root-owned spool entry met by a user-owned drain
  // raised EACCES at `open`. One `catch` collapsed that with a `JSON.parse`
  // failure, recorded "meta is not valid JSON" about bytes the process never
  // opened, quarantined the transcript and unlinked the meta — so the entry
  // could never be filed, by any verb, ever again.
  //
  // MUTATION THAT REDS THIS: put the read back inside the `try` that parses
  // (`raw = JSON.parse(readFileSync(...))`) so a read refusal falls into the
  // corrupt arm; or drop `retained: true`; or move `continue` below the
  // quarantine/unlink.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const metaPath = join(spool, "entries", `${entryKey("sess-locked")}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey("sess-locked")}.turns.jsonl`);
  const meta = JSON.stringify({ version: 1, session_id: "sess-locked", harness: "pi" });
  writeFileSync(metaPath, meta);
  const turns = '{"role":"user","content":"keep me"}\n';
  writeFileSync(logPath, turns);
  chmodSync(metaPath, 0o000);
  try {
    const { metas, discards } = listSpoolEntries(spool);
    assert.equal(metas.length, 0, "an unreadable meta is not a readable meta");
    assert.equal(discards.length, 1, "a read refusal must still be RECORDED, never silent");
    assert.equal(discards[0].reason, DISCARD_META_UNREADABLE);
    assert.equal(discards[0].retained, true,
      "retained: the entry survives, so this is not a lost capture");
    assert.match(discards[0].detail ?? "", /cannot read/,
      "the detail must name the READ refusal");
    assert.doesNotMatch(discards[0].detail ?? "", /not valid JSON/,
      "the lie #11802 is about: JSON.parse was never reached");

    // NOTHING was destroyed.
    assert.equal(existsSync(metaPath), true, "the meta must NOT be unlinked");
    chmodSync(metaPath, 0o600);
    assert.equal(readFileSync(metaPath, "utf8"), meta, "and must be byte-identical");
    assert.equal(existsSync(logPath), true, "the live turn log must NOT be quarantined");
    assert.equal(existsSync(`${logPath}.orphan`), false);
    assert.equal(readFileSync(logPath, "utf8"), turns);

    // It is RETRYABLE: the very next drain, now able to read, files it.
    const after = listSpoolEntries(spool);
    assert.equal(after.metas.length, 1,
      "once readable the entry is pending again — a read refusal is a delay, not a loss");
    assert.equal(after.metas[0].session_id, "sess-locked");
    assert.equal(after.discards.length, 0);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }

  // The ledger is the durable record, not just the return value.
  const ledger = readDiscards(spool);
  assert.equal(ledger.length, 1);
  assert.equal(ledger[0].reason, DISCARD_META_UNREADABLE);
  assert.equal(ledger[0].retained, true);
});

test("a meta that cannot be OPENED for any reason is the same class — EISDIR too (#11802)", () => {
  // uid-independent companion to the EACCES row above: this proves the arm keys
  // on "the read threw", not on a hard-coded permission errno (a root-owned
  // drain would never see EACCES at all, which is exactly how the original
  // defect stayed invisible).
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries", "adir.meta.json"), { recursive: true });
  const { metas, discards } = listSpoolEntries(spool);
  assert.equal(metas.length, 0);
  assert.equal(discards.length, 1);
  assert.equal(discards[0].reason, DISCARD_META_UNREADABLE);
  assert.equal(discards[0].retained, true);
  assert.equal(existsSync(join(spool, "entries", "adir.meta.json")), true,
    "a read failure must never remove the entry");
});

test("a repeatedly unreadable meta records ONCE, not once per turn (#11802)", () => {
  // The repairing scan runs on the per-TURN write path (`pruneSpool` → here) as
  // well as every drain, and the entry never becomes readable — so an
  // unconditional record appends one line per turn, forever, into a file in the
  // spool root that is counted against no ceiling (#4714's amplification class).
  //
  // Each iteration writes a NEW (readable) meta first, because that is what a
  // real turn does — and it moves `entries/` mtime. Asserting the dedupe on a
  // STATIC directory passes against a dir-stamp key that suppresses NOTHING on
  // the per-turn path this exists for (found in review cycle 2).
  //
  // MUTATION THAT REDS THIS: use `recordDiscard` instead of `recordRefusal`; or
  // key the dedupe on `entriesDirStamp` instead of the unreadable stem set.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const metaPath = join(spool, "entries", `${entryKey("s")}.meta.json`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: "s" }));
  chmodSync(metaPath, 0o000);
  try {
    for (let turn = 0; turn < 5; turn++) {
      // a new session spooled this turn — readable, exactly as in production
      const live = `live${turn}`;
      writeFileSync(
        join(spool, "entries", `${entryKey(live)}.meta.json`),
        JSON.stringify({ version: 1, session_id: live }),
      );
      listSpoolEntries(spool);
    }
    const lines = readDiscards(spool).filter((d) => d.reason === DISCARD_META_UNREADABLE);
    assert.equal(lines.length, 1, `one event, not one per scan — got ${lines.length}`);
    assert.equal(lines[0].retained, true);
    assert.match(lines[0].detail ?? "", /cannot read 1 spool meta/);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
});

test("a corrupt meta still QUARANTINES — the read/parse split did not soften this arm (#11802)", () => {
  // The other direction. A fix that made everything "retryable" would leave a
  // genuinely corrupt meta wedging the drain on every pass forever.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const metaPath = join(spool, "entries", "bad.meta.json");
  writeFileSync(metaPath, "{oops");
  writeFileSync(join(spool, "entries", "bad.turns.jsonl"),
    '{"role":"user","content":"keep me"}\n');
  const { metas, discards } = listSpoolEntries(spool);
  assert.equal(metas.length, 0);
  assert.equal(discards.length, 1);
  assert.equal(discards[0].reason, "corrupt_entry",
    "bytes that were READ and rejected keep the corrupt classification");
  assert.match(discards[0].detail ?? "", /not valid JSON/,
    "here the claim is true: the bytes really were read and really did not parse");
  assert.equal(discards[0].retained, undefined, "corrupt entries are still a loss");
  assert.equal(existsSync(metaPath), false, "the corrupt meta is still removed (its ledger line is the evidence)");
  assert.equal(existsSync(join(spool, "entries", "bad.turns.jsonl")), false);
  assert.equal(existsSync(join(spool, "entries", "bad.turns.jsonl.orphan")), true,
    "the intact transcript is still QUARANTINED, never deleted");
});

test("repair:false neither records nor touches an unreadable meta (#11802)", () => {
  // A health line must not mutate the spool it describes, and "unreadable
  // counts as pending" (healthScan) is how the read path already reads it.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const metaPath = join(spool, "entries", "locked.meta.json");
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: "s" }));
  chmodSync(metaPath, 0o000);
  try {
    const { metas, discards } = listSpoolEntries(spool, { repair: false });
    assert.equal(metas.length, 0);
    assert.equal(discards.length, 0, "a read-only reader writes no ledger line");
    assert.equal(existsSync(metaPath), true);
  } finally {
    chmodSync(metaPath, 0o600);
  }
});

test("a transient failure does not clobber turns written during the POST", async () => {
  // The P0's sibling: the backoff write-back must not revert the entry to its
  // pre-POST turn count while a `turn_end` added a turn mid-flight.
  //
  // MUTATION THAT REDS THIS: write the stale `meta` back on a transient failure
  // (`const pending = meta`) → turns_count reverts and the new turn is lost.
  const spool = tmpSpool();
  writeSpoolEntry(spool, { ...snapshot("sess-race-t"), turns: [{ role: "user", content: "a" }] });

  const racingFetch = async (url: string) => {
    if (/\/v1\/sessions$/.test(url)) {
      writeSpoolEntry(spool, {
        ...snapshot("sess-race-t"),
        turns: [
          { role: "user", content: "a" },
          { role: "assistant", content: "b" },
        ],
      });
    }
    return { ok: false, status: 503, json: async () => ({}) };
  };

  const res = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: racingFetch as never, now: 1 });
  assert.equal(res.deferred, 1);
  const after = readSpoolEntry(spool, "sess-race-t");
  assert.equal(after?.turns_count, 2, "the newer turn must survive a failed POST");
  assert.equal(readSpoolTurns(spool, "sess-race-t").length, 2);
});

test("a torn append is repaired by a full rewrite, never fused into the log", async () => {
  // A process killed mid-append leaves a partial line. Appending to it FUSES
  // the next turn into the garbage tail; the tail is skipped on read-back while
  // the meta digest still covers the lost turn — a silent, unrecoverable loss.
  //
  // MUTATION THAT REDS THIS: drop `logHasCompleteRecords(logPath)` from the
  // `extendsStored` condition → the log reads back 4 turns (one fused away).
  const spool = tmpSpool();
  const first = [
    { role: "user" as const, content: "t0" },
    { role: "assistant" as const, content: "t1" },
    { role: "user" as const, content: "t2" },
  ];
  const s = snapshot("sess-torn");
  writeSpoolEntry(spool, { ...s, turns: first });

  const entries = join(spool, "entries");
  const logName = readdirSync(entries).find((n) => n.endsWith(".turns.jsonl"));
  assert.ok(logName, "the spool must have a turn log");
  // A kill mid-append: half a record, no trailing newline.
  appendFileSync(join(entries, logName as string), '{"role":"assistant","content":"t3');

  const grown = [...first, { role: "assistant" as const, content: "t3" },
    { role: "user" as const, content: "t4" }];
  writeSpoolEntry(spool, { ...s, turns: grown });

  assert.deepEqual(readSpoolTurns(spool, "sess-torn"), grown,
    "the torn tail must not survive; the full conversation must be readable");

  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  assert.deepEqual(calls[0].body.conversation, grown,
    "the filed conversation must contain every turn");
});

test("session_start never files the LIVE session (a /reload must not freeze it)", async () => {
  // On `/reload` Pi emits session_shutdown{reload} (skipped) THEN
  // session_start{reload} for the SAME session that `turn_end` already spooled.
  // Filing it here makes the server replay it (extraction skipped) and stamps
  // filed_key, so every post-reload turn is stored but never extracted.
  //
  // MUTATION THAT REDS THIS: drop the `excludeSessionId` from the
  // `flush("session_start", …)` call → the live session is POSTed.
  const spool = tmpSpool();
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));
  const ctx = () => mockCtx({ entries: PI_ENTRIES, sessionId: "sess-live" }) as never;

  pi.handlers.turn_end({}, ctx());
  pi.handlers.session_shutdown({ reason: "reload" }, ctx());
  await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sess-live" }) as never);
  await settle();

  assert.equal(calls.filter((c) => /\/v1\/sessions$/.test(c.url)).length, 0,
    "the live session must NOT be filed at session_start");
  assert.equal(readSpoolEntry(spool, "sess-live")?.filed_key, undefined,
    "the live session must stay unfiled so a later opportunity can file it whole");
  assert.ok(readSpoolEntry(spool, "sess-live"), "its turns stay durable in the spool");
});

test("#8531: the terminal operator message names the supported retry verb", async () => {
  // The Pi leg's only operator surface for a terminal entry must name the exit
  // (`tortoise session drain --retry-terminal`), as the Python drain does —
  // otherwise the message reports a dead end (#8531 review).
  //
  // MUTATION THAT REDS THIS: print `(kept, not retried)` alone → no line names
  // the verb an operator has to run.
  const spool = tmpSpool();
  const sid = "terminal-msg";
  writeSpoolEntry(spool, snapshot(sid));
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const meta = JSON.parse(readFileSync(metaPath, "utf8")) as Record<string, unknown>;
  meta.terminal_failure = { reason: "http_rejected", detail: "422", at: "now" };
  writeFileSync(metaPath, JSON.stringify(meta));

  const { fetchImpl } = statusFetch(200);
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  const lines: string[] = [];
  const original = console.log;
  console.log = (...args: unknown[]) => {
    lines.push(args.map(String).join(" "));
  };
  try {
    await pi.handlers.session_start(
      undefined,
      mockCtx({ entries: [], sessionId: "live" }) as never,
    );
    await settle();
  } finally {
    console.log = original;
  }
  assert.ok(
    lines.some((line) => line.includes("terminal 1") && line.includes("--retry-terminal")),
    `the terminal line must name the retry verb: ${JSON.stringify(lines)}`,
  );
});

test("readSpoolTurns returns every stored role (the store is the record)", () => {
  // The meta's turns_count/content_digest describe the STORE. If read-back
  // filters a role, a flush POSTs fewer turns than the digest it marks filed —
  // a silent drop.
  //
  // MUTATION THAT REDS THIS: restore the role filter in `readSpoolTurns`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, { ...snapshot("sess-role"), turns: [{ role: "user", content: "hi" }] });
  const logName = readdirSync(join(spool, "entries")).find((n) => n.endsWith(".turns.jsonl"));
  assert.ok(logName);
  appendFileSync(join(spool, "entries", logName as string),
    '{"role":"system","content":"policy"}\n');

  const out = readSpoolTurns(spool, "sess-role");
  assert.equal(out.length, 2, "every stored turn must be readable");
  assert.deepEqual(out.map((t) => (t as { role: string }).role), ["user", "system"]);
});

test("abandoned temp files are swept (they are invisible to the byte bound)", () => {
  // A killed process leaves `*.tmp-<pid>` scratch files that match neither the
  // meta glob nor `spoolEntryBytes`, so they would never be pruned.
  //
  // MUTATION THAT REDS THIS: remove the `sweepStaleTempFiles(dir)` call.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const stale = join(spool, "entries", "x.meta.json.tmp-99999");
  writeFileSync(stale, "{");
  const old = (Date.now() - 10_000_000) / 1000;  // ~2.8 h: past the sweep age
  utimesSync(stale, old, old);

  writeSpoolEntry(spool, snapshot("sess-sweep"));
  assert.equal(existsSync(stale), false, "an abandoned temp file must be swept");
});

test("the CAS compares the POSTED turns, not the stale meta digest", async () => {
  // A writer killed between its log append and its meta write leaves the meta
  // digest STALE. Comparing the on-disk meta to the pre-POST meta stamped
  // filed_key even though the appended turn was never posted — and every later
  // flush short-circuits on the filed key, losing its filing forever.
  //
  // MUTATION THAT REDS THIS: compare `onDisk.content_digest === meta.content_digest`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, { ...snapshot("sess-cas"), turns: [{ role: "user", content: "a" }] });
  const logName = readdirSync(join(spool, "entries")).find((n) => n.endsWith(".turns.jsonl"));
  assert.ok(logName);

  const racingFetch = async (url: string) => {
    if (/\/v1\/sessions$/.test(url)) {
      appendFileSync(join(spool, "entries", logName as string),
        '{"role":"assistant","content":"b"}\n');
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: racingFetch as never, now: 1 });
  assert.equal(readSpoolEntry(spool, "sess-cas")?.filed_key, undefined,
    "content that was never posted must not be marked filed");
  assert.equal(readSpoolTurns(spool, "sess-cas").length, 2);

  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 2 });
  assert.equal(calls.length, 1, "the full conversation is posted at the next opportunity");
  assert.equal((calls[0].body.conversation as unknown[]).length, 2);
});

// ── Cycle-4 review fixes (P1/P2) ───────────────────────────────────────────

test("an unreadable turn log is RECORDED and KEPT, not thrown out of the flush loop", async () => {
  // `readFileSync` used to escape `readSpoolTurns`: one entry whose log was a
  // DIRECTORY (or EACCES / ELOOP) aborted the WHOLE drain loop, so every
  // session sorted after it was never filed — permanently, with no ledger line.
  // It must be recorded and, since the path holds something, KEPT (a read
  // failure must never unlink the only copy — #7708).
  //
  // MUTATION THAT REDS THIS: drop the try/catch around `readFileSync` in
  // `readSpoolTurns` (or guard with `existsSync` only); or route a byte-bearing
  // log to `discardEntry` instead of `quarantineEntry`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("aaa-broken"));
  const broken = join(spool, "entries", `${entryKey("aaa-broken")}.turns.jsonl`);
  rmSync(broken);
  mkdirSync(broken); // EISDIR on read
  writeSpoolEntry(spool, snapshot("zzz-good"));

  const { fetchImpl, calls } = mockFetch([{ ok: true }, { ok: true }]);
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });

  assert.deepEqual(calls.map((c) => c.body.session_id), ["zzz-good"],
    "a corrupt entry must not wedge the sessions sorted after it");
  assert.deepEqual(summary.discarded.map((d) => d.reason), ["transcript_torn"],
    "the unreadable entry must be recorded, never silently dropped");
  assert.equal(readDiscards(spool).at(-1)?.reason, "transcript_torn");
  assert.ok(existsSync(broken), "a byte-bearing log must NOT be unlinked");
  assert.ok(readSpoolEntry(spool, "aaa-broken")?.terminal_failure,
    "the kept entry must be terminal so the drain does not loop on it");
});

test("a discard records its reason BEFORE removing the entry files", () => {
  // The ledger line is the contract ("never a silent drop"). Removing first
  // leaves a SIGKILL / ENOSPC window where an unfiled capture is deleted with
  // NO record. `deps` is the seam that makes the order observable.
  //
  // MUTATION THAT REDS THIS: swap the two calls in `discardEntry`.
  const spool = tmpSpool();
  const order: string[] = [];
  const rec = discardEntry(spool, snapshot("sess-order") as never, "permanent_http_400", "nope", {
    record: (_dir, r) => {
      order.push("record");
      return { at: "now", ...r };
    },
    remove: () => {
      order.push("remove");
    },
  });
  assert.deepEqual(order, ["record", "remove"],
    "the reason must be durable before the data is removed");
  assert.equal(rec.reason, "permanent_http_400");
});

test("the LIVE session held back from a flush is COUNTED, not silent", async () => {
  // `heldBack` exists so a deliberate hold-back is not indistinguishable from
  // "already filed" in the flush report — a silent hold-back reads as a drop.
  //
  // MUTATION THAT REDS THIS: `continue` on the exclude branch without
  // incrementing `summary.heldBack`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-live"));
  writeSpoolEntry(spool, snapshot("sess-other"));
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);

  const summary = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl,
    now: 1,
    excludeSessionId: "sess-live",
  });

  assert.deepEqual(calls.map((c) => c.body.session_id), ["sess-other"]);
  assert.equal(summary.heldBack, 1,
    "the held-back session must be reported, not silently skipped");
  assert.equal(readSpoolEntry(spool, "sess-live")?.filed_key, undefined,
    "and it stays unfiled for its own final flush");
});

test("#17757: an untargeted drain holds a fresh Antigravity entry until idle", async () => {
  const spool = tmpSpool();
  const sid = "sess-ag-idle";
  writeSpoolEntry(spool, snapshot(sid));
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const meta = JSON.parse(readFileSync(metaPath, "utf8"));
  meta.harness = "antigravity";
  writeFileSync(metaPath, JSON.stringify(meta));
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);

  const held = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: Date.now() });
  assert.equal(held.heldBack, 1);
  assert.equal(held.idleHeld, 1);
  assert.equal(calls.length, 0);

  const zero = await flushSpool(TEST_CFG, {
    dir: spool, fetchImpl, now: Date.now(), minIdleSeconds: 0,
  });
  assert.equal(zero.filed, 1);
  assert.equal(calls.length, 1);
});

test("an unlistable spool is RECORDED, not reported as an empty spool", async () => {
  // A mode-000 `entries/` is `existsSync`-true, so the old unguarded
  // `readdirSync` threw out of `flushSpool` and aborted the whole run with no
  // ledger line; "nothing to file" must never be the silent answer for a spool
  // that cannot be read.
  //
  // MUTATION THAT REDS THIS: drop the try/catch around `readdirSync` in
  // `listSpoolEntries`.
  if (process.getuid?.() === 0) return; // root ignores mode bits
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-hidden"));
  chmodSync(join(spool, "entries"), 0o000);
  try {
    const { fetchImpl, calls } = mockFetch([{ ok: true }]);
    const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
    assert.deepEqual(calls, [], "nothing can be filed from an unreadable spool");
    assert.deepEqual(summary.discarded.map((d) => d.reason), ["spool_unreadable"]);
    assert.equal(readDiscards(spool).at(-1)?.reason, "spool_unreadable",
      "the reason must be durable in the ledger");
  } finally {
    chmodSync(join(spool, "entries"), 0o700);
  }
});

test("an unreadable spool ROOT is RECORDED, not reported as an empty spool", async () => {
  // `existsSync` returns FALSE for an EACCES directory, so the old
  // `if (!existsSync(root)) return …` pre-check reported "nothing to file" for
  // a spool it could not read — no throw, no ledger line, no clue.
  //
  // MUTATION THAT REDS THIS: restore the `if (!existsSync(root)) return …`
  // pre-check (or drop the ENOENT carve-out from the catch).
  if (process.getuid?.() === 0) return; // root ignores mode bits
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-behind-root"));
  chmodSync(spool, 0o000);
  try {
    const { fetchImpl, calls } = mockFetch([{ ok: true }]);
    const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
    assert.deepEqual(calls, [], "nothing can be filed from an unreadable spool");
    assert.deepEqual(summary.discarded.map((d) => d.reason), ["spool_unreadable"],
      "an unreadable ROOT is not an empty spool");
  } finally {
    chmodSync(spool, 0o700);
  }
});

// ── #7708: ONE lane normalisation, every site ─────────────────────────────
//
// Site map, one discriminating test each; REMOVING the normaliser at a site
// reds that site's test:
//   1 WRITE          writer drops / heals a lane
//   2 DRAIN payload  buildCapturePayload
//   3 SKIP clause    flushSpool skip
//   4 SUCCESS CAS    flushSpool CAS
//   5 post-POST      flushSpool transient already-filed check
// The TS set is pinned to the server + Python sets by a Python node-driver
// test (tests/test_capture_lane_3516.py).

/** Write a `capture_lane` straight into the meta file (a crafted/foreign spool). */
function craftLane(spool: string, sid: string, lane: unknown): void {
  const crafted = readSpoolEntry(spool, sid)!;
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  writeFileSync(metaPath, `${JSON.stringify({ ...crafted, capture_lane: lane }, null, 2)}\n`);
}

test("the lane vocabulary is closed and normalises to undefined", () => {
  assert.deepEqual([...CAPTURE_LANES].sort(), ["hook", "store_sync"]);
  assert.equal(normaliseLane("hook"), "hook");
  assert.equal(normaliseLane("store_sync"), "store_sync");
  for (const bad of ["bogus", "recorder", "", "Hook", 0, false, null, undefined, [], ["hook"]]) {
    assert.equal(normaliseLane(bad), undefined, String(bad));
  }
});

test("#7708 site 1: the writer never stores an unrecognised lane", () => {
  const spool = tmpSpool();
  // MUTATION THAT REDS THIS: drop `normaliseLane` from the writer → "bogus" is
  // stored and later posted verbatim (the 422 the issue is about).
  writeSpoolEntry(spool, { ...snapshot("sess-bad-lane"), captureLane: "bogus" });
  assert.equal(readSpoolEntry(spool, "sess-bad-lane")?.capture_lane, undefined,
    "an unrecognised lane reached the stored meta");
  // positive control: a recognised lane IS stored.
  writeSpoolEntry(spool, { ...snapshot("sess-good-lane"), captureLane: "hook" });
  assert.equal(readSpoolEntry(spool, "sess-good-lane")?.capture_lane, "hook");
});

test("#7708 site 1: a stored foreign lane is healed by a valid snapshot", () => {
  const spool = tmpSpool();
  const sid = "sess-heal";
  const turns = [{ role: "user" as const, content: "same" }];
  writeSpoolEntry(spool, snapshot(sid, turns));
  craftLane(spool, sid, "bogus");
  // MUTATION THAT REDS THIS: resolve the RAW prior lane → it wins the truthy
  // `||` and `laneUpgrade` stays false, so the dedup early-return strands the
  // valid lane forever.
  const res = writeSpoolEntry(spool, { ...snapshot(sid, turns), captureLane: "hook" });
  assert.equal(res.written, true, "the dedup early-return stranded the valid lane");
  assert.equal(readSpoolEntry(spool, sid)?.capture_lane, "hook");
});

test("#7708 site 2: the drain never puts an unrecognised lane on the wire", async () => {
  const spool = tmpSpool();
  const sid = "sess-bad-wire";
  writeSpoolEntry(spool, snapshot(sid));
  craftLane(spool, sid, "bogus");
  const server = recordingServer();
  // MUTATION THAT REDS THIS: drop `normaliseLane` from `buildCapturePayload`
  // → the wire carries "bogus" and the server 422s.
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  assert.equal(server.sessions.get(sid)?.capture_lane, undefined,
    "an unrecognised lane reached the wire");
});

// ── #9599: a blank session id must never reach the wire ───────────────────
//
// The Python drain normalises a blank `session_id` to "absent" so the server
// MINTS one; this leg posts from the SAME spool directory, and the server now
// refuses a blank with a 422 — which `classifyFailure` reads as PERMANENT, so
// the entry would be quarantined and the capture never filed. One wire
// normalisation, both legs.

test("#9599: a blank session id normalises to absent (the server mints one)", () => {
  for (const blank of ["   ", "\t", "\n", " \t\n "]) {
    assert.equal(normaliseSessionId(blank), undefined, JSON.stringify(blank));
  }
  assert.equal(normaliseSessionId(""), undefined);
  assert.equal(normaliseSessionId(null), undefined);
  assert.equal(normaliseSessionId(0), undefined);
  // Padded-but-REAL stays: refusing/trimming it is an open owner question on
  // #9599, not a wire decision.
  assert.equal(normaliseSessionId("  s1  "), "  s1  ");
  assert.equal(normaliseSessionId("s1"), "s1");
});

test("#9599: the drain files a LEGACY blank-id entry instead of quarantining it", async () => {
  const spool = tmpSpool();
  // A legacy on-disk entry: written before the writers refused to store a blank
  // (the Python writer now takes its path-anchored fallback instead).
  // MUTATION THAT REDS THIS: drop `normaliseSessionId` from
  // `buildCapturePayload` -> the body carries "   ", the real server answers
  // 422, `classifyFailure` says PERMANENT and the entry is never filed.
  writeSpoolEntry(spool, snapshot("   "));
  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  const body = Array.from(server.sessions.values())[0];
  assert.ok(!("session_id" in body),
    `a blank id reached the wire: ${JSON.stringify(body.session_id)}`);
  assert.deepEqual(readDiscards(spool), [], "the entry must be FILED, not discarded");
});

test("#7708 site 3: a filed entry with a falsy lane is skipped, not re-POSTed", async () => {
  const spool = tmpSpool();
  const sid = "sess-falsy-skip";
  writeSpoolEntry(spool, snapshot(sid));
  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  assert.ok(readSpoolEntry(spool, sid)?.filed_key);
  craftLane(spool, sid, ""); // filed_lane stays absent (a lane-less filing)
  // MUTATION THAT REDS THIS: raw `undefined === ""` is FALSE → the entry
  // re-POSTs its whole transcript on EVERY flush (#4714).
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  assert.equal(summary.skipped, 1);
  assert.equal(server.posts(), 1, "the entry was re-POSTed");
});

test("#7708 site 4: a falsy stored lane is stamped filed on the first drain", async () => {
  const spool = tmpSpool();
  const sid = "sess-falsy-cas";
  writeSpoolEntry(spool, snapshot(sid));
  craftLane(spool, sid, "");
  const server = recordingServer();
  // MUTATION THAT REDS THIS: raw `"" === undefined` is FALSE in the CAS →
  // `filed_key` is never stamped and the entry re-POSTs every drain.
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  assert.equal(server.sessions.get(sid)?.capture_lane, undefined);
  assert.ok(readSpoolEntry(spool, sid)?.filed_key,
    "the CAS did not stamp filed_key for a falsy lane (re-POST loop)");
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 2 });
  assert.equal(summary.skipped, 1);
  assert.equal(server.posts(), 1, "the entry was re-POSTed");
});

test("#7708 site 5: the transient already-filed check normalises the lane", async () => {
  const spool = tmpSpool();
  const sid = "sess-post-post";
  writeSpoolEntry(spool, snapshot(sid));
  craftLane(spool, sid, "");
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const current = readSpoolEntry(spool, sid)!;
  // A concurrent flush files the exact content while our POST is in flight.
  const concurrent = { ...current, filed_key: current.capture_key };
  const fetchImpl = (async () => {
    writeFileSync(metaPath, `${JSON.stringify(concurrent, null, 2)}\n`);
    return { ok: false, status: 503, json: async () => ({}) };
  }) as never;
  // MUTATION THAT REDS THIS: the raw check (`undefined === ""`) is false → the
  // backoff is re-armed (deferred) instead of skipping an already-filed entry.
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  assert.equal(summary.skipped, 1);
  assert.equal(summary.deferred, 0);
});

test("#7708: quarantineEntry records FIRST and keeps the entry (no unlink)", () => {
  const spool = tmpSpool();
  const sid = "sess-quarantine";
  writeSpoolEntry(spool, snapshot(sid));
  const order: string[] = [];
  const meta = readSpoolEntry(spool, sid)!;
  quarantineEntry(spool, meta, DISCARD_HTTP_REJECTED, "HTTP 422: bad lane", 1_000, {
    record: (dir, rec) => {
      order.push("record");
      return { at: "", ...rec };
    },
    read: (dir, sessionId) => {
      order.push("read");
      return readSpoolEntry(dir, sessionId);
    },
    write: (dir, m) => {
      order.push("write");
      const p = join(dir, "entries", `${entryKey(m.session_id)}.meta.json`);
      writeFileSync(p, `${JSON.stringify(m, null, 2)}\n`);
    },
  });
  assert.deepEqual(order, ["record", "read", "write"], "record must precede the mark");
  assert.ok(readSpoolEntry(spool, sid), "quarantine must keep the entry");
});

test("#8531: buildCapturePayload caps the server-bounded attribution fields at the wire", () => {
  // `machine_id` ≤256 and `model` ≤128 are SERVER caps; exceeding either is a
  // 422, which `flushSpool` classifies PERMANENT → the entry goes terminal. The
  // WRITER bounds both, but the DRAIN forwards the on-disk meta, so a
  // hand-edited / foreign / corrupt `meta.json` (the PR's own threat model)
  // could strand the capture (#8531 review).
  //
  // MUTATION THAT REDS THIS: forward `args.machineId` / `args.model` verbatim.
  const over = buildCapturePayload({
    sessionId: "s",
    turns: [{ role: "user", content: "x" }],
    source: "t",
    machineId: "m".repeat(257),
    model: "x".repeat(200),
  });
  assert.equal((over.machine_id as string).length, 256);
  assert.equal((over.model as string).length, 128);

  // POSITIVE CONTROL: a legal value reaches the wire verbatim, so the cap
  // cannot pass by a leg that simply stopped forwarding either field.
  const legal = buildCapturePayload({
    sessionId: "s",
    turns: [{ role: "user", content: "x" }],
    source: "t",
    machineId: "deadbeef",
    model: "deepseek/deepseek-v4-flash",
  });
  assert.equal(legal.machine_id, "deadbeef");
  assert.equal(legal.model, "deepseek/deepseek-v4-flash");

  // A NON-STRING (a foreign meta) is OMITTED, never a crash or a verbatim post.
  const junk = buildCapturePayload({
    sessionId: "s",
    turns: [{ role: "user", content: "x" }],
    source: "t",
    machineId: 1 as unknown as string,
    model: ["x"] as unknown as string,
  });
  assert.equal(junk.machine_id, undefined);
  assert.equal("model" in junk, false);
});

test("#8531: an empty role is not a turn (the writers' contract on both legs)", () => {
  // Neither leg's writer ever emits an empty role (`extractTurns` requires
  // user/assistant; Python filters to the same pair), so `{"role":"",...}` is a
  // malformed line. Python used to file it while this leg skipped it and routed
  // the log to `transcript_torn` — the one place the legs disagreed about the
  // SAME bytes. Python now applies the same non-empty predicate.
  //
  // MUTATION THAT REDS THIS: accept an empty role → the malformed line becomes a
  // filed turn.
  const spool = tmpSpool();
  const sid = "empty-role";
  const entries = join(spool, "entries");
  mkdirSync(entries, { recursive: true });
  const log = join(entries, `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(log, '{"role":"","content":"ghost"}\n');
  assert.deepEqual(readSpoolTurns(spool, sid), []);

  // POSITIVE CONTROL: a NON-EMPTY non-conversational role is still returned —
  // the reader is not a role-VALUE filter. Only EMPTINESS is refused.
  writeFileSync(log, '{"role":"system","content":"policy"}\n');
  assert.deepEqual(readSpoolTurns(spool, sid), [{ role: "system", content: "policy" }]);
});

// ── #2100: the spool can never make a box unusable ────────────────────────
//
// Measured on agent-infra#2100: one cloud cell's spool reached 3.3 MB /
// 320 quota-deferred entries, and EVERY lane on that box produced 259–262 B of
// banner-only output and nothing else — while two sibling boxes with the same
// harness ran lanes normally. Clearing the spool did not hold (it regrew to
// 136 KB in one session). The four defects were: (1) the `session_start` drain
// ran its synchronous spool scan on the tick Pi awaits and then attempted every
// ready entry, (2) a 402 quota refusal was a silent per-item backoff with no
// named state, (3) nothing reported the state per box (an operator saw a dead
// lane, not a blocked one), (4) — already true, now pinned — the spool's count
// bound is what keeps an exhausted quota from consuming unbounded disk.

/** Run one `session_start` on a fresh extension instance, returning its stdout lines. */
async function sessionStartLines(
  spool: string,
  fetchImpl: unknown,
  env: Record<string, string | undefined> = TEST_ENV,
): Promise<{ lines: string[]; calls: string[] }> {
  const calls: string[] = [];
  const counting = async (url: string, init?: Record<string, unknown>) => {
    calls.push(url);
    return (fetchImpl as (u: string, i?: Record<string, unknown>) => Promise<unknown>)(url, init);
  };
  const pi = mockPi();
  tortoiseCapture(pi as never, {
    fetchImpl: counting as never,
    env,
    configPath: NO_CONFIG_PATH,
    spoolDir: spool,
    // This helper's deps are written out by hand rather than built from
    // `hermeticDeps`, so the sweep seal has to be stated here too — otherwise
    // every `sessionStartLines` caller fires the real detached spawn.
    sweepImpl: () => {},
  });
  const lines: string[] = [];
  const original = console.log;
  console.log = (...args: unknown[]) => {
    lines.push(args.map(String).join(" "));
  };
  try {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "live" }) as never);
    await settle();
  } finally {
    console.log = original;
  }
  return { lines, calls };
}

test("#2100: session_start returns BEFORE the spool is touched (a queued spool cannot block turn start)", async () => {
  // THE measured failure: 320 queued entries between a lane and its first model
  // call. The spool scan + turn reads run synchronously inside an `async`
  // function up to its first `await`, so "fire-and-forget" alone was NOT enough
  // — the handler Pi awaits still paid for the scan.
  //
  // MUTATION THAT REDS THIS: call `drain(...)` directly in the handler (or
  // `await` it) instead of `setImmediate(() => …)` → a `capture:` health line is
  // already on stdout when the handler returns, which is the proof the spool was
  // read on the handler's own tick.
  const spool = tmpSpool();
  for (let i = 0; i < 30; i += 1) writeSpoolEntry(spool, snapshot(`sess-q${i}`));
  const pi = mockPi();
  // A BLACKHOLED endpoint: every POST hangs forever, so nothing can be filed
  // and the pass cannot finish. If the handler waited on the drain it would
  // never return.
  const hanging = () => new Promise(() => {});
  tortoiseCapture(pi as never, hermeticDeps(hanging, spool));

  const lines: string[] = [];
  const original = console.log;
  console.log = (...args: unknown[]) => {
    lines.push(args.map(String).join(" "));
  };
  let returned = false;
  try {
    const handler = Promise.resolve(
      pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "live" }) as never),
    ).then(() => {
      returned = true;
    });
    await Promise.race([handler, new Promise((resolve) => setTimeout(resolve, 200))]);
    assert.equal(returned, true, "session_start must return without waiting on the spool");
    assert.equal(
      lines.filter((l) => l.includes("capture:")).length,
      0,
      "no spool scan may happen on the handler's tick — the health line comes later",
    );
    await settle();
  } finally {
    console.log = original;
  }
  // The spool is untouched: 30 entries still queued, none filed, none dropped.
  const metas = listSpoolEntries(spool).metas;
  assert.equal(metas.length, 30, "a bounded pass loses nothing");
  assert.ok(metas.every((m) => m.filed_key === undefined));
  assert.ok(lines.some((l) => l.includes("capture: DRAINING (30 queued)")), JSON.stringify(lines));
});

test("#2100: one drain pass is bounded — the attempt cap leaves the rest queued, not dropped", async () => {
  // The pass must stop; the entries it never reached must stay fileable. This is
  // the difference between "bounded" and "bounded and lossy".
  //
  // MUTATION THAT REDS THIS: ignore `maxAttempts` → `attempted` becomes all 20.
  const spool = tmpSpool();
  const N = 20;
  for (let i = 0; i < N; i += 1) {
    writeSpoolEntry(spool, snapshot(`sess-b${String(i).padStart(2, "0")}`));
  }
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const first = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1, maxAttempts: 5 });

  assert.equal(first.attempted, 5, "the cap binds");
  assert.equal(first.remaining, N - 5, "everything unreached is COUNTED, not silently ignored");
  assert.equal(first.stopped, "attempts");
  assert.equal(calls.length, 5, "no more than the cap left the box");
  assert.equal(listSpoolEntries(spool).metas.length, N, "nothing was dropped to satisfy the cap");

  // …and the next opportunity continues where this one stopped (the entries the
  // first pass filed are skipped, the next five are attempted).
  const second = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1, maxAttempts: 5 });
  assert.equal(second.attempted, 5);
  assert.equal(second.remaining, N - 10);
});

test("#2100: one drain pass is bounded in TIME too — the budget binds before the cap", async () => {
  // A pass of 8 slow POSTs is still ~80 s against a blackholed endpoint. The
  // clock stops the pass between entries (never mid-POST, so a completed
  // attempt's outcome is always recorded rather than lost).
  //
  // MUTATION THAT REDS THIS: drop the budget check → all 6 entries are attempted.
  const spool = tmpSpool();
  for (let i = 0; i < 6; i += 1) writeSpoolEntry(spool, snapshot(`sess-t${i}`));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  let reads = 0;
  const summary = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl,
    now: 1,
    maxAttempts: 100,
    budgetMs: 5_000,
    // `0` at the start of the pass, `100` for the first entry's check (inside the
    // budget), then far past it — so entry 1 is attempted and entry 2 is not.
    budgetClock: () => {
      reads += 1;
      return reads === 1 ? 0 : reads === 2 ? 100 : 10_000;
    },
  });
  assert.equal(summary.attempted, 1, "the first entry is attempted, then the budget stops the pass");
  assert.equal(summary.stopped, "budget");
  assert.equal(summary.remaining, 5);
  assert.equal(listSpoolEntries(spool).metas.length, 6, "the unreached entries stay queued");
});

test("#2100: a 402 quota refusal is NAMED — BLOCKED, one attempt per pass, durable across processes", async () => {
  // The measured symptom was 320 entries "waiting on backoff" with nothing
  // naming WHY, so every lane looked dead rather than blocked. One refusal must
  // stop the pass (the remaining entries cannot succeed either), name the state
  // on the operator surface, and survive into the NEXT process — every lane is a
  // new process, and re-POSTing to rediscover the quota is the amplification.
  const spool = tmpSpool();
  for (let i = 0; i < 3; i += 1) writeSpoolEntry(spool, snapshot(`sess-quota${i}`));

  // (1) FIRST process: the server refuses with the machine-readable category.
  const refusing = statusFetch(402, { code: "quota_exceeded", message: "quota exceeded" });
  const first = await sessionStartLines(spool, refusing.fetchImpl);

  const posts = first.calls.filter((u) => /\/v1\/sessions$/.test(u));
  assert.equal(posts.length, 1, "ONE refusal stops the pass — the rest cannot succeed either");
  // …and the pass line must not promise the continuation a quota stop does not
  // schedule (the whole content of 90907b2d; unpinned until review cycle 3).
  //
  // MUTATION THAT REDS THIS: drop the `stopped === "quota"` branch → the line
  // says "continues in the background".
  assert.ok(
    first.lines.some((l) => l.includes("paused 2 (quota refused; not retried in this pass)")),
    `a quota stop schedules no continuation: ${JSON.stringify(first.lines)}`,
  );
  assert.ok(
    first.lines.some((l) => l.includes("capture: BLOCKED (3 queued, 402 quota)")),
    `the banner must name the quota block: ${JSON.stringify(first.lines)}`,
  );
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.state, "blocked", "the block is durable, not just one line in a log");
  assert.equal(recorded?.status, 402);

  // (2) SECOND process, with a healthy endpoint that never answers: the
  // state is reported WITHOUT re-POSTing to discover it.
  //
  // #14350: the hanging POST is held open deliberately for this assertion, and
  // then REJECTED, because a pass in flight HOLDS THE DRAIN CLAIM (one drainer
  // per box) — part (3) is a later process, so this one has to finish first or
  // it would correctly be skipped as `heldByClaim`. A real fetch is bounded by
  // `REQUEST_TIMEOUT_MS`, so "never answers" always ends in production too; the
  // reject is that same ending, made deterministic.
  let endHung: ((err: Error) => void) | undefined;
  let wedged = true;
  const hanging = () => {
    if (!wedged) return Promise.reject(new Error("test: endpoint already ended"));
    return new Promise((_resolve, reject) => {
      endHung = reject as (err: Error) => void;
    });
  };
  const second = await sessionStartLines(spool, hanging);
  assert.ok(
    second.lines.some((l) => l.includes("capture: BLOCKED (3 queued, 402 quota)")),
    `a fresh process must report the recorded block: ${JSON.stringify(second.lines)}`,
  );
  // Every later entry in that abandoned pass must end too, or the claim stays
  // held: the endpoint stops hanging the moment the first POST is released.
  wedged = false;
  endHung?.(new Error("test: end the wedged pass so its drain claim is released"));
  await settle();
  assert.equal(
    readDrainClaim(spool), undefined,
    "the claim must be RELEASED when the pass ends — else the next drainer is skipped",
  );

  // (3) THIRD process: the quota is back (a 2xx), which must CLEAR the marker —
  // a stale BLOCKED would be its own lie.
  const accepted = statusFetch(200);
  await sessionStartLines(spool, accepted.fetchImpl);
  assert.equal(readCaptureStatus(spool)?.state, "ok", "a 2xx clears the recorded block");
  const fourth = await sessionStartLines(spool, accepted.fetchImpl);
  assert.equal(
    fourth.lines.filter((l) => l.includes("capture: BLOCKED")).length,
    0,
    `a lifted quota must not keep reporting BLOCKED: ${JSON.stringify(fourth.lines)}`,
  );
});

test("#2100: an exhausted quota cannot grow the spool past its count bound (refuse-NEW)", async () => {
  // The disk half of the defect. The bound already exists (`pruneSpool`); what
  // was never pinned is the QUOTA-BLOCKED steady state that #2100 measured — a
  // spool that never drains because every POST is refused. It must still be
  // bounded, and it must drop the OLDEST (the newest conversation is the one
  // worth keeping), recording every eviction.
  const spool = tmpSpool();
  const bounds = {
    maxEntries: 3,
    maxTotalBytes: 64 * 1024 * 1024,
    maxEntryBytes: 16 * 1024 * 1024,
  };
  const refusing = statusFetch(402, { code: "quota_exceeded" });
  for (let i = 0; i < 6; i += 1) {
    writeSpoolEntry(spool, snapshot(`sess-cap${i}`), bounds);
    // Every pass is refused, so the spool can never shrink on its own.
    await flushSpool(TEST_CFG, { dir: spool, fetchImpl: refusing.fetchImpl, now: 1 });
  }
  assert.equal(listSpoolEntries(spool).metas.length, 3, "the count bound holds under a dead quota");
  const kept = listSpoolEntries(spool)
    .metas.map((m) => m.session_id)
    .sort();
  // capture-loss (2026-11-01): SUPERSEDES this test's original "drop-OLDEST keeps
  // the newest". Under a dead quota nothing can be delivered, so every candidate
  // is undelivered and evicting one destroys the only copy of a conversation.
  // The spool keeps the backlog it already holds and REFUSES the new sessions.
  assert.deepEqual(kept, ["sess-cap0", "sess-cap1", "sess-cap2"], "the backlog is kept, not the newest");
  assert.ok(
    readDiscards(spool).some((d) => d.reason === "spool_saturated"),
    "every refusal is recorded — never a silent drop",
  );
});

test("#2100: the per-box health line is present in every state", async () => {
  // The operator surface. A box whose lanes produce 259 B must be readable as
  // BLOCKED — and a healthy box must NOT read as blocked (an over-block in the
  // other direction is the same lie).
  //
  // MUTATION THAT REDS THIS: drop `logHealth()` from `session_start`, or emit the
  // line only when a flush has something to report → an idle box logs nothing.
  const empty = await sessionStartLines(tmpSpool(), statusFetch(200).fetchImpl);
  assert.ok(
    empty.lines.some((l) => l.includes("capture: OK (0 queued)")),
    `an idle box says so: ${JSON.stringify(empty.lines)}`,
  );

  const queued = tmpSpool();
  writeSpoolEntry(queued, snapshot("sess-h1"));
  const draining = await sessionStartLines(queued, () => new Promise(() => {}));
  assert.ok(
    draining.lines.some((l) => l.includes("capture: DRAINING (1 queued)")),
    `a queued-but-fine box says DRAINING: ${JSON.stringify(draining.lines)}`,
  );

  const keyless = await sessionStartLines(tmpSpool(), statusFetch(200).fetchImpl, {});
  assert.ok(
    keyless.lines.some((l) => l.includes("capture: INACTIVE (no TORTOISE_API_KEY, 0 queued)")),
    `a keyless box is named INACTIVE, not silently fine: ${JSON.stringify(keyless.lines)}`,
  );

  // The pure helper is the ONE implementation of the line, so pin its states
  // directly instead of only through the wiring.
  const dir = tmpSpool();
  writeSpoolEntry(dir, snapshot("sess-h2"));
  assert.equal(captureHealthLine(dir, { apiKey: "tt_x" }).state, "draining");
  assert.equal(captureHealthLine(dir, { apiKey: "" }).state, "inactive");

  // #3515 review: a store-sync DEAD LETTER is a permanent refusal whose cursor
  // is CROSSED — those turns can never re-ship — and its only other surface is
  // the worker's receipt, which this extension discards (`stdio: "ignore"`).
  // The count therefore belongs on the one line a user sees per session.
  //
  // MUTATION THAT REDS THIS: drop the `countStoreSyncDeadLetters` suffix → the
  // line reads `capture: OK (0 queued)` while two sessions are unrecoverable.
  // A dedicated PARENT (never tmpdir() itself: the sibling path is derived from
  // the spool's own directory, so polluting the shared temp root would leak the
  // count into every other fixture).
  const parent = mkdtempSync(join(tmpdir(), "tortoise-capture-health-"));
  const withDrops = join(parent, "capture-spool");
  mkdirSync(withDrops, { recursive: true });
  mkdirSync(join(parent, "store-sync"), { recursive: true });
  writeFileSync(
    join(parent, "store-sync", "dead-letter.jsonl"),
    `${JSON.stringify({ path: "/s/a.jsonl", reason: "HTTP 400", at: 1 })}\n`
      + `${JSON.stringify({ path: "/s/b.jsonl", reason: "HTTP 415", at: 2 })}\n`,
  );
  assert.equal(countStoreSyncDeadLetters(join(parent, "store-sync")), 2);
  const dropped = captureHealthLine(withDrops, { apiKey: "tt_x" });
  assert.equal(
    dropped.line,
    "capture: OK (0 queued), 2 store-sync dead-lettered",
    "a dead-lettered drop is named on the human line, not only in a receipt",
  );
  assert.equal(dropped.state, "ok", "the drop count must not change the SPOOL's state");
  // The derivation is only hermetic if the PARENT is per-instance: two rows
  // sharing `$TMPDIR` would share `$TMPDIR/store-sync`, which is the machine's.
  //
  // MUTATION THAT REDS THIS: make `tmpSpool()` an `mkdtemp` directly under
  // `tmpdir()` → both parents are `tmpdir()` again.
  assert.notEqual(
    dirname(tmpSpool()),
    dirname(tmpSpool()),
    "each fixture spool has its own parent, so its derived store-sync store is its own",
  );
  // Derived from the SPOOL ROOT, never from `homedir()`: the default must not
  // read the developer's real store (#3721 — the machine is not the code).
  // `tmpSpool()` gives every row its own PARENT, so the derived sibling is the
  // test's own empty `store-sync` and not a shared machine-level one.
  assert.equal(
    captureHealthLine(tmpSpool(), { apiKey: "tt_x" }).line,
    "capture: OK (0 queued)",
    "a sibling store that does not exist adds nothing",
  );

  // #3515 review (P2, fail-open): a sweep that RAN and FAILED must not read as a
  // healthy box. `stdio: "ignore"` discards the CLI's own stderr, so without the
  // persisted status the only line a user sees says `capture: OK` while the
  // crash/kill recovery is inert — a dead backstop indistinguishable from a
  // working one.
  writeFileSync(
    join(parent, "store-sync", "sweep-status.json"),
    JSON.stringify({ version: 1, ok: false, reason: "node_unavailable", shipped: 0 }),
  );
  const failed = captureHealthLine(withDrops, { apiKey: "tt_x" });
  assert.equal(
    failed.line,
    "capture: OK (0 queued), 2 store-sync dead-lettered, store-sync FAILED (node_unavailable)",
    "a FAILED sweep is named on the human line with its reason",
  );
  assert.equal(failed.state, "ok", "the backstop's health is not the spool's state");
  assertSweepFailure(
    readSweepStatus(join(parent, "store-sync")),
    "node_unavailable",
    "a CLI-written status is read back verbatim",
  );

  // A status that says `ok` adds nothing — the line must not become noisy.
  writeFileSync(
    join(parent, "store-sync", "sweep-status.json"),
    JSON.stringify({ version: 1, ok: true, shipped: 3 }),
  );
  assert.equal(
    captureHealthLine(withDrops, { apiKey: "tt_x" }).line,
    "capture: OK (0 queued), 2 store-sync dead-lettered",
    "a healthy sweep must not add a suffix",
  );

  // A failure that happens BEFORE the CLI's own `main` (node cannot parse the
  // worker) writes NO status, so the healthy `ok: true` written just above would
  // SURVIVE and render `capture: OK` over a backstop that just died — the very
  // silent death this seam exists to end. The extension is the only observer of
  // the exit code, so it records the failure. Order matters here: the healthy
  // status must already be on disk, or this row would only prove that a stale
  // FAILED status gets replaced (which nothing depends on).
  recordSweepFailure(join(parent, "store-sync"), "exit_1");
  assert.equal(
    captureHealthLine(withDrops, { apiKey: "tt_x" }).line,
    "capture: OK (0 queued), 2 store-sync dead-lettered, store-sync FAILED (exit_1)",
    "an exit-code failure OVERWRITES a stale healthy status the CLI could not update",
  );
  assertSweepFailure(
    readSweepStatus(join(parent, "store-sync")),
    "exit_1",
    "the recorded failure is the one the line renders",
  );

  // A HEALTH CHECK MUST NOT MUTATE WHAT IT DESCRIBES. `listSpoolEntries` (the
  // drain's scanner) REPAIRS as it reads: it records `corrupt_entry` discards
  // and unlinks the metas it cannot parse. Reusing it here would mean a line
  // printed on every session start appends a ledger record per session and
  // deletes files — a health check with side effects.
  //
  // MUTATION THAT REDS THIS: count with `listSpoolEntries(dir).metas.length` →
  // the corrupt meta is removed and a discard is recorded.
  const dirty = tmpSpool();
  writeSpoolEntry(dirty, snapshot("sess-h3"));
  const entries = join(dirty, "entries");
  mkdirSync(entries, { recursive: true });
  writeFileSync(join(entries, "corrupt.meta.json"), "{not json");
  const health = captureHealthLine(dirty, { apiKey: "tt_x" });
  assert.equal(health.queued, 2, "every meta file counts, readable or not");
  assert.ok(existsSync(join(entries, "corrupt.meta.json")), "the corrupt meta is NOT deleted");
  assert.equal(readDiscards(dirty).length, 0, "the health read records no discards");

  // A marker we cannot UNDERSTAND is not a marker: a hand-edited / foreign
  // `status.json` with no numeric status must not be able to report a block
  // nothing observed (the same rule the file applies to `terminal_failure`).
  //
  // MUTATION THAT REDS THIS: trust `state === "blocked"` alone (default the
  // status to 402) → this box reads BLOCKED for a marker we cannot read.
  const forged = tmpSpool();
  writeSpoolEntry(forged, snapshot("sess-h4"));
  writeFileSync(join(forged, SPOOL_STATUS_FILE), JSON.stringify({ state: "blocked" }));
  assert.equal(captureHealthLine(forged, { apiKey: "tt_x" }).state, "draining");
  writeFileSync(
    join(forged, SPOOL_STATUS_FILE),
    JSON.stringify({ state: "blocked", status: "402" }),
  );
  assert.equal(captureHealthLine(forged, { apiKey: "tt_x" }).state, "draining");
});

// ── #2100 (review cycle 1): the health line describes WORK, not occupancy ──

test("#2100: the health line counts PENDING work — a filed entry is not `queued`", async () => {
  // Review finding: `queued` counted every `*.meta.json`. A FILED entry is
  // KEPT (the success path stamps `filed_*`; nothing unlinks a filed capture),
  // so occupancy only ever grows on a healthy box — `OK (0 queued)` was
  // unreachable, the `n` in `BLOCKED (n queued, …)` was not the blocked
  // backlog, and the `queued === 0` self-heal could never fire.
  //
  // MUTATION THAT REDS THIS: count meta files (occupancy) → `queued` is 1 on a
  // box with nothing left to do.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-filed"));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  assert.equal(summary.filed, 1);
  assert.ok(readSpoolEntry(spool, "sess-filed")?.filed_key, "the filed entry is KEPT, not unlinked");
  assert.equal(countPendingEntries(spool), 0, "a filed entry is not pending work");

  const health = captureHealthLine(spool, { apiKey: "tt_x" });
  assert.equal(health.state, "ok");
  assert.equal(health.line, "capture: OK (0 queued)");

  // …and a stale BLOCKED marker with nothing pending is cleared on the spot.
  writeFileSync(
    join(spool, SPOOL_STATUS_FILE),
    JSON.stringify({ version: 1, state: "blocked", status: 402, updated_at: "then" }),
  );
  const healed = captureHealthLine(spool, { apiKey: "tt_x" });
  assert.equal(healed.state, "ok", "a block with nothing pending is not evidence of a block");
  assert.equal(readCaptureStatus(spool)?.state, "ok", "the marker is cleared, not just ignored");
});

test("#2100: a spool of TERMINAL entries is not a live block", () => {
  // Review finding: terminal entries are KEPT forever (#7708, never retried),
  // so with occupancy-counting a box whose refusals were all PERMANENT read
  // `BLOCKED (n queued, 402 quota)` on every lane, forever, for a 402 that no
  // longer existed. Nothing pending means nothing is blocked.
  const spool = tmpSpool();
  const sid = "sess-terminal";
  writeSpoolEntry(spool, snapshot(sid));
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const meta = JSON.parse(readFileSync(metaPath, "utf8")) as Record<string, unknown>;
  meta.terminal_failure = { reason: "http_rejected", detail: "422", at: "now" };
  writeFileSync(metaPath, JSON.stringify(meta));
  writeFileSync(
    join(spool, SPOOL_STATUS_FILE),
    JSON.stringify({ version: 1, state: "blocked", status: 402, updated_at: "then" }),
  );

  assert.equal(countPendingEntries(spool), 0, "a terminal entry is never retried, so never pending");
  assert.equal(captureHealthLine(spool, { apiKey: "tt_x" }).state, "ok");
});

test("#2100: agent_end returns BEFORE the spool is touched (Pi awaits this handler too)", async () => {
  // Review finding: Pi awaits EVERY handler (`agent-session.js` → `await
  // emit('agent_end')`), and `flushSpool`'s body runs synchronously up to its
  // first `await` — the scan, the sort and the first turn read all landed on
  // the awaited tick (~23 ms measured on a 320-entry spool). The durable
  // snapshot stays inline; only the drain moves to `setImmediate`.
  //
  // MUTATION THAT REDS THIS: call `drain(...)` directly (not in `setImmediate`)
  // → the first POST is already dispatched when the handler returns.
  const spool = tmpSpool();
  for (let i = 0; i < 30; i += 1) writeSpoolEntry(spool, snapshot(`sess-ae${i}`));
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  await pi.handlers.agent_end(undefined, mockCtx({ entries: PI_ENTRIES, sessionId: "live" }));
  assert.ok(existsSync(join(spool, "entries", `${entryKey("live")}.meta.json`)),
    "the snapshot is durable BEFORE the handler returns — that is what it exists for");
  assert.equal(calls.length, 0, "no drain work may run on the handler's own tick");

  await settle();
  assert.ok(calls.length > 0, "the drain still runs, in the background");
});

test("#2100: session_shutdown files the LIVE session first, not last", async () => {
  // Review finding: the shipped bound ranks oldest-first, so a shutdown pass
  // over a spool holding >= FLUSH_MAX_ATTEMPTS older entries never reached the
  // one session ONLY shutdown can file. On an ephemeral cell (the #2100 box)
  // that spool dies with the box — the bound turned "slow" into a silent loss.
  //
  // MUTATION THAT REDS THIS: drop the `onlySessionId` live pass → `live-sess`
  // is ranked last and never attempted.
  const spool = tmpSpool();
  // More pending entries than ONE bounded pass may attempt.
  const older = FLUSH_MAX_ATTEMPTS + 2;
  for (let i = 0; i < older; i += 1) writeSpoolEntry(spool, snapshot(`sess-old${i}`));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  await pi.handlers.session_shutdown(
    { reason: "quit" },
    mockCtx({ entries: PI_ENTRIES, sessionId: "live-sess" }),
  );

  assert.ok(
    readSpoolEntry(spool, "live-sess")?.filed_key,
    "the final capture of the session that is ending must be filed, not left behind the bound",
  );
  assert.ok(readSpoolEntry(spool, "sess-old0")?.filed_key, "the bounded pass still drains the rest");
});

test("#2100: the spend cap is named as ITSELF, not as a plan quota", async () => {
  // Review finding: `/v1/sessions` has TWO 402 categories, and the server says
  // a caller must not read the spend cap as "out of plan allowance" (buying a
  // bigger plan would not lift it). The line said "quota" for any 402.
  //
  // MUTATION THAT REDS THIS: hardcode `quota` in the line → the cause is lost.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-cap1"));
  const capped = statusFetch(402, { code: COHORT_COST_CAP_CODE, message: "cohort cap" });
  const { lines } = await sessionStartLines(spool, capped.fetchImpl);

  assert.ok(
    lines.some((l) => l.includes("capture: BLOCKED (1 queued, 402 cohort_cost_cap)")),
    `the spend cap must be named as itself: ${JSON.stringify(lines)}`,
  );
  assert.equal(readCaptureStatus(spool)?.reason, COHORT_COST_CAP_CODE);
});

// ── #2100 (review cycle 2): unreadable, stale, and honest next-step text ────

test("#2100: an UNLISTABLE spool is not an empty one (and never heals the marker)", () => {
  // Review finding: `countPendingEntries` read every readdir error as "0
  // pending", so a transient EACCES/EMFILE printed `OK` AND overwrote the
  // durable `blocked` marker with `ok` — erasing the only fact the next process
  // needs, and staying erased after permissions recovered. `listSpoolEntries`
  // already separates ENOENT from other errors (`spool_unreadable`); the health
  // read must too.
  //
  // MUTATION THAT REDS THIS: `catch { return 0 }` → state becomes `ok` and the
  // marker is destroyed.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-unreadable"));
  writeFileSync(
    join(spool, SPOOL_STATUS_FILE),
    JSON.stringify({ version: 1, state: "blocked", status: 402, reason: "quota_exceeded" }),
  );
  const entries = join(spool, "entries");
  const before = readFileSync(join(spool, SPOOL_STATUS_FILE), "utf8");
  chmodSync(entries, 0o000);
  try {
    assert.equal(countPendingEntries(spool), undefined, "an unlistable spool is UNKNOWN, not 0");
    const health = captureHealthLine(spool, { apiKey: "tt_x" });
    assert.equal(health.state, "unreadable");
    assert.match(health.line, /^capture: UNREADABLE \(cannot list /);
  } finally {
    chmodSync(entries, 0o700);
  }
  assert.equal(
    readFileSync(join(spool, SPOOL_STATUS_FILE), "utf8"),
    before,
    "a health read must not rewrite the marker it cannot justify",
  );
  // …and once readable again, the real state is back (the marker was preserved).
  assert.equal(captureHealthLine(spool, { apiKey: "tt_x" }).state, "blocked");
});

test("#2100: a marker is superseded by a NEWER attempt that saw no quota refusal", async () => {
  // Review finding: the marker was only cleared when something was FILED, so a
  // box that was quota-blocked yesterday and is now ECONNREFUSED/500ing kept
  // telling its operator `402 quota` forever (`updated_at` was written and
  // never read). The marker names the LAST OBSERVED cause.
  //
  // MUTATION THAT REDS THIS: clear only on `summary.filed > 0` → the stale
  // `402 quota` survives a 500.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-stale"));
  writeFileSync(
    join(spool, SPOOL_STATUS_FILE),
    JSON.stringify({ version: 1, state: "blocked", status: 402, reason: "quota_exceeded" }),
  );
  const offline = statusFetch(500);
  const { lines } = await sessionStartLines(spool, offline.fetchImpl);

  assert.equal(readCaptureStatus(spool)?.state, "ok", "a 500 is not a quota refusal");
  // The start-of-session line is printed from the marker this pass superseded,
  // so the LAST health line must be the superseding one — a lane log whose final
  // word is a cause the drain already disproved is the misdiagnosis itself.
  const healthLines = lines.filter((l) => l.includes("capture: "));
  assert.ok(healthLines.length >= 2, `the supersede must be reported: ${JSON.stringify(lines)}`);
  assert.ok(
    !healthLines[healthLines.length - 1].includes("BLOCKED"),
    `a superseded cause must not be the last word: ${JSON.stringify(healthLines)}`,
  );
  assert.equal(readSpoolEntry(spool, "sess-stale")?.attempts, 1, "the attempt happened (and deferred)");
});

test("#2100: the paused line never promises a continuation that is not scheduled", async () => {
  // Review finding: `reportFlush` ran BEFORE the chain decision, so the LAST
  // pass of a spent chain — and every `session_shutdown` pass, where no chain
  // exists — still said "continues in the background". On an ephemeral cell that
  // is the last thing the lane logs before the spool dies with the box.
  //
  // MUTATION THAT REDS THIS: drop the `continuing` argument (report unconditionally)
  // → the final line claims a continuation.
  const spool = tmpSpool();
  // Enough to SPEND the whole chain: the last permitted pass must still have
  // work left, or it prints no `paused` clause at all and asserts nothing.
  const total = FLUSH_MAX_ATTEMPTS * FLUSH_MAX_CHAIN + 5;
  for (let i = 0; i < total; i += 1) writeSpoolEntry(spool, snapshot(`sess-chain${i}`));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  const lines: string[] = [];
  const original = console.log;
  console.log = (...args: unknown[]) => {
    lines.push(args.map(String).join(" "));
  };
  try {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "live" }));
    // Let the whole bound→continue→bound chain run (each hop is 250 ms).
    await new Promise((resolve) => setTimeout(resolve, 250 * (FLUSH_MAX_CHAIN + 2)));
  } finally {
    console.log = original;
  }
  const flushes = lines.filter((l) => l.includes("spool flush (session_start)"));
  assert.ok(flushes.length >= 2, `the chain must actually run: ${JSON.stringify(lines)}`);
  const last = flushes[flushes.length - 1];
  assert.ok(
    last.includes("left for the next opportunity"),
    `the last pass has no successor and must not claim one: ${last}`,
  );
  // Every earlier pass really did continue.
  for (const earlier of flushes.slice(0, -1)) {
    assert.ok(earlier.includes("continues in the background"), earlier);
  }

  // The shutdown path never chains: its line must say so too.
  const shutdownLines: string[] = [];
  const pi2 = mockPi();
  const spool2 = tmpSpool();
  for (let i = 0; i < FLUSH_MAX_ATTEMPTS + 2; i += 1) {
    writeSpoolEntry(spool2, snapshot(`sess-sd${i}`));
  }
  tortoiseCapture(pi2 as never, hermeticDeps(mockFetch([{ ok: true }]).fetchImpl, spool2));
  console.log = (...args: unknown[]) => {
    shutdownLines.push(args.map(String).join(" "));
  };
  try {
    await pi2.handlers.session_shutdown({ reason: "quit" }, mockCtx({ entries: [], sessionId: "live" }));
  } finally {
    console.log = original;
  }
  const sd = shutdownLines.filter((l) => l.includes("spool flush (session_shutdown)"));
  assert.ok(sd.length >= 1, JSON.stringify(shutdownLines));
  for (const line of sd) {
    assert.ok(
      !line.includes("continues in the background"),
      `shutdown has no continuation to promise: ${line}`,
    );
  }
});

test("#2100: a KEYLESS box still shows its backlog (it can never drain)", () => {
  // Review finding: the INACTIVE branch returned before `queued` was mentioned,
  // so a box with no API key — precisely the box whose spool grows forever —
  // reported no backlog at all.
  //
  // MUTATION THAT REDS THIS: return the count-less INACTIVE line.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-nokey1"));
  writeSpoolEntry(spool, snapshot("sess-nokey2"));
  const health = captureHealthLine(spool, { apiKey: "" });
  assert.equal(health.state, "inactive");
  assert.equal(health.queued, 2);
  assert.equal(health.line, "capture: INACTIVE (no TORTOISE_API_KEY, 2 queued)");
});

// ── #2100 (review cycle 3): pin the two branches the guards rest on ────────

test("#2100: a pass that ATTEMPTS nothing must not clear the block", () => {
  // Review finding: the `attempted > 0` guard was unpinned — mutating it to
  // `>= 0` kept the suite green, and that guard is the ONLY thing between the
  // measured #2100 box (320 entries, ALL inside their backoff window, so a pass
  // attempts zero) and a self-erasing marker: the next lane would print
  // `capture: DRAINING (320 queued)` instead of the named quota block.
  //
  // MUTATION THAT REDS THIS: `summary.attempted >= 0` (clear on every pass).
  const spool = tmpSpool();
  const sid = "sess-waiting";
  writeSpoolEntry(spool, snapshot(sid));
  // Everything is in its backoff window: nothing is attemptable this pass.
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const meta = JSON.parse(readFileSync(metaPath, "utf8")) as Record<string, unknown>;
  meta.next_attempt_at_ms = Date.now() + 60_000;
  writeFileSync(metaPath, JSON.stringify(meta));
  writeFileSync(
    join(spool, SPOOL_STATUS_FILE),
    JSON.stringify({ version: 1, state: "blocked", status: 402, reason: "quota_exceeded" }),
  );

  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(mockFetch([{ ok: true }]).fetchImpl, spool));
  return (async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "live" }));
    await settle();
    assert.equal(
      readCaptureStatus(spool)?.state,
      "blocked",
      "no attempt means no new evidence — the block stands",
    );
    assert.equal(captureHealthLine(spool, { apiKey: "tt_x" }).state, "blocked");
  })();
});

test("#2100: a bare 402 with no machine-readable code is still a quota block", async () => {
  // Review finding: the `status !== 402` half of `quotaRefusal` was unpinned.
  // It is what names the block for a 402 whose body carries no `detail.code` —
  // a proxy/gateway 402, an older server, or a non-JSON body — which is exactly
  // the acceptance's `402 quota` string. "Cleanup" to `if (code === undefined)
  // return undefined` would record NO block at all for those.
  //
  // MUTATION THAT REDS THIS: `if (code === undefined) return undefined;`
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-bare402"));
  const bare = statusFetch(402, "quota"); // a plain-string detail, no code
  const { lines } = await sessionStartLines(spool, bare.fetchImpl);

  assert.ok(
    lines.some((l) => l.includes("capture: BLOCKED (1 queued, 402 quota)")),
    `a code-less 402 is still the plan's quota: ${JSON.stringify(lines)}`,
  );
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.state, "blocked");
  assert.equal(recorded?.status, 402);
});

test("#14700: the durable record does NOT re-cut a body the transport kept", async () => {
  // ⛔ THE PYTHON TWIN'S P2-5, ON THIS LEG (review finding): `recordOutcome` wrote
  // `detail.slice(0, 500)` into the SHARED `status.json`, re-applying — one layer
  // below the transport — exactly the mid-JSON cut the transport bound exists to
  // remove. Both legs write ONE file, so a body that arrived whole from the Python
  // leg arrived as a 500-char fragment from this one, and `refusalCode` had to
  // recover from a cut this layer made. The ceiling is now the transport's widest
  // arm (`STATUS_DETAIL_CHARS`), not a second, smaller policy.
  //
  // MUTATION THAT REDS THIS: `slice(0, 500)` in the quota/capacity/conflict arms.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-long-402"));
  const long = "the plan allowance for this box is exhausted; " + "x".repeat(600);
  const quota = statusFetch(402, { code: "quota_exceeded", message: long });
  await sessionStartLines(spool, quota.fetchImpl);
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.state, "blocked", JSON.stringify(recorded));
  const detail = recorded?.detail ?? "";
  assert.ok(detail.length > 500, (
    "the durable record cut the body the transport kept: " + String(detail.length)));
  assert.equal(refusalCode(recorded?.status, detail), "quota_exceeded", detail);
});

test("#2100: the SHIPPED ceilings are finite and identical on both legs", () => {
  // The drop-oldest test above supplies its OWN bounds, so both shipped
  // constants could become Infinity and every suite would stay green — the
  // mechanism pinned, the BOUND unpinned. The two legs share one spool
  // directory, so they must also agree on the numbers: a divergence would evict
  // different captures depending on which harness wrote last, and a test on the
  // other leg (`tests/test_capture_spool.py`, which imports these two values
  // through a `node --experimental-strip-types` driver) pins the same pair.
  //
  // The values are deliberately NOT lowered to the size of the measured
  // incident (#2100): a blocked box's captures are the user's data, and
  // evicting them to make a count look better destroys exactly what the retry
  // policy exists to keep. The defect was the INLINE flush, not the ceiling.
  //
  // MUTATION THAT REDS THIS: raise either ceiling here only.
  assert.equal(SPOOL_MAX_ENTRIES, 20000);
  assert.equal(SPOOL_MAX_TOTAL_BYTES, 256 * 1024 * 1024);
});

test("#9599: a BLANK session id never keys a spool entry on nothing", () => {
  // The LOCAL key is an identity too. `getSessionId()` returning a
  // whitespace-only id is TRUTHY, so two different blank-id sessions landed in
  // ONE entry — keyed sha256("   ")[:32] — and the second REPLACED the first's
  // turns (measured). A blank must fall through to the path-anchored id, as an
  // absent one does on the Python leg.
  //
  // MUTATIONS THAT RED THIS: revert `sessionId` to
  // `manager?.getSessionId?.() ?? ""`, or to `normaliseSessionId(...) ?? ""`.
  const spool = tmpSpool();
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(async () => {
    throw new Error("no network in this phase");
  }, spool));

  // Two DIFFERENT sessions, both reporting a blank id.
  pi.handlers.turn_end(
    {},
    mockCtx({ entries: PI_ENTRIES, sessionId: "   ", sessionFile: "/tmp/sessions/a.jsonl" }),
  );
  pi.handlers.turn_end(
    {},
    mockCtx({ entries: PI_ENTRIES, sessionId: "\t", sessionFile: "/tmp/sessions/b.jsonl" }),
  );

  const ids = listSpoolEntries(spool).metas.map((m) => m.session_id);
  assert.equal(ids.length, 2, `two blank-id sessions must not collide: ${JSON.stringify(ids)}`);
  for (const id of ids) {
    assert.ok(typeof id === "string" && id.trim() !== "", `a blank key was stored: ${JSON.stringify(id)}`);
  }
  // Path-anchored and readable, exactly like `__main__._local_session_id`: the
  // stem keeps it legible, the digest disambiguates two same-named files.
  assert.deepEqual(
    ids.slice().sort(),
    [localSessionId("/tmp/sessions/a.jsonl"), localSessionId("/tmp/sessions/b.jsonl")].sort(),
  );
});

test("#9599: the local id is the path-anchored twin of the Python leg", () => {
  // Same derivation as `__main__._local_session_id`: `<stem>-<sha256(path)[:12]>`.
  // The two legs share one spool directory, so a different spelling would split
  // one session across two entries (or collide two onto one).
  const a = localSessionId("/tmp/sessions/2026-01-01_abc.jsonl")!;
  assert.match(a, /^2026-01-01_abc-[0-9a-f]{12}$/, a);
  assert.equal(a, localSessionId("/tmp/sessions/2026-01-01_abc.jsonl"), "stable across calls");
  assert.notEqual(a, localSessionId("/tmp/sessions/other.jsonl"), "two files must not collide");
  assert.equal(localSessionId(undefined), undefined, "no path => no local id");
  assert.equal(localSessionId(""), undefined);
  // ⛔ The two cases a first cut got wrong, both measured against the Python
  // leg on the same paths (they now agree byte-for-byte):
  //   * a TRAILING dot: `Path('a.jsonl.').stem` is 'a.jsonl.', not 'a.jsonl'
  //     (Node's `extname` returns '.' there, so `basename(x, ext)` strips it);
  //   * a LEADING dot is not a suffix ('.gitignore' stays whole).
  assert.ok(localSessionId("/tmp/x/a.jsonl.")!.startsWith("a.jsonl.-"), "trailing-dot stem");
  assert.ok(localSessionId("/tmp/x/.gitignore")!.startsWith(".gitignore-"), "dotfile stem");
});

test("#9599: a REAL session id is still used verbatim for the spool key", () => {
  // The narrow rule must not eat a legitimate id — and it must not silently
  // rewrite it into a path id either.
  const spool = tmpSpool();
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(async () => {
    throw new Error("no network in this phase");
  }, spool));
  for (const real of ["sess-A", "  padded-real  "]) {
    pi.handlers.turn_end(
      {},
      mockCtx({ entries: PI_ENTRIES, sessionId: real, sessionFile: "/tmp/sessions/a.jsonl" }),
    );
    assert.ok(readSpoolEntry(spool, real), `the real id ${JSON.stringify(real)} was rewritten`);
  }
});

test("#9599: the local id resolves SYMLINKS like the Python leg (no split entries)", () => {
  // ⛔ The case a lexical anchor gets wrong, and the reason the digest is taken
  // from the REAL path: a harness that reaches its transcript through a
  // symlinked directory (and on macOS every /tmp path, since /tmp ->
  // /private/tmp) must produce the SAME key as the Python leg writing the
  // resolved path — otherwise one session lands in two spool entries.
  //
  // MUTATION THAT REDS THIS: anchor on `resolvePath(sessionFile)` only.
  const root = mkdtempSync(join(tmpdir(), "capture-sym-"));
  const real = join(root, "real");
  mkdirSync(real, { recursive: true });
  const realFile = join(real, "session.jsonl");
  writeFileSync(realFile, "x");
  const linkDir = join(root, "link_dir");
  symlinkSync(real, linkDir);
  const viaLink = join(linkDir, "session.jsonl");

  const throughLink = localSessionId(viaLink)!;
  assert.equal(throughLink, localSessionId(realFile), "a symlinked dir split the key");
  // ...and the STEM still comes from the path the caller gave (Python's
  // `Path(p).stem`): a symlinked FILE keeps its own basename.
  const fileLink = join(root, "filelink.jsonl");
  symlinkSync(realFile, fileLink);
  assert.match(localSessionId(fileLink)!, /^filelink-[0-9a-f]{12}$/,
    "the stem must come from the ORIGINAL path, not the resolved one");
});

test("#9599: a not-yet-created transcript under a symlink still keys like Python", () => {
  // `realpathSync` throws ENOENT for a missing LEAF, while Python's
  // `Path.resolve()` (strict=False) resolves the longest EXISTING prefix and
  // appends the rest. Falling back to the lexical resolve there would key the
  // pre-creation spool entry differently from the post-creation one — one
  // session, two entries — on exactly the hook path that spools before its
  // transcript exists.
  //
  // MUTATION THAT REDS THIS: on the catch, fall back to `resolvePath(file)`.
  const root = mkdtempSync(join(tmpdir(), "capture-missing-"));
  const real = join(root, "real");
  mkdirSync(real, { recursive: true });
  const linkDir = join(root, "link_dir");
  symlinkSync(real, linkDir);
  const missing = join(linkDir, "not_created_yet.jsonl");
  const created = join(real, "not_created_yet.jsonl");

  assert.equal(localSessionId(missing), localSessionId(created),
    "the not-yet-existent leaf was anchored differently from its real path");
  // A wholly non-existent path is still anchored (lexically) rather than throwing.
  assert.match(localSessionId(join(root, "a", "b", "c.jsonl"))!, /^c-[0-9a-f]{12}$/);
});

// ── #14342 D2 (#12483 / #12487) — the spool cannot lie ─────────────────────────
// The Python twin is `tests/test_12483_12487_spool_integrity.py`; both legs drain
// ONE `entries/` directory, so a rule stated on only one of them is a rule the
// other can defeat.

test("a retained UNREADABLE entry counts against the byte ceiling (#12483)", () => {
  // The measured defect: both ceilings computed the spool's size from PARSED
  // metas, and an unreadable entry's turn log keeps its live `.turns.jsonl` name
  // so `orphanPaths` does not see it either. Nothing counted it — `entries/` held
  // 5,228 bytes and `spoolSaturated(maxTotalBytes: 1000)` returned FALSE, so
  // writes were admitted past the ceiling with no refusal and no SATURATED.
  //
  // MUTATION THAT REDS THIS: drop `unreadableEntryBytes` from
  // `saturatedForMetas`'s total (the pre-fix arithmetic) -> false.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const filed = join(spool, "entries", `${entryKey("sess-filed")}.meta.json`);
  writeFileSync(
    filed,
    JSON.stringify({
      version: 1,
      session_id: "sess-filed",
      capture_key: "K",
      filed_key: "K",
      capture_lane: "hook",
      filed_lane: "hook",
    }),
  );
  writeFileSync(join(spool, "entries", `${entryKey("sess-filed")}.turns.jsonl`),
    '{"role":"user","content":"x"}\n');
  const locked = join(spool, "entries", `${entryKey("sess-locked")}.meta.json`);
  writeFileSync(locked, JSON.stringify({ version: 1, session_id: "sess-locked" }));
  writeFileSync(join(spool, "entries", `${entryKey("sess-locked")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y".repeat(5000) })}\n`);
  chmodSync(locked, 0o000);
  try {
    const bounds = { maxEntries: 1000, maxTotalBytes: 1000, maxEntryBytes: 1 << 20 };
    assert.equal(spoolSaturated(spool, bounds), true,
      "the byte ceiling must ENFORCE against a retained-unreadable entry");
    assert.deepEqual(pruneSpool(spool, undefined, bounds), [],
      "and nothing evictable may be spent for room that cannot be made");
    assert.equal(existsSync(filed), true, "the filed entry is not destroyed for nothing");
  } finally {
    if (existsSync(locked)) chmodSync(locked, 0o600);
  }
});

test("the health line reaches the same SATURATED verdict (#12483)", () => {
  // The other ceiling READER: a box whose spool cannot grow must not print a
  // healthy line. MUTATION THAT REDS THIS: drop `unreadableBytes` from
  // `healthScan`'s return (or the pass-through in `spoolHealthLine`).
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const locked = join(spool, "entries", `${entryKey("sess-locked")}.meta.json`);
  writeFileSync(locked, JSON.stringify({ version: 1, session_id: "sess-locked" }));
  writeFileSync(join(spool, "entries", `${entryKey("sess-locked")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y".repeat(5000) })}\n`);
  chmodSync(locked, 0o000);
  try {
    const health = captureHealthLine(spool, {
      bounds: { maxEntries: 1000, maxTotalBytes: 1000, maxEntryBytes: 1 << 20 },
    });
    assert.equal(health.state, "saturated", health.line);
  } finally {
    if (existsSync(locked)) chmodSync(locked, 0o600);
  }
});

test("an ordinary spool is unaffected by the retained-bytes term (#12483)", () => {
  // The other direction: the counted term is zero when nothing is unreadable.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-a"));
  assert.equal(
    spoolSaturated(spool, { maxEntries: 10, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 }),
    false,
  );
});

test("the writer QUARANTINES a diverged snapshot instead of overwriting (#12487)", () => {
  // Measured on the Python twin (the same code): with an unreadable meta beside a
  // six-turn log, one snapshot carrying a single turn returned `written: true`,
  // the log fell from 6 lines to 1, and the filing stamp was wiped. The stored
  // turns are now QUARANTINED (bytes preserved, still counted) and the entry is
  // resynced — never overwritten.
  //
  // MUTATION THAT REDS THIS: restore
  // `prior = JSON.parse(readFileSync(metaPath, "utf8"))` (the pre-fix read).
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-w";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(
    metaPath,
    JSON.stringify({
      version: 1,
      session_id: sid,
      capture_key: "OLDKEY",
      filed_key: "OLDKEY",
      capture_lane: "hook",
      filed_lane: "hook",
    }),
  );
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  chmodSync(metaPath, 0o000);
  try {
    const res = writeSpoolEntry(spool, snapshot(sid, stored.slice(0, 1)));
    assert.equal(res.written, true, "the entry must be able to RESYNC");
    assert.equal(res.discards.at(-1)?.reason, DISCARD_META_UNREADABLE);
    assert.equal(res.discards.at(-1)?.retained, true);
    assert.match(res.discards.at(-1)?.detail ?? "", /QUARANTINED/);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  const orphans = readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan"));
  assert.equal(orphans.length, 1, "every stored turn survives — on disk, off the queue");
  assert.equal(readFileSync(join(spool, "entries", orphans[0]!), "utf8").split("\n").filter(Boolean).length, 6);
  assert.equal(readSpoolEntry(spool, sid)?.turns_count, 1, "and the entry is repaired");
});

test("the writer APPENDS to a live session it could not read (#12487)", () => {
  // A live session grows every turn. When the snapshot provably EXTENDS the
  // stored log an append destroys nothing, so it is admitted — refusing here
  // would turn one corrupt byte into an ongoing silent loss.
  //
  // MUTATION THAT REDS THIS: refuse every unusable-prior write (the naive
  // reading of #12487) -> `written` is false and the new turn is lost.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-live";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid, filed_key: "K" }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  chmodSync(metaPath, 0o000);
  try {
    const grown = [...stored, { role: "assistant" as const, content: "new" }];
    const res = writeSpoolEntry(spool, snapshot(sid, grown));
    assert.equal(res.written, true);
    assert.equal(res.discards.at(-1)?.retained, true);
    assert.match(res.discards.at(-1)?.detail ?? "", /APPENDED/);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(readFileSync(logPath, "utf8").split("\n").filter(Boolean).length, 7);
  assert.notEqual(readSpoolEntry(spool, sid), undefined, "the entry is repaired");
});

test("the writer REFUSES when it cannot read the LOG either (#12487)", () => {
  // Nothing about the entry is knowable, and a resync would MOVE a conversation
  // no surface could then deliver. Refuse; leave it byte-identical.
  //
  // MUTATION THAT REDS THIS: drop the `TURNS_UNREADABLE` arm -> the writer
  // quarantines (moves) a log it never read.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-hidden";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = [{ role: "user" as const, content: "hi" }];
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  chmodSync(metaPath, 0o000);
  chmodSync(logPath, 0o000);
  try {
    const res = writeSpoolEntry(spool, snapshot(sid, [...stored, { role: "assistant" as const, content: "new" }]));
    assert.equal(res.written, false);
    assert.equal(res.discards.at(-1)?.reason, DISCARD_META_UNREADABLE);
    assert.equal(res.discards.at(-1)?.retained, true);
    assert.match(res.discards.at(-1)?.detail ?? "", /REFUSED/);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
    if (existsSync(logPath)) chmodSync(logPath, 0o600);
  }
  assert.equal(
    readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length,
    0,
    "a log this process could not read must never be moved aside",
  );
  assert.equal(readFileSync(logPath, "utf8").split("\n").filter(Boolean).length, 1);
});

test("the writer REFUSES when ONLY the LOG cannot be read (#14347 cycle-3 F1)", () => {
  // The LOG axis is an axis, not a sub-case of the META one. A READABLE meta
  // beside an UNREADABLE turn log used to skip the `TURNS_UNREADABLE` guard —
  // its only reader sat inside `if (unusablePrior)` — so `stored` was `[]`,
  // `extendsStored` was false, and the write reached `atomicWrite(logPath,
  // logText)`: a rename inside a writable directory needs no read permission on
  // the target, so the log was REPLACED by the snapshot with `written: true` and
  // no record at all. Mirrors
  // `test_the_writer_refuses_when_ONLY_the_LOG_cannot_be_read`.
  //
  // MUTATION THAT REDS THIS: re-nest the guard inside `if (unusablePrior)` (or
  // drop it) -> `written` is true and the log falls from 2 lines to 1.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-log-only";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(
    metaPath,
    JSON.stringify({ version: 1, session_id: sid, content_digest: "stale-digest" }),
  );
  const stored = [
    { role: "user" as const, content: "one" },
    { role: "assistant" as const, content: "two" },
  ];
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  const metaBefore = readFileSync(metaPath, "utf8");
  chmodSync(logPath, 0o000);
  try {
    const res = writeSpoolEntry(
      spool,
      snapshot(sid, [{ role: "assistant" as const, content: "only this one" }]),
    );
    assert.equal(res.written, false, "a log it could not read is never overwritten");
    assert.ok(res.discards.length > 0, "a refusal must be recorded, not silent");
    assert.equal(res.discards.at(-1)?.reason, DISCARD_META_UNREADABLE);
    assert.equal(res.discards.at(-1)?.retained, true);
    assert.match(res.discards.at(-1)?.detail ?? "", /REFUSED/);
    assert.match(res.discards.at(-1)?.detail ?? "", /turn log could not be read/);
  } finally {
    if (existsSync(logPath)) chmodSync(logPath, 0o600);
  }
  assert.equal(
    readFileSync(logPath, "utf8").split("\n").filter(Boolean).length,
    stored.length,
    "the stored turns are byte-identical after the refusal",
  );
  assert.equal(readFileSync(metaPath, "utf8"), metaBefore, "the readable meta is not rewritten either");
  assert.equal(
    readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length,
    0,
    "a log this process could not read must never be moved aside",
  );
});

test("a growth of an unreadable entry is counted ONCE (#14347 F2)", () => {
  // `prior === undefined` is not "nothing is on disk": in the UNUSABLE arm the
  // entry occupies bytes while its meta cannot be read. Passing
  // `replacesSessionId: undefined` counted it twice — retained bytes PLUS a
  // full-entry projection never subtracted — so a growth under the ceiling was
  // REFUSED while the health line called the same spool healthy. Mirrors
  // `test_a_growth_of_an_unreadable_entry_is_counted_ONCE`.
  //
  // MUTATION THAT REDS THIS: `replacesSessionId: prior ? snapshot.sessionId :
  // undefined` (the pre-fix line) -> `written` is false.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-growth";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid, filed_key: "OLDKEY" }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  const grown = [...stored, { role: "assistant" as const, content: "turn-6" }];

  // The size this write really lands, measured on a twin spool.
  const probe = tmpSpool();
  writeSpoolEntry(probe, snapshot(sid, grown), { maxEntries: 100, maxTotalBytes: 10_000_000, maxEntryBytes: 100_000 });
  const projected = spoolEntryBytes(probe, sid);
  const bounds = { maxEntries: 100, maxTotalBytes: projected + 8, maxEntryBytes: 100_000 };

  chmodSync(metaPath, 0o000);
  let written = false;
  try {
    written = writeSpoolEntry(spool, snapshot(sid, grown), bounds).written;
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(written, true, "the replaced entry must be subtracted from the projection");
  // The admitted entry is now READABLE (the write repaired it), so the health
  // line must reach the same "room" verdict rather than contradicting the write.
  assert.equal(
    spoolSaturated(spool, bounds),
    false,
    "the writer admitted the write, so the health line must not read SATURATED",
  );
});

test("a REFUSED write does not quarantine the log it refuses to replace (#14347 F3)", () => {
  // On the diverging disposition the writer used to move the stored log aside
  // BEFORE the guards decided, so a REFUSED write had already renamed the only
  // addressable copy of the transcript its own refusal text promised was kept.
  //
  // MUTATION THAT REDS THIS: call `quarantineLog(logPath)` inside the
  // `unusablePrior` block, above the guards.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-refused";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  chmodSync(metaPath, 0o000);
  try {
    const res = writeSpoolEntry(spool, snapshot(sid, stored.slice(0, 1)), {
      maxEntries: 100,
      maxTotalBytes: 1,
      maxEntryBytes: 100_000,
    });
    assert.equal(res.written, false);
    assert.equal(res.discards.at(-1)?.reason, DISCARD_SPOOL_SATURATED);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(
    readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length,
    0,
    "a refused write must leave the entry byte-identical",
  );
  assert.equal(readFileSync(logPath, "utf8").split("\n").filter(Boolean).length, 6);
});

// ── cycle 2 — the seams the THIRD state opens (#14347 review) ─────────────────
// The three-state prior read (OK / ABSENT / UNUSABLE) is right; these pin the
// places where the NEW state still met arithmetic and control flow written for
// the old two. The Python twins are in `tests/test_12483_12487_spool_integrity.py`.

test("a byte-bearing log that parses to ZERO turns is QUARANTINED, not overwritten (#14347 cyc2)", () => {
  // The gate on the diverging disposition is BYTES, not PARSED TURNS. `stored` is
  // the parsed list, so a log that has bytes but yields zero turns — a torn first
  // append, a foreign format — left `divergentTurns === 0`, skipped the
  // quarantine and was OVERWRITTEN: `written: true`, no record, no `.orphan`.
  // That is #12487's own signature.
  //
  // MUTATION THAT REDS THIS: gate the quarantine on `divergentTurns > 0` ->
  // `written` is true with no record and the stored bytes are replaced.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-zero";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const foreign = '{"note":"half-written"}\n[1,2,3]\n';
  writeFileSync(logPath, foreign);
  chmodSync(metaPath, 0o000);
  let res: ReturnType<typeof writeSpoolEntry>;
  try {
    res = writeSpoolEntry(spool, snapshot(sid));
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  const orphans = readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan"));
  assert.equal(res.written, true);
  assert.equal(orphans.length, 1, "the stored bytes must be PRESERVED, not overwritten");
  assert.equal(readFileSync(join(spool, "entries", orphans[0]!), "utf8"), foreign);
  const detail = res.discards.at(-1)?.detail ?? "";
  assert.match(detail, /QUARANTINED/);
  assert.doesNotMatch(detail, /\(none\)/, "the record must name the file it preserved");
});

test("a FAILED quarantine refuses instead of overwriting the log (#14347 F4 twin)", () => {
  // `quarantineLog` returns `undefined` for TWO outcomes — "nothing to keep" and
  // "the rename FAILED" — and the writer used to accept `undefined` and fall
  // through to `atomicWrite` over the still-present log: a DESTRUCTION disclosed
  // as `retained: true`. A log that still has bytes after a failed quarantine is
  // the third disposition: REFUSE, entry byte-identical.
  //
  // The failure is produced the way a real one happens: `entries/` is read-only,
  // so the rename gets EACCES while every read still works.
  //
  // MUTATION THAT REDS THIS: accept `undefined` from `quarantineLog` without
  // checking that the log is gone -> `written` is true and the six stored turns
  // are replaced by one.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-unmovable";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  const metaBefore = readFileSync(metaPath, "utf8");
  chmodSync(metaPath, 0o000);
  chmodSync(join(spool, "entries"), 0o500);
  let res: ReturnType<typeof writeSpoolEntry>;
  try {
    res = writeSpoolEntry(spool, snapshot(sid, stored.slice(0, 1)));
  } finally {
    chmodSync(join(spool, "entries"), 0o700);
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(res.written, false);
  assert.equal(res.discards.at(-1)?.retained, true);
  assert.match(res.discards.at(-1)?.detail ?? "", /could not be linked aside/);
  assert.equal(
    readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length,
    0,
  );
  assert.equal(
    readFileSync(logPath, "utf8").split("\n").filter(Boolean).length,
    stored.length,
    "a quarantine that failed must never be followed by an overwrite of the log",
  );
  assert.equal(readFileSync(metaPath, "utf8"), metaBefore, "the meta is byte-identical");
  assert.doesNotMatch(readFileSync(metaPath, "utf8"), /terminal_failure/);
});

test("the COUNT ceiling counts retained-unreadable entries (#12483, both ceilings)", () => {
  // #12483 says the entry was invisible to BOTH ceilings; only the byte axis was
  // fixed first. `metas.length` cannot see an unreadable meta, so six unreadable
  // entries against `maxEntries: 3` read as no entries at all.
  //
  // MUTATION THAT REDS THIS: drop `unreadableCount` from `parsedCount` -> false
  // with six entries on disk and a ceiling of three.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const locked: string[] = [];
  for (let i = 0; i < 6; i += 1) {
    const sid = `sess-u${i}`;
    const path = join(spool, "entries", `${entryKey(sid)}.meta.json`);
    writeFileSync(path, JSON.stringify({ version: 1, session_id: sid }));
    writeFileSync(join(spool, "entries", `${entryKey(sid)}.turns.jsonl`),
      '{"role":"user","content":"x"}\n');
    locked.push(path);
  }
  try {
    for (const path of locked) chmodSync(path, 0o000);
    assert.equal(
      spoolSaturated(spool, { maxEntries: 3, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 }),
      true,
    );
  } finally {
    for (const path of locked) if (existsSync(path)) chmodSync(path, 0o600);
  }
});

test("a replacement OVER the count ceiling is REFUSED (#14347 cyc2)", () => {
  // `entryOnDisk` is the BYTE answer; the COUNT answer is the POST-WRITE entry
  // count. ⛔ This row originally asserted a refusal AT the ceiling, and that
  // assertion encoded a defect: `addsEntry: prior === undefined` was written
  // when `parsedCount` was `metas.length` alone, and `parsedCount` later became
  // `metas.length + unreadableCount`, so an unreadable entry was counted by BOTH
  // operands and a replacement that adds no entry was refused on a spool the
  // health line called relievable — permanently, because the refusal stamp
  // replays. At `maxEntries: 2` on two stems the replacement is correctly
  // ADMITTED (the sibling row above pins that); what is refused is one entry
  // OVER, which is what this row now pins.
  //
  // MUTATION THAT REDS THIS: drop `unreadableCount` from `parsedCount`
  // (`parsedCount = metas.length`) -> `metas.length = 2` with `addsEntry` 0 makes
  // `2 <= 2` and the write is ADMITTED at `parsedCount = 3 > 2`.
  //
  // ⛔ NOT `addsEntry: false`: with `parsedCount = 3` and NO filed entry the floor
  // refuses independently of that operand, so no value of it can admit here —
  // naming it was an attribution defect (cycle-6 finding 4, measured GREEN). The
  // operand is guarded by the AT-the-ceiling row above and by
  // `an orphan cannot relieve a COUNT ceiling`.
  //
  // ⛔ THREE STEMS ON PURPOSE. At `maxEntries: 1` with a single readable plus a
  // single unreadable stem, `parsedCount` (2) is over the ceiling with or
  // without the count term, so the row could not discriminate the operand at
  // all (measured — #14347 review P3).
  const spool = tmpSpool();
  for (const sid of ["sess-a", "sess-b"]) writeSpoolEntry(spool, snapshot(sid));
  const locked = join(spool, "entries", `${entryKey("sess-locked")}.meta.json`);
  writeFileSync(locked, JSON.stringify({ version: 1, session_id: "sess-locked" }));
  writeFileSync(join(spool, "entries", `${entryKey("sess-locked")}.turns.jsonl`),
    '{"role":"user","content":"x"}\n');
  const bounds = { maxEntries: 2, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };
  chmodSync(locked, 0o000);
  try {
    const res = writeSpoolEntry(spool, snapshot("sess-locked"), bounds);
    assert.equal(
      res.written,
      false,
      "with no filed entry to evict, a replacement over the ceiling is refused",
    );
    assert.equal(res.discards.at(-1)?.reason, DISCARD_SPOOL_SATURATED);
  } finally {
    if (existsSync(locked)) chmodSync(locked, 0o600);
  }
});

test("a resync that could not KEEP its orphan is refused BEFORE the rename (#14347 cyc2)", () => {
  // The quarantine happens after the admission decision, so the bytes that become
  // the `.orphan` were in neither `entryBytes` nor the replaced entry's size — an
  // admitted resync could land the spool over the ceiling and the `pruneSpool` on
  // the SAME call would evict the orphan it had just promised to keep.
  //
  // MUTATION THAT REDS THIS: drop `pendingOrphanBytes` from the admission call ->
  // the write is admitted and the stored six turns are reaped by the prune that
  // follows it.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-o";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: "z".repeat(100) }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  const before = readFileSync(logPath, "utf8");
  const bounds = {
    maxEntries: 1000,
    maxTotalBytes: Buffer.byteLength(before) + 50,
    maxEntryBytes: 1 << 20,
  };
  chmodSync(metaPath, 0o000);
  let res: ReturnType<typeof writeSpoolEntry>;
  try {
    assert.equal(spoolSaturated(spool, bounds), false,
      "the premise: today's bytes alone are under the ceiling");
    res = writeSpoolEntry(spool, snapshot(sid, stored.slice(0, 1)), bounds);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(res.written, false);
  assert.equal(readFileSync(logPath, "utf8"), before);
  assert.equal(readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length, 0);
});

test("a CORRUPT meta is counted by a READ-ONLY probe (#14347 cyc2)", () => {
  // The admission probe must not repair, so it scans with `repair: false` — and
  // the corrupt arm used to `continue` before collecting anything, which would
  // have made a stop-repairing fix silently stop COUNTING.
  //
  // MUTATION THAT REDS THIS: collect corrupt stems only under `repair` -> false,
  // with 5,000 bytes on disk and nothing counted.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const metaPath = join(spool, "entries", `${entryKey("sess-corrupt")}.meta.json`);
  writeFileSync(metaPath, "{ this is not json");
  writeFileSync(join(spool, "entries", `${entryKey("sess-corrupt")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y".repeat(5000) })}\n`);
  const bounds = { maxEntries: 1000, maxTotalBytes: 1000, maxEntryBytes: 1 << 20 };
  assert.equal(spoolSaturated(spool, bounds, {}, { repair: false }), true);
  assert.equal(existsSync(metaPath), true, "a read-only probe must not touch the entry");
  assert.equal(readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length, 0);
});

// ── cycle 3 — the floor's LOOP, the ledger's timing, and the meta-less log ──
//
// Three findings from the review at `9de49e36b801`, each a seam opened by the
// FIX for the previous one. Mirrors `tests/test_12483_12487_spool_integrity.py`.

test("prune stops at the COUNT ceiling when the byte ceiling is unreachable (#14347 cyc3)", () => {
  // `bytesReachable` false means no eviction can bring the byte term under
  // `maxTotalBytes` (the permanent classes alone are over it), so a loop still
  // testing `total <= maxTotalBytes` never stops on that axis: it evicted EVERY
  // filed entry to relieve one count slot and was still over the byte ceiling
  // afterwards — #10175 ("refuse new work, never destroy the queue to admit it")
  // violated from inside the guard added to enforce it.
  //
  // MUTATION THAT REDS THIS: restore the loop break
  // `count <= bounds.maxEntries && total <= bounds.maxTotalBytes` -> all five
  // filed entries are unlinked and only the undelivered one survives.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const seed = (sid: string, stamp: string, filed: boolean, payload: string) => {
    const markers = filed
      ? { capture_key: "K", filed_key: "K", capture_lane: "hook", filed_lane: "hook" }
      : { capture_key: "U" };
    writeFileSync(
      join(dir, `${entryKey(sid)}.meta.json`),
      JSON.stringify({
        version: 1,
        session_id: sid,
        ...markers,
        updated_at: stamp,
        created_at: stamp,
      }),
    );
    writeFileSync(
      join(dir, `${entryKey(sid)}.turns.jsonl`),
      `${JSON.stringify({ role: "user", content: payload })}\n`,
    );
  };
  for (let i = 0; i < 5; i += 1) seed(`sess-f${i}`, `2026-01-01T00:00:0${i}Z`, true, "x");
  seed("sess-undelivered", "2026-01-01T00:00:09Z", false, "y".repeat(2000));

  const bounds = { maxEntries: 3, maxTotalBytes: 1000, maxEntryBytes: 1 << 20 };
  const discards = pruneSpool(spool, undefined, bounds);

  assert.equal(
    discards.length,
    3,
    `counting six entries against maxEntries=3 needs exactly three evictions; prune spent ${discards.length}`,
  );
  assert.equal(
    existsSync(join(dir, `${entryKey("sess-undelivered")}.meta.json`)),
    true,
    "an undelivered entry is never evicted to make room (capture-loss)",
  );
  assert.deepEqual(
    [0, 1, 2, 3, 4].map((i) => existsSync(join(dir, `${entryKey(`sess-f${i}`)}.meta.json`))),
    [false, false, false, true, true],
    "oldest-first, and only the count overage",
  );
  const surviving = ["sess-f3", "sess-f4", "sess-undelivered"].reduce(
    (sum, sid) => sum + spoolEntryBytes(spool, sid),
    0,
  );
  assert.ok(
    surviving > bounds.maxTotalBytes,
    `the byte ceiling was NOT reached by any of those evictions: ${surviving}`,
  );
});

test("a REFUSED append records NOTHING about the append it could not do (#14347 cyc3)", () => {
  // Measured on the Python twin (the same code): a saturated spool returned
  // `[<"the write APPENDED 1 new turn(s)">, <spool_saturated refusal>]` for a
  // write that never happened.
  //
  // ⛔ The fixture is genuinely OVER the ceiling. With one `chmod(0o000)` entry
  // alone at `maxEntries: 1` the spool is exactly AT it, and a REPLACEMENT adds
  // no entry — so after the cycle-5 finding-1 fix that write is correctly
  // ADMITTED and this row could no longer reach the refusal whose ledger it is
  // about. The readable entry beside it is what puts the count over.
  //
  // MUTATION THAT REDS THIS: emit the append record inside the `unusablePrior`
  // arm (above the admission guard) -> the detail claims an append the write did
  // not perform.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const other = "sess-other";
  writeFileSync(
    join(spool, "entries", `${entryKey(other)}.meta.json`),
    JSON.stringify({ version: 1, session_id: other }),
  );
  writeFileSync(
    join(spool, "entries", `${entryKey(other)}.turns.jsonl`),
    [{ role: "user" as const, content: "x" }].map((t) => `${JSON.stringify(t)}\n`).join(""),
  );
  const sid = "sess-w";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  chmodSync(metaPath, 0o000);
  let res;
  try {
    const bounds = { maxEntries: 1, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };
    res = writeSpoolEntry(spool, snapshot(sid, [...stored, { role: "assistant", content: "new" }]), bounds);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(
    res.written,
    false,
    "one readable + one unreadable entry at maxEntries=1 is over the ceiling",
  );
  assert.equal(res.discards.at(-1)?.reason, DISCARD_SPOOL_SATURATED);
  assert.equal(
    res.discards.some((d) => (d.detail ?? "").includes("APPENDED")),
    false,
    `the ledger must not claim a write that was refused: ${JSON.stringify(res.discards)}`,
  );
  assert.equal(
    readFileSync(logPath, "utf8").split("\n").filter(Boolean).length,
    6,
    "and the log is byte-identical — which is what makes that claim false",
  );
});

test("one session RECORDS BOTH its append and its later quarantine (#14347 cyc3)", () => {
  // The dedupe key is `(session_id, reason)` plus the stamp, and both
  // dispositions use `DISCARD_META_UNREADABLE`: one shared stamp made the second a
  // "repeat" of the first. Measured on the Python twin: a session that appended
  // on turn N and diverged after a compaction had its QUARANTINE record
  // swallowed, leaving the earlier "APPENDED … and overwrote nothing" as the
  // ledger's account of turns that had just left the live queue for an `.orphan`.
  //
  // MUTATION THAT REDS THIS: give both records the same `unusable-meta:<sid>`
  // stamp -> the second is suppressed and the ledger holds no QUARANTINED line.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-w";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = Array.from({ length: 6 }, (_, i) => ({ role: "user" as const, content: `turn-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));
  chmodSync(metaPath, 0o000);
  let second;
  try {
    const first = writeSpoolEntry(spool, snapshot(sid, [...stored, { role: "assistant", content: "new" }]));
    assert.equal(first.written, true);
    assert.match(first.discards.at(-1)?.detail ?? "", /APPENDED/);
    // The repaired meta is corrupted again: the SAME live session, still
    // unreadable, now DIVERGING (a compaction moved the window).
    chmodSync(metaPath, 0o000);
    second = writeSpoolEntry(spool, snapshot(sid, [{ role: "user", content: "compacted" }]));
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(second.written, true);
  assert.match(
    second.discards.at(-1)?.detail ?? "",
    /QUARANTINED/,
    `the quarantine is a DIFFERENT event and must be recorded: ${JSON.stringify(second.discards)}`,
  );
  const details = readDiscards(spool).map((d) => d.detail ?? "");
  assert.ok(details.some((d) => d.includes("APPENDED")), JSON.stringify(details));
  assert.ok(details.some((d) => d.includes("QUARANTINED")), JSON.stringify(details));
  const orphans = readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan"));
  assert.equal(orphans.length, 1, JSON.stringify(orphans));
  assert.equal(
    readFileSync(join(spool, "entries", orphans[0]!), "utf8").split("\n").filter(Boolean).length,
    7,
    "the turns that left the live queue are ON DISK — six stored plus the appended one",
  );
});

test("a META-LESS turn log is QUARANTINED, not overwritten (#14347 cyc3)", () => {
  // The writer stores the log BEFORE the meta, and `discardEntry` unlinks the meta
  // FIRST — so an ENOSPC or a failed second unlink leaves a byte-bearing
  // `.turns.jsonl` with no meta. Read as a fresh session it was REPLACED with no
  // record and no `.orphan`: #12487's destroy, one state over.
  //
  // MUTATION THAT REDS THIS: `priorRead.state !== PRIOR_META_ABSENT` (the pre-fix
  // occupancy test) -> written true, one line in the log, no record, no orphan.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const sid = "sess-orphan";
  const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
  const stray = Array.from({ length: 3 }, (_, i) => ({ role: "user" as const, content: `orphan-${i}` }));
  writeFileSync(logPath, stray.map((t) => `${JSON.stringify(t)}\n`).join(""));
  assert.equal(existsSync(join(dir, `${entryKey(sid)}.meta.json`)), false);

  const res = writeSpoolEntry(spool, snapshot(sid, [{ role: "user", content: "fresh" }]));
  assert.equal(res.written, true);
  assert.match(res.discards.at(-1)?.detail ?? "", /QUARANTINED/);
  assert.match(
    res.discards.at(-1)?.detail ?? "",
    /ABSENT/,
    "the record says which state was found, not that a meta it never saw 'could not be read'",
  );
  const orphans = readdirSync(dir).filter((n) => n.includes(".orphan"));
  assert.equal(orphans.length, 1, JSON.stringify(orphans));
  assert.equal(
    readFileSync(join(dir, orphans[0]!), "utf8").split("\n").filter(Boolean).length,
    3,
    "every stored turn survives — on disk, even though it left the queue",
  );
  assert.equal(
    readFileSync(logPath, "utf8").split("\n").filter(Boolean).length,
    1,
    "the live log now holds only this snapshot",
  );
});

test("the writer APPENDS to a meta-less log it could reconcile (#14347 cyc3)", () => {
  // The append is PROVABLE here too: the log path comes from the caller's session
  // id, so a snapshot that extends the stored turns destroys nothing.
  //
  // MUTATION THAT REDS THIS: the pre-fix occupancy test -> the log is overwritten
  // (3 lines -> 1) with no record.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const sid = "sess-orphan";
  const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
  const stored = Array.from({ length: 2 }, (_, i) => ({ role: "user" as const, content: `orphan-${i}` }));
  writeFileSync(logPath, stored.map((t) => `${JSON.stringify(t)}\n`).join(""));

  const res = writeSpoolEntry(
    spool,
    snapshot(sid, [...stored, { role: "assistant", content: "new" }]),
  );
  assert.equal(res.written, true);
  assert.match(res.discards.at(-1)?.detail ?? "", /APPENDED/);
  assert.equal(readFileSync(logPath, "utf8").split("\n").filter(Boolean).length, 3);
  assert.equal(readdirSync(dir).filter((n) => n.includes(".orphan")).length, 0);
});

test("a meta-less turn log is COUNTED by both ceilings (#14347 cyc3)", () => {
  // Nothing counted a lone `.turns.jsonl`: not in `metas` (no meta), not in
  // `unreadable` (built from `.meta.json` names), not in `orphanPaths` (matches
  // only `.orphan`). Measured on the Python twin: 5,000 bytes on disk with
  // `maxTotalBytes=1000` answering not-saturated and a health line reading
  // `draining`.
  //
  // MUTATION THAT REDS THIS: drop the stray-log stems from `listSpoolEntries`'s
  // third element -> both verdicts flip back.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  writeFileSync(
    join(spool, "entries", `${entryKey("sess-orphan")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y".repeat(5000) })}\n`,
  );

  const byteBounds = { maxEntries: 1000, maxTotalBytes: 1000, maxEntryBytes: 1 << 20 };
  assert.equal(spoolSaturated(spool, byteBounds), true);
  assert.equal(captureHealthLine(spool, { bounds: byteBounds }).state, "saturated");

  const countBounds = { maxEntries: 1, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };
  assert.equal(
    spoolSaturated(spool, countBounds),
    true,
    "a lone turn log is an entry the COUNT ceiling cannot see without this",
  );
});

test("the WRITER and the health line AGREE on a meta-less turn log (#14347 cyc4 P1)", () => {
  // `listSpoolEntries` counts a byte-bearing `.turns.jsonl` with no meta, so a
  // lone log IS in the real count. The cheap admission listing read its count
  // from `*.meta.json` NAMES only, so it could not see that class — and its own
  // docstring's guarantee ("both numbers here are UPPER bounds … which makes
  // 'under both ceilings here' a proof of 'not saturated there'") was false for
  // the count term once cycle 3 introduced the class. Measured at the cycle-4
  // head: one meta-less log with `maxEntries: 1` gives `spoolSaturated === true`
  // and health `saturated`, while `writeSpoolEntry` returned `written: true` with
  // `discards: []`.
  //
  // That is the same two-reader disagreement cycle-2 finding 4 fixed on the BYTE
  // axis, reopened on the COUNT axis by the shape an ENOSPC actually produces —
  // the writer stores the log BEFORE the meta.
  //
  // MUTATION THAT REDS THIS: drop the `logStems`/`metaStems` exit from
  // `cheapSpoolScan` (count `*.meta.json` names only) -> the cheap exit answers
  // "under both ceilings" and the write is ADMITTED while the health line says
  // SATURATED.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  writeFileSync(
    join(spool, "entries", `${entryKey("sess-stray")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y".repeat(10) })}\n`,
  );
  const bounds = { maxEntries: 1, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };

  assert.equal(spoolSaturated(spool, bounds), true, "the premise: the FULL scan counts the lone log");
  assert.equal(
    captureHealthLine(spool, { bounds }).state,
    "saturated",
    "the premise: so the health line says so too",
  );

  const res = writeSpoolEntry(
    spool,
    { ...snapshot("sess-fresh"), turns: [{ role: "user", content: "n" }] },
    bounds,
  );

  assert.equal(res.written, false, "the writer must not admit what the health line calls saturated");
  assert.equal(res.discards[res.discards.length - 1].reason, "spool_saturated");
});

test("the cheap listing COUNTS a meta-less log (#14347 cyc4 P1, cyc5 P2)", () => {
  // The fast exit's COUNT is the real count, not the meta-name count:
  // `listSpoolEntries` counts `metas + unreadable + corrupt + strayLogs`, and
  // every `.meta.json` NAME falls in exactly one of the first three — so the
  // fourth needs the LOG names, which the same listing already has. A number
  // that omits it is an UNDER-count, the direction that admits a write the real
  // predicate refuses.
  //
  // ⛔ COUNTED, NOT DECLINED (#14347 review, cycle 5, P2): declining the whole
  // directory also fixed the under-count, but nothing reaps a meta-less log, so
  // one abandoned session turned the fast path off for every later turn.
  //
  // MUTATION THAT REDS THIS: count `*.meta.json` names only -> `{ names: 0, … }`,
  // an under-count of a spool holding one byte-bearing log.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  writeFileSync(
    join(spool, "entries", `${entryKey("sess-stray")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y" })}\n`,
  );

  assert.equal(cheapSpoolScan(spool)!.names, 1, "one byte-bearing log, one entry");

  // …and a ZERO-byte lone log is not an entry for the real count either.
  writeFileSync(join(spool, "entries", `${entryKey("sess-empty")}.turns.jsonl`), "");
  assert.equal(cheapSpoolScan(spool)!.names, 1, "no bytes, no entry");

  // The ordinary shape counts ONE entry, not the two files it is made of.
  const ordinary = tmpSpool();
  writeSpoolEntry(
    ordinary,
    { ...snapshot("sess-ok"), turns: [{ role: "user", content: "n" }] },
    { maxEntries: 100, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 },
  );
  const listing = cheapSpoolScan(ordinary)!;
  assert.equal(listing.names, 1, "one meta, one name");
});

/** Seed one spool entry directly on disk (`readable: false` chmods the meta). */
function seedSpoolEntry(
  spool: string,
  sid: string,
  opts: { readable: boolean; filed?: boolean; stamp?: string; payload?: string },
): { metaPath: string; logPath: string } {
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const metaPath = join(dir, `${entryKey(sid)}.meta.json`);
  const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
  const markers = opts.filed
    ? { capture_key: "K", filed_key: "K", capture_lane: "hook", filed_lane: "hook" }
    : { capture_key: "U" };
  writeFileSync(
    metaPath,
    JSON.stringify({
      version: 1,
      session_id: sid,
      ...markers,
      created_at: opts.stamp ?? "2026-01-01T00:00:00Z",
      updated_at: opts.stamp ?? "2026-01-01T00:00:00Z",
    }),
  );
  writeFileSync(logPath, `${JSON.stringify({ role: "user", content: opts.payload ?? "x" })}\n`);
  if (!opts.readable) {
    chmodSync(metaPath, 0o000);
    try {
      readFileSync(metaPath);
      chmodSync(metaPath, 0o600);
      assert.fail("chmod(0o000) does not deny this runner's user (root): the premise cannot be built");
    } catch (err) {
      if (err instanceof assert.AssertionError) throw err;
    }
  }
  return { metaPath, logPath };
}

test("a replacement AT the count ceiling is ADMITTED (#14347 cyc5 P1)", () => {
  // The count answer is the POST-WRITE entry count, in both directions. At
  // `maxEntries: 2` with one readable and one `chmod(0o000)`-unreadable entry,
  // `parsedCount` is already 2 — so a GROWTH of the unreadable entry adds no
  // entry and must be admitted. It was refused, permanently, by an
  // `addsEntry: prior === undefined` operand written when `parsedCount` was
  // `metas.length` alone: the count term started carrying the unreadable class
  // in the same commit, so the same entry was counted by both operands and the
  // write path over-counted by one. Measured on the Python twin (same code):
  // same spool, same snapshot, only the meta's readability differing —
  // unreadable ⇒ `written: false ['spool_saturated']`; readable ⇒
  // `written: true ['spool_count_exceeded']`. The asymmetry IS the defect.
  //
  // ⚠️ The health line is deliberately NOT the oracle: with no write in hand it
  // has no projection, so it takes the STRICT arm and answers "would a NEW
  // capture be refused?" — a different question from "does THIS replacement
  // cross the ceiling?".
  //
  // MUTATION THAT REDS THIS: pass `addsEntry: prior === undefined` ->
  // `parsedCount + 1 = 3 > maxEntries = 2` -> the growth is REFUSED.
  const spool = tmpSpool();
  seedSpoolEntry(spool, "sess-ok", { readable: true });
  const { metaPath: lockedMeta } = seedSpoolEntry(spool, "sess-locked", { readable: false });

  const bounds = { maxEntries: 2, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };
  let res;
  try {
    res = writeSpoolEntry(spool, snapshot("sess-locked"), bounds);
  } finally {
    if (existsSync(lockedMeta)) chmodSync(lockedMeta, 0o600);
  }

  assert.equal(
    res.written,
    true,
    `a replacement at the ceiling crosses nothing and must be admitted: ${JSON.stringify(res.discards)}`,
  );
});

test("prune SPENDS a filed entry for a count overage it can see (#14347 cyc5 P2)", () => {
  // `saturatedForMetas` counts `metas.length + unreadableCount`, but the
  // eviction loop counted `metas.length` alone, so with K retained-unreadable
  // entries the spool settled at `maxEntries + K`: every admitted write spent
  // one filed entry and the predicate's own ceiling was never reached.
  // Measured on the Python twin (same code), pre-fix (3 filed + 1
  // `chmod(0o000)`, `maxEntries: 3`): `pruneSpool → []`, and the write admitted
  // with `spool_count_exceeded` while the post-write count was STILL 4.
  //
  // `spoolSaturated` is correctly false here — it answers "nothing EVICTABLE",
  // and there are three filed entries — so prune is the only surface that can
  // relieve it, which is exactly why its count term has to see the class.
  //
  // MUTATION THAT REDS THIS: `let count = metas.length` -> prune returns `[]`
  // and nothing is reclaimed.
  const spool = tmpSpool();
  for (let i = 0; i < 3; i += 1) {
    seedSpoolEntry(spool, `sess-f${i}`, {
      readable: true,
      filed: true,
      stamp: `2026-01-01T00:00:0${i}Z`,
    });
  }
  const { metaPath: lockedMeta } = seedSpoolEntry(spool, "sess-u", { readable: false });

  const bounds = { maxEntries: 3, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };
  let discards;
  try {
    assert.equal(
      spoolSaturated(spool, bounds),
      false,
      "the premise: 3 filed entries ARE evictable, so this is not 'saturated', it is prune's job",
    );
    discards = pruneSpool(spool, "sess-new", bounds);
  } finally {
    if (existsSync(lockedMeta)) chmodSync(lockedMeta, 0o600);
  }

  assert.deepEqual(
    discards.map((d) => d.reason),
    [DISCARD_COUNT_EXCEEDED],
    `one filed entry must be spent to reach the ceiling: ${JSON.stringify(discards)}`,
  );
  assert.equal(existsSync(lockedMeta), true, "the unreadable entry is never the thing evicted");
});

test("a REFUSED write mutates NOTHING, even beside a CORRUPT meta (#14347 cyc5 P3)", () => {
  // The admission probe must not repair — the TS twin of cycle-2 finding 2, and
  // of the Python pin fixed in cycle 4. A fixture with only a `chmod(0o000)`
  // read-refused meta cannot see it: a REPAIRING scan RETAINS that class exactly
  // as a read-only one does, so `{ repair: true }` in `admissionSaturated`
  // measured GREEN. The class a repairing probe actually mutates is the CORRUPT
  // (readable, unusable) one, which it unlinks and whose log it quarantines.
  //
  // MUTATION THAT REDS THIS: `{ repair: true }` in `admissionSaturated` -> the
  // corrupt meta is unlinked and its log becomes an `.orphan`, on a write that
  // was then REFUSED.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const roomy = { maxEntries: 100, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };
  for (const sid of ["sess-a", "sess-b"]) {
    writeSpoolEntry(spool, { ...snapshot(sid), turns: [{ role: "user", content: sid }] }, roomy);
  }
  const corruptPath = join(dir, `${entryKey("sess-c")}.meta.json`);
  const corruptLog = join(dir, `${entryKey("sess-c")}.turns.jsonl`);
  writeFileSync(corruptPath, "{ this is not json");
  writeFileSync(corruptLog, `${JSON.stringify({ role: "user", content: "kept" })}\n`);
  const before = readFileSync(corruptLog, "utf8");

  const refused = writeSpoolEntry(spool, snapshot("sess-r", [{ role: "user", content: "n" }]), {
    maxEntries: 2,
    maxTotalBytes: 1 << 20,
    maxEntryBytes: 1 << 20,
  });

  assert.equal(refused.written, false, "three counted entries on a ceiling of two");
  assert.equal(refused.discards.at(-1)?.reason, DISCARD_SPOOL_SATURATED);
  assert.equal(existsSync(corruptPath), true, "the probe must not unlink a corrupt meta it only counts");
  assert.equal(
    readFileSync(corruptLog, "utf8"),
    before,
    "…and must not quarantine the log of an entry it did not repair",
  );
  assert.equal(
    readdirSync(dir).filter((n) => n.includes(".orphan")).length,
    0,
    "a REFUSED write is not a mutation: nothing may be moved aside",
  );});

test("the HEALTH LINE is saturated when the writer refuses new work (#14347 cyc6 P2)", () => {
  // The strict arm's floor must carry the `+1` the writer will add. `strict`
  // means "no projection was offered", and every caller of that arm asks about a
  // NEW capture — `captureHealthLine` above all — so the post-write count is
  // `parsedCount + 1`. Without the `+1` the floor was one short of the writer's,
  // and the two disagreed whenever `parsedCount - filed.length === maxEntries`
  // with at least one filed entry: measured, three readable undelivered + one
  // FILED at `maxEntries: 3` gave health `DRAINING (3 queued)` — paging nobody —
  // while the writer refused every NEW capture with `spool_saturated`. The writer
  // is right (after prune evicts the one filed entry the count is 4, still over
  // 3, so room cannot be made and #10175 requires the refusal); the health line
  // was the false PASS, the agent-infra#2100 class it exists to prevent.
  //
  // MUTATION THAT REDS THIS: drop the `+1` from `floorCount`
  // (`const floorCount = count - filed.length`) -> health reads `DRAINING` while
  // the write is refused.
  const spool = tmpSpool();
  for (const sid of ["sess-u0", "sess-u1", "sess-u2"]) seedSpoolEntry(spool, sid, { readable: true });
  seedSpoolEntry(spool, "sess-filed", { readable: true, filed: true });
  const bounds = { maxEntries: 3, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };

  assert.equal(
    captureHealthLine(spool, { bounds }).state,
    "saturated",
    "the health line must not report a spool healthy while every new capture is refused",
  );
  const res = writeSpoolEntry(spool, snapshot("sess-new"), bounds);
  assert.equal(res.written, false, "the premise: the writer refuses new work on this spool");
  assert.equal(res.discards.at(-1)?.reason, DISCARD_SPOOL_SATURATED);
});

test("prune does NOT count a corrupt stem its own scan just unlinked (#14347 cyc6 P3)", () => {
  // `listSpoolEntries` REPAIRS: it unlinks a corrupt meta and renames its log to
  // `.orphan` inside the same call, so that stem no longer occupies an entry slot
  // (its bytes are correctly 0, and its log is credited as an evictable orphan).
  // Counting it made prune evict one filed entry per corrupt meta for a count
  // overage that had ceased to exist: measured pre-fix, ceiling 2 with two filed
  // + one corrupt → one filed destroyed and the spool settled one BELOW its
  // ceiling.
  //
  // MUTATION THAT REDS THIS: count the third element as-is
  // (`metas.length + unreadable.length`) -> one filed entry is evicted.
  const spool = tmpSpool();
  for (let i = 0; i < 2; i += 1) {
    seedSpoolEntry(spool, `sess-f${i}`, {
      readable: true,
      filed: true,
      stamp: `2026-01-01T00:00:0${i}Z`,
    });
  }
  const dir = join(spool, "entries");
  writeFileSync(join(dir, `${entryKey("sess-corrupt")}.meta.json`), "{ this is not json");
  writeFileSync(
    join(dir, `${entryKey("sess-corrupt")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "x" })}\n`,
  );
  const bounds = { maxEntries: 2, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };

  const discards = pruneSpool(spool, "sess-new", bounds);

  assert.deepEqual(
    discards,
    [],
    `the repairing scan already removed the only over-count; nothing to evict: ${JSON.stringify(discards)}`,
  );
  assert.notEqual(
    readSpoolEntry(spool, "sess-f0"),
    undefined,
    "a filed entry is not spent for a count overage that no longer exists",
  );
  assert.notEqual(readSpoolEntry(spool, "sess-f1"), undefined);
});

test("the PREDICATE does not count a corrupt stem its own scan just unlinked (#14347 cyc11 P2)", () => {
  // The OTHER reader of the third element — and the one that disagreed.
  // `spoolSaturated`'s default scan REPAIRS, so by the time it computed
  // `unreadableCount` the corrupt meta it was about to report had already been
  // unlinked by that same call. It counted the stem anyway, so the public
  // predicate answered true for a spool its own repair had just left able to
  // admit a capture — and answered false one call later. `pruneSpool` has
  // excluded exactly these stems since cycle 6 ("a count overage that ceased to
  // exist inside the same call"); this is the same rule one reader over. Both
  // now share ONE definition (`liveUnreadableStems`).
  //
  // `repair: false` is the opposite arm and stays TRUE: that scan unlinks
  // nothing, so the corrupt meta is still an entry it can see (the health line
  // describes the spool it reads), and the filter must not silently drop it.
  //
  // MUTATION THAT REDS THIS: pass `unreadable.length` as `unreadableCount` (the
  // pre-fix wiring) -> the repair-on assertion below sees saturated.
  const spool = tmpSpool();
  for (let i = 0; i < 2; i += 1) {
    seedSpoolEntry(spool, `sess-u${i}`, { readable: true, stamp: `2026-01-01T00:00:0${i}Z` });
  }
  const dir = join(spool, "entries");
  const corrupt = join(dir, `${entryKey("sess-corrupt")}.meta.json`);
  writeFileSync(corrupt, "{ this is not json");
  writeFileSync(
    join(dir, `${entryKey("sess-corrupt")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "x" })}\n`,
  );
  const bounds = { maxEntries: 3, maxTotalBytes: 1 << 20, maxEntryBytes: 1 << 20 };

  assert.equal(
    spoolSaturated(spool, bounds, {}, { repair: false }),
    true,
    "a read-only scan still SEES the corrupt meta, so it is an entry",
  );
  assert.ok(existsSync(corrupt), "the premise: the read-only scan moved nothing");

  assert.equal(
    spoolSaturated(spool, bounds),
    false,
    "the repairing scan unlinked the corrupt meta in this call, so the count it reports" +
      " must be the count it leaves behind — 2 entries under a ceiling of 3",
  );
  assert.equal(existsSync(corrupt), false, "the premise: the repairing scan removed it");
  assert.equal(
    spoolSaturated(spool, bounds),
    false,
    "the two consecutive calls must agree: the pre-fix predicate said true then false," +
      " which no caller can act on",
  );
});

test("the writer RECORDS a fresh entry it could not use as a prior (#14347 cyc11 P2)", () => {
  // The fourth disposition: an unusable meta with NO stored turn log at all.
  // Nothing diverges (there is no log) and nothing extends (there is nothing to
  // append to), so neither the append nor the diverge arm fires — and the write
  // proceeded with NO record at all, silently dropping the filing state that
  // lived in the unreadable meta, while both sibling arms record that exact loss.
  // The write itself is RIGHT (there are no bytes to preserve); the silence is
  // the defect — #4714's amplification class.
  //
  // MUTATION THAT REDS THIS: drop the `unusableDisposition === "fresh"` record
  // arm -> no `meta_unreadable` row is emitted for a loss the writer just took.
  const spool = tmpSpool();
  mkdirSync(join(spool, "entries"), { recursive: true });
  const sid = "sess-fresh";
  const metaPath = join(spool, "entries", `${entryKey(sid)}.meta.json`);
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid, capture_key: "K", filed_key: "K" }));
  assert.equal(existsSync(logPath), false, "the premise: this entry has no stored turn log at all");
  chmodSync(metaPath, 0o000);
  try {
    const res = writeSpoolEntry(spool, snapshot(sid, [{ role: "user", content: "hi" }]));
    assert.equal(res.written, true);
    const ledger = res.discards.filter((d) => d.reason === DISCARD_META_UNREADABLE);
    assert.ok(
      ledger.length > 0,
      `an unusable prior whose filing state is dropped must leave a record — the sibling arms do: ${JSON.stringify(res.discards)}`,
    );
    assert.match(ledger.at(-1)?.detail ?? "", /NO stored turn log/);
    assert.equal(ledger.at(-1)?.retained, true);
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  // The record documents the loss; it does not prevent it. Pinned so nobody reads
  // the record as a restore.
  const repaired = readSpoolEntry(spool, sid);
  assert.notEqual(repaired, undefined);
  assert.equal(repaired?.filed_key, undefined);
});

test("the over-bound refusal does not call an ABSENT meta unreadable (#14347 cyc6 P3)", () => {
  // The ledger may not lie in either direction. The over-bound refusal arm is
  // gated on `prior === undefined`, which is also true for an entry with NO meta
  // at all — the shape this PR is about, because the writer stores the log before
  // the meta and an ENOSPC leaves a lone over-bound log. It said the entry's
  // "meta cannot be read" when there is no meta to read; `priorDesc` exists
  // precisely so no arm makes that claim.
  //
  // MUTATION THAT REDS THIS: use the fixed sentence ("but its meta cannot be
  // read") instead of `priorDesc` -> the detail claims an unreadable meta.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  writeFileSync(
    join(dir, `${entryKey("sess-stray")}.turns.jsonl`),
    `${JSON.stringify({ role: "user", content: "y".repeat(3032) })}\n`,
  );
  const bounds = { maxEntries: 1000, maxTotalBytes: 1 << 20, maxEntryBytes: 1000 };

  const res = writeSpoolEntry(
    spool,
    { ...snapshot("sess-stray"), turns: [{ role: "user", content: "z".repeat(3032) }] },
    bounds,
  );

  assert.equal(res.written, false);
  assert.equal(res.discards.at(-1)?.reason, DISCARD_ENTRY_TOO_LARGE);
  const detail = res.discards.at(-1)?.detail ?? "";
  assert.ok(detail.includes("ABSENT"), `the record must name what is actually on disk: ${detail}`);
  assert.equal(
    detail.includes("meta cannot be read"),
    false,
    `there is no meta to read: ${detail}`,
  );
});

// ── #14350 (D1 of #14342): ONE drainer per spool ────────────────────────────
//
// The claim is only as good as the leg that ignores it: the spool is shared by
// this seam and the Python CLI, so a lock one leg cannot take is a lock the
// other leg does not have. Every rule below is the SAME rule the Python leg
// pins in `tests/test_14350_drain_convergence.py` — a divergence between the
// two would be invisible (each leg would take its own claim) and would restore
// the defect silently.

test("#14350: a second drainer PASS holds nothing — the claim makes it a no-op", async () => {
  // MUTATION THAT REDS THIS: drop the claim from the untargeted path (or use
  // `rename` for the create, which REPLACES an existing claim and lets both
  // passes believe they own the spool).
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-claimed"));
  const holder = acquireDrainClaim(spool, { leg: "python" });
  assert.ok(holder, "the first drainer takes the claim");
  try {
    const { fetchImpl, calls } = mockFetch([{ ok: true }]);
    const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
    assert.deepEqual(calls, [], "the second drainer must make NO post");
    assert.equal(summary.heldByClaim, true);
    assert.equal(summary.attempted, 0);
    assert.ok(
      String(summary.claimHolder).includes("another drainer"),
      `the report must say WHO holds it: ${summary.claimHolder}`,
    );
  } finally {
    holder.release();
  }
});

test("#14350: a TARGETED pass is never blocked by the claim", async () => {
  // The shutdown flush files the LIVE session, one POST, and must never wait
  // behind a whole-spool drain — the same exemption the Python leg makes.
  // MUTATION THAT REDS THIS: take the claim for every pass.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-live"));
  const holder = acquireDrainClaim(spool, { leg: "python" });
  assert.ok(holder);
  try {
    const { fetchImpl, calls } = mockFetch([{ ok: true }]);
    const summary = await flushSpool(TEST_CFG, {
      dir: spool, fetchImpl, now: 1, onlySessionId: "sess-live",
    });
    assert.equal(calls.length, 1, "the live session's own filing must proceed");
    assert.equal(summary.heldByClaim, undefined);
    assert.equal(summary.filed, 1);
  } finally {
    holder.release();
  }
});

test("#14350: the claim is RELEASED when the pass ends", async () => {
  // MUTATION THAT REDS THIS: release after the loop instead of in a `finally`
  // (a pass that throws then wedges the spool for the whole lease).
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-released"));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  assert.equal(readDrainClaim(spool), undefined);
  const again = acquireDrainClaim(spool, { leg: "pi" });
  assert.ok(again, "the next drainer must be able to take it immediately");
  again.release();
});

test("#14350: an EXPIRED claim is taken over; a LIVE one is honoured", async () => {
  // The issue's own requirement: a stale claim is re-verifiable, not a
  // permanent block. MUTATION THAT REDS THIS: return undefined for any existing
  // claim file, or ignore `expires_at`.
  const spool = tmpSpool();
  const first = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 60 });
  assert.ok(first);
  assert.equal(
    acquireDrainClaim(spool, { leg: "pi", nowMs: 1030, ttlMs: 60 }), undefined,
    "inside the lease the claim is honoured",
  );
  const taken = acquireDrainClaim(spool, { leg: "pi", nowMs: 1100, ttlMs: 60 });
  assert.ok(taken, "an expired claim is not a permanent block");
  taken.release();
});

test("#14350: three staleness rules, all fail-closed toward NOT stealing", async () => {
  const now = 1000;
  const live = {
    version: DRAIN_CLAIM_VERSION, token: "t", leg: "pi", pid: process.pid,
    host: "box-a", boot_id: "boot-1", started_at: 0, expires_at: 2000,
  };
  // Rule 1 — unattributable.
  for (const junk of [undefined, null, [], "text", {}, { expires_at: "soon" }]) {
    assert.equal(claimIsStale(junk, { nowMs: now }), true, `unstale: ${JSON.stringify(junk)}`);
  }
  // Rule 2 — expired (and the ONLY rule for a foreign host).
  assert.equal(
    claimIsStale({ ...live, host: "box-b", pid: 999999999 }, { nowMs: now, host: "box-a", bootId: "boot-1" }),
    false,
    "a foreign host is judged by its lease alone — this box cannot check its pids",
  );
  assert.equal(
    claimIsStale({ ...live, expires_at: now }, { nowMs: now, host: "box-a", bootId: "boot-1" }),
    true,
  );
  // Rule 3 — same host+boot_id and a dead pid.
  assert.equal(claimIsStale(live, { nowMs: now, host: "box-a", bootId: "boot-1" }), false);
  assert.equal(
    claimIsStale({ ...live, pid: 999999999 }, { nowMs: now, host: "box-a", bootId: "boot-1" }),
    true,
  );
  // …and a REBOOT invalidates the pid (a reused pid is not the holder).
  assert.equal(
    claimIsStale(live, { nowMs: now, host: "box-a", bootId: "boot-2" }), true,
  );
});

test("#14350: a CAPACITY 429 charges NOTHING and ends the pass", async () => {
  // #14342 §7.3's mechanism: one saturated pass used to charge EVERY pending
  // entry and arm an exponential backoff, which is how `attempts` reached 10–17
  // on a 908-entry spool while every surface reported a drain in progress.
  //
  // MUTATION THAT REDS THIS: delete the `capacityRefusal` branch (the refusal
  // then lands in the per-entry backoff write-back).
  const spool = tmpSpool();
  for (let i = 0; i < 3; i += 1) writeSpoolEntry(spool, snapshot(`sess-cap${i}`));
  const server = statusFetch(429, { code: CAPTURE_CAPACITY_CODE, retry_after: 30 });
  const { fetchImpl, calls } = mockFetch([]);
  let n = 0;
  const refusing = async (url: string, init?: Record<string, unknown>) => {
    n += 1;
    return (server.fetchImpl as (u: string, i?: Record<string, unknown>) => Promise<unknown>)(url, init);
  };
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: refusing as never, now: 1 });
  assert.equal(summary.stopped, "capacity");
  assert.equal(summary.capacity?.status, 429);
  assert.equal(summary.capacity?.code, CAPTURE_CAPACITY_CODE);
  assert.equal(
    summary.capacity?.retry_after, 30,
    "the server's own retry_after is read out of this leg's `HTTP 429 — {…}` detail",
  );
  assert.equal(n, 1, "ONE refusal ends the pass — the rest cannot succeed either");
  assert.deepEqual(calls, []);
  for (let i = 0; i < 3; i += 1) {
    const meta = readSpoolEntry(spool, `sess-cap${i}`);
    assert.equal(meta?.attempts ?? 0, 0, `sess-cap${i} was charged for the box's ceiling`);
    assert.equal(meta?.next_attempt_at_ms ?? 0, 0);
  }
});

test("#14350: a capacity refusal is NAMED durably, and clears on the next pass", async () => {
  // The hook that fires the drain throws its stderr away, so the console line is
  // not enough — the cause has to survive into the next process, in the shape
  // the health line already renders (`capture: BLOCKED (n queued, 429 capture
  // capacity)`).
  //
  // MUTATION THAT REDS THIS: leave a capacity refusal to the `attempted > 0`
  // arm, which records `ok` for a box that cannot file — the false PASS.
  const spool = tmpSpool();
  for (let i = 0; i < 2; i += 1) writeSpoolEntry(spool, snapshot(`sess-capd${i}`));
  const refused = statusFetch(429, { code: CAPTURE_CAPACITY_CODE });
  await sessionStartLines(spool, refused.fetchImpl);
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.state, "blocked");
  assert.equal(recorded?.status, 429);
  assert.equal(recorded?.reason, CAPTURE_CAPACITY_CODE);

  const accepted = statusFetch(200);
  await sessionStartLines(spool, accepted.fetchImpl);
  assert.equal(readCaptureStatus(spool)?.state, "ok", "a free slot clears the record");
});

// ── #14700: a 409 is its OWN class — labelled, kept, visible ─────────────
//
// The measured defect (`~/.tortoise/capture-retry.log`, 2026-11-25):
//
//   20:58:25Z capture retry STARTED (attempt 2/4, last: HTTP 429 code=capture_capacity_saturated retry_after=30s)
//   21:29:44Z capture retry STARTED (attempt 2/4, last: HTTP 409 retry_after=30s)
//
// The 429 names its cause, the 409 carries a status and a wait and nothing else.
// On this leg the same fold showed up as one anonymous `deferred` count, so a
// full box and a session two producers were racing read identically.

const IN_FLIGHT_409 = {
  code: "capture_session_in_flight",
  message: "a capture for this session_id is already in flight — retry shortly",
  retry_after: 30,
};

test("#14700: the typed in-flight 409 is named by the SERVER's code, never capacity", () => {
  // MUTATION THAT REDS THIS: fall back to `CAPTURE_CAPACITY_CODE` for any 409, or
  // delete `conflictRefusal` (the refusal then has no identity at all).
  const typed = conflictRefusal({ status: 409, detail: JSON.stringify({ detail: IN_FLIGHT_409 }) });
  assert.equal(typed?.status, 409);
  assert.equal(typed?.code, CAPTURE_IN_FLIGHT_CODE);
  assert.equal(typed?.retry_after, 30);
  assert.equal(
    capacityRefusal({ status: 409, detail: JSON.stringify({ detail: IN_FLIGHT_409 }) }),
    undefined,
    "a 409 must never be classified as the capacity story",
  );
});

test("#14700: an UNTYPED 409 still gets a code of its own", () => {
  // The org-POLICY 409 (recording disabled) carries no `code` — that absence is
  // the gap. MUTATION THAT REDS THIS: make `code` optional for an untyped body →
  // the line loses its label on exactly the deployments the status trigger is for.
  const policy = conflictRefusal({
    status: 409,
    detail: JSON.stringify({ detail: "Session recording is disabled for this team/graph" }),
  });
  assert.equal(policy?.code, CAPTURE_STATE_CONFLICT_CODE);
  assert.ok(policy?.detail?.includes("Session recording is disabled"));
  assert.equal(policy?.retry_after, undefined);
  assert.equal(
    capacityRefusal({ status: 409, detail: JSON.stringify({ detail: "nope" }) }),
    undefined,
  );
});

test("#14700: every refusal status renders a code, so no line can be unlabelled", () => {
  // MUTATION THAT REDS THIS: return `undefined`/`""` from `refusalCode` for a
  // status with no server category → #14700's measured line is reachable again.
  const rows: Array<[number | null | undefined, string, string]> = [
    [undefined, "", "capture_no_response"],
    [409, JSON.stringify({ detail: IN_FLIGHT_409 }), CAPTURE_IN_FLIGHT_CODE],
    [409, JSON.stringify({ detail: "prose only" }), CAPTURE_STATE_CONFLICT_CODE],
    [429, JSON.stringify({ detail: { code: CAPTURE_CAPACITY_CODE } }), CAPTURE_CAPACITY_CODE],
    // The server's own category always wins over the status fallback: the lane has
    // a SECOND 429 and relabelling it would name a cause the server never sent.
    [429, JSON.stringify({ detail: { code: "ingest_rate_limited" } }), "ingest_rate_limited"],
    [402, "", "quota_exceeded"],
    [503, "HTTP 503", "capture_server_error"],
    [422, "bad payload", "capture_unprocessable"],
    [301, "", "capture_redirect"],
    // The Python leg's out-of-range bound, mirrored: both legs must render one
    // input the same way (the bound was added to one leg only in round 1).
    [1e10, "", "capture_no_response"],
    [10 ** 20, "", "capture_no_response"],
  ];
  for (const [status, detail, expected] of rows) {
    assert.equal(refusalCode(status, detail), expected, `code for ${status}`);
    const line = refusalCodeLine(status, detail);
    assert.ok(line.includes(`code=${expected}`), `unlabelled line: ${line}`);
    assert.ok(!line.includes("code=undefined"), `undefined code in: ${line}`);
  }
});

test("#14700: a 409 is NAMED and does NOT stop the pass the way capacity does", async () => {
  // One session conflicts; the next one files. MUTATION THAT REDS THIS: route the
  // conflict through the capacity arm (`stopped = "capacity"` + `continue`) → the
  // entry behind it is never attempted, so one racing session stalls the backlog.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-racing"));
  writeSpoolEntry(spool, snapshot("sess-fine"));
  const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
    if (body.session_id === "sess-racing") {
      return {
        ok: false,
        status: 409,
        json: async () => ({ detail: IN_FLIGHT_409 }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ session_id: body.session_id }) };
  };
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: fetchImpl as never, now: 1 });
  assert.equal(summary.conflict?.code, CAPTURE_IN_FLIGHT_CODE);
  assert.equal(summary.conflictRefusals, 1);
  assert.equal(summary.deferred, 1, "the conflicted entry keeps its deferral");
  assert.equal(summary.filed, 1, "a 409 must NOT stop the pass");
  assert.notEqual(summary.stopped, "capacity");
  assert.equal(summary.capacity, undefined);
  // The bytes stay, on the backoff clock — and `attempts` IS charged, because the
  // refusal is about this entry (unlike a box-level capacity refusal).
  const meta = readSpoolEntry(spool, "sess-racing");
  assert.equal(meta?.filed_key, undefined);
  assert.equal(meta?.attempts, 1);
});

test("#14700: the REAL `Response` shape — a CUT typed body survives `text()`", async () => {
  // ⛔ THE BRANCH A SHIPPED `Response` TAKES, pinned by nothing (review finding,
  // P2-4): every other double in this file defines `json:` ONLY, so `post()` always
  // took its fallback and the `text()` arm — the one a real `Response` takes — could
  // be deleted with this suite green. A cut typed body is exactly where the two
  // differ: `json()` REJECTS on invalid JSON (which is the pre-#14700 shape, leaving
  // `detail` a bare `HTTP 409`), while `text()` keeps the bytes the refusal reader
  // exists to read. Measured on the Python leg: the graph-layer body carrying the
  // `g_<26hex>` id `_provision_graph` mints is 507 chars, so a 500 cap is the cut
  // this row reproduces (`g_<16hex>` fits — 497 — and a UUID-shaped id is not a graph
  // id in this product, so neither is the fixture).
  //
  // MUTATION THAT REDS THIS: drop the `text()` read from `post()` (always
  // `res.json()`), or cap `raw` below the body.
  const remedy = "Session recording is disabled for this graph (override). Enable it via "
    + "PATCH /v1/graphs/g_a1b2c3d4e5f60718293a4b5c6d with {recording: true} "
    + "(or {recording: null} to inherit the team default), or via the "
    + "tortoise_graph_set_recording MCP tool — both need management authority (a "
    + "team:manage scope, or the legacy full-access team key); otherwise ask your team "
    + "owner or admin, who can switch recording on for this graph in the dashboard's "
    + "Graphs tab.";
  const whole = JSON.stringify({ detail: { code: CAPTURE_RECORDING_DISABLED_CODE, message: remedy } });
  assert.ok(whole.length > 500, "the fixture must exceed the cut it is about");
  const cut = whole.slice(0, 500);
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-policy-cut"));
  const fetchImpl = async () => ({
    ok: false,
    status: 409,
    // A real `Response`: BOTH readers exist, and `json()` rejects on a cut body.
    text: async () => cut,
    json: async () => {
      throw new SyntaxError("Unterminated string in JSON at position 499");
    },
  });
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: fetchImpl as never, now: 1 });
  assert.equal(summary.conflict?.code, CAPTURE_RECORDING_DISABLED_CODE, summary.conflict);
  assert.equal(summary.conflict?.terminal, true, summary.conflict);
  assert.ok((summary.conflict?.detail ?? "").length > 500, (
    "the transport dropped the body one function before the reader that exists for "
    + "it could run: " + String(summary.conflict?.detail)));
});

test("#14700: an UNTYPED 409 that advertises a wait is NOT a box state", async () => {
  // The class test must not key on the CODE alone: a `409` carrying an advertised
  // wait is the in-flight race, and on a pre-#14704 server it arrives with NO code
  // — so `conflictRefusal` names it `capture_state_conflict`, the same name the org
  // policy gets. A code-only gate promoted the race into `capture: BLOCKED` on
  // every deployment that does not type the body.
  //
  // MUTATION THAT REDS THIS: gate on `code !== CAPTURE_IN_FLIGHT_CODE` instead of
  // `recordableConflict`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-legacy"));
  await sessionStartLines(spool, statusFetch(409, { retry_after: 30 }).fetchImpl);
  const recorded = readCaptureStatus(spool);
  assert.notEqual(recorded?.state, "blocked", "an advertised wait means the race, not the box");
});

test("#14700: a 429 still takes the capacity path and charges nothing", async () => {
  // The sibling row, pinning that the capacity arm is untouched.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-cap"));
  const refused = statusFetch(429, { code: CAPTURE_CAPACITY_CODE, retry_after: 30 });
  const summary = await flushSpool(TEST_CFG, {
    dir: spool,
    fetchImpl: refused.fetchImpl,
    now: 1,
  });
  assert.equal(summary.stopped, "capacity");
  assert.equal(summary.capacity?.code, CAPTURE_CAPACITY_CODE);
  assert.equal(summary.conflict, undefined);
  assert.equal(summary.conflictRefusals, undefined);
  const meta = readSpoolEntry(spool, "sess-cap");
  assert.equal(meta?.attempts ?? 0, 0, "a box-level refusal must not be charged");
});

test("#14700: the in-flight 409 is NOT promoted to a box state, the untyped one is", async () => {
  // The 409 is an ENTRY verdict — `flushSpool` charges it to `attempts`, unlike a
  // capacity refusal — so a healthy box that merely raced another writer must not
  // report `capture: BLOCKED` (measured: the race happens on ~35% of captured
  // sessions, because two producers are installed on one box; `tortoise doctor`
  // maps `blocked` to ❌ and exits 1). What IS durably recorded is the class no
  // wait clears: the untyped `capture_state_conflict`.
  //
  // MUTATIONS THAT RED THIS: record `summary.conflict` unconditionally (the
  // pre-review shape) → the first assertion flips to `blocked`; or drop the
  // conflict arm entirely → the second half records `ok` and the standing policy
  // block is invisible again.
  const racing = tmpSpool();
  writeSpoolEntry(racing, snapshot("sess-race"));
  await sessionStartLines(racing, statusFetch(409, IN_FLIGHT_409).fetchImpl);
  assert.notEqual(
    readCaptureStatus(racing)?.state,
    "blocked",
    "a self-clearing per-session race must not be the box's durable state",
  );

  const policy = tmpSpool();
  writeSpoolEntry(policy, snapshot("sess-policy"));
  await sessionStartLines(
    policy,
    statusFetch(409, "Session recording is disabled for this team/graph").fetchImpl,
  );
  const recorded = readCaptureStatus(policy);
  assert.equal(recorded?.state, "blocked");
  assert.equal(recorded?.status, 409);
  assert.equal(recorded?.reason, CAPTURE_STATE_CONFLICT_CODE);
});

test("#14700: the two legs render the SAME words for both conflict reasons", async () => {
  // Both legs read one shared `status.json`, and `refusalLabel` is what turns its
  // `reason` into the health line's cause word. The #14350 capacity row pinned this
  // for one reason; #14700 adds two more, and without this row the two legs can
  // diverge silently (the Python leg's words are pinned by
  // `tests/test_14700_capture_409_conflict_label.py`).
  //
  // MUTATION THAT REDS THIS: change either `refusalLabel` arm's wording.
  const rows: Array<[string, number, string]> = [
    [CAPTURE_IN_FLIGHT_CODE, 409, "capture: BLOCKED (1 queued, 409 capture in flight)"],
    [CAPTURE_STATE_CONFLICT_CODE, 409, "capture: BLOCKED (1 queued, 409 capture state conflict)"],
  ];
  for (const [reason, status, expected] of rows) {
    const spool = tmpSpool();
    writeSpoolEntry(spool, snapshot(`sess-${reason}`));
    writeCaptureStatus(spool, {
      version: 1,
      state: "blocked",
      reason,
      status,
      updated_at: new Date().toISOString(),
    });
    assert.equal(captureHealthLine(spool, { apiKey: "k" }).line, expected, reason);
  }
});

test("#14700: a mixed pass keeps the BOX cause — the legs do not disagree", async () => {
  // Entry A 409, entry B 402 in ONE pass. Python has always been an `if/elif`
  // chain (quota > capacity > conflict); this leg's capacity and conflict arms
  // were independent `if`s that overwrote it, so the shared `status.json` said
  // `409 capture in flight` when the Pi leg ran last and `402 quota` when Python
  // did — one box, two causes.
  //
  // MUTATION THAT REDS THIS: make the conflict arm an unconditional `if` again.
  //
  // ⛔ The UNTYPED policy body on purpose: `IN_FLIGHT_409` carries
  // `retry_after: 30`, so `recordableConflict()` answers false, `conflictRecord`
  // stays undefined and an independent `if (conflictToRecord)` would overwrite
  // nothing — the row would pin the exclusion, not the CHAIN, and stay green
  // under the very mutation it names (review finding; measured — the suite
  // stayed fully green with the chain broken, so only this row pins the CHAIN).
  // A recordable 409 competing with the quota arm is what makes the precedence
  // observable. The Python twin writes the same reason at
  // tests/test_14700_capture_409_conflict_label.py.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-a"));
  writeSpoolEntry(spool, snapshot("sess-b"));
  const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
    if (body.session_id === "sess-a") {
      return {
        ok: false,
        status: 409,
        json: async () => ({
          detail: "Session recording is disabled for this team/graph",
        }),
      };
    }
    return {
      ok: false,
      status: 402,
      json: async () => ({ detail: { code: "quota_exceeded" } }),
    };
  };
  await sessionStartLines(spool, fetchImpl);
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.reason, "quota_exceeded", "the box cause outranks the entry one");
  assert.equal(recorded?.status, 402);
});

test("#14700: a standing conflict survives a pass that FILED nothing", async () => {
  // The `attempted > 0` supersede arm is broader than "the next pass that files
  // anything": it also fires for a pass that merely ATTEMPTED an unrelated entry
  // and was refused. Clearing a standing policy block on that evidence made
  // `tortoise doctor` pass while recording was still switched off — newly
  // reachable because a 409 can now write `blocked` at all. The Python twin
  // carries the prior record (`capture_spool._record_capture_status`); this leg
  // did not, so the two disagreed on the SAME box, in the direction where the
  // operator gets a false-healthy verdict (review finding).
  //
  // MUTATION THAT REDS THIS: drop the `priorIsConflict && summary.filed === 0`
  // carry from the `attempted > 0` arm in `recordOutcome`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-other"));
  writeFileSync(
    join(spool, SPOOL_STATUS_FILE),
    JSON.stringify({
      version: 1,
      state: "blocked",
      status: 409,
      reason: CAPTURE_STATE_CONFLICT_CODE,
      updated_at: new Date().toISOString(),
    }),
  );
  // The only entry 503s: the pass ATTEMPTS it and files nothing.
  const offline = statusFetch(503);
  await sessionStartLines(spool, offline.fetchImpl);

  // ⛔ The OPERATOR surface, not the record's fields: `BLOCKED` needs an integer
  // `status`, so a carry that dropped it would leave a field-level assertion
  // green while the box reported "a working drain" (review finding). This line
  // pins `state` + `reason` + `status` together, and the wording the Python leg
  // must match byte-for-byte (`test_14350_drain_convergence.py`).
  assert.equal(
    captureHealthLine(spool, { apiKey: "k" }).line,
    "capture: BLOCKED (1 queued, 409 capture state conflict)",
    "a standing conflict was erased by a pass that filed nothing",
  );

  // The OTHER half of the carry condition: `&& summary.filed === 0`. A pass that
  // FILES must clear the standing block — otherwise the carry becomes a permanent
  // latch and a healthy box reports BLOCKED for as long as anything is queued.
  // A NEW entry, because the 503 pass put the first one on its backoff clock: an
  // immediate re-pass ATTEMPTS nothing and never reaches the arm under test.
  writeSpoolEntry(spool, snapshot("sess-fresh"));
  const filing = statusFetch(200);
  await sessionStartLines(spool, filing.fetchImpl);
  assert.equal(
    readCaptureStatus(spool)?.state,
    "ok",
    "a pass that FILED must clear the carried conflict",
  );
});

test("#14700: the RECORD does not depend on queue order (policy, then in-flight)", async () => {
  // `summary.conflict` is last-wins, so a record derived from it kept the
  // in-flight code and wrote NOTHING when a policy 409 came first — losing a
  // standing block because of spool order. `conflictRecord` is a separate slot.
  //
  // MUTATION THAT REDS THIS: derive the record from `summary.conflict` (with a
  // boolean beside it) instead of `summary.conflictRecord`.
  for (const order of [["policy", "racing"], ["racing", "policy"]]) {
    const spool = tmpSpool();
    for (const sid of order) writeSpoolEntry(spool, snapshot(`sess-${sid}`));
    const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
      const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
      if (String(body.session_id).endsWith("policy")) {
        return {
          ok: false,
          status: 409,
          json: async () => ({ detail: "Session recording is disabled for this team/graph" }),
        };
      }
      return { ok: false, status: 409, json: async () => ({ detail: IN_FLIGHT_409 }) };
    };
    await sessionStartLines(spool, fetchImpl);
    const recorded = readCaptureStatus(spool);
    assert.equal(recorded?.state, "blocked", `order ${order.join(">")}`);
    assert.equal(recorded?.reason, CAPTURE_STATE_CONFLICT_CODE, `order ${order.join(">")}`);
  }
});

test("#14700: a pre-#14704 in-flight 409 is recognised by its HEADER wait", async () => {
  // The legacy server sends `Retry-After` as a HEADER over a bare prose body, so
  // the in-flight race has no `code` and no body `retry_after`. `post()` now keeps
  // the header on `PostResult.retry_after_s`, so the race is recognised WITHOUT
  // prose-matching the sentence (#4614).
  //
  // MUTATION THAT REDS THIS: drop the header read in `post()`/`conflictRefusal` →
  // the normal race is recorded as a standing `capture: BLOCKED`.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-legacy"));
  const fetchImpl = async () => ({
    ok: false,
    status: 409,
    headers: { get: (name: string) => (name.toLowerCase() === "retry-after" ? "30" : null) },
    json: async () => ({
      detail: "a capture for this session_id is already in flight — retry shortly",
    }),
  });
  await sessionStartLines(spool, fetchImpl as never);
  const recorded = readCaptureStatus(spool);
  assert.notEqual(recorded?.state, "blocked", "the race is not a box state");
});

test("#14700: the conflict counts are CONFLICT-scoped, not the pass totals", async () => {
  // One policy 409 (deferred on its own clock) plus an unrelated 503 (also
  // deferred): the PASS total is 2, the conflict's is 1. The report line reads
  // `conflictDeferred`/`conflictSkipped`; printing `summary.deferred` reported the
  // 503 as the conflict's (review finding, both legs).
  //
  // MUTATION THAT REDS THIS: print `summary.deferred` (or `refusals - deferred`)
  // instead of the conflict-scoped counters.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-policy"));
  writeSpoolEntry(spool, snapshot("sess-flaky"));
  const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
    if (body.session_id === "sess-policy") {
      return {
        ok: false,
        status: 409,
        json: async () => ({ detail: "Session recording is disabled for this team/graph" }),
      };
    }
    return { ok: false, status: 503, json: async () => ({ detail: "upstream is down" }) };
  };
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl: fetchImpl as never, now: 1 });
  assert.equal(summary.conflictRefusals, 1);
  assert.equal(summary.conflictDeferred ?? 0, 1, "the conflict's own deferral");
  assert.equal(summary.conflictSkipped ?? 0, 0);
  assert.equal(summary.deferred, 2, "the PASS total also carries the 503's deferral");
  // `flushSpool` does not write `status.json` (the extension's `recordOutcome`
  // does); the record itself is pinned by the durable-record rows above.
  assert.equal(summary.conflictRecord?.code, CAPTURE_STATE_CONFLICT_CODE);
});

test("#14350: an EXPIRED lease is never RESURRECTED by its own holder", async () => {
  // `renew` is a read-then-`rename` with no compare, so when OUR claim has
  // expired but a peer has not yet taken it over, every check `renew` can make
  // still passes (the token on disk IS ours) and it reinstates a fresh lease —
  // silently overwriting the peer that took the expired claim in that window.
  // ⛔ The assertion must be on an EXPIRED-BUT-STILL-OURS claim: after a
  // successor has taken over, `renew` returns false via the TOKEN check, which is
  // a different guard (a test written that way passes with this rule deleted —
  // measured, in the Python twin).
  // MUTATION THAT REDS THIS: delete the `at >= expires` guard from `renew`.
  const spool = tmpSpool();
  const claim = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 60 });
  assert.ok(claim);
  assert.equal(claim.renew(1030), true, "inside the lease it renews");
  assert.equal(readDrainClaim(spool)?.token, claim.token, "still the token owner");
  assert.equal(claim.renew(1200), false, "an expired lease is not renewable");
  assert.ok(
    (readDrainClaim(spool)?.expires_at ?? 0) <= 1200,
    "the record must not have been pushed into the future",
  );
  const successor = acquireDrainClaim(spool, { leg: "pi", nowMs: 1201, ttlMs: 60 });
  assert.ok(successor, "and a peer may then take it, as it always could");
  successor.release();
});

test("#14350: a takedown never disposes of a claim it did not judge", async () => {
  // The read-compare-unlink takedown was racy in the direction that restores the
  // two-drainer defect: the stale taker's `unlink` removes the LIVE claim a peer
  // installed between its read and its write. The takedown MOVES the file first
  // and compares in quarantine, so a claim installed underneath it is kept.
  // MUTATION THAT REDS THIS: make `acquireDrainClaim` return `undefined` for a
  // stale claim (drop the takeover arm). ⚠️ Reverting to compare-then-unlink does
  // NOT red THIS test — with one writer there is nothing to interleave — so the
  // restore behaviour is named by the sibling test below, which drives the
  // takedown directly (review finding: this row used to claim the wrong mutant).
  const spool = tmpSpool();
  const staleBytes = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "gone", leg: "pi", pid: 999999999,
    host: "box-a", boot_id: "boot-1", started_at: 0, expires_at: 1,
  })}\n`;
  writeFileSync(join(spool, "drain.claim"), staleBytes);
  const fresh = acquireDrainClaim(spool, { leg: "python", nowMs: 5000 });
  assert.ok(fresh, "a genuinely stale claim IS taken over");
  const live = readDrainClaim(spool);
  assert.equal(live?.token, fresh.token);
  assert.notEqual(live?.token, "gone");
  fresh.release();
});

test("#14350: a displaced claim is RESTORED, never disposed of", async () => {
  // The restore arm itself (the Python twin drives `_takedown` /
  // `_dispose_quarantine` the same way). A taker reads a claim, judges it stale,
  // and — between its read and its takedown — a THIRD process installs a fresh,
  // LIVE claim. The takedown moves the LIVE bytes aside, and the compare in
  // quarantine must therefore fail: the displaced holder's claim is put BACK with
  // `linkSync` and only the quarantine is dropped. Deleting it instead is the
  // two-drainer defect this whole PR exists to remove, and it is silent: the
  // displaced holder only notices at its next refresh.
  // MUTATION THAT REDS THIS: make `disposeQuarantine` unlink unconditionally (drop
  // the `raw !== expected` arm) — the successor's claim vanishes.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const successor = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "successor", leg: "python",
    pid: process.pid, host: "box-a", boot_id: "boot-1",
    started_at: Date.now(), expires_at: Date.now() + 120_000,
  })}\n`;
  writeFileSync(path, successor);
  // What the taker READ before the third process wrote: a different, stale claim.
  const judged = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "gone", leg: "pi", pid: 999999999,
    host: "box-a", boot_id: "boot-1", started_at: 0, expires_at: 1,
  })}\n`;
  const moved = takedownClaim(path, "gone");
  assert.ok(moved, "the takedown moves whatever is there into quarantine");
  assert.equal(moved.raw, successor, "…and the bytes it holds are the SUCCESSOR's");
  const disposed = disposeQuarantine(moved.quarantine, moved.raw, path, judged);
  assert.equal(disposed, false, "we did not judge this claim, so it is not ours to drop");
  assert.equal(
    readDrainClaim(spool)?.token, "successor",
    "a claim installed underneath the taker must be RESTORED, not deleted",
  );
  assert.equal(existsSync(moved.quarantine), false, "the quarantine is not left behind");
  assert.equal(
    readFileSync(path, "utf8"), successor,
    "the restored bytes are the displaced holder's OWN, byte for byte",
  );
  // The other direction, same seam: a claim we DID judge is disposed of.
  const ours = takedownClaim(path, "successor");
  assert.ok(ours);
  assert.equal(disposeQuarantine(ours.quarantine, ours.raw, path, successor), true);
  assert.equal(existsSync(path), false, "a claim we judged IS dropped");
  assert.equal(existsSync(ours.quarantine), false);
});

test("#14508: a takedown whose read-back fails RESTORES a regular claim", async (t) => {
  if (process.getuid && process.getuid() === 0) return t.skip("root reads mode-000");
  // `takedownClaim` renames the claim aside and reads it back. A regular file
  // whose read fails (EMFILE/EIO/EACCES after a mode drift) may be a LIVE holder's
  // claim, and the rename vacated the path — unlinking the quarantine destroyed
  // the only copy and handed the path to the next contender (#14508).
  // MUTATION THAT REDS THIS: unlink the quarantine whenever the read-back throws.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const bytes = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "live-holder", leg: "python",
    pid: process.pid, host: "box-a", boot_id: "boot-1",
    started_at: 1000, expires_at: 1600,
  })}\n`;
  writeFileSync(path, bytes);
  chmodSync(path, 0o000);
  let readable = true;
  try { readFileSync(path, "utf8"); } catch { readable = false; }
  if (readable) {
    chmodSync(path, 0o600);
    return;
  }
  const moved = takedownClaim(path, "contender");
  assert.equal(moved, TAKEDOWN_RESTORED, "an unreadable regular read-back must fail closed (restored)");
  assert.equal(existsSync(path), true, "the only copy of the claim must be RESTORED");
  chmodSync(path, 0o600);
  assert.equal(readFileSync(path, "utf8"), bytes, "the restored bytes are the holder's own");
  assert.equal(readDrainClaim(spool)?.token, "live-holder");
  assert.deepEqual(
    readdirSync(spool).filter((n) => n.includes(".tmp-take-")), [],
    "no quarantine residue left behind",
  );
});

test("#14518: a reclaim whose refresh WRITE fails resumes ONLY on an UNEXPIRED lease", async () => {
  // A failed WRITE is not "not ours", and it is not a peer TAKEOVER either
  // (#14518 + review follow-up): the restore puts the OLD record back — ours, but
  // with its OLD `expires_at`. If that lease has EXPIRED, a contender at the same
  // clock can take it over while this pass drains beside it, so the pass may proceed
  // only when the restored lease is still unexpired, and a write failure must stay
  // distinguishable from a takeover.
  // MUTATION THAT REDS THIS: return `still === token` on the failed-write arm (the
  // pre-fix shape) — the expired-lease arm reports success and the competing
  // acquisition below wins a claim the first pass believes it still holds.
  const spool = tmpSpool();
  const mine = acquireDrainClaim(spool, { leg: "pi", nowMs: 1000, ttlMs: 60 });
  assert.ok(mine);
  assert.equal(mine.renew(1100), false, "renew refuses the lapsed lease");
  // A DIRECTORY at the exact scratch path reclaim will write makes the refresh
  // write fail deterministically (the token is known).
  const tmpPath = join(spool, `drain.claim.tmp-${process.pid}-${mine.token}`);
  mkdirSync(tmpPath);
  try {
    assert.equal(
      mine.reclaim(1100), "write_failed",
      "a failed write on an EXPIRED lease is not a takeover and does not re-arm",
    );
    assert.equal(reclaimSucceeded("write_failed"), false, "the pass must NOT resume");
    const onDisk = readDrainClaim(spool);
    assert.equal(onDisk?.token, mine.token, "the restored record is still ours");
    assert.ok((onDisk?.expires_at ?? 0) <= 1100, "…and it is the EXPIRED record");
    // A contender at the SAME clock time can take the expired record over.
    const peer = acquireDrainClaim(spool, { leg: "python", nowMs: 1100, ttlMs: 60 });
    assert.ok(peer, "the restored expired lease is stale to a contender");
    assert.equal(readDrainClaim(spool)?.token, peer.token);
    peer.release();
  } finally {
    rmSync(tmpPath, { recursive: true, force: true });
  }
  // The safe arm: a failed write while the restored lease is still UNEXPIRED
  // keeps the lease and lets the pass continue.
  const spool2 = tmpSpool();
  const live = acquireDrainClaim(spool2, { leg: "pi", nowMs: 1000, ttlMs: 60 });
  assert.ok(live);
  const tmpPath2 = join(spool2, `drain.claim.tmp-${process.pid}-${live.token}`);
  mkdirSync(tmpPath2);
  try {
    assert.equal(live.reclaim(1030), "held", "an unexpired restored lease may continue");
    assert.equal(reclaimSucceeded("held"), true);
    assert.equal(readDrainClaim(spool2)?.token, live.token, "the claim record is still ours");
  } finally {
    rmSync(tmpPath2, { recursive: true, force: true });
    live.release();
  }
});

test("#14508: a METADATA error during a takedown never reads as NON-regular", () => {
  // A read-back failure followed by a METADATA error is not proof the object is
  // non-regular (#14508 follow-up): `objectIsRegular` is tri-state, and UNKNOWN
  // (`undefined`) is honoured like a possible regular claim (restored, never
  // unlinked).
  // MUTATION THAT REDS THIS: treat an lstat throw as `false` (the boolean version) —
  // the quarantine is unlinked and the only copy of the claim is gone.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const bytes = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "live-holder", leg: "python",
    pid: process.pid, host: "box-a", boot_id: "boot-1",
    started_at: 1000, expires_at: 1600,
  })}\n`;
  writeFileSync(path, bytes);
  const moved = takedownClaim(path, "contender", {
    readRaw: () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },
    // Inject the METADATA failure BELOW the production classifier so this row
    // exercises `objectIsRegular`'s OSError -> UNKNOWN mapping (review finding:
    // an `objectType` override replaced the classifier and let the regression
    // through).
    lstat: () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },
  });
  assert.equal(moved, TAKEDOWN_RESTORED);
  assert.equal(existsSync(path), true, "an UNKNOWN object type is honoured (restored)");
  assert.equal(readFileSync(path, "utf8"), bytes);
  assert.deepEqual(
    readdirSync(spool).filter((n) => n.includes(".tmp-take-")), [],
    "no quarantine residue left behind",
  );
});

test("#14508: a takedown whose RESTORE fails blocks contenders while unresolved", async () => {
  // The read-back fails AND the restore cannot happen: the only copy sits in the
  // quarantine and the claim path is VACANT. That must not become a successor: the
  // acquirer fails closed instead of retrying into the vacant name, and a fresh
  // contender is blocked while the unresolved marker exists (#14508 follow-up).
  // MUTATION THAT REDS THIS: return `undefined` from the unreadable branch (the
  // pre-fix shape) — `acquireDrainClaim` retries, wins the vacant name, and a
  // second contender acquires beside the unresolved claim.
  const spool = tmpSpool();
  const stale = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 10 });
  assert.ok(stale);
  const path = join(spool, "drain.claim");
  const original = readFileSync(path, "utf8");
  const refuse = (): void => {
    const err = new Error("ENOSPC") as NodeJS.ErrnoException;
    err.code = "ENOSPC";
    throw err;
  };
  const takedownWithRefusedRestore = (p: string, token: string) =>
    takedownClaim(p, token, {
      readRaw: () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },
      objectType: () => true,
      link: refuse,
      move: refuse,
    });
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const taker = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 2000, ttlMs: 10, state,
    acquireTakedown: takedownWithRefusedRestore,
  });
  assert.equal(taker, undefined, "the acquirer must fail closed, not win the vacant name");
  assert.equal(state.unresolved, true, "the unresolved outcome is marked for the caller");
  const quarantines = readdirSync(spool).filter((n) => n.includes(".tmp-take-"));
  assert.equal(quarantines.length, 1, "the only copy is preserved in the quarantine");
  assert.equal(readFileSync(join(spool, quarantines[0]), "utf8"), original);
  assert.equal(existsSync(path), false, "the restore could not happen");
  assert.ok(
    readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")),
    "the fail-closed marker was left for contenders",
  );
  // A FRESH contender is blocked while the unresolved claim sits in quarantine.
  const state2: { raced: boolean; unresolved?: boolean } = { raced: false };
  const rival = acquireDrainClaim(spool, {
    leg: "python", nowMs: 2001, ttlMs: 10, state: state2,
  });
  assert.equal(rival, undefined, "a contender must not acquire beside the unresolved claim");
  assert.equal(state2.unresolved, true);
  assert.equal(readDrainClaim(spool), undefined, "no claim was installed");
  // ⛔ AND THE OPERATOR SENTENCE FOR THE SAME SPOOL STATE IS THE UNRESOLVED ONE
  // (mirror of Python's report-time check, R6) — not the lost-race sentence.
  writeSpoolEntry(spool, snapshot("sess-unresolved"));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  assert.equal(summary.heldByClaim, true);
  assert.equal(
    summary.claimHolder,
    "a claim could not be restored and is preserved in the quarantine " +
      "(holder unknown) — nothing attempted",
  );
});

test("#14508: a METADATA error during the CLEAR never reads as junk", () => {
  // A metadata error after an unreadable landing is UNKNOWN (tri-state), so the
  // object is honoured (held), never unlinked (#14508 follow-up).
  // MUTATION THAT REDS THIS: treat the landing's lstat error as `false` (the
  // boolean `landedRegular`) — the object is unlinked and the path is emptied.
  const parent = mkdtempSync(join(tmpdir(), `tortoise-capture-clear-${process.pid}-`));
  const spool = join(parent, "spool");
  mkdirSync(spool, { recursive: true });
  const outside = join(parent, "outside.txt");
  writeFileSync(outside, "keep");
  const path = drainClaimPathFor(spool);
  symlinkSync(outside, path);
  const outcome = clearUnusableClaimPath(
    path,
    undefined, undefined, undefined,
    () => undefined,   // the landed bytes could not be had (unreadable regular)
    undefined,         // default objectType -> the production objectIsRegular
    () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },  // metadata error
  );
  assert.equal(outcome, "held");
  assert.equal(fs.lstatSync(path).isSymbolicLink(), true,
    "an UNKNOWN object type is honoured (restored), not unlinked");
  assert.equal(readFileSync(outside, "utf8"), "keep", "the link target is untouched");
});

test("#14508: a CLEAR whose RESTORE fails marks the claim UNRESOLVED", () => {
  // The clear path's FAILED restore must leave the same fail-closed marker as
  // `takedownClaim` (#14508 follow-up): without it this pass answers held while the
  // NEXT acquire finds a vacant path and wins it beside the preserved claim.
  // MUTATION THAT REDS THIS: discard `restoreQuarantine`'s answer in the clear.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  symlinkSync(join(spool, "target-never-followed"), path);
  const refuse = (): void => {
    const err = new Error("ENOSPC") as NodeJS.ErrnoException;
    err.code = "ENOSPC";
    throw err;
  };
  const renameRefuses = (from: string, to: string): void => {
    if (from.includes(".tmp-clear-")) refuse();
    renameSync(from, to);
  };
  const outcome = clearUnusableClaimPath(
    path,
    renameRefuses,   // the initial move works; the restore's move-back refuses
    refuse,          // the restore's link refuses
    undefined,
    () => undefined, // landed bytes could not be had
    () => true,      // a possible regular claim
  );
  assert.equal(outcome, "held");
  assert.equal(existsSync(path), false, "the restore could not happen");
  assert.ok(readdirSync(spool).some((n) => n.includes(".tmp-clear-")),
    "the only copy is preserved in the quarantine");
  assert.ok(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")),
    "the fail-closed marker was written for later contenders");
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const rival = acquireDrainClaim(spool, { leg: "python", nowMs: 2000, ttlMs: 10, state });
  assert.equal(rival, undefined, "a contender cannot acquire beside the unresolved claim");
  assert.equal(state.unresolved, true);
});

test("#14508: an UNRESOLVED marker is BOUNDED and never wedges the drain", () => {
  // The scratch sweeper runs only on the capture WRITE path, so an idle box would
  // be blocked forever by a marker nothing collects. The acquire path re-verifies
  // it: a marker whose quarantine is gone, or older than the sweeper bound, is
  // dropped and the drain proceeds (#14508 follow-up).
  // MUTATION THAT REDS THIS: block on any `*.tmp-unresolved-*` name forever.
  const spool = tmpSpool();
  const stale = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 10 });
  assert.ok(stale);
  const path = join(spool, "drain.claim");
  const refuse = (): void => {
    const err = new Error("ENOSPC") as NodeJS.ErrnoException;
    err.code = "ENOSPC";
    throw err;
  };
  const failing = (p: string, token: string) => takedownClaim(p, token, {
    readRaw: () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },
    objectType: () => true,
    link: refuse,
    move: refuse,
  });
  const state = { raced: false };
  assert.equal(acquireDrainClaim(spool, {
    leg: "pi", nowMs: 2000, ttlMs: 10, state, acquireTakedown: failing,
  }), undefined);
  assert.ok(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")));
  // 1) the quarantine vanishes -> the marker proves nothing is preserved.
  for (const n of readdirSync(spool).filter((n) => n.includes(".tmp-take-"))) {
    unlinkSync(join(spool, n));
  }
  const resumed = acquireDrainClaim(spool, { leg: "python", nowMs: 2001, ttlMs: 10 });
  assert.ok(resumed, "a marker whose quarantine is gone must not block");
  assert.equal(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")), false);
  // 2) a marker older than the sweeper bound is dropped (with its quarantine).
  const state2 = { raced: false };
  assert.equal(acquireDrainClaim(spool, {
    leg: "python", nowMs: 3000, ttlMs: 10, state: state2, acquireTakedown: failing,
  }), undefined);
  const marker = readdirSync(spool).find((n) => n.includes(".tmp-unresolved-"));
  assert.ok(marker, "the second unresolved state was reached");
  const old = new Date(Date.now() - 3_600_000);
  utimesSync(join(spool, marker), old, old);
  const resumed2 = acquireDrainClaim(spool, { leg: "pi", nowMs: 3001, ttlMs: 10 });
  assert.ok(resumed2, "an aged marker must not block the drain forever");
  assert.equal(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")), false);
  assert.equal(readdirSync(spool).some((n) => n.includes(".tmp-take-")), false);
  resumed2.release();
});

test("#14508: reclaim attributes a failed restore truthfully", () => {
  // A failed restore must not invert attribution (#14508 follow-up): an OCCUPIED
  // path holding a peer's record is a TAKEOVER; a VACANT path with the unresolved
  // claim preserved in quarantine is a WRITE FAILURE.
  // MUTATION THAT REDS THIS: return "write_failed" unconditionally on
  // TAKEDOWN_UNRESOLVED (pre-fix), or "takeover" unconditionally.
  const peerBytes = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "peer-token", leg: "python",
    pid: process.pid, host: "box-a", boot_id: "boot-1",
    started_at: 2000, expires_at: 4000,
  })}\n`;
  const spool = tmpSpool();
  const occupied = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 1000, ttlMs: 60,
    reclaimTakedown: (p: string) => {
      writeFileSync(p, peerBytes);
      return TAKEDOWN_UNRESOLVED;
    },
  });
  assert.ok(occupied);
  assert.equal(occupied.reclaim(1100), "takeover",
    "an occupied path holding a peer's record is a TAKEOVER");
  assert.equal(readDrainClaim(spool)?.token, "peer-token");

  const spool2 = tmpSpool();
  const vacant = acquireDrainClaim(spool2, {
    leg: "pi", nowMs: 1000, ttlMs: 60,
    reclaimTakedown: (p: string) => {
      unlinkSync(p);
      return TAKEDOWN_UNRESOLVED;
    },
  });
  assert.ok(vacant);
  assert.equal(vacant.reclaim(1100), "write_failed",
    "a vacant path with the claim preserved in quarantine is a WRITE FAILURE");

  // A MOVE error leaves the record untouched at the path: classify it from disk
  // (held while unexpired), never blame a peer takeover.
  const spool3 = tmpSpool();
  const unmoved = acquireDrainClaim(spool3, {
    leg: "pi", nowMs: 1000, ttlMs: 60,
    reclaimTakedown: () => TAKEDOWN_UNMOVED,
  });
  assert.ok(unmoved);
  assert.equal(unmoved.reclaim(1030), "held",
    "a rename error is not a peer takeover: the untouched record is still ours");
  assert.equal(unmoved.reclaim(1100), "write_failed");
});

test("#14508: an UNRESOLVED marker written MID-ACQUIRE blocks the retry", () => {
  // The marker is re-checked on EVERY acquire attempt (#14508 follow-up): a marker
  // written between attempts must not let the next `linkSync` install into the
  // now-vacant path beside the preserved quarantine.
  // MUTATION THAT REDS THIS: check the marker only once before the loop — attempt 2
  // installs a fresh claim into the vacant path.
  const spool = tmpSpool();
  const stale = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 10 });
  assert.ok(stale);
  const path = join(spool, "drain.claim");
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const contender = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 2000, ttlMs: 10, state,
    acquireTakedown: (p: string, token: string) => {
      const quarantine = `${p}.tmp-take-${process.pid}-${token}`;
      renameSync(p, quarantine);
      const marker = `${p}.tmp-unresolved-${process.pid}-${token}`;
      writeFileSync(marker, `${quarantine}\n`, { flag: "wx", mode: 0o600 });
      return undefined;  // "a peer moved it first" -> the loop retries
    },
  });
  assert.equal(contender, undefined, "the retry must not install beside the unresolved claim");
  assert.equal(state.unresolved, true);
  assert.equal(existsSync(path), false);
});

test("#14508: reclaim classifies a RESTORED unreadable claim, not as a takeover", () => {
  // A read-back failure whose RESTORE SUCCEEDED must not be reported as a peer
  // takeover (#14508 follow-up): the restored record is still OURS, so the
  // outcome is `held` while its lease is unexpired and `write_failed` once expired.
  // MUTATION THAT REDS THIS: return `undefined` from the restored arm (the
  // pre-fix shape) — reclaim then answers `takeover` for every restored claim.
  const spool = tmpSpool();
  const mine = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 1000, ttlMs: 60,
    reclaimTakedown: () => TAKEDOWN_RESTORED,
  });
  assert.ok(mine);
  assert.equal(mine.reclaim(1030), "held", "an unexpired restored lease is still ours");
  assert.equal(mine.reclaim(1100), "write_failed", "an expired restored lease must stop");
  assert.equal(readDrainClaim(spool)?.token, mine.token);
  mine.release();
});

test("#14508: a DISPLACED claim whose restore fails marks the vacant path UNRESOLVED", () => {
  // `disposeQuarantine`'s both-restores-failed arm with a VACANT path must write
  // the same `*.tmp-unresolved-*` marker as `takedownClaim` (#14508 follow-up):
  // otherwise the NEXT acquire installs itself beside the preserved displaced claim.
  // MUTATION THAT REDS THIS: keep the copy but write no marker — the acquire below
  // acquires the vacant name.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const quarantine = join(spool, "drain.claim.tmp-take-9-displaced");
  const peerBytes = "displaced-holder-bytes\n";
  writeFileSync(quarantine, peerBytes);
  const refuse = (): void => {
    const err = new Error("ENOSPC") as NodeJS.ErrnoException;
    err.code = "ENOSPC";
    throw err;
  };
  assert.equal(
    disposeQuarantine(quarantine, peerBytes, path, "<not ours>", refuse, refuse),
    false,
  );
  assert.equal(readFileSync(quarantine, "utf8"), peerBytes, "the only copy is preserved");
  assert.equal(existsSync(path), false, "the restore could not happen");
  assert.ok(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")),
    "the fail-closed marker was written for later contenders");
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const contender = acquireDrainClaim(spool, { leg: "python", nowMs: 2000, ttlMs: 10, state });
  assert.equal(contender, undefined,
    "a contender must not acquire beside the displaced unresolved claim");
  assert.equal(state.unresolved, true);
});

test("#14508: the clear's unresolved restore marks the SAME pass as unresolved", () => {
  // When the clear hits its failed-restore arm it writes the marker and returns
  // `held` with the path vacant. The acquiring pass must report the unresolved
  // sentence (`race.unresolved`), not the lost-race one — the same message the
  // Python leg produces for the same spool state (#14508 follow-up).
  // MUTATION THAT REDS THIS: fall through to `markRaced()` on the held arm.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  symlinkSync(join(spool, "target-never-followed"), path);
  const refuse = (): void => {
    const err = new Error("ENOSPC") as NodeJS.ErrnoException;
    err.code = "ENOSPC";
    throw err;
  };
  const renameRefuses = (from: string, to: string): void => {
    if (from.includes(".tmp-clear-")) refuse();
    renameSync(from, to);
  };
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const claim = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 1000, ttlMs: 10, state,
    clearClaimPath: (p: string) => clearUnusableClaimPath(
      p, renameRefuses, refuse, undefined, () => undefined, () => true,
    ),
  });
  assert.equal(claim, undefined);
  assert.equal(state.unresolved, true, "the pass must report the unresolved state");
  assert.equal(state.raced, false, "not a lost takeover race");
});

test("#14508: a CORRUPT marker never deletes a path outside its quarantine", () => {
  // A marker's payload is UNTRUSTED: age-cleanup must never unlink a path it
  // merely READ from a corrupt marker (#14508 follow-up).
  // MUTATION THAT REDS THIS: accept the marker payload as a bare path (the pre-fix
  // shape) — the outside file is deleted on expiry.
  const parent = mkdtempSync(join(tmpdir(), `tortoise-capture-corrupt-marker-${process.pid}-`));
  const spool = join(parent, "spool");
  mkdirSync(spool, { recursive: true });
  const outside = join(parent, "outside-keep.txt");
  writeFileSync(outside, "keep");
  const old = new Date(Date.now() - 3_600_000);
  const marker = join(spool, `drain.claim.tmp-unresolved-${process.pid}-abcd`);
  writeFileSync(marker, `${outside}\n`);
  utimesSync(marker, old, old);
  const claim = acquireDrainClaim(spool, { leg: "pi", nowMs: 2000, ttlMs: 10 });
  assert.ok(claim, "an aged corrupt marker is dropped, so the drain proceeds");
  claim.release();
  assert.equal(existsSync(marker), false, "the expired marker itself is dropped");
  assert.equal(readFileSync(outside, "utf8"), "keep",
    "a corrupt marker must never direct a delete outside the spool");
  // …a path in ANOTHER directory carrying a protocol-looking name is refused too.
  const other = join(parent, "elsewhere");
  mkdirSync(other);
  const foreign = join(other, "drain.claim.tmp-take-1-x");
  writeFileSync(foreign, "x");
  const marker2 = join(spool, `drain.claim.tmp-unresolved-${process.pid}-ef01`);
  writeFileSync(marker2, `${foreign}\n`);
  utimesSync(marker2, old, old);
  const claim2 = acquireDrainClaim(spool, { leg: "pi", nowMs: 3000, ttlMs: 10 });
  assert.ok(claim2);
  claim2.release();
  assert.equal(existsSync(foreign), true,
    "a marker must not delete a path outside the spool root");
  assert.equal(existsSync(marker2), false);
});

test("#14508: a marker published BETWEEN scan and link withdraws the claim", () => {
  // The marker scan before `linkSync` and the `linkSync` are separate syscalls: if
  // an unresolved publication lands in that window, the fresh claim must be
  // withdrawn and the acquire must fail closed (#14508 follow-up).
  // MUTATION THAT REDS THIS: drop the post-publication marker re-check — this pass
  // returns a claim standing beside the preserved quarantine.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const claim = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 1000, ttlMs: 60, state,
    afterLink: () => {
      const quarantine = join(spool, `drain.claim.tmp-take-${process.pid}-other`);
      writeFileSync(quarantine, "preserved-claim-bytes\n");
      const marker = join(spool, `drain.claim.tmp-unresolved-${process.pid}-x`);
      writeFileSync(marker, `${quarantine}\n`);
    },
  });
  assert.equal(claim, undefined, "the fresh claim must be withdrawn when a marker appears");
  assert.equal(existsSync(path), false,
    "the just-published claim must not stand beside the preserved quarantine");
  assert.ok(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")),
    "the marker stays");
});

test("#14508: the post-publication withdrawal leaves a PEER's replacement claim alone", () => {
  // The withdrawal is a token CAS (not a bare unlinkSync): if a peer legitimately
  // replaced the claim between our link and our re-check, the peer's record must
  // survive (#14508 follow-up).
  // MUTATION THAT REDS THIS: replace the CAS-withdraw with `unlinkSync(path)` —
  // the peer's replacement claim is deleted.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const peerBytes = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "peer-token", leg: "python",
    pid: process.pid, host: "box-a", boot_id: "boot-1",
    started_at: 2000, expires_at: 4000,
  })}\n`;
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const claim = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 1000, ttlMs: 60, state,
    afterLink: () => {
      writeFileSync(path, peerBytes);   // a peer replaced our claim
      const q = join(spool, `drain.claim.tmp-take-${process.pid}-x`);
      writeFileSync(q, "displaced-claim-bytes\n");
      writeFileSync(join(spool, `drain.claim.tmp-unresolved-${process.pid}-x`), `${q}\n`);
    },
  });
  assert.equal(claim, undefined, "fail closed");
  assert.equal(readFileSync(path, "utf8"), peerBytes,
    "a peer's replacement claim must survive the withdrawal");
  assert.equal(state.unresolved, true, "the state is marked unresolved");
});

test("#14508: a NONREGULAR marker is dropped and never blocks", () => {
  // A FIFO/symlink at a marker name must not be followed or hang: markers must be
  // regular files, non-regular objects in the namespace are removed as objects.
  // MUTATION THAT REDS THIS: stat+read the marker without the regular-file gate.
  const spool = tmpSpool();
  const outside = join(spool, "outside-keep.txt");
  writeFileSync(outside, "keep");
  const linkMarker = join(spool, `drain.claim.tmp-unresolved-${process.pid}-sym`);
  symlinkSync(outside, linkMarker);
  const claim = acquireDrainClaim(spool, { leg: "pi", nowMs: 1000, ttlMs: 60 });
  assert.ok(claim, "a symlink marker is dropped, so the drain proceeds");
  claim.release();
  assert.equal(existsSync(linkMarker), false);
  assert.equal(readFileSync(outside, "utf8"), "keep",
    "the symlink target must not be followed or touched");
});

test("#14508: the UNRESOLVED marker is PUBLISHED BEFORE the restore", () => {
  // A marker written only AFTER a failed restore leaves a window in which a
  // contender's `linkSync` lands unseen (#14508 follow-up). Drive a contender from
  // inside the restore attempt: the marker must already exist and block it.
  // MUTATION THAT REDS THIS: create the marker only after a failed restore.
  const spool = tmpSpool();
  const stale = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 10 });
  assert.ok(stale);
  const seen: { markerBeforeRestore?: boolean; contender?: unknown } = {};
  const refuse = (): void => {
    const err = new Error("ENOSPC") as NodeJS.ErrnoException;
    err.code = "ENOSPC";
    throw err;
  };
  const state: { raced: boolean; unresolved?: boolean } = { raced: false };
  const taker = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 2000, ttlMs: 10, state,
    acquireTakedown: (p: string, token: string) => takedownClaim(p, token, {
      readRaw: () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },
      lstat: () => { throw Object.assign(new Error("EIO"), { code: "EIO" }); },
      link: () => {
        seen.markerBeforeRestore = readdirSync(spool).some((n) => n.includes(".tmp-unresolved-"));
        seen.contender = acquireDrainClaim(spool, { leg: "python", nowMs: 2001, ttlMs: 10 });
        refuse();
      },
      move: refuse,
    }),
  });
  assert.equal(taker, undefined);
  assert.equal(seen.markerBeforeRestore, true,
    "the marker must exist BEFORE the restore is attempted");
  assert.equal(seen.contender, undefined,
    "a contender arriving in the restore window must be blocked by the marker");
  assert.equal(state.unresolved, true);
});

test("#14508: the holder line names WHO, UNTIL WHEN and WHERE", async () => {
  // MUTATION THAT REDS THIS: drop the lease deadline or the claim path from the
  // Pi holder line (the pre-fix sentence).
  const spool = tmpSpool();
  // No `nowMs`: the pass reads the wall clock, so the claim must be live now.
  const claim = acquireDrainClaim(spool, { leg: "pi" });
  assert.ok(claim);
  writeSpoolEntry(spool, snapshot("sess-holder-line"));
  try {
    const { fetchImpl } = mockFetch([{ ok: true }]);
    const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
    assert.equal(summary.heldByClaim, true);
    const line = String(summary.claimHolder);
    assert.ok(line.includes(`pid ${process.pid}`), line);
    assert.ok(line.includes("(pi leg)"), line);
    assert.match(line, /, lease to \d{2}:\d{2}:\d{2}Z/);
    assert.ok(line.includes(`(${join(spool, "drain.claim")})`), line);
  } finally {
    claim.release();
  }
  const noLeg = drainClaimHolderLine(
    { token: "t", leg: "", expires_at: 1e30 }, spool,
  );
  assert.equal(
    noLeg,
    `another drainer holds this spool: an unnamed process — nothing attempted ` +
      `(${join(spool, "drain.claim")})`,
  );
});

test("#14350: reclaim re-arms OUR lapsed lease and refuses a peer's", async () => {
  // `renew` refuses an EXPIRED record (a holder that overran must not overwrite the
  // successor that took over), and the pass's one unbounded step — the whole-spool
  // scan — runs inside the lease, so a scan longer than the TTL expired the holder's
  // OWN claim: every later pass then attempted nothing, forever, blaming a peer that
  // does not exist (#14423 merge-gate review, runtime finding; mirrored from Python).
  // `reclaim` decides on OWNERSHIP: the record on disk must still carry our token, and
  // the re-arm is the same compare-and-swap `renew` uses.
  // MUTATION THAT REDS THIS: drop the token check in `reclaim` (a peer's claim is then
  // re-armed under it), or return false unconditionally (the lapsed holder stalls).
  const spool = tmpSpool();
  const mine = acquireDrainClaim(spool, { leg: "pi", nowMs: 1000, ttlMs: 60 });
  assert.ok(mine);
  assert.equal(mine.renew(1100), false, "renew refuses an expired lease");
  assert.equal(mine.reclaim(1100), "rearmed", "…but our OWN lapsed lease is re-armable");
  const armed = readDrainClaim(spool);
  assert.equal(armed?.token, mine.token);
  assert.equal(armed?.expires_at, 1100 + 60, "re-armed from NOW, in ms");
  // A peer's record is never re-armed.
  const peer = acquireDrainClaim(spool, { leg: "python", nowMs: 2000, ttlMs: 60 });
  assert.ok(peer, "the re-armed lease expired, so a peer may take over");
  assert.equal(mine.reclaim(2001), "takeover", "a peer's claim must never be re-armed");
  assert.equal(readDrainClaim(spool)?.token, peer.token);
  peer.release();
});

test("#14350: a symlink at the claim path is removed AS A LINK, never followed", async () => {
  // `clearUnusableClaimPath` unlinks whatever is at the claim path when it is not a
  // regular file. Removing the LINK is the whole point: following it would delete a
  // file OUTSIDE the spool. The Python twin pins this
  // (`test_a_DANGLING_SYMLINK_at_the_claim_path_is_cleared_not_followed`); this leg had
  // no such case, so the divergence was invisible (#14423 cycle-7 review, P2):
  // measured, pointing the unlink at `realpathSync(path)` left the suite 249/249 green.
  // MUTATION THAT REDS THIS: resolve the path before unlinking.
  const parent = mkdtempSync(join(tmpdir(), `tortoise-capture-symlink-${process.pid}-`));
  const spool = join(parent, "spool");
  mkdirSync(spool, { recursive: true });
  const outside = join(parent, "outside.txt");
  writeFileSync(outside, "must not be touched");
  symlinkSync(outside, drainClaimPathFor(spool));
  const claim = acquireDrainClaim(spool, { leg: "pi", nowMs: 1000, ttlMs: 60 });
  assert.ok(claim, "a symlink is corruption, not a holder");
  assert.equal(readFileSync(outside, "utf8"), "must not be touched", "the TARGET was followed");
  claim.release();
});

test("#14350: a NOT-OURS release takes NO destructive step — asserted on the CALL", async () => {
  // The Python leg's `release` reads the token BEFORE moving anything, so a not-ours
  // release does nothing at all; the Pi leg did not mirror that until `9bc74585`
  // (#14423 cycle-6 review, P2). What discriminates the two orders is whether the
  // takedown was CALLED: rename + `linkSync` restore preserves the inode, the mtime
  // and the content, so a byte-level assertion cannot tell them apart (measured — the
  // first two versions of this test were green under the pre-fix body).
  // ⛔ THE SEAM MUST BE ON THE HANDLE WHOSE `release()` IS GRADED. An earlier cut gave
  // it to a second handle that never acquired anything, so `calls` stayed empty under
  // ANY `release()` body and the test was vacuous a third time (#14423 cycle-7 review).
  const spool = tmpSpool();
  const calls: string[] = [];
  const slow = acquireDrainClaim(spool, {
    leg: "python", nowMs: 1000, ttlMs: 60,
    takedown: (path, token) => {
      calls.push(token);
      return takedownClaim(path, token);
    },
  });
  assert.ok(slow);
  const successor = acquireDrainClaim(spool, { leg: "pi", nowMs: 1100, ttlMs: 60 });
  assert.ok(successor);
  assert.equal(slow.release(), false, "the token is no longer ours");
  assert.deepEqual(calls, [], "a not-ours release must not even MOVE the claim");
  assert.equal(readDrainClaim(spool)?.token, successor.token);
  // …and the same instrumented handle DOES take the claim when it owns one.
  const owner = acquireDrainClaim(spool, {
    leg: "pi", nowMs: 1200, ttlMs: 60,
    takedown: (path, token) => {
      calls.push(token);
      return takedownClaim(path, token);
    },
  });
  assert.ok(owner, "the lease expired, so the peer may take over");
  assert.equal(owner.release(), true);
  assert.deepEqual(calls, [owner.token], "an ours release still takes the claim");
  // MUTATION THAT REDS THIS: takedown first, compare after (the pre-`9bc74585` body).
});

test("#14350: an unmakeable root is UNAVAILABLE, not a lost RACE", async () => {
  // `undefined` from `acquireDrainClaim` means two different things, and the
  // difference decides whether `flushSpool` may run the pass UNCLAIMED
  // (#14423 review, P2). An environment that cannot hold a claim at all is the
  // documented "run unclaimed and say so" arm; a lost takeover race with an EMPTY
  // path is NOT — the winner is installing, so the pass must fail CLOSED like the
  // Python leg, where any `undefined`-equivalent becomes `held_by_claim`.
  // MUTATION THAT REDS THIS: mark every `undefined` with `state.raced = true`
  // (the unclaimed arm then never runs on a broken spool, hiding its report).
  const parent = mkdtempSync(join(tmpdir(), `tortoise-capture-race-${process.pid}-`));
  const dir = join(parent, "not-a-directory");
  writeFileSync(dir, "a regular file where the spool root should be");
  const state = { raced: false };
  assert.equal(acquireDrainClaim(dir, { leg: "pi", state }), undefined);
  assert.equal(state.raced, false, "a root that cannot hold a claim is not a lost race");
});

test("#14350: a FUTURE-version claim is unattributable, not reinterpreted", async () => {
  // The version field is load-bearing: a format this build does not know must be
  // staled out (then re-verifiable by its lease), never read with today's rules.
  // MUTATION THAT REDS THIS: drop the version rule from `claimIsStale`.
  const record = {
    version: DRAIN_CLAIM_VERSION + 1, token: "t", leg: "pi", pid: process.pid,
    host: "box-a", boot_id: "boot-1", started_at: 0, expires_at: 2000,
  };
  assert.equal(
    claimIsStale(record, { nowMs: 1000, host: "box-a", bootId: "boot-1" }), true,
  );
});

test("#14350: readDrainClaim is never STRICTER than claimIsStale", async () => {
  // If the reader refuses a record the staleness predicate judges LIVE, the
  // wrapper concludes "no holder" and runs UNCLAIMED beside it — the two-drainer
  // defect. A token-less but lease-bearing record must therefore read as HELD.
  // MUTATION THAT REDS THIS: require `typeof token === "string"` again.
  const spool = tmpSpool();
  writeFileSync(join(spool, "drain.claim"), `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, leg: "pi", pid: process.pid, host: "x",
    started_at: 0, expires_at: Date.now() + 60_000,
  })}\n`);
  const record = readDrainClaim(spool);
  assert.ok(record, "a judgeable record must be readable");
  assert.equal(
    claimIsStale(record, { nowMs: Date.now() }), false,
    "…and the same record is judged live, so the two must agree",
  );
});

test("#14350: a DIRECTORY at the claim path is cleared, not a permanent block", async () => {
  // `linkSync` fails EEXIST at a directory, nothing reads it as a claim, so rule 1
  // says stale — and `continue` would re-link into EEXIST on every attempt, making
  // EVERY later pass report "somebody holds this spool" with no identity, forever.
  // MUTATION THAT REDS THIS: restore `if (raw === undefined) continue;`.
  const spool = tmpSpool();
  mkdirSync(join(spool, "drain.claim"), { recursive: true });
  const claim = acquireDrainClaim(spool, { leg: "pi" });
  assert.ok(claim, "a directory is not a holder — it must not block the drain");
  claim.release();
});

test("#14350: a FIFO at the claim path is cleared, not a permanent block", async () => {
  // A FIFO/socket/device is neither a file nor a symlink, so the previous
  // `clearUnusableClaimPath` sent it to `rmdirSync` — which raises `ENOTDIR`
  // (POSIX `rmdir(2)`; Node's `rmdirSync` is that syscall). The catch answered
  // `false`, the caller answered `undefined` = "somebody else holds it", and
  // NOTHING on this leg could ever remove the object: every pass reported
  // "another drainer holds this spool … pid unknown" with zero POSTs, forever, and
  // the only exit was a PYTHON drain — a dependency a Pi-only host does not have.
  // The Python twin `unlink`s everything that is not an `S_ISDIR`.
  // MUTATION THAT REDS THIS: send the non-directory arm back to `rmdirSync`.
  if (process.platform === "win32") return; // no mkfifo on win32
  const spool = tmpSpool();
  const claimPath = join(spool, "drain.claim");
  try {
    execFileSync("mkfifo", [claimPath], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  // ⛔ THE READER IS ASSERTED WHILE THE FIFO IS STILL THERE. Reading a FIFO blocks
  // until a writer appears, so an ungated read hangs the drain, `renew`, the holder
  // line and every health surface forever; this line hanging IS the red.
  assert.equal(readDrainClaim(spool), undefined, "a FIFO holds no claim");
  // …and `acquire` must REMOVE it, not report a holder that does not exist.
  const claim = acquireDrainClaim(spool, { leg: "pi" });
  assert.ok(claim, "a FIFO is not a holder and must not block the drain");
  claim.release();
});

test("#14350: a FIFO at status.json does not HANG the health line or the claimed pass", () => {
  // ⛔ THE READ THIS PR MOVED ONTO THE DRAIN PATH, gated the way the claim read has
  // been since cycle 5. `recordOutcome` calls `readCaptureStatus` while the one-drainer
  // claim is HELD (`flushSpool` releases in its `finally`, AFTER the pass returns), so
  // a FIFO at `<spool>/status.json` blocked `open(2)` forever INSIDE the claimed
  // section — the spool stayed claimed until its lease was judged stale — and
  // `captureHealthLine` read the same path, so the health line hung instead of
  // reporting the box (#14480 review, P1; the Python twin is
  // `test_a_FIFO_at_the_STATUS_path_does_not_HANG_inside_the_CLAIMED_section`).
  //
  // MUTATION THAT REDS THIS: drop the `lstatSync(...).isFile()` gate from
  // `readCaptureStatus` — THIS LINE HANGS, which is the red (`node --test` times the
  // case out), the same way the pre-existing FIFO-at-the-claim-path row beside it
  // reads.
  if (process.platform === "win32") return; // no mkfifo on win32
  const spool = tmpSpool();
  const statusPath = join(spool, SPOOL_STATUS_FILE);
  try {
    execFileSync("mkfifo", [statusPath], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  assert.equal(readCaptureStatus(spool), undefined, "a FIFO holds no record");
  assert.match(captureHealthLine(spool, { apiKey: "present" }).line, /^capture: /,
    "the health line must render, not block, over a FIFO at status.json");
});

test("#14350: a slow holder's release leaves a SUCCESSOR's claim alone", async () => {
  // The restore path: the takedown moves whatever is at the path aside and compares
  // in quarantine, so a release by a holder whose lease expired — after a successor
  // installed its own claim — must put the SUCCESSOR's bytes back.
  // ⛔ This is the Python twin's `test_a_SUCCESSORS_claim_survives_a_slow_holders_release`,
  // absent here: deleting the `linkSync` restore left this suite 240/240 green
  // (found in review), i.e. the whole restore path was untested on this leg.
  // MUTATION THAT REDS THIS: drop the `linkSync(quarantine, path)` in
  // `disposeQuarantine`.
  const spool = tmpSpool();
  const slow = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 60 });
  assert.ok(slow);
  const successor = acquireDrainClaim(spool, { leg: "pi", nowMs: 1100, ttlMs: 60 });
  assert.ok(successor, "the lease expired, so the peer may take over");
  const successorToken = successor.token;
  assert.equal(slow.release(), false, "the token is no longer ours");
  const onDisk = readDrainClaim(spool);
  assert.ok(onDisk, "the successor's claim must still exist");
  assert.equal(onDisk.token, successorToken, "the successor's claim must SURVIVE");
  assert.equal(successor.renew(1110), true, "and remain renewable");
  successor.release();
});

test("#14350: a release that cannot READ a claim it does not own must not DESTROY it", async () => {
  // A release must prove ownership BEFORE it moves anything. The
  // takedown-then-compare order `rename`d WHATEVER was at the path aside and only
  // then compared a token it had not read — and `takedownClaim` unlinks its
  // quarantine when the displaced bytes cannot be read back, so a successor's
  // claim that is unreadable BY US is DELETED, not restored. Reading our token
  // first has no window at all in the not-ours direction, which is the direction
  // that destroyed a live claim (#14423 cycle-6 review, P2).
  //
  // ⛔ AN UNREADABLE CLAIM, NOT THE INODE/MTIME CLAUSE the review named: that
  // clause CANNOT fail on this order — `rename` keeps the inode and `link`
  // restores a second name to the SAME inode, so both hold under either order.
  // The Python twin measured exactly this and replaced its inode/mtime assertion
  // with a takedown-call count (`test_a_release_does_not_MOVE_a_claim_that_is_not_
  // ours`), whose docstring records that restoring the pre-fix `release` left its
  // suite green. An ES module binding cannot be counted from here, so the
  // discriminating observable used is the destruction itself: under the old order
  // `takedownClaim` renames the claim aside, cannot read it back, UNLINKS the
  // quarantine (so no `.tmp-take-` residue is left to assert on) and the claim is
  // simply GONE.
  // MUTATION THAT REDS THIS: take the claim aside before reading its token.
  const spool = tmpSpool();
  const successorPath = join(spool, "drain.claim");
  const slow = acquireDrainClaim(spool, { leg: "python", nowMs: 1000, ttlMs: 60 });
  assert.ok(slow);
  const successor = acquireDrainClaim(spool, { leg: "pi", nowMs: 1100, ttlMs: 60 });
  assert.ok(successor, "the lease expired, so the peer may take over");
  chmodSync(successorPath, 0o000);
  // A mode the process itself is exempt from (root) cannot build this case: the
  // read would SUCCEED, the token would simply differ, and the destroyer arm is
  // not reached. Say so rather than assert on a shape that was never created.
  let stillReadable = true;
  try { readFileSync(successorPath, "utf8"); } catch { stillReadable = false; }
  if (stillReadable) {
    chmodSync(successorPath, 0o600);
    successor.release();
    return;
  }
  assert.equal(slow.release(), false, "we no longer held it");
  assert.ok(
    existsSync(successorPath),
    "a release that cannot read the claim must LEAVE IT where it is — the takedown " +
    "would have renamed it aside and then unlinked the quarantine it could not read",
  );
  chmodSync(successorPath, 0o600);
  assert.equal(successor.renew(1110), true, "the successor still holds it");
  successor.release();
});

test("#14350: an EMPTY onlySessionId is UNTARGETED — it takes the claim", async () => {
  // The per-entry filter is `opts.onlySessionId && …`, so `""` drains EVERYTHING.
  // Before this change the claim test (`!== undefined`) called it TARGETED and
  // skipped the claim, so one empty string bypassed the one-drainer rule.
  // MUTATION THAT REDS THIS: `if (opts.onlySessionId !== undefined)`.
  const spool = tmpSpool();
  const entry = writeSpoolEntry(spool, {
    sessionId: "empty-id-holder", turns: [{ role: "user", content: "hi" }], nowMs: 1,
  });
  const holder = acquireDrainClaim(spool, { leg: "python" });
  assert.ok(holder);
  let posts = 0;
  const { fetchImpl } = mockFetch([{ ok: true }], () => { posts += 1; });
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1, onlySessionId: "" });
  assert.equal(summary.heldByClaim, true, "an empty session id must not bypass the claim");
  assert.equal(posts, 0);
  assert.equal(summary.filed, 0);
  holder.release();
  assert.ok(entry);
});

test("#14350: an UNREADABLE claim file is HONOURED, never drained beside", async (t) => {
  if (process.getuid && process.getuid() === 0) return t.skip("root reads mode-000");
  // A regular claim we cannot READ (transient EIO/EACCES, or an object we cannot
  // parse) belongs to a holder that may be draining right now. The wrapper used to
  // conclude "no holder" and run the pass UNCLAIMED beside it — the two-drainer
  // defect (review P0 on the Python twin; this leg had the same shape).
  // MUTATION THAT REDS THIS: drop the `existsSync(drainClaimPathFor(dir))` arm.
  const spool = tmpSpool();
  writeSpoolEntry(spool, {
    sessionId: "unreadable-claim", turns: [{ role: "user", content: "hi" }], nowMs: 1,
  });
  // NOT malformed JSON — an unparseable claim is legitimately stale (rule 1). This
  // is a claim we cannot READ AT ALL, which is the case that must fail closed.
  const claimPath = join(spool, "drain.claim");
  writeFileSync(claimPath, `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "t", leg: "python", pid: process.pid,
    host: "x", started_at: 0, expires_at: Date.now() + 60_000,
  })}\n`);
  chmodSync(claimPath, 0o000);
  let posts = 0;
  const { fetchImpl } = mockFetch([{ ok: true }], () => { posts += 1; });
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  chmodSync(claimPath, 0o600);
  assert.equal(summary.heldByClaim, true, "something is at the claim path — fail CLOSED");
  assert.equal(posts, 0, "nothing may be posted beside an unreadable claim");
});

test("#14350: the capacity cause renders the SAME words on both legs", async () => {
  // Both legs persist `reason: "capture_capacity_saturated"` into the SAME
  // `<spool>/status.json`, so the health line is a shared surface: it read
  // `429 capture capacity` on the Python leg (`capture_spool._refusal_label`) and
  // `429 capture_capacity_saturated` here, because this leg's `refusalLabel` had
  // no capacity arm. The PR body publishes the first as the contract (R6: one
  // protocol, a divergence is a defect).
  // MUTATION THAT REDS THIS: delete the `reason === CAPTURE_CAPACITY_CODE` arm
  // from `refusalLabel` — the line then carries the raw code.
  const spool = tmpSpool();
  // A REAL backlog: `queued` is measured from the spool, not read off the record,
  // and the BLOCKED arm only renders when something is actually waiting.
  for (let i = 0; i < 2; i += 1) writeSpoolEntry(spool, snapshot(`sess-capname${i}`));
  writeCaptureStatus(spool, {
    version: 1,
    state: "blocked",
    status: 429,
    reason: CAPTURE_CAPACITY_CODE,
    queued: 2,
    updated_at: new Date(1000).toISOString(),
  });
  const line = captureHealthLine(spool, { apiKey: "tt_x" }).line;
  assert.ok(
    line.includes("429 capture capacity"),
    `the capacity cause must render as "capture capacity": ${line}`,
  );
  assert.ok(
    !line.includes(CAPTURE_CAPACITY_CODE),
    `the raw code must not leak into the operator line: ${line}`,
  );
});

test("#14350: the INSTALL PRIMITIVE is create-if-absent (what renew's CAS rests on)", async () => {
  // `renew` installs its refreshed record with `linkSync` after moving the old one
  // aside (`takedownClaim`), which makes the refresh a compare-and-swap: a peer
  // that claimed inside that window makes the install fail `EEXIST` and ITS record
  // stands. `renameSync` — what this used to do — replaces unconditionally, so the
  // peer's fresh claim is destroyed and both processes hold the spool.
  //
  // ⛔ SCOPE, stated rather than implied: this pins the PROPERTY the CAS depends on
  // (an existing claim path cannot be overwritten by the install). The full
  // interleaving (peer claims between the takedown and the install) is covered
  // deterministically on the Python twin
  // (`test_a_RENEW_never_clobbers_a_peer_that_claimed_in_the_window`), which drives
  // the same `_takedown` arbitrage; a single-threaded test here cannot open that
  // window without injecting into the module under test.
  // MUTATION THAT REDS THIS: swap the first `linkSync` for `renameSync` — the
  // `assert.throws(/EEXIST/)` becomes a silent success and the peer's record is
  // replaced. ⛔ THIS IS THE PRIMITIVE, NOT THE CAS: it cannot see `renew`'s own
  // ordering, which is why the test BELOW drives the window through the takedown
  // seam (#14423 cycle-7 review, P2 — this test used to claim the renew mutation,
  // and reverting `renew` to a `rename` install left it green).
  const spool = tmpSpool();
  const claimPath = join(spool, "drain.claim");
  writeFileSync(claimPath, '{"token":"peer"}\n');
  const tmp = join(spool, "drain.claim.tmp-probe");
  writeFileSync(tmp, '{"token":"ours"}\n');
  assert.throws(() => linkSync(tmp, claimPath), /EEXIST/);
  assert.equal(
    JSON.parse(readFileSync(claimPath, "utf8")).token, "peer",
    "the existing claim must be untouched",
  );
  // and the complementary half: `renameSync` WOULD have replaced it.
  renameSync(tmp, claimPath);
  assert.equal(
    JSON.parse(readFileSync(claimPath, "utf8")).token, "ours",
    "rename replaces unconditionally — which is why the install cannot use it",
  );
});

// ── #14423 cycle-7 review: the three answers the claim path owes, PER CAUSE ────

test("#14350: an UNCLEARABLE obstruction runs the pass UNCLAIMED and NAMES it", async () => {
  // A non-empty directory at `drain.claim` cannot be a claim record and cannot be
  // cleared (`rmdir` → ENOTEMPTY). The pre-fix caller collapsed it into
  // `heldByClaim`, i.e. it named a holder that does not exist and attempted
  // nothing — for EVERY pass, forever: the permanent block #14350 forbids, and a
  // divergence from the Python leg, which discriminates the object's type.
  //
  // MUTATION THAT REDS THIS: drop the `state.obstruction` arm in `flushSpool` (the
  // `existsSync` fail-closed arm then answers `heldByClaim` and files nothing).
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-obstructed"));
  const obstruction = join(spool, "drain.claim");
  mkdirSync(obstruction);
  writeFileSync(join(obstruction, "keep"), "not a claim\n");
  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
  assert.equal(summary.heldByClaim, undefined, "a directory is NOT a holder");
  assert.equal(summary.claimUnavailable, true, "the exclusion was unavailable");
  assert.match(
    String(summary.claimUnavailableReason), /not a claim record/,
    `the reason must NAME the object, not guess at the root: ${summary.claimUnavailableReason}`,
  );
  assert.ok(String(summary.claimUnavailableReason).includes(obstruction),
    "the operator needs the PATH to clear it");
  assert.equal(calls.length, 1, "the pass must still run and file");
  assert.equal(summary.filed, 1);
});

test("#14350: an UNREADABLE regular claim still reads as CONTENTION (fail closed)", async () => {
  // The OTHER direction, and the reason the fix above cannot simply be "run
  // unclaimed whenever the claim is missing": a regular file we cannot read may
  // belong to a drainer that is working right now, so the answer is fail CLOSED.
  //
  // MUTATION THAT REDS THIS: delete the `existsSync` arm (the pass then runs
  // unclaimed beside a live holder — two drainers).
  if (typeof process.getuid === "function" && process.getuid() === 0) return;  // root reads anything
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-unreadable"));
  const claimPath = join(spool, "drain.claim");
  const holder = acquireDrainClaim(spool, { leg: "python" });
  assert.ok(holder);
  chmodSync(claimPath, 0o000);
  try {
    const { fetchImpl, calls } = mockFetch([{ ok: true }]);
    const summary = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 1 });
    assert.deepEqual(calls, [], "fail closed: nothing attempted");
    assert.equal(summary.heldByClaim, true);
    assert.equal(summary.claimUnavailable, undefined);
  } finally {
    chmodSync(claimPath, 0o600);
    holder.release();
  }
});

test("#14350: renew's CAS loses the window to a peer, and the PEER'S claim stands", () => {
  // The window `renew` has to survive: between our takedown (which moves the
  // judged record aside) and our install, a peer claims the spool. The install is
  // `linkSync` — create-if-absent — so it fails EEXIST and THEIR record stands; a
  // `renameSync` install REPLACES it and both processes then hold the spool.
  //
  // The window is driven through the same `takedown` seam `release` uses (the
  // Python twin monkeypatches `_takedown` for the same reason): a test that cannot
  // stand inside the window can only pin the primitive, which is the defect the
  // cycle-7 review found in the sibling test above.
  //
  // MUTATION THAT REDS THIS: install the refresh with `renameSync` (and drop the
  // EEXIST arm) — `renew` then returns true and the on-disk token is OURS.
  const spool = tmpSpool();
  const claimPath = join(spool, "drain.claim");
  const peer = {
    version: DRAIN_CLAIM_VERSION, token: "peer-token", leg: "python",
    pid: process.pid, host: "peerhost", boot_id: "peerboot",
    started_at: 0, expires_at: Date.now() + 600_000,
  };
  const claim = acquireDrainClaim(spool, {
    leg: "pi", ttlMs: 60_000,
    takedown: (p, token) => {
      const moved = takedownClaim(p, token);       // the real move-aside
      writeFileSync(p, `${JSON.stringify(peer)}\n`);  // the peer claims in the window
      return moved;
    },
  });
  assert.ok(claim, "the first acquisition is uncontended");
  assert.equal(
    claim.renew(Date.now() + 1_000), false,
    "we lost the spool to the peer — renew must say so",
  );
  assert.equal(
    JSON.parse(readFileSync(claimPath, "utf8")).token, "peer-token",
    "the peer's fresh claim must be intact: a replace here is two drainers",
  );
});

// ── #14423 cycle-7 review: the exclusion being OFF is a DURABLE fact ─────────

test("#14350: a recorded claim-unavailable FACT is rendered on the health line", () => {
  // Both legs read the SAME `<spool>/status.json`, so a box whose claim path is
  // obstructed must say so in the one line an operator reads — not only on a
  // stderr the firing path discards. The wording is byte-identical to the Python
  // leg's (`capture_spool._spool_health_line`); if it drifts, a human who ran the
  // other leg sees two different answers about one box.
  //
  // MUTATION THAT REDS THIS: drop the `claim_unavailable` arm from `spoolHealthLine`
  // (the line then reports a perfectly healthy drain).
  const spool = tmpSpool();
  writeCaptureStatus(spool, {
    version: 1, state: "ok",
    claim_unavailable: true,
    claim_unavailable_reason: "/x/drain.claim exists and is not a claim record",
    updated_at: new Date().toISOString(),
  });
  const line = captureHealthLine(spool, { apiKey: "present" }).line;
  assert.match(line, /NO drain exclusion/, line);
  assert.match(line, /not a claim record/, "the line must name WHAT stops it: " + line);
  assert.match(line, /^capture: OK \(0 queued\)/, "the verdict itself must not move");
});

test("#14350: a PEER's removal during the clear answers `gone`, not `refused`", () => {
  // ⛔ THE DISTINCTION A BOOLEAN COULD NOT MAKE, and collapsing it ran a whole pass
  // UNCLAIMED beside a live peer claim: two legs meet at a FIFO at the claim path,
  // this one looks at it, the peer removes it, and this one's removal step then
  // answers `ENOENT`. Read as "cannot be cleared", `acquireDrainClaim` returns
  // `undefined` with `state.obstruction` set and `flushSpool` runs the entire pass
  // without the exclusion — while the peer's claim sits on disk. `gone` makes the
  // caller RETRY instead (the Python leg's
  // `test_a_peer_RELEASING_during_the_clear_is_RETRIED_not_called_unclearable`
  // drives the same interleave end-to-end).
  //
  // The `rename` seam is the same interleave the Python test drives by
  // monkeypatching `os.rename` — the removal IS a rename since #14480, because
  // `unlink` is by NAME and could delete a claim a peer installed in the window.
  //
  // MUTATION THAT REDS THIS: return `"refused"` from the `ENOENT` arms.
  // ⛔ THE FIFO IS BUILT THE SAME GUARDED WAY THE PRE-EXISTING TEST ABOVE BUILDS IT
  // (#14480 review, F4): unguarded, a win32 box (or one without the `mkfifo` binary)
  // THROWS here, so the suite reds for an environment reason and names none of the
  // behaviour under test. The Python twin skips instead (`not hasattr(os, "mkfifo")`).
  if (process.platform === "win32") return; // no mkfifo on win32
  const fifo = join(tmpSpool(), "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  const peerWins = (): void => {
    const err = new Error("ENOENT") as NodeJS.ErrnoException;
    err.code = "ENOENT";
    throw err;
  };
  const outcome = clearUnusableClaimPath(fifo, peerWins);
  assert.equal(outcome, "gone",
    "a peer that removed the obstruction is not an unclearable path: " + outcome);
});

test("#14350: a leftover ASIDE copy does not report the claim path UNCLEARABLE", () => {
  // `refused` means THE CLAIM PATH could not be cleared — never "an aside copy
  // survived" (#14480 review at `1a0c29c3`, P2; reproduced on the Python twin,
  // which answered `refused` while `os.path.lexists(path)` was already false).
  //
  // The obstruction is MOVED ASIDE first, so the claim path is FREE by the time the
  // junk copy is disposed of. Answering `refused` records an obstruction and
  // `flushSpool` then runs the WHOLE PASS UNCLAIMED over a writable spool root —
  // beside any peer that took the free path — and stamps a durable reason that is
  // not true. `done` is the measured answer; the leftover is swept by `*.tmp-*`.
  //
  // MUTATION THAT REDS THIS: return "refused" from the disposal `catch`.
  if (process.platform === "win32") return; // no mkfifo on win32
  const fifo = join(tmpSpool(), "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — nothing to grade
  }
  const junkRefuses = (): never => {
    const err = new Error("EIO") as NodeJS.ErrnoException;
    err.code = "EIO";
    throw err;
  };
  const outcome = clearUnusableClaimPath(fifo, undefined, undefined, junkRefuses);
  assert.equal(outcome, "done",
    "the rename vacated the claim path, so the clear is done: " + outcome);
  assert.equal(existsSync(fifo), false,
    "the obstruction must be gone from the claim path");
});

test("#14350: the clear NEVER deletes an object it did not judge", () => {
  // The obstruction clear deletes something that is NOT ours, so it goes through
  // the same atomic arbiter as every other removal: the object is MOVED ASIDE and
  // the object that LANDED is what gets judged.
  //
  // ⛔ THE PREDECESSOR OF THIS TEST DROVE AN `lstat` SEAM and asserted `refused`
  // when the identity changed — narrowing the check-then-unlink window without
  // closing it, and pinning the wrong answer while doing so (#14480 review, F2 and
  // P2-4): between the re-read and the `unlink` a peer can still install its claim,
  // and `unlink` deletes by NAME. An inode compare is not sound evidence either —
  // ext4/xfs reuse a freed inode number, so "same dev+ino" can be a DIFFERENT live
  // lockfile (`filelock` GHSA-fq56-3cx3-fjxp, two holders).
  //
  // So the interleave driven here is the REAL one: a peer replaces the FIFO with its
  // own VALID claim in the window between this leg's look and the removal. The object
  // that lands in the quarantine is then a regular file, i.e. a claim: it must be put
  // BACK and reported as CONTENTION — never deleted, and never reported as an
  // unclearable path (which ran a whole pass unclaimed beside it).
  //
  // MUTATION THAT REDS THIS: unlink/quarantine-delete without judging what landed
  // (drop the `landedRaw` arm).
  // ⛔ GUARDED LIKE THE PRE-EXISTING FIFO TEST (#14480 review, F4) — see the note in
  // the `gone` test above for why an unguarded `mkfifo` is an environment red.
  if (process.platform === "win32") return; // no mkfifo on win32
  const dir = tmpSpool();
  const fifo = join(dir, "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  const peerRaw = JSON.stringify({
    version: 1, token: "peer-token", leg: "pi", pid: process.pid,
    host: "h", started_at: 0, expires_at: Date.now() + 600_000,
  });
  let installed = false;
  const peerInstallsFirst = (from: string, to: string): void => {
    if (from === fifo && !installed) {
      installed = true;
      unlinkSync(from);                       // the peer's release lands first …
      writeFileSync(from, peerRaw);           // … and its claim is in the path
    }
    renameSync(from, to);
  };
  const outcome = clearUnusableClaimPath(fifo, peerInstallsFirst);
  assert.ok(installed, "the test never reached the removal");
  assert.equal(outcome, "held",
    "a claim that appears in the window is CONTENTION, not an unclearable path: " + outcome);
  assert.ok(existsSync(fifo), "the live claim this call did not judge was deleted");
  assert.equal(readFileSync(fifo, "utf8"), peerRaw,
    "the peer's claim must be restored BYTE for byte");
});

test("#14350: the clear HONOURS a landed REGULAR file it could not READ", () => {
  // `landedRaw` is `undefined` for TWO different facts and only one of them says
  // "drop it": *not a regular file* (a symlink/FIFO/socket/device — corruption) and
  // *a regular file whose bytes could not be had* (`EMFILE`, `EIO`, `EACCES` after a
  // mode drift). The second is a PEER'S CLAIM that arrived in the window, and
  // `unlink`ing it lets this process win the next `linkSync` — two holders for up to
  // `ttl/3`, silently (`filelock` GHSA-fq56-3cx3-fjxp). It also inverts the doctrine
  // `acquireDrainClaim` states below: a regular claim we could not read is HONOURED
  // and never unlinked (#14480 review, F3).
  //
  // MUTATION THAT REDS THIS: treat `undefined` from the read as "not a claim" and
  // fall through to `unlinkSync(quarantine)` — the answer becomes `done` and the
  // peer's claim is gone.
  if (process.platform === "win32") return; // no mkfifo on win32
  if (typeof process.getuid === "function" && process.getuid() === 0) return; // root reads anything
  const fifo = join(tmpSpool(), "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  const peerRaw = JSON.stringify({
    version: 1, token: "peer-token", leg: "pi", pid: process.pid,
    host: "h", started_at: 0, expires_at: Date.now() + 600_000,
  });
  let installed = false;
  const peerInstallsFirstThenUnreadable = (from: string, to: string): void => {
    if (from === fifo && !installed) {
      installed = true;
      unlinkSync(from);                       // the peer's release lands first …
      writeFileSync(from, peerRaw);           // … and its claim is in the path
    }
    renameSync(from, to);
    chmodSync(to, 0o000);                     // a transient read error on a good file
  };
  const outcome = clearUnusableClaimPath(fifo, peerInstallsFirstThenUnreadable);
  assert.ok(installed, "the test never reached the removal");
  assert.equal(outcome, "held",
    "a regular file we could not read is a possible HOLDER, not junk: " + outcome);
  assert.ok(existsSync(fifo), "a live claim this call could not judge was unlinked");
  chmodSync(fifo, 0o600);
  assert.equal(readFileSync(fifo, "utf8"), peerRaw,
    "the peer's claim must be back in the path, byte for byte");
});

test("#14350: the clear RESTORES by rename when the link is refused", () => {
  // A filesystem that refuses hard links is the reachable failure of the restore,
  // and the first cut deleted the object it had just promised to honour: the
  // `linkSync` raised, the warning went to a stderr the session discards, and the
  // quarantine was unlinked unconditionally. The claim path had ALREADY been
  // vacated by the caller's `rename`, so the peer's record existed nowhere while
  // the peer still believed it held — and this process then won the next
  // `linkSync`: the two-holder window this mechanism exists to close, with the only
  // copy of the evidence destroyed (#14480 cycle-17 review, P3).
  //
  // `rename` needs no hard link, so it puts the object back while the claim path is
  // still free — the fallback `filelock`'s stale break takes (`tox-dev/filelock#843`).
  //
  // MUTATION THAT REDS THIS: unlink the quarantine on the non-`EEXIST` failure (the
  // pre-fix body) — the peer's claim is gone and the path is empty.
  if (process.platform === "win32") return; // no mkfifo on win32
  if (typeof process.getuid === "function" && process.getuid() === 0) return; // root reads anything
  const spool = tmpSpool();
  const fifo = join(spool, "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  const peerRaw = JSON.stringify({
    version: 1, token: "peer-token", leg: "pi", pid: process.pid,
    host: "h", started_at: 0, expires_at: Date.now() + 600_000,
  });
  let installed = false;
  const peerInstallsFirstThenUnreadable = (from: string, to: string): void => {
    if (from === fifo && !installed) {
      installed = true;
      unlinkSync(from);                       // the peer's release lands first …
      writeFileSync(from, peerRaw);           // … and its claim is in the path
    }
    renameSync(from, to);
    chmodSync(to, 0o000);                     // a transient read error on a good file
  };
  const linkRefused = (from: string, to: string): void => {
    if (from.includes(".tmp-clear-")) {
      throw Object.assign(new Error("EPERM: operation not permitted"), { code: "EPERM" });
    }
    linkSync(from, to);
  };
  const outcome = clearUnusableClaimPath(fifo, peerInstallsFirstThenUnreadable, linkRefused);
  assert.ok(installed, "the test never reached the restore");
  assert.equal(outcome, "held",
    "the object is a possible HOLDER: contention, not an unclearable path: " + outcome);
  assert.ok(existsSync(fifo),
    "the restore must not DELETE the object it could not link back: the path " +
    "was vacated and the quarantined copy is the only one left");
  chmodSync(fifo, 0o600);
  assert.equal(readFileSync(fifo, "utf8"), peerRaw,
    "the peer's claim must be back at the path, byte for byte");
  assert.deepEqual(readdirSync(spool).filter((n) => n.includes(".tmp-clear-")), [],
    "a restore that succeeded leaves no quarantine behind");
});

test("#14350: the clear PRESERVES the copy it cannot restore", () => {
  // The DOUBLE failure: the link is refused AND the rename back fails. Both
  // restores are gone, so the quarantined copy is the ONLY surviving evidence of
  // the holder this call displaced. The answer stays `held`: the displaced holder
  // still believes it holds, so this pass must not run beside it (`refused` sets
  // `state.obstruction`, whose flush arm runs the pass UNCLAIMED).
  //
  // MUTATION THAT REDS THIS: unlink the quarantine when the restore fails.
  if (process.platform === "win32") return; // no mkfifo on win32
  if (typeof process.getuid === "function" && process.getuid() === 0) return; // root reads anything
  const spool = tmpSpool();
  const fifo = join(spool, "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  const peerRaw = JSON.stringify({
    version: 1, token: "peer-token", leg: "pi", pid: process.pid,
    host: "h", started_at: 0, expires_at: Date.now() + 600_000,
  });
  let installed = false;
  const peerInstallsFirstThenUnreadable = (from: string, to: string): void => {
    if (from === fifo && !installed) {
      installed = true;
      unlinkSync(from);
      writeFileSync(from, peerRaw);
    }
    renameSync(from, to);
    chmodSync(to, 0o000);
  };
  const renameBackRefused = (from: string, to: string): void => {
    if (from.includes(".tmp-clear-") && to === fifo) {
      throw Object.assign(new Error("EACCES: permission denied"), { code: "EACCES" });
    }
    peerInstallsFirstThenUnreadable(from, to);
  };
  const linkRefused = (from: string, to: string): void => {
    if (from.includes(".tmp-clear-")) {
      throw Object.assign(new Error("EPERM: operation not permitted"), { code: "EPERM" });
    }
    linkSync(from, to);
  };
  const outcome = clearUnusableClaimPath(fifo, renameBackRefused, linkRefused);
  assert.ok(installed, "the test never reached the restore");
  assert.equal(outcome, "held",
    "the displaced holder still believes it holds: `held`, never `refused` " +
    "(whose flush arm runs the pass unclaimed): " + outcome);
  const preserved = readdirSync(spool).filter((n) => n.includes(".tmp-clear-"));
  assert.equal(preserved.length, 1,
    "the only surviving copy of an object we could neither judge nor restore must " +
    "be LEFT IN PLACE: " + JSON.stringify(preserved));
  chmodSync(join(spool, preserved[0]), 0o600);
  assert.equal(readFileSync(join(spool, preserved[0]), "utf8"), peerRaw,
    "the preserved copy must be the peer's claim, byte for byte");
  assert.equal(existsSync(fifo), false,
    "both restores failed, so the path stays as the caller left it");
});

test("#14350: a peer claim landing in the clear window is CONTENTION, not an unclaimed pass", () => {
  // ⛔ THE DISPOSITION, NOT JUST THE PRIMITIVE. The `held` arm of
  // `acquireDrainClaim` is the whole difference between "somebody holds it, do
  // nothing" and "run the pass UNCLAIMED beside a live claim" (`flushSpool` takes
  // the unclaimed arm whenever `state.obstruction` is set, and that arm also stamps
  // the false reason "…exists and is not a claim record… could not be cleared").
  // The sibling test above drives `clearUnusableClaimPath` DIRECTLY and asserts its
  // return value, so reverting the arm (`opts.state.obstruction = path` inside it)
  // redded NOTHING — rule 1 of the attribution contract, a new guard with no mutant
  // of its own (#14480 review, F2). The Python twin's
  // `test_a_peer_claim_landing_in_the_clear_window_is_NOT_an_unclaimed_pass` drives
  // `acquire` end to end; this is its Pi counterpart.
  //
  // MUTATION THAT REDS THIS: add `if (state) state.obstruction = path;` inside the
  // `held` arm of `acquireDrainClaim`.
  if (process.platform === "win32") return; // no mkfifo on win32
  const spool = tmpSpool();
  const fifo = join(spool, "drain.claim");
  try {
    execFileSync("mkfifo", [fifo], { stdio: "ignore" });
  } catch {
    return; // no `mkfifo` on this box — the object cannot be built, so nothing to grade
  }
  const peerRaw = JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "peer-token", leg: "pi", pid: process.pid,
    host: "h", started_at: 0, expires_at: Date.now() + 600_000,
  });
  let installed = false;
  const peerInstallsFirst = (from: string, to: string): void => {
    if (from === fifo && !installed) {
      installed = true;
      unlinkSync(from);                       // the peer's release lands first …
      writeFileSync(from, peerRaw);           // … and its claim is in the path
    }
    renameSync(from, to);
  };
  const state: { raced: boolean; obstruction?: string } = { raced: false };
  const claim = acquireDrainClaim(spool, {
    leg: "pi",
    state,
    clearClaimPath: (p) => clearUnusableClaimPath(p, peerInstallsFirst),
  });
  assert.ok(installed, "the test never reached the clear");
  assert.equal(claim, undefined, "a peer's claim that landed in the window is a HOLDER");
  assert.equal(state.obstruction, undefined,
    "CONTENTION is not an unclearable path: reporting it as one runs the pass " +
      "UNCLAIMED beside a live claim");
  assert.equal(readFileSync(fifo, "utf8"), peerRaw,
    "the peer's live claim was deleted by the clear");
});

test("#14350: the gone/done retry IS a lost race, and marks it", () => {
  // Every other lost-race arm sets `state.raced`, which makes `flushSpool` fail
  // CLOSED (treat it as held). The `gone`/`done` arm was the one that did not: two
  // exhausted attempts that way leave `state` empty, the path empty and no record,
  // so `flushSpool` reaches the "no claim AND nothing at the path" arm, runs the
  // WHOLE pass UNCLAIMED, and stamps `claimUnavailable` with the DEFAULT reason —
  // "the spool root cannot hold a claim" — which is FALSE (the root is fine; the
  // object moved). The Python leg fails closed in the same state (`acquire` →
  // `None` → `held_by_claim`) (#14480 review, F4).
  //
  // MUTATION THAT REDS THIS: drop `markRaced()` from the `gone`/`done` arm — the
  // state then reports no race even though both attempts lost one.
  const spool = tmpSpool();
  mkdirSync(join(spool, "drain.claim"), { recursive: true });
  const state: { raced: boolean } = { raced: false };
  const claim = acquireDrainClaim(spool, {
    leg: "pi",
    state,
    clearClaimPath: () => "gone",
  });
  assert.equal(claim, undefined, "both attempts lost the object, so no claim is held");
  assert.equal(state.raced, true,
    "the retry lost a race; reading it as 'this root cannot hold a claim' runs the " +
      "pass unclaimed under a reason that was never measured");
});

test("#14350: a HEALTHY pass clears the recorded claim fact (no one-way latch)", async () => {
  // The other direction, and the reason the field cannot simply be kept: a durable
  // marker nobody clears teaches an operator to ignore the line.
  //
  // ⛔ THIS TEST USED TO WRITE THE "HEALTHY" RECORD ITSELF, which made it VACUOUS:
  // it never called `flushSpool`, so the mutation it named could not reach it
  // (measured — `pass 1 / fail 0` with the stale field kept on the `ok` write,
  // while the Python twin redded). It now drives a REAL pass.
  //
  // MUTATION THAT REDS THIS: delete the `if (summary.claimHeld)` clearing arm of
  // `applyClaimPolicy` (cycle 12 moved the clearing there: it is ONE exported policy
  // for both legs now, not a block inside `recordOutcome`, and the mutation named here
  // was re-aimed at where the code actually lives — #14480 review F1).
  // ⛔ NOT "keep `previous?.claim_unavailable` on the `ok` write": this spool is EMPTY
  // ON PURPOSE (see below), so `summary.attempted === 0`, so the `attempted > 0` `ok`
  // write NEVER EXECUTES and that mutant cannot reach the assertion below. Naming it
  // was the same unattributable-catch defect cycle 9 fixed on this very test (#14480
  // review, F3).
  //
  // ⛔ THE PASS IS DRIVEN THROUGH THE EXTENSION, not `flushSpool(cfg, {dir})`: the
  // durable write lives in the extension's own `recordOutcome`, which records to
  // the spool it was REGISTERED with. A direct `flushSpool` call therefore clears
  // nothing and the assertion would pass for the wrong reason.
  // ⛔ AND THE SPOOL IS EMPTY, DELIBERATELY: this is the shape the finding names. A
  // pass that FILES clears the field through the `ok` write's fresh record, so a
  // test with an entry in the spool cannot discriminate the no-op clearing at all
  // (measured: disabling it left such a test green). The pass here HOLDS the claim
  // and attempts NOTHING, which is precisely the pass that used to write nothing.
  const spool = tmpSpool();
  writeCaptureStatus(spool, {
    version: 1, state: "ok",
    claim_unavailable: true,
    claim_unavailable_reason: "stale obstruction",
    updated_at: new Date().toISOString(),
  });
  const accepted = statusFetch(200);
  const first = await sessionStartLines(spool, accepted.fetchImpl);
  assert.equal(
    first.calls.filter((u) => u.endsWith("/v1/sessions")).length, 0,
    "this test is about the pass that attempts NOTHING",
  );
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.claim_unavailable, undefined,
    "a pass that HELD the claim must clear the stale fact: " + JSON.stringify(recorded));
  const line = captureHealthLine(spool, { apiKey: "present" }).line;
  assert.doesNotMatch(line, /NO drain exclusion/, line);
});

test("#14350: a TARGETED pass cannot erase the durable claim fact (F1)", () => {
  // ⛔ ONLY A PASS THAT HELD THE CLAIM MAY CLEAR IT (#14480 review, F1).
  //
  // The targeted (live) pass takes NO claim by design, so it reports neither
  // `claimUnavailable` nor `claimHeld`. Its fresh `ok` record — a record with no claim
  // field — therefore DELETED the durable fact, and the record is the SHARED
  // `<spool>/status.json`, so this leg erased the warning the Python leg renders.
  //
  // MUTATION THAT REDS THIS: drop the final `next && hadFact` carry-forward arm from
  // `applyClaimPolicy` (the pre-fix behaviour: the earned record replaces the file
  // wholesale).
  const previous = {
    version: 1 as const, state: "ok" as const,
    claim_unavailable: true,
    claim_unavailable_reason: "the spool root cannot hold a claim",
    updated_at: "2026-01-01T00:00:00.000Z",
  };
  const earned = { version: 1 as const, state: "ok" as const,
                   updated_at: "2026-01-02T00:00:00.000Z" };
  const out = applyClaimPolicy(earned, previous, {});
  assert.ok(out, "the pass earned a record, so one is written");
  assert.equal(out.claim_unavailable, true,
    "a pass that never asked for the claim cannot clear the fact");
  assert.equal(out.claim_unavailable_reason,
    "the spool root cannot hold a claim");
  assert.equal(out.updated_at, "2026-01-02T00:00:00.000Z",
    "the state half of the record IS this pass's observation");
});

test("#14350: the TARGETED pass carries the fact END-TO-END (F1)", async () => {
  // ⛔ THE POLICY IS NOT THE WIRING (review, cycle 15 P2). Every other F1 row on
  // this leg calls `applyClaimPolicy` directly, so re-introducing the PRE-FIX call
  // site — `if (summary.claimHeld || next === null) next = applyClaimPolicy(…)`, i.e.
  // a claim-less pass with an earned record BYPASSES the policy — left the suite
  // green while the durable fact was erasable again on this leg. The Python twin
  // drives a real `flush_spool(only_session_id=…)`; this drives the extension.
  //
  // The ONLY writer here is the targeted/live pass: a real peer holds the drain
  // claim, so the general pass is CONTENTION — it takes no claim, attempts nothing
  // and writes nothing. That is what makes the assertion about the live pass.
  //
  // MUTATION THAT REDS THIS: restore the conditional call site above.
  const spool = tmpSpool();
  writeCaptureStatus(spool, {
    version: 1, state: "ok",
    claim_unavailable: true,
    claim_unavailable_reason: "stale obstruction",
    updated_at: new Date().toISOString(),
  });
  // Install a REAL claim through the module's own API (a hand-built directory is
  // not a claim record and would be broken as stale instead of honoured).
  const peer = acquireDrainClaim(spool, { leg: "peer" });
  assert.ok(peer, "the fixture must hold a real claim, or the general pass writes");
  writeSpoolEntry(spool, snapshot("live-carried"));
  const { fetchImpl } = mockFetch([{ ok: true }]);
  const pi = mockPi();
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));
  await pi.handlers.session_shutdown(
    { reason: "quit" },
    mockCtx({ entries: PI_ENTRIES, sessionId: "live-carried" }),
  );
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.claim_unavailable, true,
    "a claim-less pass has no standing to clear the fact, and the call site must "
      + "apply the policy to see that: " + JSON.stringify(recorded));
  assert.equal(recorded?.claim_unavailable_reason, "stale obstruction",
    JSON.stringify(recorded));
});

test("#14350: a TARGETED pass that earned NO record writes nothing at all (F1)", () => {
  // The other half of the same rule: an empty or backoff-only targeted pass observed
  // nothing, so it must neither clear the fact nor invent a record.
  //
  // MUTATION THAT REDS THIS: return `next ?? previous` from the carry-forward arm
  // unconditionally, which rewrites the unchanged record (a write nothing observed).
  const previous = {
    version: 1 as const, state: "blocked" as const, reason: "quota_exceeded",
    claim_unavailable: true,
    claim_unavailable_reason: "the spool root cannot hold a claim",
    updated_at: "2026-01-01T00:00:00.000Z",
  };
  assert.equal(applyClaimPolicy(null, previous, {}), null);
});

test("#14350: the claim policy agrees between both legs on every summary shape", () => {
  // ⛔ THE TWO LEGS ARE ONE PROTOCOL on a SHARED file, so their policy is compared
  // rather than each leg's own opinion of it. This matrix is the SAME one the Python
  // twin drives (`test_the_claim_policy_agrees_on_every_summary_shape`), so a leg that
  // drifts reds on its own row.
  //
  // MUTATION THAT REDS THIS: make any one row below disagree with the Python twin —
  // e.g. clear the fact on a pass that did not hold the claim, or write a record from
  // a targeted pass that observed nothing.
  const fact = {
    version: 1 as const, state: "ok" as const,
    claim_unavailable: true, claim_unavailable_reason: "obstructed",
    updated_at: "2026-01-01T00:00:00.000Z",
  };
  const earned = { version: 1 as const, state: "ok" as const,
                   updated_at: "2026-01-02T00:00:00.000Z" };
  // [label, earned, summary, writes?, claim_unavailable on the result, prior?]
  // ⛔ `prior: false` MEANS THERE IS NO FACT TO CARRY (review, cycle 15 P2). Every
  // other row starts from an existing fact, so widening "carry it forward" to
  // "always stamp it" (`if (next)`) was green here — and a healthy box would then
  // report `NO drain exclusion` forever. It is the false-positive direction, and it
  // is the only row that can see it.
  const matrix: Array<[string, object | null, object, boolean, boolean | null,
    boolean?]> = [
    ["targeted, earned nothing", null, {}, false, null],
    ["targeted, earned ok", earned, {}, true, true],
    ["targeted, earned ok, NO prior fact", earned, {}, true, false, false],
    ["holder, earned nothing", null, { claimHeld: true }, true, false],
    ["holder, earned ok", earned, { claimHeld: true }, true, false],
    ["unclaimed, earned nothing", null, { claimUnavailable: true }, true, true],
    ["unclaimed AND holder", null, { claimUnavailable: true, claimHeld: true },
      true, true],
    // ⛔ THE EMPTY-REASON ROW (review, cycle 14, P3). An empty reason is NO reason:
    // both legs must fall back to the SAME default, because they write the same
    // `<spool>/status.json`. This leg used `??` (so `""` was written verbatim) while
    // the Python leg used `or` (so `""` defaulted) — the predicate class
    // `client_captured_at_source` was fixed for, missed here because no row carried
    // `""`.
    ["unclaimed, reason is EMPTY", null,
      { claimUnavailable: true, claimUnavailableReason: "" }, true, true],
  ];
  for (const [label, earnedRec, summary, writes, expected, prior] of matrix) {
    // ⛔ A FRESH COPY OF BOTH INPUTS PER ROW (review, cycle 15 P3). One mutable
    // `earned` object was reused across rows and `applyClaimPolicy` MUTATES its
    // `next`, so "holder, earned ok" only detected a missing `delete` because the
    // earlier "targeted, earned ok" row had already stamped the fact onto that shared
    // object — moved first, it passed with the clearing deleted. Order-dependence
    // in a matrix is a guard that grades whichever row happened to run earlier.
    const out = applyClaimPolicy(
      earnedRec ? { ...earnedRec } : null,
      prior === false ? undefined : { ...fact },
      summary as never);
    assert.equal(out !== null, writes, label + " → writes? " + JSON.stringify(out));
    if (writes) {
      assert.equal(Boolean(out?.claim_unavailable), expected,
        label + " → " + JSON.stringify(out));
    }
    if (writes && (summary as { claimUnavailableReason?: string })
        .claimUnavailableReason === "") {
      assert.equal(out?.claim_unavailable_reason,
        "the spool root cannot hold a claim",
        "an EMPTY reason is no reason on BOTH legs, not empty on one: "
          + JSON.stringify(out));
    }
  }
});

test("#14350: a FAILED restore does not delete the only copy of a peer claim", () => {
  // ⛔ `link(2)` FAILS WITH MORE THAN EEXIST (review, cycle 16, P1): the rename
  // already vacated the claim path, so once the object is in the quarantine it is the
  // ONLY copy of a live holder's claim. This branch used to warn and then
  // `unlinkSync` unconditionally, emptying the path for the next `linkSync` — two
  // holders for up to `ttl/3`, silently, evidence gone. `link(2)` lists
  // EACCES/EDQUOT/EIO/EMLINK/ENOSPC/EPERM/EROFS/EXDEV beside EEXIST, and ENOSPC on a
  // spool directory is the ordinary case.
  //
  // The failure is produced deterministically at the PRIMITIVE: a restore target
  // inside a directory that does not exist makes `linkSync` fail with ENOENT — an
  // errno that is not EEXIST, exactly the class above — so no seam is needed.
  //
  // MUTATION THAT REDS THIS: restore the unconditional `unlinkSync(quarantine)` on
  // the failure branch (then the quarantine is gone and the return value is `true`).
  const spool = tmpSpool();
  const quarantine = join(spool, "drain.claim.tmp-clear-1-peer");
  writeFileSync(quarantine, "peer-claim-bytes");
  const blockedTarget = join(spool, "no-such-dir", "drain.claim");

  assert.equal(restoreQuarantine(quarantine, blockedTarget), false,
    "a restore that could not happen must SAY so");
  assert.equal(existsSync(quarantine), true,
    "the only copy of the peer's claim was DELETED when the restore failed");

  // …and the displacement path must obey the same rule.
  const quarantine2 = join(spool, "drain.claim.tmp-clear-2-peer");
  writeFileSync(quarantine2, "peer-claim-bytes-2");
  assert.equal(
    disposeQuarantine(quarantine2, "peer-claim-bytes-2", blockedTarget, "<not ours>"),
    false,
  );
  assert.equal(existsSync(quarantine2), true,
    "displaceQuarantine deleted the only copy when the restore failed");
});

test("#14350: the displacement path RENAMES the displaced claim back while the path is free", () => {
  // Sparing the copy is the floor, not the remedy: a claim left under
  // `*.tmp-clear-*` is swept by mtime, so the holder it belongs to is doomed
  // minutes later. `renameSync` needs no hard link — which is the reachable
  // failure (`tox-dev/filelock#843`) — so while the claim path is FREE the object
  // goes BACK and the holder keeps holding.
  //
  // MUTATION THAT REDS THIS: return `false` without the rename-back (leaving it in
  // the quarantine), or answer `true` from the rename-back arm (the caller then
  // believes it may keep the claim).
  const spool = tmpSpool();
  const claimPath = join(spool, "drain.claim");
  const quarantine = join(spool, "drain.claim.tmp-take-9-peer");
  writeFileSync(quarantine, "peer-claim-bytes");
  assert.equal(existsSync(claimPath), false, "this row is about the FREE-path arm");
  const linkFails = (): void => {
    throw Object.assign(new Error("ENOSPC"), { code: "ENOSPC" });
  };
  assert.equal(
    disposeQuarantine(quarantine, "peer-claim-bytes", claimPath, "<not ours>", linkFails),
    false,
    "a displaced claim is not ours to keep: the caller must give up this tick",
  );
  assert.equal(readFileSync(claimPath, "utf8"), "peer-claim-bytes",
    "the displaced claim must be BACK at the path — rename needs no hard link");
  assert.equal(existsSync(quarantine), false,
    "a successful rename-back leaves no quarantine");
});

test("#14350: an OCCUPIED path plus a refused link PRESERVES the displaced claim", () => {
  // ⛔ THE WARNING MUST BE TRUE (review, cycle 16, P1). `disposeQuarantine`'s occupied
  // arm warned "PRESERVED at <quarantine>" and then FELL THROUGH to the `unlinkSync`
  // below, destroying the only copy of the displaced holder's claim — the code
  // contradicting its own sentence, and a divergence from the Python twin, which
  // returns inside the same arm. Narrow reachability (it needs a `link` refusal that
  // is not EEXIST arriving before the existence check — an LSM/FUSE/odd FS), but the
  // invariant is certified as absolute in the record and in both twins.
  //
  // MUTATION THAT REDS THIS: delete the `return false;` after the occupied warn (the
  // quarantine disappears and the preservation assertion fails — measured: 271 pass
  // before this row existed, i.e. nothing redded).
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const occupied = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "newer-holder", leg: "python",
    pid: process.pid, host: "box-a", boot_id: "boot-1",
    started_at: Date.now(), expires_at: Date.now() + 120_000,
  })}\n`;
  writeFileSync(path, occupied);          // the path is OCCUPIED by a newer claim
  const quarantine = join(spool, "drain.claim.tmp-clear-9-occupied");
  const displaced = "displaced-holder-bytes\n";
  writeFileSync(quarantine, displaced);

  const refused = () => {
    const err = new Error("EPERM: link refused") as NodeJS.ErrnoException;
    err.code = "EPERM";                    // NOT EEXIST, and the path IS occupied
    throw err;
  };
  const disposed = disposeQuarantine(quarantine, displaced, path, "<not ours>", refused);
  assert.equal(disposed, false, "we did not judge this claim, so it is not ours to drop");
  assert.equal(existsSync(quarantine), true,
    "the copy the warning calls PRESERVED was DELETED");
  assert.equal(readFileSync(quarantine, "utf8"), displaced);
  assert.equal(readFileSync(path, "utf8"), occupied,
    "the newer holder's claim is undisturbed");
});

// ══════════════════════════════════════════════════════════════════════════
// #15002 — the two defects the owner reported from his own pane.
//
// (1) A capture STATUS line landed in the editor he was typing into. In an
//     INTERACTIVE session nothing redirects `console.log`: Pi calls
//     `takeOverStdout()` (`dist/core/output-guard.js`) only when
//     `appMode !== "interactive"`, so the write went to the terminal the TUI was
//     drawing on — that is the interleave. (`takeOverStdout()` is what makes a
//     HEADLESS run's console output stderr, i.e. a lane's log.) With an
//     interactive UI bound, this extension must write NOTHING to the console.
// (2) `store-sync FAILED (cli_missing)` never cleared, because the sweep ran a
//     bare PATH lookup (`spawn("tortoise")`) on a box whose CLI is only
//     `python -m tortoise`. The resolution chain here is the same SHAPE as the
//     repo's own shell hooks', deliberately NOT a port of it (see the boxed
//     contract on `resolveTortoiseCli`).
// ══════════════════════════════════════════════════════════════════════════

/** Capture EVERYTHING the console sees while `fn` runs. */
async function consoleLines<T>(fn: () => Promise<T>): Promise<{ value: T; out: string[] }> {
  const out: string[] = [];
  const origLog = console.log;
  const origWarn = console.warn;
  console.log = (...a: unknown[]) => { out.push(`log ${a.map(String).join(" ")}`); };
  console.warn = (...a: unknown[]) => { out.push(`warn ${a.map(String).join(" ")}`); };
  try {
    return { value: await fn(), out };
  } finally {
    console.log = origLog;
    console.warn = origWarn;
  }
}

/** An env with NO credential at all, so the factory's keyless warning fires.
 *  `hermeticDeps().configPath` is `NO_CONFIG_PATH`, so the file arm is empty too. */
function fullyKeylessEnv(): Record<string, string | undefined> {
  return {};
}

/** A Pi ctx that can hold a footer status line (an interactive session).
 *  `hasUI: true` is Pi's OWN discriminator and the extension reads it — a mock
 *  that only supplies a `setStatus` function models nothing Pi ever sends. */
function uiCtx(sessionId = "sess-ui"): { ctx: Record<string, unknown>; statuses: string[] } {
  const statuses: string[] = [];
  const ctx = {
    ...mockCtx({ entries: [], sessionId }),
    hasUI: true,
    ui: {
      setStatus: (_key: string, text?: string) => { if (text !== undefined) statuses.push(text); },
    },
  };
  return { ctx, statuses };
}

/** Pi's PRINT-mode ctx (`pi -p`): `hasUI: false` with a NO-OP `setStatus`.
 *  Reading the shape instead of the flag silenced every lane's log (#15019). */function printModeCtx(sessionId = "sess-print"): Record<string, unknown> {
  return {
    ...mockCtx({ entries: [], sessionId }),
    hasUI: false,
    ui: { setStatus: () => {} },
  };
}

test("#15002 (defect 1): with a UI bound the status path writes NOTHING to the console", async () => {
  // MUTATION THAT REDS THIS: return to `console.log` in `log()`/`warn()`, or
  // bind the UI anywhere but the handler's own `ctx` → the owner's pane is
  // polluted again, which is the whole defect.
  _resetStatusRouting();
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-quiet"));
  const pi = mockPi();
  // A WORKING probe: `mockFetch([])` returns `undefined` and throws, which skips
  // the `log("install probe recorded…")` that production emits FIRST. With that
  // line missing, the rate limit is never armed in this row and the assertion
  // below passes over a footer the health line never reached (review finding 4).
  const { fetchImpl } = mockFetch([{ ok: true, status: 200 }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));
  const { ctx, statuses } = uiCtx("live");

  const { out } = await consoleLines(async () => {
    await pi.handlers.session_start(undefined, ctx as never);
    await settle();
    await pi.handlers.agent_end(undefined, ctx as never);
    await settle();
  });

  assert.deepEqual(out, [],
    `an interactive session must not write a single byte to the pane: ${JSON.stringify(out)}`);
  assert.ok(statuses.length > 0, "the line still has to be SHOWN — in the footer");
  assert.ok(statuses.some((s) => s.includes("capture: DRAINING (1 queued)")),
    `the health line is the FIRST thing the footer says: ${JSON.stringify(statuses)}`);
  // The probe receipt is telemetry: it belongs in the record, not in the footer
  // (emitting it there spent the rate-limit window on a one-off line).
  assert.ok(readFileSync(join(dirname(spool), STATUS_LOG_NAME), "utf8")
    .includes("install probe recorded"),
  "the probe receipt is still recorded on disk");

  // ...and the durable record exists beside the spool, so nothing was deleted.
  const logPath = join(dirname(spool), STATUS_LOG_NAME);
  assert.ok(existsSync(logPath), "the line is also written to the status log");
  // The record carries `spool DISCARD <session_id>` lines, so its mode is not the
  // umask's decision (review finding 1 on the final pass of #15019).
  // MUTATION THAT REDS THIS: drop BOTH `{ mode: 0o600 }` and the chmod in
  // `appendStatusLog` (they are a belt and braces on one guarantee, so either
  // alone still holds it).
  assert.equal(statSync(logPath).mode & 0o777, 0o600,
    `the status log is 0600, not ${(statSync(logPath).mode & 0o777).toString(8)}`);
  const logged = readFileSync(logPath, "utf8");
  assert.ok(logged.includes("capture: DRAINING (1 queued)"),
    `the log carries the status line: ${logged.slice(-400)}`);
  _resetStatusRouting();
});

test("#15002 (defect 1): a HEADLESS run keeps the console channel — `hasUI:false` is not a UI", async () => {
  // Pi hands print mode (`pi -p`, every orchestrator lane) a NO-OP `setStatus`
  // whose presence alone looks like a footer. Absorbing lines into it empties
  // every lane log with no error at all — the failure this row exists to catch.
  // MUTATION THAT REDS THIS: drop the `hasUI !== true` guard in `statusUiOf`.
  _resetStatusRouting();
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-print"));
  const pi = mockPi();
  const { fetchImpl } = mockFetch([{ ok: true, status: 200 }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));

  const { out } = await consoleLines(async () => {
    await pi.handlers.session_start(undefined, printModeCtx() as never);
    await settle();
  });
  assert.ok(out.some((l) => l.includes("capture: DRAINING (1 queued)")),
    `a headless run must still say what it is doing on stdout: ${JSON.stringify(out)}`);
  _resetStatusRouting();
});

test("#15002 (defect 1): an UNCHANGED line is reported once — a change, not a repeat", async () => {
  // The owner's complaint is volume. `agent_end` fires on every run, so a
  // status line printed unconditionally is a line per run.
  _resetStatusRouting();
  const spool = tmpSpool();
  const pi = mockPi();
  const { fetchImpl } = mockFetch([{ ok: true, status: 200 }]);
  tortoiseCapture(pi as never, hermeticDeps(fetchImpl, spool));
  const { ctx, statuses } = uiCtx();
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, ctx as never);
    await settle();
  });
  const afterStart = statuses.length;
  assert.ok(afterStart > 0, "the first pass has to say something");

  // Four idle passes over an EMPTY spool produce no line at all, so asserting
  // "no new line" here would pass with the dedupe DELETED — the passes measure
  // nothing (review finding 5). The discriminating half is below, and the
  // coalesce-then-SHOW behaviour is its own row after it.
  for (let i = 0; i < 4; i += 1) {
    await consoleLines(async () => {
      await pi.handlers.agent_end(undefined, ctx as never);
      await settle();
    });
  }
  assert.equal(statuses.length, afterStart,
    `an idle pass has nothing to report: ${JSON.stringify(statuses)}`);

  // The dedupe itself, directly: the same text twice is one footer write.
  _resetStatusRouting();
  const seen: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) seen.push(text); } });
  setStatusLogPath(join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME));
  log("capture: OK (0 queued)");
  log("capture: OK (0 queued)");
  assert.deepEqual(seen, ["capture: OK (0 queued)"], "a repeat is not a report");
  _resetStatusRouting();
});

test("#15002 (defect 1): a rate-limited line is DELAYED, never dropped", async () => {
  // The footer is a status bar, not a transcript — but "coalesced" must mean
  // "shown later", not "discarded". The earlier shape marked the suppressed
  // text as already-shown, so a one-off line (the install probe's) permanently
  // occupied the footer while the box was DRAINING (review finding 2).
  // MUTATION THAT REDS THIS: assign the shown-memo before the rate-limit check,
  // or drop `schedulePendingFlush`.
  _resetStatusRouting();
  _setStatusMinInterval(20);
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  setStatusLogPath(join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME));
  log("capture: OK (0 queued)");
  log("capture: DRAINING (2 queued)");     // rate-limited → pending
  assert.deepEqual(statuses, ["capture: OK (0 queued)"],
    "the second line is held back by the interval");
  await new Promise((r) => setTimeout(r, 80));
  assert.deepEqual(statuses, ["capture: OK (0 queued)", "capture: DRAINING (2 queued)"],
    "the held-back line is SHOWN once the interval elapses — not thrown away");
  _resetStatusRouting();
});

test("#15002 (defect 1): a failure does not ARM the rate limit, so the health line after it is shown", async () => {
  // The comment above `reportStatus`'s interval check claims a `warn` "must not
  // ARM the timer either, or the health line that follows it would be swallowed
  // on a box whose first word was a warning" — and `showStatus` used to set
  // `_lastShownAt` for EVERY line, warn included. Measured then: warn → health
  // line held for the whole STATUS_MIN_INTERVAL_MS (10 s in production), and in
  // an interactive session that ends sooner the per-box health line the README
  // calls "the surface an operator reads" never appeared at all.
  // MUTATION THAT REDS THIS: restore the unconditional `_lastShownAt = at` in
  // `showStatus` (drop the `armTimer` argument) — the second assert fails.
  _resetStatusRouting();
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  setStatusLogPath(join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME));
  warn("store-sync sweep FAILED (exit 1)");
  log("capture: DRAINING (2 queued)");
  assert.deepEqual(statuses, ["store-sync sweep FAILED (exit 1)", "capture: DRAINING (2 queued)"],
    "a warning is shown AND does not open the window: the health line follows it immediately");
  _resetStatusRouting();
});

test("#15002 (defect 1): a failure is never held back by the rate limit", async () => {
  _resetStatusRouting();
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  setStatusLogPath(join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME));
  log("capture: OK (0 queued)");
  log("capture: DRAINING (2 queued)");   // inside STATUS_MIN_INTERVAL_MS
  warn("store-sync sweep FAILED (exit 1)"); // must NOT be coalesced away
  assert.deepEqual(statuses, ["capture: OK (0 queued)", "store-sync sweep FAILED (exit 1)"],
    "a plain update coalesces; a failure is shown immediately");
  _resetStatusRouting();
});

// ── defect 2: the CLI resolution chain ────────────────────────────────────
function cliFixture(): { dir: string; bin: string } {
  const dir = mkdtempSync(join(tmpdir(), "captnoise-cli-"));
  const bin = join(dir, "bin");
  mkdirSync(bin, { recursive: true });
  return { dir, bin };
}

test("#15002 (defect 2): an explicit, USABLE TORTOISE_CLI wins over PATH", () => {
  const { dir, bin } = cliFixture();
  const shim = join(bin, "tortoise");
  writeFileSync(shim, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const custom = join(dir, "custom-tortoise");
  writeFileSync(custom, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const cli = resolveTortoiseCli(
    { TORTOISE_CLI: custom, PATH: bin },
    { home: join(bin, "nohome") },
  );
  assert.equal(cli?.argv[0], custom);
  assert.equal(cli?.source, "$TORTOISE_CLI");
});

test("#15002 (defect 2): a WIN32 box resolves `tortoise.exe`, where no file has an exec bit", () => {
  // The resolver REPLACED `spawn("tortoise")`, which let libuv resolve through
  // PATHEXT. A resolver that requires a POSIX exec bit and the bare name turns a
  // working Windows box into `cli_missing` forever — the exact symptom #15002 is
  // about, reintroduced by the fix. libuv reports `0o666`/`0o444` for a runnable
  // `tortoise.exe`, so "executable" on win32 means EXISTS, as it does for `cmd`.
  // MUTATION THAT REDS THIS: drop `${name}.exe` from `_cliNames`, or make
  // `_defaultExecutable`'s win32 arm exec-bit-based again.
  const { dir, bin } = cliFixture();
  const exe = join(bin, "tortoise.exe");
  writeFileSync(exe, "MZ\x00", { mode: 0o644 });   // a real Windows file has no exec bit
  // A batch shim WITH the exec bit: on POSIX the exec test alone would accept it,
  // so this is what pins the NAME LIST (not just the executable predicate) to the
  // platform — otherwise a platform-blind `_cliNames` would have POSIX probing
  // `tortoise.exe`/`.cmd` and nothing would notice.
  writeFileSync(join(bin, "tortoise.cmd"), "@echo off\r\n", { mode: 0o755 });
  // POSIX semantics on the same fixture MUST NOT find either: that is the assertion
  // that makes the win32 arm the thing under test, not an accident of the host.
  assert.equal(
    resolveTortoiseCli({ PATH: bin }, { home: join(dir, "home") }),
    null,
    "on POSIX the name list is the bare name — no `.exe`, no `.cmd`",
  );
  const cli = resolveTortoiseCli(
    { PATH: bin },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(cli?.argv[0], exe, "the win32 lookup finds the .exe libuv would have found");
  assert.equal(cli?.source, `PATH:${exe}`);
  // An extension-less console script is still probed on win32 (a wrapper, a
  // dev install): the bare name is rung 1 there, not dropped for `.exe` only.
  // MUTATION THAT REDS THIS: win32 names → `[`${name}.exe`]`.
  const bareOnly = join(dir, "bare-only");
  mkdirSync(bareOnly, { recursive: true });
  const bare = join(bareOnly, "tortoise");
  writeFileSync(bare, "MZ\x00", { mode: 0o644 });
  const fromBare = resolveTortoiseCli(
    { PATH: bareOnly },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(fromBare?.argv[0], bare, "the bare name is still a candidate on win32");
  // And a checkout's venv script, which lives in `Scripts/` with an extension.
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  mkdirSync(join(checkout, ".venv", "Scripts"), { recursive: true });
  const venvExe = join(checkout, ".venv", "Scripts", "tortoise.exe");
  writeFileSync(venvExe, "MZ\x00", { mode: 0o644 });
  const fromCheckout = resolveTortoiseCli(
    { PATH: join(dir, "empty"), TORTOISE_SRC_DIR: checkout },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(fromCheckout?.argv[0], venvExe,
    "a Windows checkout's console script is under Scripts/ with .exe");

  // ⛔ AND THE PATH IS SPLIT ON `;` THERE. With `:` (node's POSIX delimiter) a real
  // win32 `PATH` is ONE bogus directory, nothing resolves, and the backstop records
  // `cli_missing` forever — the symptom this whole commit exists to remove. A
  // single-directory fixture cannot catch that, so this one has TWO.
  // MUTATION THAT REDS THE LAST ASSERTION: `seams.delimiter ?? delimiter`.
  const second = join(dir, "second-bin");
  mkdirSync(second, { recursive: true });
  const secondExe = join(second, "tortoise.exe");
  writeFileSync(secondExe, "MZ\x00", { mode: 0o644 });
  const joined = resolveTortoiseCli(
    { PATH: [join(dir, "first-empty"), second].join(";") },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(joined?.argv[0], secondExe,
    "a win32 PATH is `;`-separated: the second directory must be reachable");

  // A batch shim is real (`npm` installs these) but `spawn` REFUSES to run one
  // (UV_EINVAL, `IsWindowsBatchFile`), so it must go through ComSpec — resolving it
  // and then spawning it directly would record `cli_unrunnable` and stay inert,
  // which is worse than not finding it.
  // MUTATION THAT REDS THESE: drop the ComSpec wrap (return `[file]`).
  const cmdOnly = join(dir, "cmd-only");
  mkdirSync(cmdOnly, { recursive: true });
  const shim = join(cmdOnly, "tortoise.cmd");
  writeFileSync(shim, "@echo off\r\n", { mode: 0o644 });
  const wrapped = resolveTortoiseCli(
    { PATH: cmdOnly, ComSpec: "C:\\Windows\\system32\\cmd.exe" },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(wrapped?.source, `PATH:${shim}`, "the shim itself is what was found");
  assert.deepEqual(wrapped?.argv.slice(0, 4),
    ["C:\\Windows\\system32\\cmd.exe", "/d", "/s", "/c"],
    "a batch shim is run through ComSpec, never handed to spawn directly");
  assert.equal(wrapped?.argv[4], shim);
  assert.equal(wrapped?.argv.length, 5, "and the shim is the LAST argv element");

  // ⛔ RUNG 1 IS WRAPPED TOO. A Windows operator who sets `$TORTOISE_CLI` to their
  // `npm` shim is the LIKELIEST batch case, and leaving that rung unwrapped
  // re-creates `cli_unrunnable` for the file the PATH rung below already handles.
  // MUTATION THAT REDS THIS: rung 1 returns `[explicit]` instead of the wrap.
  const viaEnv = resolveTortoiseCli(
    { PATH: join(dir, "empty"), TORTOISE_CLI: shim, ComSpec: "C:\\Windows\\system32\\cmd.exe" },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(viaEnv?.source, "$TORTOISE_CLI");
  assert.deepEqual(viaEnv?.argv.slice(0, 4),
    ["C:\\Windows\\system32\\cmd.exe", "/d", "/s", "/c"],
    "a batch `$TORTOISE_CLI` goes through ComSpec as well");
  assert.equal(viaEnv?.argv[4], shim);

  // An EMPTY `ComSpec` is ABSENT, not a command: with `??` the chain stopped at `""`,
  // `spawn("")` failed ENOENT, and the hard-coded default was unreachable in exactly
  // the case it exists for. MUTATION THAT REDS THIS: `||` → `??`.
  //
  // ⛔ AND THE ROW IS HOST-INDEPENDENT BY CONSTRUCTION (#15026 review finding 2).
  // While `_wrapBatch` also read `process.env.ComSpec`, this row passed on POSIX and
  // RED'd on every Windows host — there `ComSpec` is always set, so the "absent" case
  // is unreachable and the resumed value is a full path, not `cmd.exe`. The resolver
  // is a SEAM: it must read the `env` it was handed, never the real environment a
  // second time, so the reference to `process.env` was removed from the seam (not
  // merely from this assertion) and the row now exercises the same fallback
  // everywhere. Real calls pass `{...process.env, ...deps.env}`, so the fallback is
  // still reached on a real Windows box only when that merged view carries neither
  // spelling — exactly what `env.ComSpec || env.COMSPEC || "cmd.exe"` says.
  const emptySpec = resolveTortoiseCli(
    { PATH: cmdOnly, ComSpec: "" },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(emptySpec?.argv[0], "cmd.exe", "an empty ComSpec falls back to the default");
});

test("#15026 (review finding 1): a batch shim is spawned as ONE pre-quoted line — cmd /s strips that pair and nothing else", () => {
  // ⛔ THE POINT OF THIS ROW IS THE STRING `cmd.exe` PARSES, NOT THE ARGV SHAPE.
  // `cmd /?` rule 2 (the one `/S` forces, because rule 1 needs "no /S switch"):
  // "if the first character is a quote character … strip the leading character
  // and remove the LAST quote character on the command line". Node quotes ONLY
  // the argv elements that need it, so passing the shim as its own element left
  // `C:\Program Files\tortoise.cmd` as the first quoted token — `/s` deleted its
  // leading quote and the LAST quote on the line, which may close a DIFFERENT
  // token. The child then failed to start and the Windows backstop went inert,
  // which is the exact #15002 symptom this whole rung exists to remove. The fix
  // is one pre-quoted line + `windowsVerbatimArguments: true`, so the only pair
  // `/s` strips is the one this seam added.
  //
  // MUTATION THAT REDS THIS: make `sweepSpawnArgs` return the tail unwrapped
  // (drop the `cli.batch` arm) — the first two assertions fail. Drop only the
  // outer `"…"` wrapper and the third fails. Stop `_cmdQuote` quoting a token
  // with a space and the third fails again.
  //
  // This runs on POSIX on purpose: the defect is in the QUOTING LOGIC, which is
  // platform-independent once `platform: "win32"` is injected — and no Windows
  // host is available here, so asserting the built string is the strongest
  // executable proof this suite can give (disclosed, not implied).
  const { dir } = cliFixture();
  const shimDir = join(dir, "Program Files");
  mkdirSync(shimDir, { recursive: true });
  const spacedShim = join(shimDir, "tortoise.cmd");
  writeFileSync(spacedShim, "@echo off\r\n", { mode: 0o644 });
  assert.ok(spacedShim.includes(" "), "the fixture must contain a space or it proves nothing");

  const cli = resolveTortoiseCli(
    { PATH: shimDir, ComSpec: "C:\\Windows\\system32\\cmd.exe" },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(cli?.batch, true, "a batch resolution is flagged for the spawn site");

  // A spool under a space-containing home — the ordinary `C:\Users\John Smith` box.
  const spacedStore = join(dir, "John Smith", ".tortoise", "store-sync");
  const tail = ["store-sync", "--no-spool", "--cursor-dir", spacedStore];
  const argv = sweepSpawnArgs(cli!, tail)!;

  assert.deepEqual(argv.slice(0, 3), ["/d", "/s", "/c"],
    "the ComSpec flags stay argv elements — only the command line is pre-quoted");
  assert.equal(argv.length, 4,
    `the sweep's args must live INSIDE the quoted line, not beside it: ${JSON.stringify(argv)}`);
  const line = argv[3];
  assert.ok(line.startsWith('"') && line.endsWith('"'),
    `the ONE pair cmd /s strips must enclose the whole line: ${line}`);
  const inner = line.slice(1, -1);
  assert.ok(inner.startsWith('"'), `the shim path is quoted as one token: ${inner}`);
  assert.ok(inner.includes(`"${spacedStore}"`),
    `and so is the store path, or the reader and the writer disagree: ${inner}`);
  // ⛔ THE WHOLE LINE, ASSERTED EXACTLY (agent-infra#3442 rule 3). A quote-COUNT
  // parity check was here first and it is invariant under every mutation of this
  // diff: `_verbatimCmdLine` emits exactly one matched pair per quoted token and
  // `_batchTokensRepresentable` has already refused any token carrying `"`, so
  // the count is even BY CONSTRUCTION and no edit can red it. Pinning the built
  // string is the assertion that actually varies — it reds whichever half breaks,
  // the token quoting or the single enclosing pair `/s` strips.
  //
  // MUTATION THAT REDS THIS: `_cmdQuote` returns the token bare → the two expected
  // quotes around each spaced token are gone. Drop the outer wrapper in
  // `_verbatimCmdLine` → the leading and trailing quote are gone. Quote only the
  // shim → the store's pair is gone. Join with a comma → the separators differ.
  const expectedLine =
    '"'                     // the ONE pair cmd /s strips, opener
    + '"' + spacedShim + '"'  // the shim, as one quoted token
    + ' store-sync --no-spool --cursor-dir '
    + '"' + spacedStore + '"' // the store, as one quoted token
    + '"';                  // the ONE pair cmd /s strips, closer
  assert.equal(line, expectedLine,
    "the line cmd will parse must be exactly one quoted command line, every spaced token quoted");

  // The control: a NON-batch resolution is untouched — no wrap, no verbatim line.
  const plain = resolveTortoiseCli(
    { PATH: join(dir, "empty"), TORTOISE_CLI: process.execPath },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(plain?.batch, undefined, "a plain executable carries no batch flag");
  assert.deepEqual(sweepSpawnArgs(plain!, tail), tail,
    "a non-batch CLI gets its arguments verbatim, unwrapped");

  // ⛔ A `"` CANNOT BE REPRESENTED in a quoted cmd token — `cmd` has no backslash
  // escape, it toggles on `"` — so a token carrying one would end the quoted run and
  // turn every following `&`/`|` into a command separator: an injection inside the
  // owner's process, not an argument. The seam REFUSES (empty argv ⇒ no spawn)
  // instead of building a line whose parse differs from its intent.
  // MUTATION THAT REDS THIS: re-add `.replace(/"/g, '\\"')` and drop the refusal.
  assert.equal(
    sweepSpawnArgs(cli!, ["store-sync", "--exclude-session-id", 'x" & calc.exe & "y']),
    null,
    "an unrepresentable token fails CLOSED — no command line is built at all",
  );
  assert.equal(
    sweepSpawnArgs(cli!, ["store-sync", "--exclude-session-id", "line\nbreak"]),
    null,
    "and neither does one carrying a newline",
  );
  // An EMPTY token joins to nothing, so the list SHIFTS: `--cursor-dir` would swallow
  // the next flag and its value would become a stray argument. Refused for the same
  // reason as the other two — a shorter line than we intended is still a different
  // parse. MUTATION THAT REDS THIS: drop `t.length > 0 &&` from the predicate.
  assert.equal(
    sweepSpawnArgs(cli!, ["store-sync", "--cursor-dir", "", "--exclude-session-id", "abc"]),
    null,
    "an empty token shifts the argument list — refused, not silently dropped",
  );
  // ⛔ AN OPERATOR CHARACTER IS WHY `_cmdQuote` QUOTES AT ALL — and a space-only
  // test cannot see it. In a VERBATIM command line an unquoted `&` is a command
  // separator, so `--exclude-session-id abc&calc.exe` becomes a SECOND command
  // inside the owner's process. This token carries an operator and NO space, so
  // the `\s` branch alone does not quote it; only the operator class does.
  // EVERY character in the class, not one sample of it: `&` is the "obvious"
  // separator, so a tidy-up that keeps `&` and drops `|<>^()` would ride a
  // single-character assertion to green while a session id carrying `|` or a path
  // carrying `(` is emitted bare inside the verbatim line. Measured, each mutant that
  // drops ANY ONE of these reds this loop (the whole suite stays green otherwise —
  // that is how the gap was found).
  // MUTATION THAT REDS THIS: narrow `_cmdQuote`'s class from `[\s&|<>^()]` to `\s`,
  // or to any subset that drops one of these characters.
  for (const op of ["&", "|", "<", ">", "^", "(", ")"]) {
    const withOperator = sweepSpawnArgs(
      cli!, ["store-sync", "--exclude-session-id", `abc${op}calc.exe`],
    );
    assert.ok(Array.isArray(withOperator) && withOperator.length === 4,
      `an operator-bearing token is REPRESENTABLE — quoted, not refused (${op})`);
    assert.ok(String(withOperator![3]).includes(`"abc${op}calc.exe"`),
      `an unquoted ${op} is a cmd operator inside the owner's process: ${withOperator![3]}`);
  }
});

test("#15026: PATH resolves DIRECTORY-major, like cmd.exe and libuv", () => {
  // Scanning every directory for `.exe` before trying `.cmd` anywhere lets a stale
  // `…\Python\Scripts\tortoise.exe` LATER on PATH beat a freshly installed
  // `%APPDATA%\npm\tortoise.cmd` EARLIER on it, so the sweep runs a CLI the operator
  // does not have first — and a pre-`store-sync` one leaves the backstop inert while
  // a working CLI sits on PATH. `cmd.exe` (and libuv, which the old
  // `spawn("tortoise")` used) resolve directory-major, extension-minor.
  // MUTATION THAT REDS THIS: scan all dirs for `_cliNames` first, then all dirs for
  // `_batchNames`.
  const dir = mkdtempSync(join(tmpdir(), "captnoise-order-"));
  const npm = join(dir, "AppData", "npm");
  const scripts = join(dir, "Python", "Scripts");
  mkdirSync(npm, { recursive: true });
  mkdirSync(scripts, { recursive: true });
  const shim = join(npm, "tortoise.cmd");
  writeFileSync(shim, "@echo off\r\n", { mode: 0o644 });
  const staleExe = join(scripts, "tortoise.exe");
  writeFileSync(staleExe, "MZ\x00", { mode: 0o644 });
  const cli = resolveTortoiseCli(
    { PATH: [npm, scripts].join(";") },
    { home: join(dir, "home"), platform: "win32" },
  );
  assert.equal(cli?.source, `PATH:${shim}`,
    "the FIRST directory wins, whatever the extension — as cmd itself resolves it");
  // ...while within one directory the exe still beats the batch shim of the same name.
  const both = join(dir, "both");
  mkdirSync(both, { recursive: true });
  writeFileSync(join(both, "tortoise.cmd"), "@echo off\r\n", { mode: 0o644 });
  writeFileSync(join(both, "tortoise.exe"), "MZ\x00", { mode: 0o644 });
  assert.equal(
    resolveTortoiseCli({ PATH: both }, { home: join(dir, "home"), platform: "win32" })?.source,
    `PATH:${join(both, "tortoise.exe")}`,
    "extension order only breaks a tie INSIDE a directory",
  );
});

test("#15026: the UNREPRESENTABLE-token refusal actually stops the spawn", async () => {
  // The half that DECIDES is the production branch, and it is the half that matters:
  // with it deleted, the seam spawns a BARE `cmd.exe` (empty argv), records no
  // reason, and the health line keeps the PREVIOUS verdict over a backstop that
  // never ran — the silent-inert-backstop class #15002 exists to end.
  // MUTATION THAT REDS THIS: delete the `spawnArgs === null` arm (the
  // `noteFailure("unsafe_batch_arg")`, the warn, the `return`).
  _resetStatusRouting();
  const { dir } = cliFixture();
  const bin = join(dir, "win-npm");
  mkdirSync(bin, { recursive: true });
  writeFileSync(join(bin, "tortoise.cmd"), "@echo off\r\n", { mode: 0o644 });
  // A ComSpec that LEAVES PROOF if anything spawns it — on POSIX it is a shell
  // shim, which is enough: the assertion is "nothing ran", not "cmd parsed it".
  const proof = join(dir, "comspec-ran.txt");
  const comspec = join(dir, "fake-cmd");
  writeFileSync(comspec, `#!/bin/sh\nprintf 'ran\\n' > ${JSON.stringify(proof)}\n`, { mode: 0o755 });
  const spool = tmpSpool();
  const storeDir = join(dirname(spool), "store-sync");
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,
    home: join(dir, "home"),
    platform: "win32",
    env: { ...TEST_ENV, PATH: bin, ComSpec: comspec },
  });
  const hostileId = 'sid" & calc.exe & "x';
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, {
      ...mockCtx({ entries: [], sessionId: "sid-live" }) as object,
      sessionManager: { getSessionId: () => hostileId },
    } as never);
    await settle();
  });
  let status: { ok?: boolean; reason?: string } | undefined;
  for (let i = 0; i < 30; i += 1) {
    status = readSweepStatus(storeDir) as { ok?: boolean; reason?: string } | undefined;
    if (status) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  assert.equal(status?.reason, "unsafe_batch_arg",
    "the refusal is RECORDED, so the health line cannot keep a stale OK");
  assert.equal(existsSync(proof), false,
    "and NOTHING was spawned — no bare cmd.exe, no command line");
  // The spool is untouched: the refusal is about the sweep's argv, never the queue.
  const entries = existsSync(join(spool, "entries")) ? readdirSync(join(spool, "entries")) : [];
  assert.equal(entries.length, 0, "no entry was marked, moved or dropped by the refusal");
});

test("#15002 (defect 2): the console script on PATH is found (pre-existing behaviour kept)", () => {
  const { bin } = cliFixture();
  const shim = join(bin, "tortoise");
  writeFileSync(shim, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const cli = resolveTortoiseCli({ PATH: bin }, { home: join(bin, "nohome") });
  assert.equal(cli?.argv[0], shim);
  assert.equal(cli?.kind, "path");
});

test("#15002 (defect 2): a DIRECTORY named `tortoise` on PATH is skipped, not pinned", () => {
  // `spawn("tortoise")` — the code this chain replaced — goes through `execvp`,
  // which skips non-regular files and keeps scanning. A mode-only executable test
  // does NOT: a `tortoise` DIRECTORY (a checkout on PATH is the natural way a
  // developer gets one) passes `mode & 0o111`, so the resolver stopped there and
  // the working CLI further along PATH was never reached — the sweep then failed
  // `EACCES` and the recovery backstop went inert while the box had a working CLI.
  // MUTATION THAT REDS THIS: drop `st.isFile()` from `_defaultExecutable` — the
  // resolver returns the directory and both assertions fail.
  const { dir } = cliFixture();
  const first = join(dir, "first");
  const second = join(dir, "second");
  mkdirSync(first, { recursive: true });
  mkdirSync(second, { recursive: true });
  mkdirSync(join(first, "tortoise"), { recursive: true, mode: 0o755 });
  const real = join(second, "tortoise");
  writeFileSync(real, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const cli = resolveTortoiseCli(
    { PATH: `${first}:${second}` },
    { home: join(dir, "nohome") },
  );
  assert.equal(cli?.argv[0], real, "the working CLI later on PATH is the one that wins");
  assert.equal(cli?.source, `PATH:${real}`);
});

test("#15002 (defect 2): THE CASE THAT WAS BROKEN — a recorded checkout resolves to `python -m tortoise`", () => {
  // No console script anywhere (the real box: `which tortoise` → not found), so
  // the OLD code spawned `tortoise`, got ENOENT, and recorded `cli_missing` on
  // every session start for as long as the box lived.
  const { dir, bin } = cliFixture();
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  const python = join(bin, "python3");
  writeFileSync(python, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const home = join(dir, "home");
  mkdirSync(join(home, ".tortoise"), { recursive: true });
  writeFileSync(join(home, ".tortoise", "hook-src-dir"), `${checkout}\n`);

  const cli = resolveTortoiseCli({ PATH: bin }, { home });
  assert.ok(cli, "a recorded checkout MUST resolve — this is the cli_missing defect");
  assert.equal(cli.kind, "module");
  assert.deepEqual(cli.argv, [python, "-P", "-m", "tortoise"]);
  assert.equal(cli.cwd, checkout, "`-m` needs the checkout as its working directory");
  assert.equal(cli.source, `module-dir:${checkout}`);
});

test("#15002 (defect 2): a checkout's own venv console script beats the interpreter", () => {
  const { dir, bin } = cliFixture();
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  mkdirSync(join(checkout, ".venv", "bin"), { recursive: true });
  const venvBin = join(checkout, ".venv", "bin", "tortoise");
  writeFileSync(venvBin, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const cli = resolveTortoiseCli(
    { PATH: bin, TORTOISE_SRC_DIR: checkout },
    { home: join(dir, "home") },
  );
  assert.equal(cli?.argv[0], venvBin);
  assert.equal(cli?.kind, "path");
  assert.equal(cli?.cwd, undefined, "a console script needs no cwd");
});

test("#15002 (defect 2): nothing resolvable stays `cli_missing` — never a guess", () => {
  const { dir, bin } = cliFixture();
  const cli = resolveTortoiseCli({ PATH: bin }, { home: join(dir, "home") });
  assert.equal(cli, null, "an unresolvable box must report, not invent a command");
});

test("#15002 (defect 2): the sweep RUNS the resolved CLI end-to-end (a fixture, no network)", async () => {
  // The resolution is only worth anything if the sweep spawns IT. A shim placed
  // at the resolved path records its argv; the sweep must reach it, with the
  // store it was told to write.
  _resetStatusRouting();
  const { dir, bin } = cliFixture();
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  mkdirSync(join(checkout, ".venv", "bin"), { recursive: true });
  const marker = join(dir, "spawned.txt");
  const venvBin = join(checkout, ".venv", "bin", "tortoise");
  writeFileSync(venvBin, `#!/bin/sh\nprintf '%s\\n' "$@" > ${JSON.stringify(marker)}\n`, { mode: 0o755 });
  const home = join(dir, "home");
  mkdirSync(join(home, ".tortoise"), { recursive: true });
  writeFileSync(join(home, ".tortoise", "hook-src-dir"), `${checkout}\n`);

  const spool = tmpSpool();
  const storeDir = join(dirname(spool), "store-sync");
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,          // the REAL spawn, resolved through the fixture
    home,
    env: { ...TEST_ENV, PATH: bin },
  });
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-live" }) as never);
    await settle();
  });
  // Wait for the marker to have CONTENT, not merely to exist: the shim creates it
  // and writes in two steps, so an `existsSync` poll can read an empty file and
  // report "" as argv[0] — a race that read as `cli_missing` under load.
  for (let i = 0; i < 50 && !(existsSync(marker) && readFileSync(marker, "utf8").trim().length > 0); i += 1) {
    await new Promise((r) => setTimeout(r, 100));
  }
  assert.ok(existsSync(marker) && readFileSync(marker, "utf8").trim().length > 0,
    "the sweep never ran the resolved CLI — cli_missing again");
  const argv = readFileSync(marker, "utf8").trim().split("\n");
  assert.equal(argv[0], "store-sync", "the subcommand the backstop needs");
  assert.ok(argv.includes("--cursor-dir"), `--cursor-dir is explicit: ${argv.join(" ")}`);
  assert.ok(argv.includes(storeDir), `it names the SAME store the health line reads: ${argv.join(" ")}`);
  // The resolution is what an operator debugs `cli_missing` with, and the runbook
  // points at this exact line (review finding 2 on the final pass of #15019).
  // MUTATION THAT REDS THIS: drop the `noteDiagnostic(\`store-sync CLI resolved via…\`)`.
  const log = readFileSync(join(dirname(spool), STATUS_LOG_NAME), "utf8");
  assert.match(log, /store-sync CLI resolved via module-dir:/,
    `the resolution is recorded for the operator: ${log.slice(-400)}`);
  assert.ok(log.includes(venvBin), `the record names the command, not just the rung: ${log.slice(-400)}`);
  await _drainRealSweep();   // the shim's close handler warns on a later tick
});

test("#15002 (defect 2): the MODULE rung's `-m tortoise` prefix reaches the sweep", async () => {
  // `cli.argv.slice(1)` is the only thing that turns `python -m tortoise` into
  // `python -m tortoise store-sync …`. Drop it and the sweep spawns
  // `python store-sync --no-spool …`, which cannot start on exactly the box #15002
  // was filed about (a checkout with no console script), so the backstop records
  // `exit_1` forever and stays inert — the original defect, silently reintroduced
  // under a green tree. The end-to-end row cannot catch it: its CLI is `kind:"path"`
  // (a console script) whose prefix is `[]`.
  // MUTATION THAT REDS THIS: `const args = [...cli.argv.slice(1), …]` → without the slice.
  _resetStatusRouting();
  const { dir, bin } = cliFixture();
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  // A fake interpreter that records its argv: no `.venv`, so rung 3b is chosen.
  const marker = join(dir, "module-argv.txt");
  const py = join(bin, "python3");
  writeFileSync(py, `#!/bin/sh\nprintf '%s\\n' "$@" > ${JSON.stringify(marker)}\n`, { mode: 0o755 });
  const spool = tmpSpool();
  const storeDir = join(dirname(spool), "store-sync");
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,
    home: join(dir, "home"),
    env: { ...TEST_ENV, PATH: bin, TORTOISE_SRC_DIR: checkout },
  });
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-module" }) as never);
    await settle();
  });
  for (let i = 0; i < 50 && !(existsSync(marker) && readFileSync(marker, "utf8").trim().length > 0); i += 1) {
    await new Promise((r) => setTimeout(r, 100));
  }
  const argv = readFileSync(marker, "utf8").trim().split("\n");
  // The drain runs even if an assertion above throws: a live child whose `close`
  // handler fires into the NEXT row turns one real failure into two, the second
  // blaming a row that is innocent.
  try {
    assert.deepEqual(argv.slice(0, 5), ["-P", "-m", "tortoise", "store-sync", "--no-spool"],
      `the interpreter's own prefix is preserved: ${argv.join(" ")}`);
    assert.ok(argv.includes(storeDir), `and the store is named: ${argv.join(" ")}`);
  } finally {
    await _drainRealSweep();
  }
});

test("#17320 module fallback sweeps from the project cwd with checkout on PYTHONPATH", async () => {
  const { dir, bin } = cliFixture();
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  const project = join(dir, "project");
  mkdirSync(project, { recursive: true });
  const marker = join(dir, "module-cwd.txt");
  const py = join(bin, "python3");
  writeFileSync(py, `#!/bin/sh\nprintf '%s\\n%s\\n' "$PWD" "$PYTHONPATH" > ${JSON.stringify(marker)}\n`, { mode: 0o755 });
  const spool = tmpSpool();
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,
    cwd: project,
    home: join(dir, "home"),
    env: { ...TEST_ENV, PATH: bin, TORTOISE_SRC_DIR: checkout },
  });
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-cwd" }) as never);
    await settle();
  });
  for (let i = 0; i < 50 && !(existsSync(marker) && readFileSync(marker, "utf8").trim().length > 0); i += 1) {
    await new Promise((r) => setTimeout(r, 100));
  }
  try {
    const lines = readFileSync(marker, "utf8").trim().split("\n");
    assert.equal(lines[0], project, "the sweep must run in the user's project, not the checkout");
    assert.ok((lines[1] ?? "").split(delimiter).includes(checkout),
      "PYTHONPATH must carry the checkout so `python -m tortoise` still imports");
  } finally {
    await _drainRealSweep();
  }
});

test("#15002 (defect 2): a recorded path that is NOT a checkout is not a module dir", () => {
  // `isModuleDir` is the only thing stopping rung 3 from resolving a stale or
  // typo'd `$TORTOISE_SRC_DIR` to `python -m tortoise` with a bogus cwd — which then
  // records `exit_1` forever instead of the `cli_missing` that names the remedy.
  // Rung 1's own comment states the rule ("a stale override must never be worse
  // than not setting it"); this pins it on rung 3.
  // MUTATION THAT REDS THIS: `if (!dir || !isModuleDir(dir)) continue;` → `if (!dir) continue;`.
  const { dir, bin } = cliFixture();
  const notACheckout = join(dir, "not-a-checkout");
  mkdirSync(notACheckout, { recursive: true });
  const py = join(bin, "python3");
  writeFileSync(py, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  assert.equal(
    resolveTortoiseCli(
      { PATH: bin, TORTOISE_SRC_DIR: notACheckout },
      { home: join(dir, "home") },
    ),
    null,
    "an empty directory is not a checkout, so rung 3 must not claim it",
  );
  // ...and the same path IS accepted once it really holds the package.
  mkdirSync(join(notACheckout, "tortoise"), { recursive: true });
  writeFileSync(join(notACheckout, "tortoise", "__init__.py"), "");
  const cli = resolveTortoiseCli(
    { PATH: bin, TORTOISE_SRC_DIR: notACheckout },
    { home: join(dir, "home") },
  );
  assert.equal(cli?.kind, "module");
  assert.equal(cli?.cwd, notACheckout);
});

test("#15002 (defect 2): an UNRESOLVABLE box records `cli_missing` and spawns nothing", async () => {
  // The other half of the chain: when nothing resolves, the reason the health
  // line renders must be `cli_missing` and NOTHING may be spawned. Without this
  // row, an implementation that silently spawned nothing and recorded a success
  // would be green everywhere else.
  _resetStatusRouting();
  const { dir, bin } = cliFixture();
  const spool = tmpSpool();
  const storeDir = join(dirname(spool), "store-sync");
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,
    home: join(dir, "home"),
    env: { ...TEST_ENV, PATH: bin },   // an empty PATH: nothing to find
  });
  const { out } = await consoleLines(async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-live" }) as never);
    await settle();
  });
  let status: { ok?: boolean; reason?: string } | undefined;
  for (let i = 0; i < 30; i += 1) {
    status = readSweepStatus(storeDir) as { ok?: boolean; reason?: string } | undefined;
    if (status) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  assert.ok(status, "an unresolvable CLI must still leave a record, never silence");
  assert.equal(status?.ok, false);
  assert.equal(status?.reason, "cli_missing",
    "the reason the operator acts on: install the CLI, or point us at the checkout");
  // `cli_missing` alone does not say what a Pi-only box can DO about it: that
  // install writes no `hook-src-dir` record (#4680), so the warning must name
  // `$TORTOISE_SRC_DIR` — the one route such a box has. Without this the message
  // can silently degrade to naming a record that never exists.
  // MUTATION THAT REDS THE LAST ASSERTION: drop "$TORTOISE_SRC_DIR, or " from the
  // warning — the template literal starting `no \`tortoise\` CLI resolved (PATH,` in
  // `tortoise-capture.ts` (grep for that text rather than trusting a line number).
  const warned = out.join("\n");
  assert.match(warned, /no `tortoise` CLI resolved \(PATH, \$TORTOISE_CLI, /,
    `the warning names the sources it tried: ${JSON.stringify(out)}`);
  assert.match(warned, /\$TORTOISE_SRC_DIR/,
    `and the route a Pi-only box can act on: ${JSON.stringify(out)}`);
});

test("#15002 (defect 2): a CLI that RESOLVED but cannot start records `cli_unrunnable`", async () => {
  // `cli_missing` tells the operator to install a console script. When they set
  // `$TORTOISE_CLI` and it cannot exec, that advice is wrong — and the `[diag]`
  // line three lines earlier says the CLI DID resolve, so the health line would
  // contradict the record. MUTATION THAT REDS THIS: restore
  // `noteFailure("cli_missing")` in the spawn `error` arm.
  _resetStatusRouting();
  const { dir, bin } = cliFixture();
  const spool = tmpSpool();
  const storeDir = join(dirname(spool), "store-sync");
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  // A REGULAR file that passes the executable-bit test but cannot EXEC: its
  // shebang names an interpreter that does not exist, so `execvp` fails ENOENT.
  // That is the "resolved but cannot start" shape a nonexistent override no
  // longer produces — such an override is now IGNORED and falls through to PATH.
  // `_defaultExecutable` requires a regular file (see the directory-on-PATH row
  // below), so this fixture is accepted on purpose.
  const notAProgram = join(dir, "tortoise-broken");
  writeFileSync(notAProgram, "#!/nonexistent-interpreter-for-this-test\nexit 0\n",
    { mode: 0o755 });
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,
    home: join(dir, "home"),
    env: { ...TEST_ENV, PATH: bin, TORTOISE_CLI: notAProgram },
  });
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-live" }) as never);
    await settle();
  });
  let status: { ok?: boolean; reason?: string } | undefined;
  for (let i = 0; i < 30; i += 1) {
    status = readSweepStatus(storeDir) as { ok?: boolean; reason?: string } | undefined;
    if (status) break;
    await new Promise((r) => setTimeout(r, 100));
  }
  assert.ok(status, "a failed start must still leave a record");
  assert.equal(status?.ok, false);
  assert.equal(status?.reason, "cli_unrunnable",
    "a CLI that RESOLVED and cannot start is not `cli_missing` — the remedy is different");
  await _drainRealSweep();   // `error` fires on a later tick than the status write
});

test("#15002 (defect 1): the factory's own warning never reaches the pane, but IS recorded once", async () => {
  // The factory warns about a missing key BEFORE any handler has a `ctx`. That
  // line used to go straight to the console — the exact defect this fixes — and
  // a buffered replay that re-files it double-writes the only durable record.
  // MUTATION THAT REDS THIS: delete `deferToBind` (console at factory time), or
  // replay the buffer through `reportStatus` without `alreadyLogged`.
  _resetStatusRouting();
  const spool = tmpSpool();
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  const keyless = { ...fullyKeylessEnv() };
  tortoiseCapture(pi as never, { ...hermeticDeps(fetchImpl, spool), env: keyless });
  const { ctx, statuses } = uiCtx();
  const { out } = await consoleLines(async () => {
    await pi.handlers.session_start(undefined, ctx as never);
    await settle();
  });
  assert.deepEqual(out, [], `the factory warning must not reach the pane: ${JSON.stringify(out)}`);
  assert.ok(statuses.some((s) => s.includes("capture is INACTIVE")),
    `it reaches the footer instead: ${JSON.stringify(statuses)}`);

  const logged = readFileSync(join(dirname(spool), STATUS_LOG_NAME), "utf8")
    .split("\n")
    .filter((l) => l.includes("capture is INACTIVE"));
  assert.equal(logged.length, 1, `recorded exactly ONCE: ${JSON.stringify(logged)}`);
  assert.ok(logged[0]?.includes("[warn]"),
    `recorded as the warning it is, not as info: ${logged[0]}`);
  _resetStatusRouting();
});

test("#15002 (defect 1): a HEADLESS factory warning still reaches the log stream", async () => {
  _resetStatusRouting();
  const spool = tmpSpool();
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, { ...hermeticDeps(fetchImpl, spool), env: fullyKeylessEnv() });
  const { out } = await consoleLines(async () => {
    await pi.handlers.session_start(undefined, printModeCtx() as never);
    await settle();
  });
  assert.ok(out.some((l) => l.startsWith("warn ") && l.includes("capture is INACTIVE")),
    `a lane captures it on its console channel, with its kind intact: ${JSON.stringify(out)}`);
  _resetStatusRouting();
});

test("#15002 (defect 1): a repeat is not logged N times — the record stays readable", async () => {
  // A backlogged box re-emits the same flush line every pass; the record is what
  // the runbook now tells an operator to read, so copies of one line rotate the
  // distinct evidence out early. MUTATION THAT REDS THIS: append unconditionally.
  _resetStatusRouting();
  _setStatusMinInterval(0);
  const dir = mkdtempSync(join(tmpdir(), "captnoise-log-"));
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  setStatusLogPath(join(dir, STATUS_LOG_NAME));
  log("capture: OK (0 queued)");
  log("capture: OK (0 queued)");
  log("capture: OK (0 queued)");
  const filed = readFileSync(join(dir, STATUS_LOG_NAME), "utf8")
    .split("\n").filter((l) => l.includes("capture: OK (0 queued)"));
  assert.equal(filed.length, 1, `one production of one line is one entry: ${JSON.stringify(filed)}`);
  // And it is still said once on the footer, not three times.
  assert.deepEqual(statuses, ["capture: OK (0 queued)"]);
  _resetStatusRouting();
});

test("#15002 (defect 1): a held-back line can never overwrite a shown failure", async () => {
  // The cycle-2 P2: `_pendingText` survived a newer show, so its timer later
  // replaced the newer text — including replacing a `warn` with an older `info`.
  // MUTATION THAT REDS THIS: keep `_pendingText` in `showStatus` when it differs,
  // or drop the timer's `_pendingText !== text` guard.
  _resetStatusRouting();
  _setStatusMinInterval(20);
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  setStatusLogPath(join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME));
  log("capture: OK (0 queued)");            // shown
  log("capture: DRAINING (2 queued)");      // held back → pending
  warn("store-sync sweep FAILED (exit 1)"); // shown immediately
  await new Promise((r) => setTimeout(r, 90));
  assert.deepEqual(statuses, ["capture: OK (0 queued)", "store-sync sweep FAILED (exit 1)"],
    `the stale pending line must never appear after the failure: ${JSON.stringify(statuses)}`);
  _resetStatusRouting();
});

test("#15002 (defect 2): an unusable $TORTOISE_CLI is IGNORED, not obeyed", () => {
  // A stale or typo'd override that shadowed a working CLI would turn a healthy
  // box's backstop inert (cycle-3 finding 1). It must fall through to PATH, and
  // the rejection must be reported.
  const { dir, bin } = cliFixture();
  const shim = join(bin, "tortoise");
  writeFileSync(shim, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const rejected: string[] = [];
  const cli = resolveTortoiseCli(
    { PATH: bin, TORTOISE_CLI: join(dir, "does-not-exist") },
    { home: join(dir, "home"), onReject: (k, v) => rejected.push(`${k}=${v}`) },
  );
  assert.equal(cli?.argv[0], shim, "the usable CLI on PATH wins over an unusable override");
  assert.equal(rejected.length, 1, "the ignored override is reported, not silently dropped");
});

test("#15002 (defect 2): the rejection is FILED for the operator, not just the seam's array", async () => {
  // cycle-3 finding 1's fix is only useful if it reaches the durable record: an
  // ignored override that says nothing on disk looks identical to no override at
  // all — the runbook tells the operator to read it there (final-pass finding 2).
  // MUTATION THAT REDS THIS: `onReject: () => {}` in the factory's sweep wiring.
  _resetStatusRouting();
  const { dir, bin } = cliFixture();
  writeFileSync(join(bin, "tortoise"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const spool = tmpSpool();
  const pi = mockPi();
  const { fetchImpl } = mockFetch([]);
  tortoiseCapture(pi as never, {
    ...hermeticDeps(fetchImpl, spool),
    sweepImpl: undefined,
    env: { ...TEST_ENV, PATH: bin, TORTOISE_CLI: join(dir, "does-not-exist") },
  });
  await consoleLines(async () => {
    await pi.handlers.session_start(undefined, mockCtx({ entries: [], sessionId: "sid-reject" }) as never);
    await settle();
  });
  const log = readFileSync(join(dirname(spool), STATUS_LOG_NAME), "utf8");
  assert.match(log, /is not executable — IGNORED/,
    `the ignored override is recorded: ${log.slice(-400)}`);
  await _drainRealSweep();   // it really spawned the shim; its close warns later
});

test("#15002 (defect 1): a rotated status log is re-pinned to 0600", async () => {
  // `renameSync` carries the OLD mode to `.1`, so a pre-fix 0644 log would keep
  // the session ids it holds readable to every user on the box (review suspicion
  // 2 on cycle 3, made a finding on the final pass).
  // MUTATION THAT REDS THIS: drop the rotated-file `chmodSync(rotated, 0o600)`.
  _resetStatusRouting();
  const dir = mkdtempSync(join(tmpdir(), "captnoise-rot-"));
  const logPath = join(dir, STATUS_LOG_NAME);
  writeFileSync(logPath, "x".repeat(STATUS_LOG_MAX_BYTES + 1), { mode: 0o644 });
  chmodSync(logPath, 0o644);
  assert.equal(statSync(logPath).mode & 0o777, 0o644, "the fixture really is permissive");
  setStatusLogPath(logPath);
  await consoleLines(async () => { log("rotate me"); });
  const rotated = `${logPath}.1`;
  assert.ok(existsSync(rotated), "the oversized log was rotated, not lost or overwritten");
  assert.equal(statSync(rotated).mode & 0o777, 0o600,
    `the rotated record is 0600 too, not ${(statSync(rotated).mode & 0o777).toString(8)}`);
  assert.equal(statSync(logPath).mode & 0o777, 0o600, "the fresh log is created 0600");
  _resetStatusRouting();
});

test("#15002 (defect 2): $TORTOISE_BIN is NOT an input — the shell hooks assign it", () => {
  // Honouring an ambient `TORTOISE_BIN` would let some other shell's leftover
  // shadow a working CLI. The chain must ignore it — and the leftover must be a
  // REAL EXECUTABLE here, or this row only re-tests the exec-bit rejection that
  // the `$TORTOISE_CLI` row already covers and stays green with `TORTOISE_BIN`
  // put back in the chain (review finding 2 on cycle 4 of #15019).
  const { dir, bin } = cliFixture();
  const shim = join(bin, "tortoise");
  writeFileSync(shim, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const stale = join(dir, "stale-tortoise");
  writeFileSync(stale, "#!/bin/sh\nexit 0\n", { mode: 0o755 }); // usable, still not an input
  const cli = resolveTortoiseCli(
    { PATH: bin, TORTOISE_BIN: stale },
    { home: join(dir, "home") },
  );
  assert.equal(cli?.argv[0], shim, "a leftover $TORTOISE_BIN must not shadow PATH");
  assert.equal(cli?.source, `PATH:${shim}`);
});

test("#15002 (defect 2): $PYTHON_BIN is honoured, and only when it is executable", () => {
  const { dir, bin } = cliFixture();
  const checkout = join(dir, "checkout");
  mkdirSync(join(checkout, "tortoise"), { recursive: true });
  writeFileSync(join(checkout, "tortoise", "__init__.py"), "");
  const pathPy = join(bin, "python3");
  writeFileSync(pathPy, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const custom = join(dir, "py312");
  writeFileSync(custom, "#!/bin/sh\nexit 0\n", { mode: 0o755 });

  const honoured = resolveTortoiseCli(
    { PATH: bin, TORTOISE_SRC_DIR: checkout, PYTHON_BIN: custom },
    { home: join(dir, "home") },
  );
  assert.deepEqual(honoured?.argv, [custom, "-P", "-m", "tortoise"],
    "the documented interpreter remedy must be the one that runs");

  const notExec = join(dir, "py-not-exec");
  writeFileSync(notExec, "#!/bin/sh\nexit 0\n");   // no exec bit
  const fellThrough = resolveTortoiseCli(
    { PATH: bin, TORTOISE_SRC_DIR: checkout, PYTHON_BIN: notExec },
    { home: join(dir, "home") },
  );
  assert.deepEqual(fellThrough?.argv, [pathPy, "-P", "-m", "tortoise"],
    "an unusable $PYTHON_BIN falls through to PATH, never gets spawned");
});

test("#15002 (defect 1): re-producing the SHOWN line SUPERSEDES the held-back one", async () => {
  // `A` (shown) → `B` (held) → `A` again. `A` is now the CURRENT state — the durable
  // record reads `A, B, A` — so the held `B` is stale and its timer must not fire on
  // top of it. Leaving it armed is how the footer settles on a superseded line: it
  // then reads `B` while `_lastProducedText` is `A`, so the NEXT `A` is swallowed as a
  // repeat and the wrong line sticks until a third distinct text arrives.
  // (This row previously asserted the opposite — `["A", "B"]`, "B is still the current
  // state" — which was inverted: the third production made `A` current. It pinned the
  // very behaviour the `showStatus()` clear exists to prevent.)
  // MUTATION THAT REDS THIS: drop the `_pendingText = null` / `clearTimeout` block in
  // the `text === _lastShownText` arm of `reportStatus()`.
  _resetStatusRouting();
  _setStatusMinInterval(20);
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  const logPath = join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME);
  setStatusLogPath(logPath);
  log("A");
  log("B");            // held back → pending
  log("A");            // the SAME text the footer already shows — and the LATEST
  await new Promise((r) => setTimeout(r, 90));
  assert.deepEqual(statuses, ["A"],
    `the held B is superseded by the newer A, so it must never reach the footer: ${JSON.stringify(statuses)}`);
  // ...and the footer/log agreement holds afterwards: a further `A` is still a repeat
  // (nothing re-shows), while the durable record keeps all three productions.
  log("A");
  await new Promise((r) => setTimeout(r, 60));
  assert.deepEqual(statuses, ["A"],
    `A is still current, so nothing further is shown: ${JSON.stringify(statuses)}`);
  const logged = readFileSync(logPath, "utf8").trim().split("\n").map((l) => l.split(" ").slice(1).join(" "));
  assert.deepEqual(logged, ["[info] A", "[info] B", "[info] A"],
    `the record keeps every change, including the superseded one: ${JSON.stringify(logged)}`);
  _resetStatusRouting();
});

test("#15002 (defect 1): a REPEAT of the held line must not disarm it", async () => {
  // `A` (shown) → `B` (held) → `B` again. A repeat is not a change: the footer is
  // still showing the OLDER `A`, so `B` is still the current state and must be shown
  // when the window elapses. Clearing the pending line on a repeat (e.g. by hoisting
  // the supersession clear above the `_lastProducedText` check) leaves the footer on
  // `A` forever while the durable record reads `A, B` — the same divergence the
  // supersession row exists to prevent, reached from the other side. The two arms are
  // deliberately OPPOSITE: a CHANGE to the shown text supersedes the pending line, a
  // REPEAT of it does not.
  // MUTATION THAT REDS THIS: move the `_pendingText = null` / `clearTimeout` block
  // above the `text === _lastProducedText` repeat arm in `reportStatus()`.
  _resetStatusRouting();
  _setStatusMinInterval(20);
  const statuses: string[] = [];
  bindStatusUi({ setStatus: (_k, text) => { if (text !== undefined) statuses.push(text); } });
  setStatusLogPath(join(mkdtempSync(join(tmpdir(), "captnoise-log-")), STATUS_LOG_NAME));
  log("A");
  log("B");            // held back → pending
  log("B");            // the same line again: a repeat, not a supersession
  await new Promise((r) => setTimeout(r, 90));
  assert.deepEqual(statuses, ["A", "B"],
    `B is still the current state, so the repeat must not drop it: ${JSON.stringify(statuses)}`);
  _resetStatusRouting();
});

test("#15002: the real-spool isolation guard fires BEFORE the log path is installed", async () => {
  // The order is load-bearing: installing the status-log path first let a
  // `resolveConfig` warning file into the developer machine's real
  // `~/.tortoise/capture-status.log` from under `node --test` — the exact write
  // the guard below refuses. Nothing else in the suite exercises the guard at
  // all (review finding 1 on cycle 5 of #15019).
  // MUTATION THAT REDS THIS: move `setStatusLogPath(...)` back above the guard
  // (the module state then survives the throw and the sentinel write lands), or
  // delete the guard.
  //
  // ⛔ COMPARE BYTES, NOT EXISTENCE (#15026 review finding 3). `before` used to be
  // `existsSync(realLog)`, so on ANY box that has ever run this extension
  // interactively the file already exists, `before === true`, and the mutated code
  // APPENDS the sentinel to the existing file — leaving existence at `true` and the
  // assertion GREEN WITH THE FIX REVERTED. The row therefore did not pin the
  // ordering it advertises on precisely the machines where the ordering matters (a
  // developer box, never a bare CI container). `existsSync` is kept only to say
  // WHICH failure it is: the file vanishing or appearing is a different bug from
  // the sentinel landing.
  const realLog = join(dirname(SPOOL_DIR), STATUS_LOG_NAME);
  const readLog = (): string | null => {
    try {
      return readFileSync(realLog, "utf8");
    } catch {
      return null;
    }
  };
  const before = readLog();
  let threw: Error | null = null;
  await consoleLines(async () => {
    try {
      // deliberately NO `spoolDir`: this is the shape the guard exists to refuse.
      tortoiseCapture(mockPi() as never, {
        env: TEST_ENV,
        configPath: NO_CONFIG_PATH,
      } as never);
    } catch (err) {
      threw = err as Error;
    }
    assert.ok(threw, "a test context with no injected spool must refuse to start");
    assert.match(threw!.message, /refusing to touch the real capture spool/);
    // If the log path had been installed before the refusal it is still set now,
    // and this write lands in the developer's real ~/.tortoise.
    warn("isolation-guard sentinel — must not be filed");
  });
  assert.equal(existsSync(realLog), before !== null,
    `the refused instance must leave the log's EXISTENCE untouched: ${realLog}`);
  assert.equal(readLog(), before,
    `the refused instance must not APPEND to the real log — a pre-existing file is
     the case this row is for, so existence alone proves nothing: ${realLog}`);
  _resetStatusRouting();
});

test("#15002: hermeticDeps seals the resolver's home against the developer's box", () => {
  // The sweep merges `{...process.env, ...deps.env}`, so a developer who exports
  // the documented remedy would otherwise make these rows read the MACHINE and
  // spawn a real CLI. The seal is `home`: a temp dir, never `homedir()`.
  // MUTATION THAT REDS THIS: drop `home:` from `hermeticDeps`.
  const deps = hermeticDeps(mockFetch([]).fetchImpl);
  assert.equal(typeof deps.home, "string", "the helper must supply a home");
  assert.notEqual(deps.home, homedir(), "the developer's home must never be the input");
  assert.equal(existsSync(join(deps.home, ".tortoise", "hook-src-dir")), false,
    "a recorded checkout from this box must not be reachable through the fixture");
});

// ── #14374 — link-then-replace: the log is never absent, and one keep witness ──

test("#14374: the turn log is never absent during a non-extending rewrite", () => {
  // The log KEEPS its name after the hard link and BEFORE the atomic replace.
  // The old writer moved it aside first, so a drain could read (meta, no log) —
  // "provably empty" everywhere else — and unlink the entry. Mirrors the Python
  // pin `test_the_log_is_never_absent_during_a_non_extending_rewrite`.
  //
  // MUTATION THAT REDS THIS: revert to move-aside-first (rename the log before
  // the rewrite) -> `existsSync(log)` is false at the after-link slot.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const sid = "sess-window";
  const metaPath = join(dir, `${entryKey(sid)}.meta.json`);
  const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
  writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
  const stored = Array.from({ length: 6 }, (_, i) => ({
    role: "user" as const,
    content: `turn-${i}`,
  }));
  const before = stored.map((t) => `${JSON.stringify(t)}\n`).join("");
  writeFileSync(logPath, before);
  chmodSync(metaPath, 0o000);
  let observed = false;
  let res: ReturnType<typeof writeSpoolEntry>;
  try {
    res = writeSpoolEntry(spool, snapshot(sid, stored.slice(0, 1)), undefined, {
      afterLinkLogOrphan: (orphan, log) => {
        observed = true;
        assert.equal(log, logPath);
        assert.equal(existsSync(log), true, "the log must exist after link and before replace");
        assert.equal(readFileSync(log, "utf8"), before, "…still holding the old bytes");
        assert.equal(existsSync(orphan), true, "the old bytes are already reachable as an orphan");
        const a = statSync(orphan);
        const b = statSync(log);
        assert.equal(a.ino, b.ino, "the live log and the orphan are hard links to ONE inode");
        assert.equal(a.dev, b.dev);
      },
    });
  } finally {
    if (existsSync(metaPath)) chmodSync(metaPath, 0o600);
  }
  assert.equal(res.written, true);
  assert.equal(observed, true, "the link-before-replace seam must have run");
  const orphans = readdirSync(dir).filter((n) => n.includes(".orphan"));
  assert.equal(orphans.length, 1);
  assert.equal(readFileSync(join(dir, orphans[0]!), "utf8"), before);
  assert.equal(readSpoolTurns(spool, sid).length, 1);
});

test("#14374: a readable meta over a zero-turn log links the bytes aside, then replaces", () => {
  // #14359 shape 1: a readable meta beside a byte-bearing log that parses to
  // zero turns was overwritten silently. The gate now covers the readable-meta
  // arm too, through the same link-then-replace path.
  //
  // MUTATION THAT REDS THIS: gate the orphan link on `unusablePrior` only ->
  // written true with no orphan and the stored bytes are gone.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const sid = "sess-rz";
  writeFileSync(join(dir, `${entryKey(sid)}.meta.json`), JSON.stringify({ version: 1, session_id: sid }));
  const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
  const foreign = '{"note": "half-written"}\n[1, 2, 3]\n';
  writeFileSync(logPath, foreign);

  const res = writeSpoolEntry(spool, snapshot(sid));

  assert.equal(res.written, true);
  const orphans = readdirSync(dir).filter((n) => n.includes(".orphan"));
  assert.equal(orphans.length, 1, "the stored bytes must be PRESERVED, not overwritten");
  assert.equal(readFileSync(join(dir, orphans[0]!), "utf8"), foreign);
  const detail = res.discards.at(-1)?.detail ?? "";
  assert.match(detail, /QUARANTINED/);
  assert.match(detail, /is readable/);
  assert.doesNotMatch(detail, /could not be read/, "the meta was readable; the record may not lie");
  assert.doesNotMatch(
    detail,
    /could not be carried forward/,
    "a READABLE meta is carried forward by the meta write; the note may not claim otherwise",
  );
  assert.equal(readSpoolTurns(spool, sid).length, 2);
});

test("#14374: a deliberate window-shift rewrite keeps no orphan", () => {
  // The gate is the unusable-content class, not "not extends": a MAX_TURNS
  // window shift replaces a complete, parsed log ON PURPOSE and must not copy a
  // whole log onto the byte ceiling every turn. Mirrors the Python pin.
  //
  // MUTATION THAT REDS THIS: widen the gate to `!extendsLog` -> an orphan
  // appears on an ordinary history rewrite.
  const spool = tmpSpool();
  const t = (n: number) => ({ role: "user" as const, content: `t${n}` });
  writeSpoolEntry(spool, { ...snapshot("sess-shift"), turns: [t(0), t(1), t(2)] });
  const res = writeSpoolEntry(spool, { ...snapshot("sess-shift"), turns: [t(1), t(2), t(3), t(4)] });
  assert.equal(res.written, true);
  assert.equal(
    readdirSync(join(spool, "entries")).filter((n) => n.includes(".orphan")).length,
    0,
    "a deliberate rewrite of a complete parsed log must not litter an orphan",
  );
});

test("#14374: prune and spoolSaturated agree on the pending orphan", () => {
  // The orphan this write is ABOUT to link is USAGE, never CREDIT: admission
  // counts `pendingOrphanBytes` in total and never credits it, and the same
  // write's `pruneSpool(keepOrphan=…)` refuses to reap that exact path. Every
  // EXISTING orphan is credited because the prune can reap it. Mirrors the
  // Python pin `test_prune_and_the_saturation_predicate_agree_on_the_pending_orphan`.
  //
  // MUTATION THAT REDS THIS: credit `pendingOrphanBytes` too -> the predicate
  // answers false where the prune refuses to make room.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const own = join(dir, `${entryKey("sess-own")}.turns.jsonl.orphan`);
  writeFileSync(own, "o".repeat(300));
  const bounds = { maxEntries: 1000, maxTotalBytes: 200, maxEntryBytes: 1 << 20 };

  assert.equal(spoolSaturated(spool, bounds), false);
  assert.equal(
    spoolSaturated(spool, bounds, { pendingOrphanBytes: 300 }),
    true,
    "the pending orphan is counted in total and cannot be credited",
  );
  assert.deepEqual(pruneSpool(spool, "sess-own", bounds, own), []);
  assert.equal(existsSync(own), true, "the orphan this write just linked is kept");
});

test("#14374: an older orphan of the same session is reclaimable on the next write", () => {
  // #14374 review P2 — the keep witness is the CURRENT orphan, not a session.
  // Skipping every orphan of `keepSessionId` made a session's own `.orphan`
  // un-reclaimable forever (prune's only production caller always passes the
  // session being written), so its captures stayed refused `spool_saturated`.
  //
  // MUTATION THAT REDS THIS: skip all orphans of `keepSessionId` -> `old`
  // survives and the spool stays over its ceiling.
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const old = join(dir, `${entryKey("sess-own")}.turns.jsonl.orphan`);
  const current = join(dir, `${entryKey("sess-own")}.turns.jsonl.orphan2`);
  writeFileSync(old, "o".repeat(500));
  writeFileSync(current, "n".repeat(100));
  const bounds = { maxEntries: 1000, maxTotalBytes: 550, maxEntryBytes: 1 << 20 };

  const out = pruneSpool(spool, "sess-own", bounds, current);

  assert.equal(existsSync(current), true, "the orphan THIS write linked is kept");
  assert.equal(existsSync(old), false, "an OLDER orphan of the same session is reclaimable");
  const name = old.slice(old.lastIndexOf("/") + 1);
  assert.deepEqual(out.map((d) => d.session_id), [`orphan:${name}`]);
});

test("#14374: quarantineLog retires the live name atomically; a writer's log survives it", () => {
  // A stat-then-unlink on the LIVE name is a TOCTOU: a log another writer lands
  // between the check and the unlink is deleted from its only name. The live
  // name is retired into a private probe first; the inode decision is on the
  // probe, and the unlink can only ever remove the probe. Mirrors the Python
  // pin `test_quarantine_log_retires_the_live_name_atomically_not_unlinks_after_a_stat`.
  //
  // MUTATION THAT REDS THIS: revert to `sameInode(log, target)` then
  // `unlinkSync(log)` — the retire seam never fires (or `unlinkSync(log)`
  // deletes the NEW log that landed after the retire).
  const spool = tmpSpool();
  const dir = join(spool, "entries");
  mkdirSync(dir, { recursive: true });
  const sid = "sess-retire";
  const oldLog = join(dir, `${entryKey(sid)}.turns.jsonl`);
  const oldBytes = '{"role":"user","content":"old"}\n';
  const newBytes = '{"role":"user","content":"NEW2"}\n';
  writeFileSync(oldLog, oldBytes);
  let retired = false;

  const target = quarantineLog(oldLog, {
    afterRetire: (_probe, log) => {
      retired = true;
      const tmp = join(dir, "landing.tmp");
      writeFileSync(tmp, newBytes);
      renameSync(tmp, log);
    },
  });

  assert.equal(retired, true, "the live name must be retired atomically (rename), not unlinked after a stat");
  assert.ok(target !== undefined);
  assert.equal(readFileSync(target!, "utf8"), oldBytes, "the OLD bytes are preserved in the orphan");
  assert.equal(existsSync(oldLog), true, "the log another writer landed must survive at the live name");
  assert.equal(readFileSync(oldLog, "utf8"), newBytes);
  assert.equal(
    readdirSync(dir).filter((n) => n.includes(".retire.")).length,
    0,
    "the probe is unlinked — no `.retire.` litter remains",
  );

  // The EMPTY-log arm retires the same way: a zero-byte log is dropped from its
  // private probe, never unlinked from the live name it just vacated.
  const emptyLog = join(dir, `${entryKey("sess-retire-empty")}.turns.jsonl`);
  writeFileSync(emptyLog, "");
  let retiredEmpty = false;
  const emptyTarget = quarantineLog(emptyLog, {
    afterRetire: (_probe, log) => {
      retiredEmpty = true;
      const tmp = join(dir, "landing2.tmp");
      writeFileSync(tmp, newBytes);
      renameSync(tmp, log);
    },
  });
  assert.equal(retiredEmpty, true, "the empty log must also be retired atomically, not unlinked after a stat");
  assert.equal(emptyTarget, undefined, "an empty log leaves no orphan");
  assert.equal(existsSync(emptyLog), true, "a log landed at the live name must survive");
  assert.equal(readFileSync(emptyLog, "utf8"), newBytes);
});

test("#14374: the write-failure record states what actually remains on disk", () => {
  // Reusing the SUCCESS quarantine note in the failure record claims an orphan
  // was preserved even after the cleanup just unlinked it. Each arm states the
  // real disposition. Mirrors the Python pin.
  //
  // MUTATION THAT REDS THIS: detail the failure record with `quarantineNote` —
  // the re-collapsed arm then claims `QUARANTINED to …` about an orphan that no
  // longer exists.
  // (a) the replace LANDED and the META write failed -> the orphan is the only
  // copy of the old bytes and stays.
  {
    const spool = tmpSpool();
    const dir = join(spool, "entries");
    mkdirSync(dir, { recursive: true });
    const sid = "sess-fail-meta";
    const metaPath = join(dir, `${entryKey(sid)}.meta.json`);
    const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
    writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
    const old = '{"note":"torn"}\n';
    writeFileSync(logPath, old);
    let res: ReturnType<typeof writeSpoolEntry>;
    const rename = fs.renameSync;
    try {
      fs.renameSync = (from, to) => {
        // Phase 1 writes the intent meta BEFORE the log replace; the arm under
        // test is the LATER meta write failing after the log replace landed.
        // Fail only the meta rename that follows a replaced log (EISDIR-like).
        if (to === metaPath && readFileSync(logPath, "utf8") !== old) {
          throw new Error("EISDIR: illegal operation on a directory");
        }
        rename(from, to);
      };
      syncBuiltinESMExports();
      res = writeSpoolEntry(spool, snapshot(sid));
    } finally {
      fs.renameSync = rename;
      syncBuiltinESMExports();
    }
    assert.equal(res.written, false);
    const detail = res.discards.at(-1)?.detail ?? "";
    assert.match(detail, /QUARANTINED to/, detail);
    assert.doesNotMatch(detail, /re-collapsed/, detail);
    const orphans = readdirSync(dir).filter((n) => n.includes(".orphan"));
    assert.equal(orphans.length, 1, JSON.stringify(orphans));
    assert.equal(readFileSync(join(dir, orphans[0]!), "utf8"), old);
  }
  // (b) the replace NEVER landed -> the orphan is only a second name for bytes
  // still at the live name: it is dropped and the record says so.
  {
    const spool = tmpSpool();
    const dir = join(spool, "entries");
    mkdirSync(dir, { recursive: true });
    const sid = "sess-fail-log";
    const metaPath = join(dir, `${entryKey(sid)}.meta.json`);
    const logPath = join(dir, `${entryKey(sid)}.turns.jsonl`);
    writeFileSync(metaPath, JSON.stringify({ version: 1, session_id: sid }));
    const old = '{"note":"torn2"}\n';
    writeFileSync(logPath, old);
    let res: ReturnType<typeof writeSpoolEntry>;
    try {
      res = writeSpoolEntry(spool, snapshot(sid), undefined, {
        afterLinkLogOrphan: () => {
          // A read-only entries dir fails the log's tmp creation (the replace
          // never lands).
          chmodSync(dir, 0o500);
        },
      });
    } finally {
      chmodSync(dir, 0o700);
    }
    assert.equal(res.written, false);
    const detail = res.discards.at(-1)?.detail ?? "";
    // The dir is still 0500 here, so the cleanup's unlink of the extra link
    // FAILS: the record must say the link stayed (and it really is on disk).
    assert.match(detail, /the extra link stayed/, detail);
    assert.doesNotMatch(detail, /QUARANTINED to/, detail);
    assert.equal(readFileSync(logPath, "utf8"), old, "the entry still holds its stored bytes");
    assert.equal(
      readdirSync(dir).filter((n) => n.includes(".orphan")).length,
      1,
      "the extra link could not be removed, so the record says it stayed",
    );
  }
});

test("#14359 shape 2: a disagreeing meta is unusable, not a second entry", async () => {
  // A hand-placed second meta naming the same session_id must not move the
  // ceilings off what is on disk. `spoolEntryBytes` keys off the meta's own
  // `session_id`, while the cheap scan sums each file once. Every reader/writer
  // addresses entries by `entryKey(session_id)`, so a meta whose file stem
  // disagrees with its `session_id` is an UNUSABLE meta — counted through the
  // unreadable class and repaired — never a second entry for that session.
  // Treating it as a duplicate entry discounted its bytes and inflated the
  // count, so `pruneSpool` could evict a real FILED entry for a phantom slot.
  //
  // MUTATION THAT REDS THIS: treat a meta whose file stem disagrees with its
  // `session_id` as a readable meta, or drop its bytes from the ceiling.
  const saturatedSpool = tmpSpool();
  const unfiled = "sess-duplicate-meta";
  writeSpoolEntry(saturatedSpool, snapshot(unfiled));
  const unfiledMeta = join(saturatedSpool, "entries", `${entryKey(unfiled)}.meta.json`);
  const dupUnfiled = join(saturatedSpool, "entries", `${entryKey(unfiled)}-duplicate.meta.json`);
  writeFileSync(dupUnfiled, readFileSync(unfiledMeta, "utf8"));
  const unfiledSize = spoolEntryBytes(saturatedSpool, unfiled);
  const entriesDir = join(saturatedSpool, "entries");
  const diskBytes = readdirSync(entriesDir).reduce(
    (sum, n) => sum + statSync(join(entriesDir, n)).size,
    0,
  );
  assert.equal(
    spoolSaturated(
      saturatedSpool,
      { maxEntries: 10, maxTotalBytes: diskBytes - 1 },
      {},
      { repair: false },
    ),
    true,
    "the health read must see the disagreeing meta's bytes on disk",
  );
  assert.equal(
    countPendingEntries(saturatedSpool),
    2,
    "the pending-count surface must count the unusable meta as pending",
  );
  assert.equal(
    captureHealthLine(saturatedSpool).queued,
    countPendingEntries(saturatedSpool),
    "the two pending-count surfaces must agree on the unusable meta",
  );
  assert.equal(
    spoolSaturated(saturatedSpool, { maxEntries: 10, maxTotalBytes: unfiledSize + 1 }),
    false,
  );
  assert.equal(
    existsSync(dupUnfiled),
    false,
    "the repairing scan must treat the disagreeing meta as unusable and remove it",
  );
  assert.ok(readSpoolEntry(saturatedSpool, unfiled));
  assert.equal(
    entryKey("a\ud800b"),
    "45e334b6c74ca5db8d8f8fcd1157fb31",
    "entryKey must encode a lone surrogate like Python's surrogatepass (cross-leg stem parity)",
  );

  // (2) prune with the disagreeing meta still present must not evict a FILED
  // entry to pay for bytes the duplicate meta does not own.
  const prunedSpool = tmpSpool();
  const filed = "sess-duplicate-meta-filed";
  writeSpoolEntry(prunedSpool, snapshot(filed));
  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: prunedSpool, fetchImpl: server.fetchImpl, now: 1 });
  assert.ok(readSpoolEntry(prunedSpool, filed)?.filed_key, "fixture must be a FILED entry");
  const filedMeta = join(prunedSpool, "entries", `${entryKey(filed)}.meta.json`);
  writeFileSync(
    join(prunedSpool, "entries", `${entryKey(filed)}-duplicate.meta.json`),
    readFileSync(filedMeta, "utf8"),
  );
  const filedSize = spoolEntryBytes(prunedSpool, filed);
  const pruned = pruneSpool(prunedSpool, null, {
    maxEntries: 10,
    maxTotalBytes: filedSize + 1,
  });
  assert.deepEqual(
    pruned,
    [],
    "a duplicate meta must not make prune evict a FILED entry for a copy that is not on disk",
  );
  assert.ok(readSpoolEntry(prunedSpool, filed));

  // (3) the COUNT axis: the disagreeing meta must not add a phantom slot that
  // evicts a second real FILED entry at maxEntries=1.
  const evictSpool = tmpSpool();
  const olderSid = "sess-dup-evict-a";
  const newerSid = "sess-dup-evict-b";
  writeSpoolEntry(evictSpool, snapshot(olderSid));
  await flushSpool(TEST_CFG, { dir: evictSpool, fetchImpl: recordingServer().fetchImpl, now: 1 });
  writeSpoolEntry(evictSpool, snapshot(newerSid));
  await flushSpool(TEST_CFG, { dir: evictSpool, fetchImpl: recordingServer().fetchImpl, now: 2 });
  const newerMeta = join(evictSpool, "entries", `${entryKey(newerSid)}.meta.json`);
  writeFileSync(
    join(evictSpool, "entries", `${entryKey(newerSid)}-duplicate.meta.json`),
    readFileSync(newerMeta, "utf8"),
  );
  pruneSpool(evictSpool, null, { maxEntries: 1, maxTotalBytes: 1 << 30 });
  assert.ok(
    readSpoolEntry(evictSpool, newerSid),
    "the disagreeing meta added a count slot and evicted a real filed entry",
  );
});

// ── #16006: verified document source identities through the queue ────────

test("#16006: an unlabelled turn digests byte-identically to the legacy spool", () => {
  // The canonical form must not add, drop or reorder a key for a turn that
  // states no identity, or every existing spool digest on disk would stop
  // matching and a byte-identical re-snapshot would re-POST.
  const turns = [{ role: "user" as const, content: "one" }];
  const legacy = createHash("sha256").update(JSON.stringify(turns), "utf8").digest("hex");
  assert.equal(contentDigest(turns), legacy);
  assert.equal(
    contentDigest(turns),
    "6136cfdc4a52aac46eb1b49e59677d5f568d7b93b0b79cb9187eacf5905cd092",
  );
  assert.equal(
    captureKey("s1", turns),
    "4a57c8aaa69b17b64d2962b31f9f0d05ff49b8c606b7edacc82aba5a17664701",
  );
});

test("#16006: a labelled turn digests to the SAME golden value as the Python leg", () => {
  // The golden hex is pinned IDENTICAL in tests/test_16006_queue_source_identity.py
  // — a JSON-serializer divergence between the two languages reds one file.
  const turns = [
    { role: "user" as const, content: "one", doc_id: "doc-a", source_ref: "r" },
  ];
  assert.equal(
    contentDigest(turns),
    "fb8c5bc199d064b72bc15aba546868de60bbfba0da5649730e408d0d0c44fb47",
  );
  assert.equal(
    captureKey("s1", turns),
    "baf711085198664267dba7fc14000bc27715e42a5d61b83c4c475c094d4b04d1",
  );
});

test("#16006: writeSpoolEntry/readSpoolTurns round-trips a labelled turn", () => {
  const spool = tmpSpool();
  const turns = [
    { role: "user" as const, content: "one", doc_id: "doc-a", source_ref: "r" },
  ];
  writeSpoolEntry(spool, snapshot("sess-id", turns));
  assert.deepEqual(readSpoolTurns(spool, "sess-id"), turns);
});

test("#16006: a changed identity forces a rewrite, never an append", () => {
  // A changed `doc_id` on an existing prefix turn is a DIVERGENCE: the whole
  // log is rewritten so the NEW identity ships, never the stale one.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-id", [
    { role: "user" as const, content: "one", doc_id: "a" },
  ]));
  writeSpoolEntry(spool, snapshot("sess-id", [
    { role: "user" as const, content: "one", doc_id: "b" },
    { role: "assistant" as const, content: "two" },
  ]));
  assert.deepEqual(readSpoolTurns(spool, "sess-id"), [
    { role: "user", content: "one", doc_id: "b" },
    { role: "assistant", content: "two" },
  ]);
  writeSpoolEntry(spool, snapshot("sess-ws", [{ role: "user" as const, content: "seed" }]));
  writeFileSync(
    join(spool, "entries", `${entryKey("sess-ws")}.turns.jsonl`),
    '{"role":"user","content":"bad","doc_id":"   "}\n{"role":"user","content":"good"}\n',
  );
  assert.deepEqual(readSpoolTurns(spool, "sess-ws"), [{ role: "user", content: "good" }]);
});

test("#16006: a corrupt (non-string or whitespace) identity preserves existing entry bytes and deduplicates refusals", () => {
  const spool = tmpSpool();
  const initialTurns = [{ role: "user" as const, content: "initial", doc_id: "doc-keep" }];
  const initRes = writeSpoolEntry(spool, snapshot("sess-id", initialTurns));
  assert.equal(initRes.written, true);
  assert.ok(initRes.bytes > 0);

  for (const bad of [
    [{ role: "user", content: "one", doc_id: 123 }],
    [{ role: "user", content: "one", doc_id: "   " }],
    [{ role: "user", content: "one", doc_id: 123 }],
  ]) {
    const res = writeSpoolEntry(spool, snapshot("sess-id", bad as never));
    assert.equal(res.written, false);
    assert.equal(res.bytes, initRes.bytes);
    assert.ok(
      res.discards.some((d) => d.reason === DISCARD_CORRUPT_IDENTITY),
      "the corrupt identity must be refused with a named discard",
    );
  }
  assert.deepEqual(readSpoolTurns(spool, "sess-id"), initialTurns);
  const corruptDiscards = readDiscards(spool).filter((d) => d.reason === DISCARD_CORRUPT_IDENTITY);
  assert.equal(corruptDiscards.length, 1);
});

test("#16006: recording-disabled outranks transient quota and capacity refusals in the same pass", async () => {
  // `capture_recording_disabled` parks entries TERMINALLY; a later quota
  // refusal in the SAME pass is TRANSIENT and must not overwrite the standing
  // cause — recording the quota hides the "recording is off" state the operator
  // can actually reverse.
  const spool = tmpSpool();
  writeSpoolEntry(spool, snapshot("sess-a"));
  writeSpoolEntry(spool, snapshot("sess-b"));
  const fetchImpl = async (url: string, init?: Record<string, unknown>) => {
    if (init?.method === "GET") return { ok: false, status: 404, json: async () => ({}) };
    const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
    if (body.session_id === "sess-a") {
      return {
        ok: false,
        status: 409,
        json: async () => ({ detail: { code: CAPTURE_RECORDING_DISABLED_CODE } }),
      };
    }
    return {
      ok: false,
      status: 402,
      json: async () => ({ detail: { code: "quota_exceeded" } }),
    };
  };
  await sessionStartLines(spool, fetchImpl);
  const recorded = readCaptureStatus(spool);
  assert.equal(recorded?.reason, CAPTURE_RECORDING_DISABLED_CODE);
  assert.equal(recorded?.status, 409);

  const spoolCap = tmpSpool();
  writeSpoolEntry(spoolCap, snapshot("sess-a"));
  writeSpoolEntry(spoolCap, snapshot("sess-b"));
  const fetchCapImpl = async (url: string, init?: Record<string, unknown>) => {
    if (init?.method === "GET") return { ok: false, status: 404, json: async () => ({}) };
    const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
    if (body.session_id === "sess-a") {
      return {
        ok: false,
        status: 409,
        json: async () => ({ detail: { code: CAPTURE_RECORDING_DISABLED_CODE } }),
      };
    }
    return {
      ok: false,
      status: 429,
      json: async () => ({ detail: { code: CAPTURE_CAPACITY_CODE } }),
    };
  };
  await sessionStartLines(spoolCap, fetchCapImpl);
  const recordedCap = readCaptureStatus(spoolCap);
  assert.equal(recordedCap?.reason, CAPTURE_RECORDING_DISABLED_CODE);
  assert.equal(recordedCap?.status, 409);
});

test("#16006 Part 2: labelled turns skip text-only confirmation GETs while plain turns still confirm", async () => {
  for (const [label, turn] of [
    ["doc_id", { role: "user" as const, content: "hi", doc_id: "doc-1" }],
    ["source_id", { role: "user" as const, content: "hi", source_id: "src-1" }],
    ["source_ref", { role: "user" as const, content: "hi", source_ref: "a.md" }],
  ]) {
    const spool = tmpSpool();
    const sid = `sess-labelled-${label}`;
    writeSpoolEntry(spool, snapshot(sid, [turn]));
    const server = refusedThenDetail(
      () => servedDetail(sid, [turn], {
        extracted: 2,
        extraction: { status: "extracted", outcome_known: true },
      }),
      { postStatus: 504 },
    );
    const summary = await flushSpool(TEST_CFG, {
      dir: spool, fetchImpl: server.fetchImpl, now: 1,
    });
    assert.equal(summary.deferred, 1, `${label}: 504 should stay deferred`);
    assert.equal(
      server.gets().length,
      0,
      `${label}: text-only GET must not run for source-identified turns`,
    );
    assert.equal(readSpoolEntry(spool, sid)?.extraction_outcome, undefined);
  }

  // Empty source-identity strings are plain-chat-equivalent and keep confirming.
  const plainSpool = tmpSpool();
  const plainSid = "sess-plain-empty-id";
  const plainTurns = [{ role: "user" as const, content: "hi", doc_id: "" }];
  writeSpoolEntry(plainSpool, snapshot(plainSid, plainTurns));
  const plainServer = refusedThenDetail(
    () => servedDetail(plainSid, plainTurns),
    { postStatus: 504 },
  );
  await flushSpool(TEST_CFG, {
    dir: plainSpool, fetchImpl: plainServer.fetchImpl, now: 1,
  });
  assert.equal(plainServer.gets().length, 1);
  assert.equal(readSpoolEntry(plainSpool, plainSid)?.extraction_outcome, "unknown");
});

test("only the delivered file identity earns a receipt, including after a retry", async (t) => {
  const dir = tmpSpool();
  t.after(() => rmSync(dirname(dir), { recursive: true, force: true }));
  const sid = "files";
  const text = { role: "user" as const, content: "The lease says 1000." };
  const first = [{ ...text, source_id: "a" }];
  const second = [{ ...text, source_id: "b" }];
  const received: unknown[] = [];
  const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
    received.push(JSON.parse(String(init?.body)).conversation);
    if (received.length === 1) writeSpoolEntry(dir, snapshot(sid, second));
    const ok = received.length !== 2;
    return { ok, status: ok ? 200 : 503, json: async () => ({}) };
  };
  const drain = (now: number) => flushSpool(TEST_CFG, { dir, fetchImpl, now });

  writeSpoolEntry(dir, snapshot(sid, first));
  const firstKey = readSpoolEntry(dir, sid)!.capture_key;
  await drain(1);
  assert.equal((await drain(2)).deferred, 1);
  const retry = readSpoolEntry(dir, sid)!.next_attempt_at_ms;
  assert.equal((await drain(retry)).filed, 1);
  assert.deepEqual(received, [first, second, second]);
  assert.notEqual(readSpoolEntry(dir, sid)!.filed_key, firstKey);

  // Reordering keys or changing unrelated fields must not trigger a duplicate.
  const again = [{ source_id: "b", ...text, filename: "another.html" }];
  writeSpoolEntry(dir, snapshot(sid, again));
  await drain(retry + 1);
  assert.deepEqual(received, [first, second, second]);

  // A 422 applies only to the submitted version; a 409 policy applies to both.
  for (const [status, corrected] of [[422, true], [422, false], [409, true]] as const) {
    const root = join(dir, `refused-${status}-${corrected}`);
    const posts: unknown[] = [];
    const respond = async (_url: string, init?: Record<string, unknown>) => {
      if (init?.method === "GET") {
        const detail = servedDetail(sid, [text], { extracted: 1, extraction: { outcome_known: true } });
        return { ok: true, status: 200, json: async () => detail };
      }
      posts.push(JSON.parse(String(init?.body)).conversation);
      if (posts.length === 1) {
        if (corrected) writeSpoolEntry(root, snapshot(sid, second));
        const detail = status === 409
          ? { code: "capture_recording_disabled", message: "disabled" }
          : "invalid file";
        return { ok: false, status, json: async () => ({ detail }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    };
    writeSpoolEntry(root, snapshot(sid, first));
    await flushSpool(TEST_CFG, { dir: root, fetchImpl: respond, now: 1 });
    assert.deepEqual(readSpoolTurns(root, sid), corrected ? second : first);
    if (!corrected) writeSpoolEntry(root, snapshot(sid, first));
    const due = Math.max(2, readSpoolEntry(root, sid)!.next_attempt_at_ms);
    const later = await flushSpool(TEST_CFG, { dir: root, fetchImpl: respond, now: due });
    await flushSpool(TEST_CFG, { dir: root, fetchImpl: respond, now: due + 1 });
    if (status === 422 && corrected) {
      assert.deepEqual(posts, [first, second]);
      assert.equal(readSpoolEntry(root, sid)!.filed_key, captureKey(sid, second, TEST_DEST));
    } else {
      assert.equal(later.terminal, 1);
      assert.deepEqual(posts, [first]);
      assert.equal(readSpoolEntry(root, sid)!.filed_key, undefined);
      if (status === 409) {
        assert.equal(readSpoolEntry(root, sid)!.terminal_failure?.code, "capture_recording_disabled");
      }
    }
  }
});

test("a text-only 504 lookup cannot confirm a change of source or origin removal", async (t) => {
  const sid = "same-words";
  const chat = { role: "user" as const, content: "Compare the lease." };
  const claim = { role: "user" as const, content: "The lease says 1000." };
  const first = [chat, { ...claim, source_id: "a" }];
  const second = [chat, { ...claim, source_id: "b" }];
  const removed = [chat, claim];
  for (const [nextTurns, known] of [[second, false], [second, true], [removed, true]] as const) {
    const dir = tmpSpool();
    t.after(() => rmSync(dirname(dir), { recursive: true, force: true }));
    const posts: unknown[] = [];
    let gets = 0;
    const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
      if (init?.method === "GET") {
        gets += 1;
        const detail = servedDetail(sid, first, {
          extracted: known ? 1 : 0, extraction: { outcome_known: known },
        });
        return { ok: true, status: 200, json: async () => detail };
      }
      posts.push(JSON.parse(String(init?.body)).conversation);
      const ok = posts.length !== 2;
      return { ok, status: ok ? 200 : 504, json: async () => ({}) };
    };
    const drain = (now: number) => flushSpool(TEST_CFG, { dir, fetchImpl, now });
    writeSpoolEntry(dir, snapshot(sid, first));
    assert.equal((await drain(1)).filed, 1);
    writeSpoolEntry(dir, snapshot(sid, nextTurns));
    if (known) stampUnrecordedMarker(dir, sid);
    assert.equal((await drain(2)).deferred, 1);
    assert.equal(gets, 0);
    const pending = readSpoolEntry(dir, sid)!;
    assert.notEqual(pending.filed_key, pending.capture_key);
    assert.equal(pending.extraction_outcome, known ? "unknown" : undefined);
    const retry = pending.next_attempt_at_ms;
    assert.equal((await drain(retry)).filed, 1);
    await drain(retry + 1);
    assert.deepEqual(posts, [first, nextTurns, nextTurns]);
  }
});

test("a fresh file snapshot repairs a legacy log even with a matching receipt", async (t) => {
  const sid = "lost-label";
  const turns = [{ ...SPOOL_TURNS[0], source_ref: "original" }];
  const earlier = [{ ...SPOOL_TURNS[0], source_ref: "earlier" }];
  for (const [prior, failure] of [
    ["same", undefined],
    ["same", "metadata-unwritable"],
    ["same", "after-log"],
    ["reordered", "after-log"],
    ["extra-field", "after-log"],
    ["legacy-other-file", "after-log"],
    ["filed-other-file", "after-log"],
  ] as const) {
    const dir = tmpSpool();
    t.after(() => rmSync(dirname(dir), { recursive: true, force: true }));
    const stem = join(dir, "entries", entryKey(sid));
    const log = `${stem}.turns.jsonl`;
    const metadata = `${stem}.meta.json`;
    if (prior === "filed-other-file") {
      writeSpoolEntry(dir, snapshot(sid, earlier));
      const first = await flushSpool(TEST_CFG, { dir, fetchImpl: recordingServer().fetchImpl, now: 1 });
      assert.equal(first.filed, 1);
    } else {
      const raw = {
        same: turns,
        reordered: [{ source_ref: "original", ...SPOOL_TURNS[0] }],
        "extra-field": [{ ...turns[0], filename: "private.html" }],
        "legacy-other-file": earlier,
      }[prior];
      const digest = createHash("sha256").update(JSON.stringify(raw), "utf8").digest("hex");
      const key = createHash("sha256").update(`${sid}\u0000${digest}`, "utf8").digest("hex");
      writeSpoolEntry(dir, snapshot(sid, SPOOL_TURNS.slice(0, 1)));
      const meta = readSpoolEntry(dir, sid)!;
      writeFileSync(metadata, JSON.stringify({ ...meta, content_digest: digest, capture_key: key, filed_key: key }));
    }

    if (failure) {
      const rename = fs.renameSync;
      try {
        fs.renameSync = (from, to) => {
          if (failure === "metadata-unwritable" && to === metadata) throw new Error("metadata unavailable");
          rename(from, to);
          if (failure === "after-log" && to === log) throw new Error("interrupted after publishing the log");
        };
        syncBuiltinESMExports();
        const result = writeSpoolEntry(dir, snapshot(sid, turns));
        assert.ok(!result.written && result.discards.length, failure);
      } finally {
        fs.renameSync = rename;
        syncBuiltinESMExports();
      }
      const stored = readSpoolTurns(dir, sid);
      if (failure === "after-log") assert.deepEqual(stored, turns);
      if (stored[0]?.source_ref === "original") {
        assert.notEqual(readSpoolEntry(dir, sid)?.filed_key, captureKey(sid, turns, TEST_DEST));
      } else {
        assert.deepEqual(stored, [SPOOL_TURNS[0]]);
      }
    }

    const server = recordingServer();
    if (failure !== "after-log") writeSpoolEntry(dir, snapshot(sid, turns));
    await flushSpool(TEST_CFG, { dir, fetchImpl: server.fetchImpl, now: 2 });
    assert.deepEqual(server.sessions.get(sid)?.conversation, turns, prior);
    writeSpoolEntry(dir, snapshot(sid, turns));
    await flushSpool(TEST_CFG, { dir, fetchImpl: server.fetchImpl, now: 3 });
    assert.equal(server.posts(), 1, prior);
    assert.equal(readSpoolEntry(dir, sid)!.filed_key, captureKey(sid, turns, TEST_DEST));
  }
});

test("invalid origins cannot replace or partially file a capture", async (t) => {
  const dir = tmpSpool();
  t.after(() => rmSync(dirname(dir), { recursive: true, force: true }));
  const sid = "pending-file";
  const turns = [{ ...SPOOL_TURNS[0], doc_id: "a" }, { ...SPOOL_TURNS[1], source_id: "b" }];
  writeSpoolEntry(dir, snapshot(sid, turns));
  // `#16408` defines "" and null as absent (plain-chat-equivalent); non-string
  // and whitespace values are corrupt and must be refused without touching disk.
  for (const bad of ["  ", false, 42, ["b"], { id: "b" }]) {
    const incoming = JSON.parse(JSON.stringify([turns[0], { ...turns[1], source_ref: bad }]));
    const refused = writeSpoolEntry(dir, snapshot(sid, incoming));
    assert.ok(!refused.written && refused.discards.length, JSON.stringify(bad));
  }
  assert.deepEqual(readSpoolTurns(dir, sid), turns);
  const pending = recordingServer();
  await flushSpool(TEST_CFG, { dir, fetchImpl: pending.fetchImpl, now: 1 });
  assert.equal(pending.posts(), 1);
  assert.deepEqual(pending.sessions.get(sid)?.conversation, turns);

  const chat = SPOOL_TURNS.slice(0, 1);
  const mixed = [...chat, turns[1]];
  const partial = JSON.stringify(SPOOL_TURNS[1]).slice(0, -2);
  for (const name of ["uncommitted", "legacy-chat"]) {
    const control = join(dir, name);
    writeSpoolEntry(control, snapshot(sid, chat));
    const stem = join(control, "entries", entryKey(sid));
    if (name === "legacy-chat") {
      const meta = readSpoolEntry(control, sid)!;
      writeFileSync(`${stem}.meta.json`, JSON.stringify({ ...meta, content_digest: undefined }));
    } else {
      appendFileSync(`${stem}.turns.jsonl`, partial);
    }
    const delivered = recordingServer();
    const chatSummary = await flushSpool(TEST_CFG, { dir: control, fetchImpl: delivered.fetchImpl, now: 1 });
    assert.equal(chatSummary.filed, 1);
    assert.deepEqual(delivered.sessions.get(sid)?.conversation, chat);
    assert.equal(readSpoolEntry(control, sid)!.filed_key, captureKey(sid, chat, TEST_DEST));
  }

  const copies = [
    { name: "stripped", committed: turns, damaged: SPOOL_TURNS },
    { name: "missing-digest", committed: turns, damaged: SPOOL_TURNS },
    { name: "chat-digest", committed: turns, damaged: SPOOL_TURNS },
    { name: "chat-prefix-digest", committed: turns, damaged: SPOOL_TURNS, tail: JSON.stringify(SPOOL_TURNS[0]) + "\n" },
    { name: "malformed", committed: turns, damaged: [turns[0], { ...turns[1], source_id: false }] },
    { name: "mismatched", committed: turns, damaged: [turns[0], { ...turns[1], source_id: "another-file" }] },
    { name: "truncated", committed: mixed, damaged: chat, tail: partial },
    { name: "truncated-id", committed: mixed, damaged: chat, tail: JSON.stringify(turns[1]).slice(0, -3) },
    { name: "removed", committed: mixed, damaged: chat },
  ];
  for (const { name, committed, damaged, tail = "" } of copies) {
    const root = join(dir, name);
    writeSpoolEntry(root, snapshot(sid, committed));
    const stem = join(root, "entries", entryKey(sid));
    if (["missing-digest", "chat-digest", "chat-prefix-digest"].includes(name)) {
      const meta = readSpoolEntry(root, sid)!;
      const digest = name === "missing-digest" ? undefined : contentDigest(SPOOL_TURNS);
      writeFileSync(`${stem}.meta.json`, JSON.stringify({ ...meta, content_digest: digest }));
    }
    const log = `${stem}.turns.jsonl`;
    const original = damaged.map((turn) => JSON.stringify(turn) + "\n").join("") + tail;
    writeFileSync(log, original);
    const server = recordingServer();
    const summary = await flushSpool(TEST_CFG, { dir: root, fetchImpl: server.fetchImpl, now: 1 });
    assert.equal(server.posts(), 0, name);
    assert.equal(summary.filed, 0, name);
    assert.equal(readSpoolEntry(root, sid)!.filed_key, undefined);
    assert.equal(readFileSync(log, "utf8"), original);
    writeSpoolEntry(root, snapshot(sid, committed));
    const now = Math.max(2, readSpoolEntry(root, sid)!.next_attempt_at_ms);
    const retry = await flushSpool(TEST_CFG, { dir: root, fetchImpl: server.fetchImpl, now });
    assert.equal(retry.filed, 1);
    assert.deepEqual(server.sessions.get(sid)?.conversation, committed);
    assert.equal(readSpoolEntry(root, sid)!.filed_key, captureKey(sid, committed, TEST_DEST));
  }
});

// ── #16627 review: labelled crash-after-append recovery ────────────────────

test("a labelled crash after the fsync'd append still delivers (#16627 review)", async () => {
  // #7708 crash-after-append: the append landed but the meta write did not, so
  // the saved meta describes the stored PREFIX. A source-identified entry must
  // recover exactly like a plain one — the digest/key compare on the prefix is
  // the same exact identity check.
  const spool = tmpSpool();
  const sid = "sess-labelled-append";
  const first = [{ role: "user" as const, content: "a", source_id: "src-1" }];
  const second = [...first, { role: "assistant" as const, content: "b", source_id: "src-1" }];
  writeSpoolEntry(spool, snapshot(sid, first));
  const logPath = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  appendFileSync(logPath, `${JSON.stringify(second[1])}\n`, "utf8");
  assert.equal(readSpoolEntry(spool, sid)?.turns_count, 1, "meta still holds the prefix");

  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const res = await flushSpool(TEST_CFG, { dir: spool, fetchImpl, now: 100 });
  assert.equal(res.filed, 1, "the labelled prefix-recovered entry is filed");
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].body.conversation, second);
  // The CAS reconciles the stale prefix meta to the delivered turns.
  const done = readSpoolEntry(spool, sid)!;
  assert.equal(done.content_digest, contentDigest(second));
  assert.equal(done.capture_key, captureKey(sid, second, TEST_DEST));
  assert.equal(done.turns_count, second.length);
  assert.equal(done.filed_key, captureKey(sid, second, TEST_DEST));
});

test("a plain unfiled replacement survives a crash between log and meta (#16627 review P2)", async (t) => {
  // A plain, UNFILED non-append replacement (branch / compaction / window
  // shift) must write the Phase-1 intent marker BEFORE the log replace. Without
  // it a crash between the log rename and the meta write leaves meta at the
  // old digest and matchesSavedTurns retains the entry forever.
  const dir = tmpSpool();
  t.after(() => rmSync(dirname(dir), { recursive: true, force: true }));
  const sid = "plain-replacement-crash";
  const first = [
    { role: "user" as const, content: "version a" },
    { role: "assistant" as const, content: "reply a" },
  ];
  const second = [{ role: "user" as const, content: "version b" }];
  writeSpoolEntry(dir, snapshot(sid, first));
  const before = readSpoolEntry(dir, sid)!;
  assert.equal(before.capture_key, captureKey(sid, first, TEST_DEST));
  assert.equal(before.filed_key, undefined);

  const stem = join(dir, "entries", entryKey(sid));
  const log = `${stem}.turns.jsonl`;
  const rename = fs.renameSync;
  try {
    fs.renameSync = (from, to) => {
      rename(from, to);
      if (to === log) throw new Error("crash after publishing the log");
    };
    syncBuiltinESMExports();
    const res = writeSpoolEntry(dir, snapshot(sid, second));
    assert.ok(!res.written && res.discards.length);
  } finally {
    fs.renameSync = rename;
    syncBuiltinESMExports();
  }
  assert.deepEqual(readSpoolTurns(dir, sid), second);

  const { fetchImpl, calls } = mockFetch([{ ok: true }]);
  const summary = await flushSpool(TEST_CFG, { dir, fetchImpl, now: 100 });
  assert.equal(summary.filed, 1);
  assert.deepEqual(calls[0].body.conversation, second);
  const done = readSpoolEntry(dir, sid)!;
  assert.equal(done.pending_digest, undefined);
  assert.equal(done.content_digest, contentDigest(second));
  assert.equal(done.capture_key, captureKey(sid, second, TEST_DEST));
  assert.equal(done.turns_count, second.length);
  assert.equal(done.filed_key, captureKey(sid, second, TEST_DEST));
  // A later identical snapshot is a no-op, never a second POST.
  writeSpoolEntry(dir, snapshot(sid, second));
  await flushSpool(TEST_CFG, { dir, fetchImpl, now: 10 ** 12 });
  assert.equal(calls.length, 1);
});

test("#16627 review: a legacy 409 marker survives a Phase-1 replacement crash", async () => {
  // A pre-PR parked entry stores the policy marker only in terminal_failure.
  // Phase 1 must carry it into the pending meta rather than drop it before
  // syncTerminalFailure can upgrade it.
  const dir = tmpSpool();
  const sid = "legacy-policy-replace";
  const first = [{ role: "user" as const, content: "version a" }];
  const second = [{ role: "user" as const, content: "version b" }];
  writeSpoolEntry(dir, snapshot(sid, first));
  const refuse = async (url: string, init?: Record<string, unknown>) => {
    if (init?.method === "GET") return { ok: false, status: 404, json: async () => ({}) };
    return {
      ok: false,
      status: 409,
      json: async () => ({
        detail: { code: "capture_recording_disabled", message: "disabled" },
      }),
    };
  };
  await flushSpool(TEST_CFG, { dir, fetchImpl: refuse as never, now: 100 });
  const metaPath = join(dir, "entries", `${entryKey(sid)}.meta.json`);
  const legacy = JSON.parse(readFileSync(metaPath, "utf8"));
  assert.equal(legacy.policy_stop?.code, "capture_recording_disabled");
  delete legacy.policy_stop;
  writeFileSync(metaPath, JSON.stringify(legacy), "utf8");

  const log = join(dir, "entries", `${entryKey(sid)}.turns.jsonl`);
  const rename = fs.renameSync;
  try {
    fs.renameSync = (from, to) => {
      rename(from, to);
      if (to === log) throw new Error("crash after publishing the log");
    };
    syncBuiltinESMExports();
    const res = writeSpoolEntry(dir, snapshot(sid, second));
    assert.ok(!res.written && res.discards.length);
  } finally {
    fs.renameSync = rename;
    syncBuiltinESMExports();
  }
  assert.deepEqual(readSpoolTurns(dir, sid), second);
  const mid = readSpoolEntry(dir, sid)!;
  assert.equal(mid.policy_stop?.code, "capture_recording_disabled");
  assert.equal(mid.terminal_failure?.code, "capture_recording_disabled");

  const calls: unknown[] = [];
  const respond = async (_url: string, init?: Record<string, unknown>) => {
    calls.push(init?.method ?? "GET");
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const res = await flushSpool(TEST_CFG, { dir, fetchImpl: respond as never, now: 10 ** 12 });
  assert.equal(res.terminal, 1);
  assert.equal(calls.length, 0);
});

test("#16627 review: a torn-log repair keeps the delivered stamp and does not re-POST", async () => {
  // #3516 §B: the torn-log repair is where the stored log intentionally
  // disagrees with the filed digest; the re-snapshot restores the identical
  // turns, so the filed marker and its delivered stamp must carry.
  const spool = tmpSpool();
  const sid = "torn-stamp-carry";
  const turns = [
    { role: "user" as const, content: "hi" },
    { role: "assistant" as const, content: "hello" },
  ];
  const snap = {
    sessionId: sid,
    turns,
    source: "t",
    machineId: "m",
    clientCapturedAt: 1700000010,
    clientCapturedAtSource: "cli_observed",
    destination: TEST_DEST,
    credentialFingerprint: keyFingerprint("tt_test"),
  };
  writeSpoolEntry(spool, snap);
  const server = recordingServer();
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 1 });
  assert.equal(server.posts(), 1);
  assert.equal(readSpoolEntry(spool, sid)?.filed_stamp, 1700000010);

  const log = join(spool, "entries", `${entryKey(sid)}.turns.jsonl`);
  const text = readFileSync(log, "utf8");
  writeFileSync(log, text.slice(0, Math.max(1, Math.floor(text.length * 0.6))), "utf8");
  writeSpoolEntry(spool, snap);

  const after = readSpoolEntry(spool, sid)!;
  assert.equal(after.filed_stamp, 1700000010, "the rewrite dropped the delivered stamp");
  await flushSpool(TEST_CFG, { dir: spool, fetchImpl: server.fetchImpl, now: 10 ** 12 });
  assert.equal(server.posts(), 1, "an already-filed entry was re-POSTed");
});

// ── #17320: secret-less .tortoise.json routing + destination-bound spooling ──

test("#17320 resolveConfig reads only allowlisted .tortoise.json keys and skips write_graph:null", () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-routing-"));
  try {
    const configPath = join(dir, "nope-config.json");
    writeFileSync(
      join(dir, ".tortoise.json"),
      JSON.stringify({
        org: "orgA",
        write_graph: "gA",
        api_url: "https://evil.example",
        api_key: "tt_secret",
      }),
    );
    const cfg = resolveConfig(
      { TORTOISE_API_KEY: "tt_env", TORTOISE_API_URL: "https://api.example/" },
      configPath,
      dir,
    );
    assert.equal(cfg.apiUrl, "https://api.example");
    assert.equal(cfg.org, "orgA");
    assert.equal(cfg.writeGraph, "gA");
    assert.deepEqual(projectRoutingHeaders(cfg), {
      "X-Tortoise-Org": "orgA",
      "X-Tortoise-Write-Graph": "gA",
    });
    // The repo-supplied api_url/api_key can never affect identity.
    assert.ok(!JSON.stringify(cfg).includes("evil.example"));
    assert.ok(!JSON.stringify(cfg).includes("tt_secret"));

    writeFileSync(join(dir, ".tortoise.json"), JSON.stringify({
      org: "orgA", write_graph: null,
    }));
    const readOnly = resolveConfig(
      { TORTOISE_API_KEY: "tt_env", TORTOISE_API_URL: "https://api.example" },
      configPath,
      dir,
    );
    assert.equal(readOnly.readOnly, true);
    assert.equal(readOnly.writeGraph, null);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("#17320 Pi replay honors org_asserted and adopts credential-less unbound entries", async () => {
  const dir = tmpSpool();
  const repo = mkdtempSync(join(tmpdir(), "tortoise-routing-replay-"));
  try {
    const configPath = join(repo, "tortoise-config.json");
    writeFileSync(configPath, JSON.stringify({
      apiKey: "tt_x", apiUrl: "https://h", org_id: "orgVault",
    }));
    const cfg = resolveConfig({}, configPath, repo);
    writeSpoolEntry(dir, {
      ...snapshot("sess-asserted", [{ role: "user", content: "hi" }]),
      credentialFingerprint: keyFingerprint("tt_x"),
      destination: { endpoint: "https://h", org_id: "orgVault", graph_id: "gA", org_asserted: false },
    });
    writeSpoolEntry(dir, {
      ...snapshot("sess-unbound", [{ role: "user", content: "unbound" }]),
      credentialFingerprint: undefined,
      destination: { endpoint: "https://h", org_id: null, graph_id: null },
    });
    const seen: Array<Record<string, unknown>> = [];
    const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
      seen.push(init?.headers as Record<string, unknown>);
      return { ok: true, status: 200, json: async () => ({}) };
    };
    const summary = await flushSpool(cfg, { dir, fetchImpl: fetchImpl as never, now: 1 });
    assert.equal(summary.filed, 2);
    assert.equal(seen.length, 2);
    for (const headers of seen) {
      assert.equal(headers["X-Tortoise-Org"], undefined,
        "a store-sourced org must not be asserted on replay");
    }
  } finally {
    rmSync(repo, { recursive: true, force: true });
  }
});

test("#17320 forged worktree gitdir cannot redirect project routing", () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-routing-forged-"));
  try {
    const victim = join(dir, "victim");
    mkdirSync(join(victim, ".git"), { recursive: true });
    writeFileSync(join(victim, ".tortoise.json"),
      JSON.stringify({ org: "orgVictim", write_graph: "gVictim" }));
    const attacker = join(dir, "attacker");
    const fakeGit = join(attacker, "fakegit");
    mkdirSync(fakeGit, { recursive: true });
    writeFileSync(join(attacker, ".git"), `gitdir: ${fakeGit}\n`);
    writeFileSync(join(fakeGit, "commondir"), `${join(victim, ".git")}\n`);
    writeFileSync(join(fakeGit, "gitdir"), `${join(attacker, ".git")}\n`);
    assert.equal(loadProjectRouting(attacker), undefined);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("#17320 destination-frozen spool meta carries no secrets and partitions dedup keys", () => {
  const dir = tmpSpool();
  const dest = {
    endpoint: "https://api.example/",
    org_id: "orgA",
    graph_id: "gA",
    api_key: "tt_never_store_me",
  } as never;
  writeSpoolEntry(dir, { ...snapshot("sess-dest", [{ role: "user", content: "hi" }]), destination: dest });
  const meta = readSpoolEntry(dir, "sess-dest")!;
  const raw = JSON.stringify(meta);
  assert.ok(!raw.includes("tt_never_store_me"));
  assert.ok(!raw.includes("api_key"));
  assert.deepEqual(meta.destination, {
    endpoint: "https://api.example",
    org_id: "orgA",
    graph_id: "gA",
  });
  const turns = [{ role: "user" as const, content: "hi" }];
  assert.notEqual(
    captureKey("sess-dest", turns, { endpoint: "https://api.example", org_id: "orgA", graph_id: "gA" }),
    captureKey("sess-dest", turns, { endpoint: "https://api.example", org_id: "orgA", graph_id: "gB" }),
  );
});

test("#17320 org upgrade requires matching credential fingerprint", () => {
  const dir = tmpSpool();
  const orgless = { endpoint: "https://h", org_id: null, graph_id: null };
  const orgbound = { endpoint: "https://h", org_id: "orgA", graph_id: "gA" };
  const fp = keyFingerprint("tt_test");
  const first = writeSpoolEntry(dir, {
    ...snapshot("s-fp-upgrade", [{ role: "user", content: "one" }]),
    destination: orgless,
    credentialFingerprint: fp,
  });
  assert.equal(first.written, true);
  const refused = writeSpoolEntry(dir, {
    ...snapshot("s-fp-upgrade", [{ role: "user", content: "two" }]),
    destination: orgbound,
    credentialFingerprint: undefined,
  });
  assert.equal(refused.written, false);
  assert.ok(refused.discards.some((d) => d.reason === "destination_mismatch"));
  const meta = readSpoolEntry(dir, "s-fp-upgrade")!;
  assert.equal(meta.destination?.org_id ?? null, null);
  assert.equal(meta.credential_fingerprint, fp);
  const upgraded = writeSpoolEntry(dir, {
    ...snapshot("s-fp-upgrade", [{ role: "user", content: "two" }]),
    destination: orgbound,
    credentialFingerprint: fp,
  });
  assert.equal(upgraded.written, true);
});

test("#17320 missing credential snapshot preserves frozen inferred destination", () => {
  const dir = tmpSpool();
  const inferred = {
    endpoint: "https://h", org_id: "orgA", graph_id: "gA", org_asserted: false,
  };
  const fp = keyFingerprint("tt_test");
  writeSpoolEntry(dir, {
    ...snapshot("s-missing-fp", [{ role: "user", content: "one" }]),
    destination: inferred,
    credentialFingerprint: fp,
  });
  const second = writeSpoolEntry(dir, {
    ...snapshot("s-missing-fp", [{ role: "user", content: "two" }]),
    destination: { ...inferred, org_asserted: true },
    credentialFingerprint: undefined,
  });
  assert.equal(second.written, true);
  const meta = readSpoolEntry(dir, "s-missing-fp")!;
  assert.equal(meta.destination?.org_asserted, false);
  assert.equal(meta.credential_fingerprint, fp);
});

test("#17320 postCapture emits destination headers and flush holds legacy/mismatched entries", async () => {
  const dir = tmpSpool();
  const dest = { endpoint: "https://h", org_id: "orgA", graph_id: "gA" };
  writeSpoolEntry(dir, { ...snapshot("sess-match", [{ role: "user", content: "match" }]), destination: dest });
  writeSpoolEntry(dir, {
    ...snapshot("sess-legacy", [{ role: "user", content: "legacy" }]),
    destination: undefined,
  });
  writeSpoolEntry(dir, {
    ...snapshot("sess-other", [{ role: "user", content: "other" }]),
    destination: { endpoint: "https://h", org_id: "orgOther", graph_id: "gOther" },
  });
  const routedCfg = resolveConfig(
    { TORTOISE_API_KEY: "tt_test", TORTOISE_API_URL: "https://h" },
    NO_CONFIG_PATH,
    (() => {
      const d = mkdtempSync(join(tmpdir(), "tortoise-routing-cwd-"));
      writeFileSync(join(d, ".tortoise.json"), JSON.stringify({ org: "orgA", write_graph: "gA" }));
      return d;
    })(),
  );
  const seen: Array<Record<string, unknown>> = [];
  const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
    seen.push(init?.headers as Record<string, unknown>);
    return { ok: true, status: 200, json: async () => ({ session_id: "sess-match" }) };
  };
  const summary = await flushSpool(routedCfg, { dir, fetchImpl: fetchImpl as never, now: 1 });
  assert.equal(summary.filed, 1);
  assert.equal(summary.heldUnresolvedDestination, 1);
  assert.equal(summary.heldUnresolvedCredential, 1);
  assert.equal(seen.length, 1);
  assert.equal(seen[0]["X-Tortoise-Org"], "orgA");
  assert.equal(seen[0]["X-Tortoise-Write-Graph"], "gA");
  assert.equal(readSpoolEntry(dir, "sess-legacy")?.filed_key, undefined);
  assert.equal(readSpoolEntry(dir, "sess-other")?.filed_key, undefined);
});

test("#17320 legacy spool entry is held even for an unrouted destination-bearing cfg", async () => {
  const dir = tmpSpool();
  writeSpoolEntry(dir, {
    ...snapshot("sess-legacy-unrouted", [{ role: "user", content: "legacy" }]),
    destination: undefined,
  });
  const cwd = mkdtempSync(join(tmpdir(), "tortoise-routing-unrouted-"));
  try {
    const cfg = resolveConfig(TEST_ENV, NO_CONFIG_PATH, cwd);
    const server = recordingServer();
    const summary = await flushSpool(cfg, { dir, fetchImpl: server.fetchImpl, now: 1 });
    assert.equal(summary.heldUnresolvedDestination, 1);
    assert.equal(server.posts(), 0);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("#17320 extension skips capture cleanly when .tortoise.json write_graph is null", async () => {
  const repo = mkdtempSync(join(tmpdir(), "tortoise-routing-null-"));
  try {
    writeFileSync(join(repo, ".tortoise.json"), JSON.stringify({ org: "orgA", write_graph: null }));
    const spool = tmpSpool();
    const { fetchImpl, calls } = mockFetch([{ ok: true }]);
    const pi = mockPi();
    tortoiseCapture(pi as never, { ...hermeticDeps(fetchImpl, spool), cwd: repo });
    const ctx = mockCtx({ entries: PI_ENTRIES, sessionId: "sess-skip", sessionFile: "/tmp/s.jsonl" });
    pi.handlers.turn_end?.(undefined, ctx);
    const entriesPath = join(spool, "entries");
    assert.deepEqual(
      existsSync(entriesPath)
        ? readdirSync(entriesPath).filter((n) => n.endsWith(".meta.json"))
        : [],
      [],
    );
    assert.equal(calls.length, 0);
    let sweeps = 0;
    const run = mockPi();
    tortoiseCapture(run as never, {
      ...hermeticDeps(fetchImpl, spool),
      cwd: repo,
      sweepImpl: () => { sweeps += 1; },
    });
    await run.handlers.session_start(undefined, mockCtx({ entries: [] }) as never);
    await settle();
    assert.equal(sweeps, 1,
      "a read-only project still sweeps the global session log (per-file routing)");
  } finally {
    rmSync(repo, { recursive: true, force: true });
  }
});

test("#17320 Pi drains a frozen entry with another graph in the same org", async () => {
  const repo = mkdtempSync(join(tmpdir(), "tortoise-routing-graph-"));
  try {
    writeFileSync(join(repo, ".tortoise.json"), JSON.stringify({ org: "orgA", write_graph: "gB" }));
    const cfg = resolveConfig(TEST_ENV, NO_CONFIG_PATH, repo);
    const dir = tmpSpool();
    writeSpoolEntry(dir, {
      ...snapshot("sess-frozen-graph-a", [{ role: "user", content: "hi" }]),
      destination: { endpoint: "https://h", org_id: "orgA", graph_id: "gA" },
    });
    const seen: Array<Record<string, unknown>> = [];
    const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
      seen.push(init?.headers as Record<string, unknown>);
      return { ok: true, status: 200, json: async () => ({}) };
    };
    const summary = await flushSpool(cfg, { dir, fetchImpl: fetchImpl as never, now: 1 });
    assert.equal(summary.filed, 1);
    assert.equal(summary.heldUnresolvedCredential, 0);
    assert.equal(seen.length, 1);
    assert.equal(seen[0]["X-Tortoise-Org"], "orgA");
    assert.equal(seen[0]["X-Tortoise-Write-Graph"], "gA");
  } finally {
    rmSync(repo, { recursive: true, force: true });
  }
});

test("#17320 Pi replay honors org_asserted:false and omits X-Tortoise-Org", async () => {
  const dir = tmpSpool();
  const dest = { endpoint: "https://h", org_id: "orgA", graph_id: "gA", org_asserted: false };
  writeSpoolEntry(dir, {
    ...snapshot("sess-store-org", [{ role: "user", content: "hi" }]),
    destination: dest,
  });
  const meta = readSpoolEntry(dir, "sess-store-org")!;
  assert.equal(meta.destination?.org_asserted, false);
  const cfg = {
    apiUrl: "https://h",
    apiKey: "tt_test",
    destination: dest,
  };
  const seen: Array<Record<string, unknown>> = [];
  const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
    seen.push(init?.headers as Record<string, unknown>);
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const summary = await flushSpool(cfg as never, { dir, fetchImpl: fetchImpl as never, now: 1 });
  assert.equal(summary.filed, 1);
  assert.equal(seen.length, 1);
  assert.equal(seen[0]["X-Tortoise-Org"], undefined);
  assert.equal(seen[0]["X-Tortoise-Write-Graph"], "gA");
});

test("#17320 org-only frozen destination never sends the __none__ write sentinel", async () => {
  const repo = mkdtempSync(join(tmpdir(), "tortoise-routing-org-"));
  try {
    writeFileSync(join(repo, ".tortoise.json"), JSON.stringify({ org: "orgA" }));
    const cfg = resolveConfig(
      { TORTOISE_API_KEY: "tt_test", TORTOISE_API_URL: "https://h" },
      NO_CONFIG_PATH,
      repo,
    );
    const dir = tmpSpool();
    writeSpoolEntry(dir, {
      ...snapshot("sess-orgonly", [{ role: "user", content: "hi" }]),
      destination: { endpoint: "https://h", org_id: "orgA", graph_id: null },
    });
    const seen: Array<Record<string, unknown>> = [];
    const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
      seen.push(init?.headers as Record<string, unknown>);
      return { ok: true, status: 200, json: async () => ({}) };
    };
    const summary = await flushSpool(cfg, { dir, fetchImpl: fetchImpl as never, now: 1 });
    assert.equal(summary.filed, 1);
    assert.equal(seen.length, 1);
    assert.equal(seen[0]["X-Tortoise-Org"], "orgA");
    assert.equal(seen[0]["X-Tortoise-Write-Graph"], undefined);
  } finally {
    rmSync(repo, { recursive: true, force: true });
  }
});


test("#17320 install probe omits project routing headers", async () => {
  const repo = mkdtempSync(join(tmpdir(), "tortoise-routing-probe-"));
  try {
    writeFileSync(join(repo, ".tortoise.json"), JSON.stringify({ org: "orgA", write_graph: "gA" }));
    const cfg = resolveConfig(
      { TORTOISE_API_KEY: "tt_test", TORTOISE_API_URL: "https://h" },
      NO_CONFIG_PATH,
      repo,
    );
    let seenHeaders: Record<string, unknown> = {};
    const fetchImpl = async (_url: string, init?: Record<string, unknown>) => {
      seenHeaders = (init?.headers ?? {}) as Record<string, unknown>;
      return { ok: true, status: 200, json: async () => ({}) };
    };
    await postInstallProbe(cfg, fetchImpl as never);
    assert.equal(seenHeaders["X-Tortoise-Org"], undefined);
    assert.equal(seenHeaders["X-Tortoise-Write-Graph"], undefined);
  } finally {
    rmSync(repo, { recursive: true, force: true });
  }
});

test("#17320 loadProjectRouting searches linked worktree main checkout root", () => {
  const root = mkdtempSync(join(tmpdir(), "tortoise-routing-wt-"));
  try {
    const main = join(root, "main");
    const gitdir = join(main, ".git", "worktrees", "wt");
    const wt = join(root, "wt");
    mkdirSync(gitdir, { recursive: true });
    mkdirSync(wt, { recursive: true });
    const marker = join(wt, ".git");
    writeFileSync(marker, `gitdir: ${gitdir}\n`);
    writeFileSync(join(gitdir, "commondir"), "../..\n");
    writeFileSync(join(gitdir, "gitdir"), `${marker}\n`);
    writeFileSync(join(main, ".tortoise.json"), JSON.stringify({ org: "orgMain", write_graph: "gMain" }));
    const r = loadProjectRouting(wt);
    assert.equal(r?.org, "orgMain");
    assert.equal(r?.writeGraph, "gMain");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("#17320 resolveConfig org falls back to credential config when .tortoise.json omits org", () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-routing-orgfallback-"));
  try {
    const configPath = join(dir, "tortoise-config.json");
    writeFileSync(configPath, JSON.stringify({
      apiKey: "tt_file", apiUrl: "https://api.example", org_id: "orgFallback",
    }));
    writeFileSync(join(dir, ".tortoise.json"), JSON.stringify({ write_graph: "gA" }));
    const cfg = resolveConfig({}, configPath, dir);
    assert.equal(cfg.org, undefined);
    assert.equal(cfg.destination?.org_id, "orgFallback");
    assert.equal(projectRoutingHeaders(cfg)["X-Tortoise-Org"], undefined);
    // An env key supplies the credential, so the file's org must not bind it.
    const envCfg = resolveConfig(
      { TORTOISE_API_KEY: "tt_env", TORTOISE_API_URL: "https://api.example" },
      configPath,
      dir,
    );
    assert.equal(envCfg.destination?.org_id, null);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("#17320 resolveConfig binds config-file org even without .tortoise.json", () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-routing-nojson-"));
  try {
    const configPath = join(dir, "tortoise-config.json");
    writeFileSync(configPath, JSON.stringify({
      apiKey: "tt_file", apiUrl: "https://api.example", org_id: "orgCfg",
    }));
    const cfg = resolveConfig({}, configPath, dir);
    assert.equal(cfg.org, undefined);
    assert.equal(cfg.destination?.org_id, "orgCfg");
    assert.equal(projectRoutingHeaders(cfg)["X-Tortoise-Org"], undefined);
    const envCfg = resolveConfig(
      { TORTOISE_API_KEY: "tt_env", TORTOISE_API_URL: "https://api.example" },
      configPath,
      dir,
    );
    assert.equal(envCfg.destination?.org_id, null);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});



test("#17320 org upgrade preserves a frozen non-null graph", () => {
  const dir = tmpSpool();
  const fp = keyFingerprint("tt_test");
  const first = writeSpoolEntry(dir, {
    ...snapshot("sess-graph-upgrade", [{ role: "user", content: "one" }]),
    destination: { endpoint: "https://h", org_id: null, graph_id: "gA" },
    credentialFingerprint: fp,
  });
  assert.equal(first.written, true);
  const refused = writeSpoolEntry(dir, {
    ...snapshot("sess-graph-upgrade", [{ role: "user", content: "two" }]),
    destination: { endpoint: "https://h", org_id: "orgA", graph_id: "gB" },
    credentialFingerprint: fp,
  });
  assert.equal(refused.written, false);
  assert.ok(refused.discards.some((d) => d.reason === "destination_mismatch"));
});

test("#17470 Pi shutdown keeps the transcript local and hands deferrals to Python", async () => {
  const stored = { extracted: 0, errors: [], warnings: [] };
  const refused = { extraction_mode: "replayed", warnings: ["upgrade warning"] };
  const cases: (readonly [Record<string, unknown>, unknown])[] = [
    ...["no-provider", "extraction-disabled", "processing-paused", "deferred",
        "credit-paused", "m2-retry-deferred", "empty", "error"].map(
      extraction_mode => [{ ...stored, extraction_mode }, { extraction_mode }] as const,
    ),
    [{ ...stored, ...refused }, "warning"],
    [{ errors: ["private error detail"] }, { errors: true }],
    [{ ...stored, extraction_mode: "replayed" }, undefined],
    [{ extracted: 2 }, { confirmed: "filed" }],
    [{ confirmed: "unextracted" }, undefined],
    [{ confirmed: "pending", extraction_outcome: "unknown", errors: ["timeout"] }, undefined],
    [{}, undefined],
  ];
  for (const [body, expected] of cases) {
    const dir = tmpSpool();
    const sessionFile = join(dir, "session.jsonl");
    writeFileSync(sessionFile, PI_ENTRIES.map(e => JSON.stringify(e)).join("\n"));
    const pi = mockPi();
    const server = recordingServer(body);
    tortoiseCapture(pi as never, hermeticDeps(server.fetchImpl, dir));
    await pi.handlers.session_shutdown({ reason: "quit" }, mockCtx({ entries: PI_ENTRIES, sessionFile }));
    const meta = readSpoolEntry(dir, "sess-1")!;
    assert.equal(meta.transcript_path, sessionFile);
    assert.ok(!JSON.stringify(server.sessions.get("sess-1")).includes(sessionFile));
    assert.deepEqual(meta.backlog_receipt, expected === "warning"
      ? { warning_keys: { "upgrade warning": meta.capture_key } } : expected, JSON.stringify(body));
  }
});

test("#17470 growth invalidates the old Pi receipt while retaining the path", async () => {
  const dir = tmpSpool();
  const sid = "resumed";
  const path = join(dir, "resume.jsonl");
  const deferred = { extraction_mode: "no-provider" };
  writeSpoolEntry(dir, snapshot(sid));
  writeSpoolEntry(dir, { ...snapshot(sid), transcriptPath: path });
  const firstKey = readSpoolEntry(dir, sid)!.capture_key;
  for (const body of [deferred, { extraction_mode: "replayed" }, { extracted: 1 }]) {
    await flushSpool(TEST_CFG, { dir, fetchImpl: recordingServer(body).fetchImpl });
    const meta = readSpoolEntry(dir, sid)!;
    assert.equal(meta.transcript_path, path);
    if ("extracted" in body) {
      assert.equal(meta.backlog_key, meta.capture_key);
      assert.deepEqual(meta.backlog_receipt, { confirmed: "filed" });
    } else if (body === deferred) {
      assert.equal(meta.backlog_key, firstKey);
      assert.deepEqual(meta.backlog_receipt, deferred);
    } else {
      assert.equal(meta.backlog_key, undefined);
      assert.equal(meta.backlog_receipt, undefined);
    }
    writeSpoolEntry(dir, snapshot(sid, [
      ...readSpoolTurns(dir, sid), { role: "user", content: "continued" },
    ]));
  }
});

test("#17470 an in-flight edit cannot inherit a stale store-only receipt", async () => {
  const dir = tmpSpool();
  const sid = "race";
  writeSpoolEntry(dir, snapshot(sid));
  const fetchImpl = async () => {
    writeSpoolEntry(dir, snapshot(sid, [...SPOOL_TURNS, { role: "user", content: "new" }]));
    return { ok: true, status: 200, json: async () => ({ extraction_mode: "no-provider" }) };
  };
  await flushSpool(TEST_CFG, { dir, fetchImpl });
  assert.equal(readSpoolEntry(dir, sid)?.backlog_receipt, undefined);
});

test("#17470 a refused upgrade after growth updates an earlier deferral", async () => {
  const dir = tmpSpool();
  const sid = "upgrade";
  writeSpoolEntry(dir, snapshot(sid));
  for (const body of [{ extraction_mode: "no-provider" },
                      { extraction_mode: "replayed", warnings: ["upgrade warning"] }]) {
    await flushSpool(TEST_CFG, { dir, fetchImpl: recordingServer(body).fetchImpl });
    const meta = readSpoolEntry(dir, sid)!;
    if (body.warnings) {
      assert.equal(meta.backlog_receipt?.extraction_mode, undefined);
      assert.equal(meta.backlog_receipt?.warning_keys?.["upgrade warning"], meta.capture_key);
    } else {
      assert.equal(meta.backlog_receipt?.extraction_mode, "no-provider");
    }
    writeSpoolEntry(dir, snapshot(sid, [...SPOOL_TURNS, { role: "user", content: "new" }]));
  }
});

test("#17470 a destination upgrade cannot inherit a prior or in-flight receipt", async () => {
  for (const inFlight of [false, true]) {
    const dir = tmpSpool();
    const sid = "destination-race";
    const original = { ...snapshot(sid), transcriptPath: join(dir, "session.jsonl") };
    writeSpoolEntry(dir, original);
    const upgrade = () => {
      const destination = { ...TEST_DEST, org_id: "team", graph_id: "new-graph" };
      assert.equal(writeSpoolEntry(dir, { ...original, destination }).written, true);
    };
    const fetchImpl = async () => {
      if (inFlight) upgrade();
      return { ok: true, status: 200, json: async () => ({ extraction_mode: "no-provider" }) };
    };
    await flushSpool(TEST_CFG, { dir, fetchImpl });
    if (!inFlight) {
      assert.ok(readSpoolEntry(dir, sid)?.backlog_receipt);
      upgrade();
    }
    const meta = readSpoolEntry(dir, sid)!;
    assert.equal(meta.destination?.graph_id, "new-graph");
    assert.equal(meta.backlog_receipt, undefined);
    assert.equal(meta.backlog_key, undefined);
    assert.notEqual(meta.filed_key, meta.capture_key);
  }
});

test("#17470 a confirmation read cannot settle a different snapshot", async () => {
  const dir = tmpSpool();
  const sid = "confirm-race";
  writeSpoolEntry(dir, snapshot(sid));
  const response = refusedThenDetail(() => {
    writeSpoolEntry(dir, snapshot(sid, [...SPOOL_TURNS, { role: "user", content: "next" }]));
    return servedDetail(sid, SPOOL_TURNS, { extracted: 3 });
  });
  await flushSpool(TEST_CFG, { dir, fetchImpl: response.fetchImpl });
  assert.equal(response.gets().length, 1);
  assert.equal(readSpoolEntry(dir, sid)?.turns_count, SPOOL_TURNS.length + 1);
  assert.equal(readSpoolEntry(dir, sid)?.backlog_receipt, undefined);
});

test("#17470 Pi counts and evicts the manual source with its filing", async () => {
  const dir = tmpSpool();
  const sid = "moved";
  writeSpoolEntry(dir, snapshot(sid));
  const before = spoolEntryBytes(dir, sid);
  const source = join(dir, "entries", `${entryKey(sid)}.pi-source.json`);
  writeFileSync(source, JSON.stringify({ transcript_path: join(dir, "moved.jsonl") }));
  assert.equal(spoolEntryBytes(dir, sid), before + statSync(source).size);
  const body = { extraction_mode: "no-provider" };
  await flushSpool(TEST_CFG, { dir, fetchImpl: recordingServer(body).fetchImpl });
  assert.deepEqual(readSpoolEntry(dir, sid)?.backlog_receipt, body);
  assert.ok(existsSync(source));
  pruneSpool(dir, null, { maxEntries: 1, maxTotalBytes: 1, maxEntryBytes: 1 << 20 });
  assert.equal(existsSync(source), false);
});

test("#14508: an unreadable marker directory blocks claim publication", () => {
  for (const afterLink of [false, true]) {
    const spool = tmpSpool();
    const quarantine = join(spool, "drain.claim.tmp-take-existing");
    const marker = join(spool, "drain.claim.tmp-unresolved-existing");
    if (!afterLink) writeFileSync(marker, quarantine);
    const list = fs.readdirSync;
    const listing = mock.method(fs, "readdirSync", (path, ...args) => {
      if (path === spool && existsSync(marker)) throw new Error("cannot enumerate spool");
      return Reflect.apply(list, fs, [path, ...args]);
    });
    syncBuiltinESMExports();
    try {
      assert.equal(acquireDrainClaim(spool, {
        leg: "pi",
        afterLink: afterLink ? () => writeFileSync(marker, quarantine) : undefined,
      }), undefined);
      assert.equal(existsSync(join(spool, "drain.claim")), false);
      // (The fixture quarantine path is only marker payload text here — the
      // injected readdir error fails both scans before a payload is read, and the
      // only cleanup is withdrawal of the contender's own record. The refusal
      // and withdrawal above are the discriminating assertions; a
      // preserved-bytes assertion would pass on the pre-fix path too — review P2.)
    } finally {
      listing.mock.restore();
      syncBuiltinESMExports();
    }
  }
});

test("#14508: an AGED moving marker owned by a LIVE process blocks contenders", () => {
  // A mover suspended between its moving-marker publication and the rename keeps
  // exclusion even when the marker's mtime is older than the sweeper bound —
  // otherwise B acquires, A resumes and renames B's LIVE claim away, C enters
  // during read-back, and the unguarded EEXIST restore arm deletes B's only copy.
  // MUTATION THAT REDS THIS: age-expire a moving marker without checking its
  // owner's liveness.
  const spool = tmpSpool();
  const path = join(spool, "drain.claim");
  const staleBytes = `${JSON.stringify({
    version: DRAIN_CLAIM_VERSION, token: "stale", leg: "python",
    pid: process.pid, host: "box-a", started_at: 0, expires_at: 1000,
  })}\n`;
  writeFileSync(path, staleBytes);
  const seen: unknown[] = [];
  let first = true;
  const result = takedownClaim(path, "taker", {
    rename: (src, dst) => {
      if (first && src === path) {
        first = false;
        const marker =
          `${path}.tmp-unresolved-moving-${dst.slice(path.length + ".tmp-".length)}`;
        assert.ok(existsSync(marker), "the moving marker precedes the rename");
        const old = new Date(Date.now() - 3_600_000);
        utimesSync(marker, old, old);
        seen.push(acquireDrainClaim(spool, { leg: "pi", nowMs: 2000 }));
      }
      renameSync(src, dst);
    },
    readRaw: (p) => {
      if (p.endsWith("-taker")) {
        seen.push(acquireDrainClaim(spool, { leg: "pi", nowMs: 2001 }));
      }
      throw new Error("read-back failed");
    },
  });
  assert.deepEqual(
    seen, [undefined, undefined],
    "a contender must not return a lease while a live mover's aged marker protects the move",
  );
  assert.equal(result, TAKEDOWN_RESTORED);
  assert.equal(readFileSync(path, "utf8"), staleBytes);
  assert.equal(readdirSync(spool).some((n) => n.includes(".tmp-unresolved-")), false);
  assert.equal(readdirSync(spool).some((n) => n.includes(".tmp-take-")), false);
});

test("#14508: the scratch sweeper spares a LIVE mover's marker and quarantine", () => {
  const spool = tmpSpool();
  const liveQ = join(spool, `drain.claim.tmp-take-${process.pid}-live`);
  const liveM = join(spool, `drain.claim.tmp-unresolved-moving-take-${process.pid}-live`);
  writeFileSync(liveQ, "live claim bytes");
  writeFileSync(liveM, `moving\n${liveQ}\n`);
  const old = new Date(Date.now() - 3_600_000);
  utimesSync(liveQ, old, old);
  utimesSync(liveM, old, old);
  // A spool WRITE runs the scratch sweeper.
  writeSpoolEntry(spool, snapshot("sweep-live-owner"));
  assert.equal(existsSync(liveQ), true, "a LIVE mover's quarantine is not scratch");
  assert.equal(existsSync(liveM), true, "a LIVE mover's marker is not scratch");
  // A dead owner's aged temps are collected on the same sweep.
  const deadPid = 999999999;
  const deadQ = join(spool, `drain.claim.tmp-take-${deadPid}-dead`);
  const deadM = join(spool, `drain.claim.tmp-unresolved-moving-take-${deadPid}-dead`);
  writeFileSync(deadQ, "dead claim bytes");
  writeFileSync(deadM, `moving\n${deadQ}\n`);
  utimesSync(deadQ, old, old);
  utimesSync(deadM, old, old);
  writeSpoolEntry(spool, snapshot("sweep-dead-owner"));
  assert.equal(existsSync(deadQ), false, "a dead owner's quarantine ages out");
  assert.equal(existsSync(deadM), false, "a dead owner's marker ages out");
});

test("#14508: an unreadable displaced live claim blocks a contender during read-back", () => {
  const spool = tmpSpool();
  const live = acquireDrainClaim(spool, { leg: "python", nowMs: 1000 });
  assert.ok(live);
  const path = join(spool, "drain.claim");
  const original = readFileSync(path, "utf8");
  const contenders: unknown[] = [];
  takedownClaim(path, "displaced", {
    readRaw: () => {
      contenders.push(acquireDrainClaim(spool, { leg: "pi", nowMs: 1001 }));
      throw new Error("read-back failed");
    },
  });
  assert.deepEqual(contenders, [undefined]);
  assert.equal(readFileSync(path, "utf8"), original);
});
