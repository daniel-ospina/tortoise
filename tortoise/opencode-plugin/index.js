// tortoise-hook-version: 1
// tortoise-opencode-plugin
// Tortoise volunteering-memory seam for OpenCode V2 (epic #2080, issue #2124).
//
// Primary-source contract (verified against anomalyco/opencode@v2.6.7):
//   - Discovery: `.opencode/plugins/tortoise/index.js` (PluginSourceDirectory.discover)
//   - Entrypoint: default export `{ id: "tortoise", async setup(ctx) }`
//     (`packages/plugin/src/promise/plugin.ts::define` returns the object verbatim;
//     `packages/core/src/plugin/module.ts::Module` accepts `{ id, setup }`)
//   - Per-turn prompt hook: `ctx.session.hook("prompt", (event) => ...)`
//     (`SessionPrompt`: `{ sessionID, messageID, prompt: { text, ... } }`)
//   - Per-request context hook: `ctx.session.hook("context", async (event) => ...)`
//     (`SessionContext`: `{ sessionID, model, agent, system: SystemPart[], messages }`;
//     `SystemPart` = `{ type: "text", text: string }` per `packages/ai/src/schema/messages.ts`)
//   - Ingestion: `tortoise sessions import --harness opencode <opencode.db>`
//     (reads `$XDG_DATA_HOME/opencode/opencode.db` read-only via private WAL snapshot).
//
// Fail-open: a reflex failure must NEVER break the agent turn. Every hook catches
// and returns cleanly without throwing into OpenCode.

