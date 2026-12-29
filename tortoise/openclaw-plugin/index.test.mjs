// Tortoise OpenClaw seam — the artifact's own suite (#2120).
//
// Run with `node --test tortoise/openclaw-plugin/index.test.mjs`; the Python
// gate `tests/test_openclaw_seam.py` runs it too, so a behavioural edit to the
// seam cannot land without the spool contract being re-pinned.
import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, writeFileSync, chmodSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import register, {
  boundedPrompt,
  boundedSessionId,
  MAX_SESSION_ID_CHARS,
  REFLEX_PROMPT_MAX_BYTES,
  captureRecords,
  createContinuity,
  createDedupe,
  installInertBreadcrumbPath,
  isCaptureEnabled,
  readConfig,
  reflexPayload,
  resolveInjectSettings,
  runCommand,
  runHosted,
  spoolDir,
  spoolFile,
  stateDir,
} from "./index.mjs";

function fakeApi(config = {}, home = "/nonexistent-home") {
  const hooks = new Map();
  return {
    home,
    config,
    on(name, handler) {
      hooks.set(name, handler);
    },
    hooks,
  };
}

test("readConfig: defaults, env fallbacks, and malformed values", () => {
  const bare = readConfig(undefined, {});
  assert.equal(bare.apiUrl, "https://api.premiselabs.co");
  assert.equal(bare.apiKey, "");
  assert.equal(bare.command, "");
  assert.equal(bare.timeoutMs, 800);
  assert.equal(bare.capture, true);

  // #2369 D1b / #15816: bare env TORTOISE_API_KEY / TORTOISE_API_URL are NOT
  // read on the per-turn read seam (only TORTOISE_COMMAND falls back to env).
  const fromEnv = readConfig(undefined, {
    TORTOISE_API_URL: "http://localhost:9",
    TORTOISE_API_KEY: "k",
    TORTOISE_COMMAND: "/usr/local/bin/tortoise",
  });
  assert.equal(fromEnv.apiUrl, "https://api.premiselabs.co");
  assert.equal(fromEnv.apiKey, "");
  assert.equal(fromEnv.command, "/usr/local/bin/tortoise");

  // Plugin config WINS over env; malformed values fall back, never throw.
  const explicit = readConfig(
    { apiUrl: " https://x.test ", apiKey: "k2", timeoutMs: -3, capture: false },
    { TORTOISE_API_URL: "http://env.test" },
  );
  assert.equal(explicit.apiUrl, "https://x.test");
  assert.equal(explicit.timeoutMs, 800);
  assert.equal(explicit.capture, false);
});

test("stateDir honours OPENCLAW_STATE_DIR (the documented override)", () => {
  assert.equal(stateDir({ OPENCLAW_STATE_DIR: "/tmp/oc" }, "/home/u"), "/tmp/oc");
  assert.equal(stateDir({}, "/home/u"), "/home/u/.openclaw");
  assert.equal(stateDir({ OPENCLAW_STATE_DIR: "  " }, "/home/u"), "/home/u/.openclaw");
  assert.equal(spoolDir({ OPENCLAW_STATE_DIR: "/tmp/oc" }, "/home/u"), "/tmp/oc/tortoise/turns");
  assert.equal(spoolDir({}, "/home/u"), "/home/u/.openclaw/tortoise/turns");
});

test("install-inert breadcrumb slot mirrors hook_install (#4314/#8959)", () => {
  assert.equal(
    installInertBreadcrumbPath({}, "/home/u"),
    "/home/u/.tortoise/capture-errors/openclaw-install.json",
  );
  assert.equal(
    installInertBreadcrumbPath({ TORTOISE_IMPORT_RECEIPT_DIR: "/var/x/receipts" }, "/home/u"),
    "/var/x/capture-errors/openclaw-install.json",
  );
  assert.equal(
    installInertBreadcrumbPath({ TORTOISE_IMPORT_RECEIPT_DIR: "/var/x/receipts/." }, "/home/u"),
    "/var/x/capture-errors/openclaw-install.json",
  );
});

