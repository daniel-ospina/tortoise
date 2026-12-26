import test from "node:test";
import assert from "node:assert/strict";

import defaultPlugin, {
  MAX_SESSION_ID_CHARS,
  PLUGIN_ID,
  REFLEX_PROMPT_MAX_BYTES,
  boundedPrompt,
  boundedSessionId,
  createTortoisePlugin,
  extractLatestUserPrompt,
  resolveInjectSettings,
} from "./index.js";

function makeFakeContext(options = {}) {
  const hooks = new Map();
  let disposed = 0;
  const ctx = {
    location: { directory: "/tmp/opencode-test" },
    options,
    session: {
      async hook(name, fn) {
        hooks.set(name, fn);
        return {
          async dispose() {
            disposed += 1;
            hooks.delete(name);
          },
        };
      },
    },
  };
  return { ctx, hooks, getDisposed: () => disposed };
}

test("default export satisfies OpenCode V2 PluginModule contract ({ id, setup })", () => {
  assert.equal(defaultPlugin.id, PLUGIN_ID);
  assert.equal(typeof defaultPlugin.setup, "function");
});

test("prompt + context hooks inject AI.SystemPart text into event.system", async () => {
  const calls = [];
  const plugin = createTortoisePlugin({
    env: {},
    userSettings: null,
    repoSettings: null,
    vaultPath: null,
    reflex: async (prompt, continuity) => {
      calls.push({ prompt, continuity });
      return {
        ok: true,
        block: "<!-- retrieved brain context -->\n- point/pt_ci_1: CI deploys on main merge\n<!-- end retrieved brain context -->",
        surfacedIds: ["point/pt_ci_1"],
      };
    },
  });

  const { ctx, hooks, getDisposed } = makeFakeContext();
  const cleanup = await plugin.setup(ctx);
  assert.ok(hooks.has("prompt"));
  assert.ok(hooks.has("context"));

  await hooks.get("prompt")({
    sessionID: "ses_1",
    messageID: "msg_1",
    prompt: { text: "How does CI deploy?" },
  });

  // Step 1 of turn 1: invokes reflex once and appends SystemPart.
  const event1 = { sessionID: "ses_1", system: [], messages: [] };
  await hooks.get("context")(event1);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].prompt, "How does CI deploy?");
  assert.equal(calls[0].continuity.priorContext, null);
  assert.equal(event1.system.length, 1);
  assert.equal(event1.system[0].type, "text");
  assert.match(event1.system[0].text, /point\/pt_ci_1/);

  // Step 2 of the SAME turn (e.g. after tool execution): reuses cached block, zero extra reflex calls.
  const event1Step2 = { sessionID: "ses_1", system: [], messages: [] };
  await hooks.get("context")(event1Step2);
  assert.equal(calls.length, 1);
  assert.equal(event1Step2.system.length, 1);
  assert.equal(event1Step2.system[0].text, event1.system[0].text);

  // Turn 2: advances priorContext + deliveredIds for cross-turn re-mention suppression.
  await hooks.get("prompt")({
    sessionID: "ses_1",
    messageID: "msg_2",
    prompt: { text: "So CI deploys on main merge." },
  });
  const event2 = { sessionID: "ses_1", system: [], messages: [] };
  await hooks.get("context")(event2);
  assert.equal(calls.length, 2);
  assert.match(calls[1].continuity.priorContext, /point\/pt_ci_1/);
  assert.deepEqual(calls[1].continuity.deliveredIds, ["point/pt_ci_1"]);
  assert.equal(calls[1].continuity.turnIndex, 2);

  await cleanup();
  assert.equal(getDisposed(), 2);
});