import { execFile, execFileSync } from "node:child_process";
import {
  closeSync,
  constants as fsConstants,
  existsSync,
  fstatSync,
  openSync,
  readSync,
  realpathSync,
  statSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

export const PLUGIN_ID = "tortoise";
export const DEFAULT_TIMEOUT_MS = 2500;
export const DEFAULT_API_URL = "https://api.premiselabs.co";

// Mirrored from tortoise/volunteer.py (MAX_WINDOW_BYTES = 15 KiB, PER_TURN_OVERHEAD_BYTES = 64).
export const REFLEX_MAX_WINDOW_BYTES = 15 * 1024;
export const REFLEX_PER_TURN_OVERHEAD_BYTES = 64;
export const REFLEX_PROMPT_MAX_BYTES =
  REFLEX_MAX_WINDOW_BYTES - REFLEX_PER_TURN_OVERHEAD_BYTES;
export const MAX_SESSION_ID_CHARS = 256;

const MAX_TRACKED_SESSIONS = 256;
const MAX_REPO_SETTINGS_BYTES = 65536;
const MAX_DELIVERED_IDS = 500;
const ENTITY_REF_RE = /^(?:(?:point|object|event|subject)\/)?[A-Za-z0-9_.:-]{4,128}$/;
const TYPED_REF_RE = /\b(point|object|event|subject)\/([A-Za-z0-9_.:-]{3,127}[A-Za-z0-9_-])/g;

const TRUTHY_ENV = new Set(["1", "true", "yes", "on"]);
const FALSY_ENV = new Set(["0", "false", "no", "off"]);
const MODE_BITS = { off: 0, "session-start": 1, "per-turn": 2, both: 3 };
const BITS_TO_MODE = { 0: "off", 1: "session-start", 2: "per-turn", 3: "both" };
const SENSITIVITY_PRESETS = {
  quiet: { minConfidence: 0.85, maxPointers: 1 },
  balanced: { minConfidence: 0.7, maxPointers: 3 },
};
const ALLOWED_REPO_INJECT_KEYS = new Set([
  "mode",
  "sensitivity",
  "min_confidence",
  "max_pointers",
]);

function stripTrailingSlashes(s) {
  let end = s.length;
  while (end > 0 && s.charCodeAt(end - 1) === 47) end--;
  return s.slice(0, end);
}

function positiveInt(value, fallback) {
  return Number.isInteger(value) && value > 0 ? value : fallback;
}

export function boundedSessionId(sessionId) {
  if (!sessionId) return null;
  const cleaned = String(sessionId).replace(/[\r\n\x00]/g, "").trim();
  return cleaned ? cleaned.slice(0, MAX_SESSION_ID_CHARS) : null;
}

/** Bound a prompt to the reflex's UTF-8 byte budget, keeping the tail without splitting codepoints. */
export function boundedPrompt(text) {
  const encoded = Buffer.from(String(text ?? ""), "utf8");
  if (encoded.length <= REFLEX_PROMPT_MAX_BYTES) return encoded.toString("utf8");
  let start = encoded.length - REFLEX_PROMPT_MAX_BYTES;
  while (start < encoded.length && (encoded[start] & 0xc0) === 0x80) start += 1;
  return encoded.subarray(start).toString("utf8");
}

function readJsonFileSafe(filePath, maxBytes) {
  let fd = null;
  try {
    fd = openSync(filePath, fsConstants.O_RDONLY | (fsConstants.O_NONBLOCK ?? 0));
    const st = fstatSync(fd);
    if (!st.isFile()) return null;
    if (maxBytes !== undefined && st.size > maxBytes) return null;
    const chunks = [];
    let total = 0;
    const buf = Buffer.allocUnsafe(8192);
    while (true) {
      const n = readSync(fd, buf, 0, buf.length, null);
      if (n <= 0) break;
      total += n;
      if (maxBytes !== undefined && total > maxBytes) return null;
      chunks.push(Buffer.from(buf.subarray(0, n)));
    }
    const parsed = JSON.parse(Buffer.concat(chunks).toString("utf-8"));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  } finally {
    if (fd !== null) {
      try {
        closeSync(fd);
      } catch {}
    }
  }
}

const settingsMtimeCache = new Map();
function readCachedJson(filePath, maxBytes) {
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

function findGitRoot(startDir) {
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

function isWithinBoundary(target, boundary) {
  const rel = relative(boundary, target);
  if (rel === "") return true;
  return rel !== ".." && !rel.startsWith(".." + sep) && !isAbsolute(rel);
}

export function findRepoSettingsPath(cwd) {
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

function isVaultGitTracked(vaultPath) {
  const dir = dirname(resolve(vaultPath));
  const name = vaultPath.split(/[\\/]/).pop() || "";
  const scrubbedEnv = {};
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
  } catch (err) {
    if (err?.status === 1) return false;
    return findGitRoot(dir) !== null;
  }
}

export function resolveInjectSettings(opts = {}) {
  const env = opts.env ?? process.env;
  const normHarness = String(opts.harness ?? "opencode").trim().toLowerCase();
  const state = {
    mode: "both",
    minConfidence: 0.7,
    maxPointers: 3,
    visibility: "silent",
  };
  const applyLayer = (layer) => {
    if (typeof layer.mode === "string" && layer.mode in MODE_BITS) state.mode = layer.mode;
    if (typeof layer.sensitivity === "string" && layer.sensitivity in SENSITIVITY_PRESETS) {
      state.minConfidence = SENSITIVITY_PRESETS[layer.sensitivity].minConfidence;
      state.maxPointers = SENSITIVITY_PRESETS[layer.sensitivity].maxPointers;
    }
    if (
      typeof layer.min_confidence === "number" &&
      Number.isFinite(layer.min_confidence) &&
      layer.min_confidence >= 0 &&
      layer.min_confidence <= 1
    ) {
      state.minConfidence = layer.min_confidence;
    }
    if (
      typeof layer.max_pointers === "number" &&
      Number.isInteger(layer.max_pointers) &&
      layer.max_pointers >= 1 &&
      layer.max_pointers <= 5
    ) {
      state.maxPointers = layer.max_pointers;
    }
    if (layer.visibility === "silent" || layer.visibility === "marker") {
      state.visibility = layer.visibility;
    }
  };

  let userDoc = null;
  if (opts.userSettings !== undefined) {
    userDoc = opts.userSettings;
  } else {
    const sp =
      opts.settingsPath !== undefined
        ? opts.settingsPath
        : process.env?.NODE_TEST_CONTEXT
          ? null
          : join(homedir(), ".tortoise", "settings.json");
    if (sp) userDoc = readCachedJson(sp);
  }
  if (userDoc && typeof userDoc.inject === "object" && userDoc.inject && !Array.isArray(userDoc.inject)) {
    applyLayer(userDoc.inject);
    const hObj = userDoc.inject.harnesses?.[normHarness];
    if (hObj && typeof hObj === "object" && !Array.isArray(hObj)) applyLayer(hObj);
  }

  let repoDoc = null;
  if (opts.repoSettings !== undefined) {
    repoDoc = opts.repoSettings;
  } else {
    const rp =
      opts.repoSettingsPath !== undefined ? opts.repoSettingsPath : findRepoSettingsPath(opts.cwd);
    if (rp) repoDoc = readCachedJson(rp, MAX_REPO_SETTINGS_BYTES);
  }
  if (repoDoc && typeof repoDoc.inject === "object" && repoDoc.inject && !Array.isArray(repoDoc.inject)) {
    const inject = {};
    for (const [k, v] of Object.entries(repoDoc.inject)) {
      if (ALLOWED_REPO_INJECT_KEYS.has(k)) inject[k] = v;
    }
    if (typeof inject.mode === "string" && inject.mode in MODE_BITS) {
      state.mode = BITS_TO_MODE[MODE_BITS[state.mode] & MODE_BITS[inject.mode]];
    }
    let repoMc = null;
    let repoMp = null;
    if (typeof inject.sensitivity === "string" && inject.sensitivity in SENSITIVITY_PRESETS) {
      repoMc = SENSITIVITY_PRESETS[inject.sensitivity].minConfidence;
      repoMp = SENSITIVITY_PRESETS[inject.sensitivity].maxPointers;
    }
    if (
      typeof inject.min_confidence === "number" &&
      Number.isFinite(inject.min_confidence) &&
      inject.min_confidence >= 0 &&
      inject.min_confidence <= 1
    ) {
      repoMc = repoMc === null ? inject.min_confidence : Math.max(repoMc, inject.min_confidence);
    }
    if (
      typeof inject.max_pointers === "number" &&
      Number.isInteger(inject.max_pointers) &&
      inject.max_pointers >= 1 &&
      inject.max_pointers <= 5
    ) {
      repoMp = repoMp === null ? inject.max_pointers : Math.min(repoMp, inject.max_pointers);
    }
    if (repoMc !== null && repoMc > state.minConfidence) state.minConfidence = repoMc;
    if (repoMp !== null && repoMp < state.maxPointers) state.maxPointers = repoMp;
  }

  const rawInject = env?.TORTOISE_INJECT;
  if (rawInject !== undefined && FALSY_ENV.has(String(rawInject).trim().toLowerCase())) {
    state.mode = "off";
  } else if (TRUTHY_ENV.has(String(env?.TORTOISE_VOLUNTEER_DISABLE ?? "").trim().toLowerCase())) {
    state.mode = "off";
  }
  const bits = MODE_BITS[state.mode] ?? 0;
  return {
    mode: state.mode,
    minConfidence: state.minConfidence,
    maxPointers: state.maxPointers,
    visibility: state.visibility,
    allowsSessionStart: Boolean(bits & 1),
    allowsPerTurn: Boolean(bits & 2),
  };
}

/** Vault-first config (~/.tortoise/credentials.json, git-tracked refused), then plugin options. */
export function readConfig(options, env = process.env, opts = {}) {
  const raw = options && typeof options === "object" ? options : {};
  const effectiveVault =
    opts.vaultPath !== undefined
      ? opts.vaultPath
      : process.env?.NODE_TEST_CONTEXT
        ? null
        : join(homedir(), ".tortoise", "credentials.json");
  let apiKey = "";
  let apiUrl = DEFAULT_API_URL;
  if (effectiveVault && existsSync(effectiveVault) && !isVaultGitTracked(effectiveVault)) {
    const vault = readJsonFileSafe(effectiveVault);
    const vKey = typeof vault?.api_key === "string" ? vault.api_key.trim() : "";
    if (vKey) {
      apiKey = vKey;
      const vUrl = typeof vault?.api_url === "string" ? vault.api_url.trim() : "";
      apiUrl = vUrl || DEFAULT_API_URL;
    }
  }
  if (!apiKey) {
    apiKey = typeof raw.apiKey === "string" && raw.apiKey.trim() ? raw.apiKey.trim() : "";
    apiUrl =
      typeof raw.apiUrl === "string" && raw.apiUrl.trim() ? raw.apiUrl.trim() : DEFAULT_API_URL;
  }
  return {
    apiUrl: stripTrailingSlashes(apiUrl),
    apiKey,
    command:
      typeof raw.command === "string" && raw.command.trim()
        ? raw.command.trim()
        : env?.TORTOISE_COMMAND || "",
    timeoutMs: positiveInt(raw.timeoutMs, DEFAULT_TIMEOUT_MS),
  };
}

function validEntityRef(ref) {
  if (typeof ref !== "string") return "";
  const s = ref.trim();
  return s.length > 0 && s.length <= 128 && ENTITY_REF_RE.test(s) ? s : "";
}

function extractTypedRefs(text) {
  if (typeof text !== "string" || !text) return [];
  const out = [];
  const seen = new Set();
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

function refsFromResponseBody(body, block) {
  const out = [];
  const seen = new Set();
  const push = (raw) => {
    const ref = validEntityRef(raw);
    if (ref && !seen.has(ref)) {
      seen.add(ref);
      out.push(ref);
    }
  };
  if (Array.isArray(body?.pointers)) {
    for (const p of body.pointers) {
      if (p && typeof p === "object" && typeof p.id === "string" && p.id.trim()) {
        const et = ["point", "object", "event", "subject"].includes(p.entity_type)
          ? p.entity_type
          : "point";
        push(`${et}/${p.id.trim()}`);
      }
    }
  }
  if (Array.isArray(body?.surfaced_ids)) {
    for (const sid of body.surfaced_ids) push(sid);
  }
  if (out.length === 0 && typeof block === "string" && block) {
    for (const ref of extractTypedRefs(block)) push(ref);
  }
  return out.slice(-MAX_DELIVERED_IDS);
}

export function reflexPayload(prompt, { sessionId, priorContext, deliveredIds, turnIndex } = {}) {
  const payload = {
    window: [{ role: "user", content: prompt }],
    session_id: boundedSessionId(sessionId),
    prior_context: priorContext ? String(priorContext) : null,
  };
  if (Array.isArray(deliveredIds) && deliveredIds.length > 0) {
    payload.delivered_ids = deliveredIds
      .map((id) => validEntityRef(id))
      .filter(Boolean)
      .slice(-MAX_DELIVERED_IDS);
  }
  if (typeof turnIndex === "number" && Number.isInteger(turnIndex) && turnIndex >= 1 && turnIndex <= 10000) {
    payload.turn_index = turnIndex;
  }
  return JSON.stringify(payload);
}

function parseCommandOutput(stdout) {
  const raw = String(stdout ?? "");
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, block: "", surfacedIds: [] };
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      if (parsed.policy_disabled === true || parsed.status === "error") {
        return { ok: parsed.status !== "error", block: "", surfacedIds: [] };
      }
      const block = typeof parsed.block === "string" ? parsed.block : "";
      return {
        ok: true,
        block,
        surfacedIds: refsFromResponseBody(parsed, block),
      };
    }
  } catch {
    // Plain-text fallback for older CLIs / stubs.
  }
  return { ok: true, block: raw, surfacedIds: extractTypedRefs(raw) };
}

export function runCommandDetailed(command, prompt, timeoutMs, continuity = {}, execFn = execFile) {
  return new Promise((resolvePromise) => {
    try {
      const child = execFn(
        command,
        ["volunteer", "--auto", "--harness", "opencode", "--json"],
        { timeout: timeoutMs, maxBuffer: 1 << 20 },
        (error, stdout) => {
          if (error) {
            resolvePromise({ ok: false, block: "", surfacedIds: [] });
            return;
          }
          resolvePromise(parseCommandOutput(stdout));
        },
      );
      if (!child?.stdin) {
        resolvePromise({ ok: false, block: "", surfacedIds: [] });
        return;
      }
      child.stdin.on("error", () => {});
      child.stdin.end(reflexPayload(prompt, continuity));
    } catch {
      resolvePromise({ ok: false, block: "", surfacedIds: [] });
    }
  });
}

export async function callHostedReflex(
  config,
  prompt,
  settings,
  continuity = {},
  fetchFn = globalThis.fetch,
) {
  if (!config.apiKey || typeof fetchFn !== "function") {
    return { ok: false, block: "", surfacedIds: [] };
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), config.timeoutMs);
  try {
    const body = {
      window: [{ role: "user", content: prompt }],
      session_id: boundedSessionId(continuity.sessionId),
      prior_context: continuity.priorContext ? String(continuity.priorContext) : null,
      harness: "opencode",
      min_confidence: settings.minConfidence,
      max_pointers: settings.maxPointers,
    };
    if (Array.isArray(continuity.deliveredIds) && continuity.deliveredIds.length > 0) {
      body.delivered_ids = continuity.deliveredIds
        .map((id) => validEntityRef(id))
        .filter(Boolean)
        .slice(-MAX_DELIVERED_IDS);
    }
    if (
      typeof continuity.turnIndex === "number" &&
      Number.isInteger(continuity.turnIndex) &&
      continuity.turnIndex >= 1
    ) {
      body.turn_index = continuity.turnIndex;
    }
    const resp = await fetchFn(`${config.apiUrl}/v1/context`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${config.apiKey}`,
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (!resp.ok) return { ok: false, block: "", surfacedIds: [] };
    const parsed = await resp.json();
    if (!parsed || typeof parsed !== "object") {
      return { ok: false, block: "", surfacedIds: [] };
    }
    const block = typeof parsed.block === "string" ? parsed.block : "";
    return {
      ok: true,
      block,
      surfacedIds: refsFromResponseBody(parsed, block),
    };
  } catch {
    return { ok: false, block: "", surfacedIds: [] };
  } finally {
    clearTimeout(timer);
  }
}

/** Extract the latest user utterance from OpenCode's `event.messages` array as fallback. */
export function extractLatestUserPrompt(messages) {
  if (!Array.isArray(messages)) return "";
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (!msg || typeof msg !== "object") continue;
    if (msg.role !== "user" && msg.type !== "user") continue;
    if (typeof msg.text === "string" && msg.text.trim()) return msg.text;
    if (typeof msg.content === "string" && msg.content.trim()) return msg.content;
    if (Array.isArray(msg.content)) {
      const pieces = [];
      for (const part of msg.content) {
        if (typeof part === "string") {
          pieces.push(part);
        } else if (part && typeof part === "object" && part.type === "text" && typeof part.text === "string") {
          pieces.push(part.text);
        }
      }
      const joined = pieces.join("\n").trim();
      if (joined) return joined;
    }
  }
  return "";
}

function getOrCreateSessionState(sessions, key) {
  let st = sessions.get(key);
  if (st) {
    // Refresh LRU order.
    sessions.delete(key);
    sessions.set(key, st);
    return st;
  }
  if (sessions.size >= MAX_TRACKED_SESSIONS) {
    const oldest = sessions.keys().next().value;
    if (oldest !== undefined) sessions.delete(oldest);
  }
  st = {
    turnIndex: 0,
    currentKey: "",
    currentPrompt: "",
    currentFetched: false,
    currentBlock: "",
    priorContext: "",
    deliveredIds: [],
  };
  sessions.set(key, st);
  return st;
}

/**
 * Create the OpenCode V2 plugin definition.
 *
 * Exported as a factory for dependency-injected tests as well as the default
 * `{ id: "tortoise", setup(ctx) }` export OpenCode V2 auto-discovers.
 */
export function createTortoisePlugin(deps = {}) {
  const env = deps.env ?? process.env;
  const fetchFn = deps.fetch ?? globalThis.fetch;
  const execFn = deps.execFile ?? execFile;

  return {
    id: PLUGIN_ID,
    async setup(ctx) {
      const sessions = new Map();
      const config = readConfig(ctx?.options, env, { vaultPath: deps.vaultPath });
      const cwd = deps.cwd ?? ctx?.location?.directory ?? process.cwd();

      const resolveSettings = () =>
        resolveInjectSettings({
          env,
          harness: "opencode",
          cwd,
          settingsPath: deps.settingsPath,
          repoSettingsPath: deps.repoSettingsPath,
          userSettings: deps.userSettings,
          repoSettings: deps.repoSettings,
        });

      const invokeReflex = async (prompt, settings, continuity) => {
        if (deps.reflex) {
          const out = await deps.reflex(prompt, continuity, settings);
          if (typeof out === "string") {
            return { ok: true, block: out, surfacedIds: extractTypedRefs(out) };
          }
          if (out && typeof out === "object") {
            const block = typeof out.block === "string" ? out.block : "";
            return {
              ok: out.ok !== false,
              block,
              surfacedIds: Array.isArray(out.surfacedIds)
                ? out.surfacedIds
                : refsFromResponseBody(out, block),
            };
          }
          return { ok: false, block: "", surfacedIds: [] };
        }
        if (config.apiKey) {
          return callHostedReflex(config, prompt, settings, continuity, fetchFn);
        }
        const cmd = config.command || "tortoise";
        return runCommandDetailed(cmd, prompt, config.timeoutMs, continuity, execFn);
      };

      const registrations = [];

      if (typeof ctx?.session?.hook === "function") {
        // 1. Prompt hook: record the user's prompt & advance cross-turn continuity.
        const promptReg = await ctx.session.hook("prompt", (event) => {
          try {
            const sid = boundedSessionId(event?.sessionID) || "default";
            const text = typeof event?.prompt?.text === "string" ? event.prompt.text : "";
            if (!text.trim()) return;
            const st = getOrCreateSessionState(sessions, sid);
            if (st.currentBlock) {
              st.priorContext = st.currentBlock;
            }
            st.turnIndex += 1;
            st.currentKey = String(event?.messageID || `turn:${st.turnIndex}:${text.slice(0, 64)}`);
            st.currentPrompt = text;
            st.currentFetched = false;
            st.currentBlock = "";
          } catch {
            // Fail-open.
          }
        });
        if (promptReg && typeof promptReg.dispose === "function") {
          registrations.push(promptReg);
        }

        // 2. Context hook: inject recalled memory into `event.system` as a SystemPart.
        const contextReg = await ctx.session.hook("context", async (event) => {
          try {
            if (!event || !Array.isArray(event.system)) return;
            const settings = resolveSettings();
            if (!settings.allowsPerTurn) return;

            const sid = boundedSessionId(event.sessionID) || "default";
            const st = getOrCreateSessionState(sessions, sid);

            // If `prompt` didn't fire (e.g. resumed session or programmatic prompt),
            // derive the latest user prompt from `event.messages`.
            let promptText = st.currentPrompt;
            if (!promptText) {
              const fallback = extractLatestUserPrompt(event.messages);
              if (!fallback) return;
              const fallbackKey = `msg:${fallback.slice(0, 96)}`;
              if (st.currentKey !== fallbackKey) {
                if (st.currentBlock) st.priorContext = st.currentBlock;
                st.turnIndex += 1;
                st.currentKey = fallbackKey;
                st.currentFetched = false;
                st.currentBlock = "";
              }
              promptText = fallback;
            }

            // Within a multi-step tool loop for the SAME user turn, reuse the
            // already-recalled block without making redundant reflex calls.
            if (!st.currentFetched) {
              st.currentFetched = true;
              const bounded = boundedPrompt(promptText);
              if (!bounded.trim()) return;
              const res = await invokeReflex(bounded, settings, {
                sessionId: sid,
                priorContext: st.priorContext || null,
                deliveredIds: st.deliveredIds,
                turnIndex: st.turnIndex || 1,
              });
              const block = typeof res?.block === "string" ? res.block.trim() : "";
              st.currentBlock = block;
              if (Array.isArray(res?.surfacedIds) && res.surfacedIds.length > 0) {
                const seen = new Set(st.deliveredIds);
                for (const id of res.surfacedIds) {
                  const ref = validEntityRef(id);
                  if (ref && !seen.has(ref)) {
                    seen.add(ref);
                    st.deliveredIds.push(ref);
                  }
                }
                if (st.deliveredIds.length > MAX_DELIVERED_IDS) {
                  st.deliveredIds = st.deliveredIds.slice(-MAX_DELIVERED_IDS);
                }
              }
            }

            if (st.currentBlock) {
              event.system.push({ type: "text", text: st.currentBlock });
            }
          } catch {
            // Fail-open: never break the agent turn.
          }
        });
        if (contextReg && typeof contextReg.dispose === "function") {
          registrations.push(contextReg);
        }
      }

      return async () => {
        sessions.clear();
        for (const reg of registrations) {
          try {
            await reg.dispose();
          } catch {}
        }
      };
    },
  };
}

export default createTortoisePlugin();