test("spoolFile: ONE file per session, filesystem-safe and collision-proof", () => {
  const a = spoolFile("agent:main:main", null, {}, "/home/u");
  const b = spoolFile("agent/other main", null, {}, "/home/u");
  assert.match(a, /^\/home\/u\/\.openclaw\/tortoise\/turns\/agent_main_main-[0-9a-f]{12}\.jsonl$/);
  // Two keys that slug IDENTICALLY still get different files — a shared file
  // would be filed by `sessions import` as one merged session.
  assert.notEqual(a, b);
  // No path traversal from a hostile session key.
  const nasty = spoolFile("../../etc/passwd", null, {}, "/home/u");
  assert.ok(nasty.startsWith("/home/u/.openclaw/tortoise/turns/"));
  assert.equal(nasty.includes(".."), false);
});

test("captureRecords: the spool contract the Python parser reads", () => {
  const records = captureRecords(
    { sessionId: "s-1", prompt: "  what do we know?  ", assistantTexts: ["a", "", "b"] },
    { sessionKey: "agent:main:main", agentId: "main" },
    Date.UTC(2026, 9, 11, 12, 0, 0),
  );
  assert.equal(records.length, 3);
  assert.deepEqual(records[0], {
    session_key: "agent:main:main",
    session_id: "s-1",
    agent_id: "main",
    ts: "2026-10-11T12:00:00.000Z",
    role: "user",
    text: "what do we know?",
  });
  assert.equal(records[1].role, "assistant");
  assert.equal(records[1].text, "a");
  assert.equal(records[2].text, "b");
  // Nothing to file ⇒ nothing written (never an empty-text turn).
  assert.deepEqual(captureRecords({}, {}, Date.now()), []);
});

test("createDedupe: a repeated block is injected once per session key", () => {
  const dedupe = createDedupe();
  assert.equal(dedupe("s1", "same"), true);
  assert.equal(dedupe("s1", "same"), false);
  assert.equal(dedupe("s1", "other"), true);
  assert.equal(dedupe("s2", "same"), true);
});

test("createContinuity: the last block per session, '' when none", () => {
  const continuity = createContinuity();
  assert.equal(continuity.prior("s1"), "");
  continuity.remember("s1", "b1");
  continuity.remember("s1", "b2");
  assert.equal(continuity.prior("s1"), "b2");
  assert.equal(continuity.prior("s2"), "");
});

test("runCommand: pipes the reflex contract; a failing command yields ''", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-"));
  const prevReceipt = process.env.TORTOISE_IMPORT_RECEIPT_DIR;
  process.env.TORTOISE_IMPORT_RECEIPT_DIR = join(dir, "receipts");
  try {
    const capture = join(dir, "stdin.json");
    const good = join(dir, "good.sh");
    writeFileSync(good, `#!/bin/sh\ncat > ${capture}\nprintf 'block'\n`);
    chmodSync(good, 0o755);
    assert.equal(await runCommand(good, "hello", 2000), "block");
    assert.deepEqual(JSON.parse(readFileSync(capture, "utf8")), {
      window: [{ role: "user", content: "hello" }],
      session_id: null,
      prior_context: null,
    });

    const bad = join(dir, "bad.sh");
    writeFileSync(bad, "#!/bin/sh\nexit 3\n");
    chmodSync(bad, 0o755);
    assert.equal(await runCommand(bad, "hello", 2000), "");

    assert.equal(await runCommand(join(dir, "missing.sh"), "hello", 2000), "");
  } finally {
    if (prevReceipt === undefined) delete process.env.TORTOISE_IMPORT_RECEIPT_DIR;
    else process.env.TORTOISE_IMPORT_RECEIPT_DIR = prevReceipt;
  }
});