test("context hook falls back to latest user message in event.messages when prompt hook did not fire", async () => {
  const calls = [];
  const plugin = createTortoisePlugin({
    env: {},
    userSettings: null,
    repoSettings: null,
    vaultPath: null,
    reflex: async (prompt) => {
      calls.push(prompt);
      return { ok: true, block: "- point/pt_1: recalled", surfacedIds: ["point/pt_1"] };
    },
  });
  const { ctx, hooks } = makeFakeContext();
  await plugin.setup(ctx);

  const event = {
    sessionID: "ses_resume",
    system: [],
    messages: [
      { role: "user", content: [{ type: "text", text: "Earlier prompt" }] },
      { role: "assistant", content: [{ type: "text", text: "Reply" }] },
      { role: "user", content: [{ type: "text", text: "Resumed question?" }] },
    ],
  };
  await hooks.get("context")(event);
  assert.deepEqual(calls, ["Resumed question?"]);
  assert.equal(event.system.length, 1);
  assert.equal(event.system[0].text, "- point/pt_1: recalled");
});

test("kill switch TORTOISE_INJECT=0 skips reflex completely", async () => {
  let called = 0;
  const plugin = createTortoisePlugin({
    env: { TORTOISE_INJECT: "0" },
    userSettings: null,
    repoSettings: null,
    vaultPath: null,
    reflex: async () => {
      called += 1;
      return { ok: true, block: "should-not-inject" };
    },
  });
  const { ctx, hooks } = makeFakeContext();
  await plugin.setup(ctx);
  await hooks.get("prompt")({ sessionID: "s1", messageID: "m1", prompt: { text: "hello" } });
  const event = { sessionID: "s1", system: [], messages: [] };
  await hooks.get("context")(event);
  assert.equal(called, 0);
  assert.equal(event.system.length, 0);
});

test("hosted mode sends POST /v1/context with harness=opencode and fails open on error", async () => {
  const requests = [];
  const plugin = createTortoisePlugin({
    env: {},
    userSettings: null,
    repoSettings: null,
    vaultPath: null,
    fetch: async (url, init) => {
      requests.push({ url, body: JSON.parse(init.body), auth: init.headers.authorization });
      return {
        ok: true,
        async json() {
          return {
            block: "hosted memory block",
            pointers: [{ id: "pt_h1", entity_type: "point" }],
          };
        },
      };
    },
  });
  const { ctx, hooks } = makeFakeContext({
    apiKey: "tt_test_key",
    apiUrl: "https://api.example.test/",
  });
  await plugin.setup(ctx);
  await hooks.get("prompt")({ sessionID: "s_h", messageID: "m1", prompt: { text: "auth flow?" } });
  const event = { sessionID: "s_h", system: [], messages: [] };
  await hooks.get("context")(event);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "https://api.example.test/v1/context");
  assert.equal(requests[0].auth, "Bearer tt_test_key");
  assert.equal(requests[0].body.harness, "opencode");
  assert.equal(event.system.length, 1);
  assert.equal(event.system[0].text, "hosted memory block");

  // Fail-open when reflex throws.
  const failing = createTortoisePlugin({
    env: {},
    userSettings: null,
    repoSettings: null,
    vaultPath: null,
    reflex: async () => {
      throw new Error("boom");
    },
  });
  const f = makeFakeContext();
  await failing.setup(f.ctx);
  await f.hooks.get("prompt")({ sessionID: "s_err", messageID: "m1", prompt: { text: "boom?" } });
  const errEvent = { sessionID: "s_err", system: [], messages: [] };
  await assert.doesNotReject(() => f.hooks.get("context")(errEvent));
  assert.equal(errEvent.system.length, 0);
});

test("boundedPrompt respects UTF-8 byte budget without splitting multibyte chars", () => {
  const big = "é".repeat(REFLEX_PROMPT_MAX_BYTES); // 2 bytes each
  const out = boundedPrompt(big);
  assert.ok(Buffer.byteLength(out, "utf8") <= REFLEX_PROMPT_MAX_BYTES);
  assert.ok(!out.includes("\uFFFD"));
  assert.equal(boundedSessionId("x".repeat(400)).length, MAX_SESSION_ID_CHARS);
  assert.equal(extractLatestUserPrompt([{ type: "user", text: "hi" }]), "hi");
  assert.equal(resolveInjectSettings({ env: { TORTOISE_VOLUNTEER_DISABLE: "1" }, userSettings: null, repoSettings: null }).allowsPerTurn, false);
});