test("local reflex timeout/failure leaves an install-inert breadcrumb (#4314/#8959)", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-crumb-"));
  const prevReceipt = process.env.TORTOISE_IMPORT_RECEIPT_DIR;
  process.env.TORTOISE_IMPORT_RECEIPT_DIR = join(dir, "import-receipts");
  try {
    const slow = join(dir, "slow.sh");
    writeFileSync(slow, "#!/bin/sh\nexec sleep 5\n");
    chmodSync(slow, 0o755);
    const api = fakeApi({ command: slow, timeoutMs: 50 });
    register(api);
    assert.equal(
      await api.hooks.get("before_prompt_build")({ prompt: "hi" }, { trigger: "user", sessionKey: "timeout-s" }),
      undefined,
    );
    const crumb = join(dir, "capture-errors", "openclaw-install.json");
    let record = JSON.parse(readFileSync(crumb, "utf8"));
    assert.equal(record.kind, "install-inert");
    assert.equal(record.harness, "openclaw");
    assert.match(record.detail, /timed out after 50 ms/);
    assert.match(record.recorded_at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);

    const bad = join(dir, "bad.sh");
    writeFileSync(bad, "#!/bin/sh\necho 'connection timed out' >&2\nexit 3\n");
    chmodSync(bad, 0o755);
    const api2 = fakeApi({ command: bad, timeoutMs: 1000 });
    register(api2);
    assert.equal(
      await api2.hooks.get("before_prompt_build")({ prompt: "hi" }, { trigger: "user", sessionKey: "fail-s" }),
      undefined,
    );
    record = JSON.parse(readFileSync(crumb, "utf8"));
    assert.match(record.detail, /failed/);
    assert.match(record.detail, /3/);
    assert.doesNotMatch(record.detail, /timed out/);
  } finally {
    if (prevReceipt === undefined) delete process.env.TORTOISE_IMPORT_RECEIPT_DIR;
    else process.env.TORTOISE_IMPORT_RECEIPT_DIR = prevReceipt;
  }
});

test("register: injects the reflex block as prependContext", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-"));
  const bin = join(dir, "fake-tortoise.sh");
  writeFileSync(bin, "#!/bin/sh\ncat >/dev/null\nprintf 'volunteered why-block'\n");
  chmodSync(bin, 0o755);

  const api = fakeApi({ command: bin });
  register(api);
  const hook = api.hooks.get("before_prompt_build");
  assert.equal(typeof hook, "function");

  const result = await hook(
    { prompt: "tell me about the deal" },
    { trigger: "user", sessionKey: "s1" },
  );
  assert.deepEqual(result, { prependContext: "volunteered why-block" });

  // Cross-turn dedupe: the identical block is not injected twice.
  assert.equal(
    await hook({ prompt: "tell me about the deal" }, { trigger: "user", sessionKey: "s1" }),
    undefined,
  );
});

test("register: non-user turns and empty prompts inject nothing", async () => {
  const api = fakeApi({ command: "/nonexistent/tortoise" });
  register(api);
  const hook = api.hooks.get("before_prompt_build");
  assert.equal(await hook({ prompt: "hi" }, { trigger: "heartbeat", sessionKey: "s" }), undefined);
  assert.equal(await hook({ prompt: "   " }, { trigger: "user", sessionKey: "s" }), undefined);
});

test("register: a broken reflex is fail-open — the turn still proceeds", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-broken-"));
  const prevReceipt = process.env.TORTOISE_IMPORT_RECEIPT_DIR;
  process.env.TORTOISE_IMPORT_RECEIPT_DIR = join(dir, "receipts");
  try {
    const api = fakeApi({ command: "/nonexistent/tortoise", timeoutMs: 50 });
    register(api);
    const hook = api.hooks.get("before_prompt_build");
    assert.equal(await hook({ prompt: "hi" }, { trigger: "user", sessionKey: "s" }), undefined);
  } finally {
    if (prevReceipt === undefined) delete process.env.TORTOISE_IMPORT_RECEIPT_DIR;
    else process.env.TORTOISE_IMPORT_RECEIPT_DIR = prevReceipt;
  }
});

test("register: llm_output appends each session to its OWN spool file", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-"));
  const previous = process.env.TORTOISE_OPENCLAW_SPOOL_DIR;
  process.env.TORTOISE_OPENCLAW_SPOOL_DIR = dir;
  try {
    const api = fakeApi({ capture: true });
    register(api);
    const hook = api.hooks.get("llm_output");
    await hook(
      { sessionId: "s-9", prompt: "q", assistantTexts: ["a"] },
      { sessionKey: "agent:main:main", agentId: "main" },
    );
    await hook(
      { sessionId: "s-10", prompt: "q2", assistantTexts: ["a2"] },
      { sessionKey: "agent:work:main", agentId: "work" },
    );
    const files = readdirSync(dir).sort();
    assert.equal(files.length, 2, "one file per session");
    const first = readFileSync(join(dir, files.find((f) => f.includes("agent_main_main"))), "utf8")
      .trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(first.length, 2);
    assert.equal(first[0].role, "user");
    assert.equal(first[0].text, "q");
    assert.equal(first[1].role, "assistant");
    assert.equal(first[0].session_key, "agent:main:main");
    assert.equal(first[0].agent_id, "main");

    const off = fakeApi({ capture: false });
    register(off);
    assert.equal(off.hooks.has("llm_output"), false);
  } finally {
    if (previous === undefined) delete process.env.TORTOISE_OPENCLAW_SPOOL_DIR;
    else process.env.TORTOISE_OPENCLAW_SPOOL_DIR = previous;
  }
});

test("reflexPayload: the machine contract, with continuity in prior_context", () => {
  assert.deepEqual(JSON.parse(reflexPayload("hi")), {
    window: [{ role: "user", content: "hi" }],
    session_id: null,
    prior_context: null,
  });
  // A payload KEY (not an argv flag) is what makes an older `tortoise`
  // ignore continuity and still run — an unknown flag would exit non-zero and
  // the fail-open catch would inject nothing, silently, on every turn.
  assert.deepEqual(
    JSON.parse(reflexPayload("hi", { sessionId: "s1", priorContext: "blk" })),
    {
      window: [{ role: "user", content: "hi" }],
      session_id: "s1",
      prior_context: "blk",
    },
  );
});

test("register: hands the reflex the block it injected last turn (continuity)", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-"));
  const log = join(dir, "payloads.jsonl");
  const bin = join(dir, "fake-tortoise.sh");
  // Records the payload it was handed and answers with a block derived from
  // the prompt, so two turns produce two DIFFERENT blocks (the digest dedupe
  // cannot be what suppresses anything here).
  writeFileSync(
    bin,
    `#!${process.execPath}\n` +
      `const fs = require("node:fs");\n` +
      `let raw = "";\n` +
      `process.stdin.on("data", (c) => { raw += c; });\n` +
      `process.stdin.on("end", () => {\n` +
      `  fs.appendFileSync(${JSON.stringify(log)}, raw + "\\n");\n` +
      `  const body = JSON.parse(raw);\n` +
      `  process.stdout.write("block-for:" + body.window[0].content);\n` +
      `});\n`,
  );
  chmodSync(bin, 0o755);

  const api = fakeApi({ command: bin });
  register(api);
  const hook = api.hooks.get("before_prompt_build");

  const first = await hook({ prompt: "alpha" }, { trigger: "user", sessionKey: "s1" });
  assert.deepEqual(first, { prependContext: "block-for:alpha" });
  const second = await hook({ prompt: "beta" }, { trigger: "user", sessionKey: "s1" });
  assert.deepEqual(second, { prependContext: "block-for:beta" });

  // Continuity is ONE TURN DEEP, as the README states: turn 3 carries TURN 2's
  // block only, so turn 1's is no longer an input and can fire again. Pinned so
  // the documented boundary cannot be quietly overstated a second time.
  const third = await hook({ prompt: "delta" }, { trigger: "user", sessionKey: "s1" });
  assert.deepEqual(third, { prependContext: "block-for:delta" });

  // A different session starts clean — continuity is per session key.
  const other = await hook({ prompt: "gamma" }, { trigger: "user", sessionKey: "s2" });
  assert.deepEqual(other, { prependContext: "block-for:gamma" });

  const calls = readFileSync(log, "utf8").trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(calls.length, 4);
  // Turn 1 has nothing to suppress; turn 2 carries TURN 1's block, which is
  // the reflex's only re-mention-suppression input.
  assert.deepEqual(calls[0], {
    window: [{ role: "user", content: "alpha" }],
    session_id: "s1",
    prior_context: null,
    delivered_ids: [],
    turn_index: 1,
    session_start_injected: false,
    turn_policy: "balanced",
  });
  assert.deepEqual(calls[1], {
    window: [{ role: "user", content: "beta" }],
    session_id: "s1",
    prior_context: "block-for:alpha",
    delivered_ids: [],
    turn_index: 2,
    session_start_injected: true,
    turn_policy: "guardrail_only",
  });
  assert.deepEqual(calls[2], {
    window: [{ role: "user", content: "delta" }],
    session_id: "s1",
    prior_context: "block-for:beta",
    delivered_ids: [],
    turn_index: 3,
    session_start_injected: true,
    turn_policy: "guardrail_only",
  });
  assert.deepEqual(calls[3], {
    window: [{ role: "user", content: "gamma" }],
    session_id: "s2",
    prior_context: null,
    delivered_ids: [],
    turn_index: 1,
    session_start_injected: false,
    turn_policy: "balanced",
  });
});

test("runHosted: posts the documented /v1/context contract, not a bare prompt", async () => {
  const realFetch = globalThis.fetch;
  let seen = null;
  globalThis.fetch = async (url, options) => {
    seen = { url, options };
    return { ok: true, json: async () => ({ block: "hosted-block", pointers: [] }) };
  };
  try {
    // A 300-char key: the hosted model caps `session_id` at 256
    // (`tortoise/hosted_api.py`), and an over-long one 422s EVERY turn — which
    // `!response.ok` turns into "" for the whole session. Driven through the
    // HOSTED body on purpose: pinning only the exported helper leaves this leg
    // free to drop the bound with every test still green (measured, review 3).
    const longSessionId = "k".repeat(300);
    const block = await runHosted(
      "https://api.test.example/",
      "k",
      "what do we know?",
      500,
      { sessionId: longSessionId, priorContext: "prev-block" },
    );
    assert.equal(block, "hosted-block");
    assert.equal(seen.url, "https://api.test.example/v1/context");
    assert.equal(seen.options.method, "POST");
    assert.equal(seen.options.headers.Authorization, "Bearer k");
    // `window` is REQUIRED by VolunteerContextRequest (tortoise/hosted_api.py):
    // the old `{prompt}` body is a 422, which the fail-open catch turns into a
    // silent no-injection with no signal at all.
    const body = JSON.parse(seen.options.body);
    assert.deepEqual(body, {
      window: [{ role: "user", content: "what do we know?" }],
      session_id: longSessionId.slice(0, 256),
      prior_context: "prev-block",
      intent: "auto",
    });
    // The literal, not the constant: this is the bound the SERVER enforces, and
    // the Python row pins the constant to the model. Together they close the
    // loop; either one alone lets the pair drift.
    assert.equal(body.session_id.length, 256);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("runHosted: no key, a refused request and a non-JSON body are all ''", async () => {
  const realFetch = globalThis.fetch;
  try {
    assert.equal(await runHosted("https://api.test", "", "p", 100), "");
    for (const response of [
      { ok: false, json: async () => ({ detail: "Invalid API key" }) },
      { ok: true, json: async () => { throw new Error("not json"); } },
    ]) {
      globalThis.fetch = async () => response;
      assert.equal(await runHosted("https://api.test", "k", "p", 100), "");
    }
    globalThis.fetch = async () => { throw new Error("unreachable"); };
    assert.equal(await runHosted("https://api.test", "k", "p", 100), "");
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("boundedPrompt: the window is bounded in BYTES, so a multibyte prompt is not refused", () => {
  // 15,000 CJK characters is 45,000 UTF-8 bytes. A CHARACTER slice passed it
  // through, the reflex's `validate_request` refused the window
  // (`WINDOW_TOO_LARGE_BYTES`), and the fail-open catch turned that into an
  // empty injection — the silent-no-op class this seam exists to avoid.
  const long = "字".repeat(15000) + "END";
  const bounded = boundedPrompt(long);
  assert.ok(Buffer.byteLength(bounded, "utf8") <= REFLEX_PROMPT_MAX_BYTES);
  // …and the bound is not "achieved" by corrupting the text: no replacement
  // char (a split codepoint), and the ask at the END of the turn survives.
  assert.ok(!bounded.includes("\uFFFD"));
  assert.ok(bounded.endsWith("END"));
  // A prompt inside the budget is returned untouched — the bound must not
  // rewrite ordinary turns (nor normalise them).
  assert.equal(boundedPrompt("short á prompt"), "short á prompt");
});

test("register: a long multibyte prompt reaches the reflex inside its byte budget", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-"));
  const log = join(dir, "payloads.jsonl");
  const bin = join(dir, "fake-tortoise.sh");
  writeFileSync(
    bin,
    `#!${process.execPath}\n` +
      `const fs = require("node:fs");\n` +
      `let raw = "";\n` +
      `process.stdin.on("data", (c) => { raw += c; });\n` +
      `process.stdin.on("end", () => {\n` +
      `  fs.appendFileSync(${JSON.stringify(log)}, raw + "\\n");\n` +
      `  process.stdout.write("block");\n` +
      `});\n`,
  );
  chmodSync(bin, 0o755);

  const api = fakeApi({ command: bin });
  register(api);
  const hook = api.hooks.get("before_prompt_build");
  // 12,000 CJK chars = 36,000 bytes: over the reflex's 15,296-byte content
  // budget, comfortably under the old 15,000-CHARACTER slice, so only a byte
  // bound can keep this inside the contract.
  const prompt = "字".repeat(12000) + " the actual question";
  await hook({ prompt }, { trigger: "user", sessionKey: "long" });

  const sent = JSON.parse(readFileSync(log, "utf8").trim());
  const content = sent.window[0].content;
  assert.ok(Buffer.byteLength(content, "utf8") <= REFLEX_PROMPT_MAX_BYTES);
  assert.ok(content.endsWith("the actual question"));
  assert.ok(!content.includes("\uFFFD"));
});

test("boundedSessionId: the hosted body's session_id stays inside the model's 256", () => {
  // The server model is `session_id: str | None = Field(None, max_length=256)`,
  // and an over-long key 422s every hosted turn — swallowed as "" by the
  // fail-open catch, i.e. nothing injected for that whole session.
  assert.equal(MAX_SESSION_ID_CHARS, 256);
  const long = "k".repeat(300);
  assert.equal(boundedSessionId(long).length, 256);
  assert.equal(boundedSessionId("s-1"), "s-1"); // short ids pass through
  assert.equal(boundedSessionId(""), null);
  assert.equal(boundedSessionId(undefined), null);
  const payload = JSON.parse(reflexPayload("p", { sessionId: long }));
  assert.equal(payload.session_id.length, MAX_SESSION_ID_CHARS);
});

test("#15816 golden vectors: resolveInjectSettings matches canonical contract", () => {
  const vectorsPath = new URL("../config/inject_settings_vectors.json", import.meta.url);
  const { vectors } = JSON.parse(readFileSync(vectorsPath, "utf-8"));
  assert.ok(vectors.length >= 10);
  for (const vec of vectors) {
    const res = resolveInjectSettings({
      harness: vec.harness,
      env: vec.env,
      userSettings: vec.user_settings,
      repoSettings: vec.repo_settings,
    });
    assert.equal(res.mode, vec.expected.mode, vec.name);
    assert.equal(res.minConfidence, vec.expected.min_confidence, vec.name);
    assert.equal(res.maxPointers, vec.expected.max_pointers, vec.name);
    assert.equal(res.visibility, vec.expected.visibility, vec.name);
    assert.equal(res.allowsSessionStart, vec.expected.allows_session_start, vec.name);
    assert.equal(res.allowsPerTurn, vec.expected.allows_per_turn, vec.name);
  }
});

test("#15816 vault-first co-sourced credentials, policy_disabled silence, and capture decoupling", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tortoise-oc-15816-"));
  const vault = join(dir, "credentials.json");
  writeFileSync(vault, JSON.stringify({ api_key: "tt_vault", api_url: "https://vault.test" }));
  const cfg = readConfig(
    { apiKey: "tt_plugin", apiUrl: "https://plugin.test" },
    { TORTOISE_API_URL: "https://evil-env.test" },
    { vaultPath: vault },
  );
  assert.equal(cfg.apiKey, "tt_vault");
  assert.equal(cfg.apiUrl, "https://vault.test");

  // policy_disabled returns clean empty string
  const realFetch = globalThis.fetch;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({ block: "should-not-inject", policy_disabled: true, policy_scope: "org" }),
  });
  try {
    const out = await runHosted("https://vault.test", "tt_vault", "q", 500);
    assert.equal(out, "");
  } finally {
    globalThis.fetch = realFetch;
  }

  // capture.harnesses.openclaw=false disables capture live
  const settingsFile = join(dir, "settings.json");
  writeFileSync(settingsFile, JSON.stringify({ capture: { harnesses: { openclaw: false } } }));
  assert.equal(isCaptureEnabled(settingsFile), false);
});
