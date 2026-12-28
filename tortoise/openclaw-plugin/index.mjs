// tortoise-hook-version: 5
// Tortoise volunteering-memory seam for OpenClaw (epic #2080, issue #2120).
//
// The `tortoise-hook-version` marker above is the install-contract generation
// for this seam (see tortoise/hook_install.py): column-0, one per file, bumped
// on ANY behavioural edit. `tortoise session verify --harness openclaw` and
// `tortoise doctor` read it to tell an already-installed copy that it is stale.
//
// WHY A PLUGIN, NOT A SHELL HOOK (#2120 re-measure, 2026-10-11)
// ---------------------------------------------------------------
// OpenClaw has NO shell-hook surface. Its per-turn seam is the in-process
// plugin hook `before_prompt_build`, which returns `{ prependContext }`; the
// docs/research/2026-09-01-gbrain-learnings/platform-seams.md row that named
// `~/.openclaw/*.claw` + `handle_AgentRequest` was NOT a real contract (no
// `.claw` file extension and no `handle_AgentRequest` symbol exist anywhere in
// openclaw/openclaw). The verified contract this file implements:
//
//   inject  before_prompt_build -> { prependContext }   (docs/plugins/hooks/
//           prompt-and-session.md; payload types in src/plugins/hook-types.ts:
//           PluginHookBeforePromptBuildEvent.prompt is a string)
//   capture llm_output -> { prompt?: string, assistantTexts: string[] }
//           (PluginHookLlmOutputEvent) appended to a local JSONL spool that
//           `tortoise sessions import --harness openclaw` parses
//
// This mirrors the Pi capture extension (`tortoise/pi-hooks/tortoise-capture.ts`):
// it is installed BY THE PRODUCT (`tortoise install openclaw`), it is
// self-contained, and it requires no local `tortoise` CLI — the reflex can run
// over the hosted `POST /v1/context` with an API key.
//
// Fail-open: a reflex failure must NEVER break the agent turn. Every handler
// catches and returns nothing; nothing here throws into the host.
//
// W4 user-exposure gate: nothing auto-registers. Installing this plugin IS the
// opt-in, and the Installer is the only writer (`tortoise install openclaw`).

import { execFile, execFileSync } from "node:child_process";
import {
  appendFileSync,
  closeSync,
  constants as fsConstants,
  existsSync,
  fstatSync,
  mkdirSync,
  openSync,
  readSync,
  realpathSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { createHash } from "node:crypto";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

export const PLUGIN_ID = "tortoise";
export const DEFAULT_TIMEOUT_MS = 800;
export const DEFAULT_API_URL = "https://api.premiselabs.co";
export const INSTALL_INERT_KIND = "install-inert";

function stripTrailingSlashes(s) {
  let end = s.length;
  while (end > 0 && s.charCodeAt(end - 1) === 47) end--;
  return s.slice(0, end);
}

// The reflex's WINDOW bound, mirrored from the service it talks to (the plugin is
// JS, the reflex is Python — and `test_openclaw_seam.py` pins these numbers
// against `tortoise/volunteer.py` so a drift cannot pass silently).
//
// A CHARACTER count is not a byte bound, and the difference is not academic:
// `validate_request` charges the UTF-8 BYTES of each turn's content plus
// `PER_TURN_OVERHEAD_BYTES` against `MAX_WINDOW_BYTES`, so a 15,000-CHARACTER
// slice sends ~30 KB for accented text and ~45 KB for CJK — over the cap — and
// the refusal lands in the fail-open boundary as an empty injection. The symptom
// is a silent no-op in exactly the long prompt the bound exists for.
// `tortoise/framework.py::_bounded_window` states the same rule on the Python
// side of the same contract.
export const REFLEX_MAX_WINDOW_BYTES = 15 * 1024;
export const REFLEX_PER_TURN_OVERHEAD_BYTES = 64;
/** Content budget for the ONE turn this plugin sends. */
export const REFLEX_PROMPT_MAX_BYTES =
  REFLEX_MAX_WINDOW_BYTES - REFLEX_PER_TURN_OVERHEAD_BYTES;

/**
 * The hosted body's `session_id` is `str | None = Field(None, max_length=256)`
 * (`tortoise/hosted_api.py`), so an OpenClaw session key longer than 256
 * characters — a gateway is free to mint one — makes EVERY hosted turn a 422,
 * which `!response.ok` turns into an empty injection for that whole session:
 * the same silent fail-open the hosted-body fix removed. The id is carried, not
 * consulted (the reflex validates it and never keys suppression on it), so
 * truncation costs no correctness and keeps the turn inside the contract.
 */
export const MAX_SESSION_ID_CHARS = 256;
export function boundedSessionId(sessionId) {
  if (!sessionId) return null;
  return String(sessionId).slice(0, MAX_SESSION_ID_CHARS);
}

/**
 * Bound a prompt to the reflex's BYTE budget, keeping the TAIL.
 *
 * Tail, not head, for the same reason `framework.py` keeps it: the ask being
 * answered is at the END of the turn, and that is what the reflex resolves
 * against. Slicing BYTES (not characters) is what keeps a multibyte prompt
 * inside the bound it was truncated to; the continuation-byte walk stops the
 * slice from splitting a codepoint into a U+FFFD, which would corrupt the
 * window the reflex tokenizes.
 */
export function boundedPrompt(text) {
  const encoded = Buffer.from(String(text ?? ""), "utf8");
  if (encoded.length <= REFLEX_PROMPT_MAX_BYTES) return encoded.toString("utf8");
  let start = encoded.length - REFLEX_PROMPT_MAX_BYTES;
  // UTF-8 continuation bytes are 10xxxxxx — step over them so the first byte
  // kept is a sequence START.
  while (start < encoded.length && (encoded[start] & 0xc0) === 0x80) start += 1;
  return encoded.subarray(start).toString("utf8");
}

/** OpenClaw's state dir: `$OPENCLAW_STATE_DIR`, else `~/.openclaw`. */
export function stateDir(env = process.env, home = homedir()) {
  const override = env?.OPENCLAW_STATE_DIR;
  return override && override.trim() ? override : join(home, ".openclaw");
}

/** The directory holding the capture spools (one file per session). */
export function spoolDir(env = process.env, home = homedir()) {
  const override = env?.TORTOISE_OPENCLAW_SPOOL_DIR;
  return override && override.trim()
    ? override
    : join(stateDir(env, home), "tortoise", "turns");
}

/**
 * The spool file for ONE session.
 *
 * One file per session is load-bearing, not cosmetic: `tortoise sessions
 * import` files ONE session per file (it hashes the file for its idempotency
 * key and POSTs one conversation), so a single shared spool would file every
 * session as one merged conversation — wrong provenance and a wrong
 * `session_id`, permanently. The name is a filesystem-safe slug plus a short
 * digest of the raw key so two keys that slug identically cannot collide.
 */
export function spoolFile(sessionKey, sessionId, env = process.env, home = homedir()) {
  const raw = String(sessionKey || sessionId || "unknown");
  const slug = raw
    .replace(/[^A-Za-z0-9._-]+/g, "_")
    .replace(/^[._-]+/, "")
    .slice(0, 80)
    .replace(/[._-]+$/, "");
  const digest = createHash("sha256").update(raw).digest("hex").slice(0, 12);
  return join(spoolDir(env, home), `${slug || "session"}-${digest}.jsonl`);
}

function positiveInt(value, fallback) {
  return Number.isInteger(value) && value > 0 ? value : fallback;
}

/**
 * Canonical #4314 ``install-inert`` breadcrumb slot for OpenClaw.
 *
 * Mirrors ``hook_install.local_state_dir`` / ``breadcrumb_name``:
 * ``<receipt-dir>.parent/capture-errors/<harness>-install.json`` where the
 * receipt dir is ``$TORTOISE_IMPORT_RECEIPT_DIR`` or
 * ``$HOME/.tortoise/import-receipts``.
 */
export function installInertBreadcrumbPath(env = process.env, home = homedir()) {
  const override = env?.TORTOISE_IMPORT_RECEIPT_DIR;
  const baseHome = env?.HOME && env.HOME.trim() ? env.HOME.trim() : home || "/nonexistent";
  const receiptDir = override && override.trim()
    ? override.trim()
    : join(baseHome, ".tortoise", "import-receipts");
  return join(dirname(receiptDir), "capture-errors", "openclaw-install.json");
}

/** Write the best-effort #4314 breadcrumb; never throws into the turn. */
export function recordInstallInert(detail, env = process.env, home = homedir()) {
  try {
    const crumb = installInertBreadcrumbPath(env, home);
    mkdirSync(dirname(crumb), { recursive: true });
    const payload = {
      harness: "openclaw",
      detail: String(detail || "local reflex failed").slice(0, 2000),
      recorded_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
      kind: INSTALL_INERT_KIND,
    };
    writeFileSync(crumb, `${JSON.stringify(payload, null, 2)}\n`, "utf8");
    return crumb;
  } catch {
    return null;
  }
}

const TRUTHY_ENV = new Set(["1", "true", "yes", "on"]);
const FALSY_ENV = new Set(["0", "false", "no", "off"]);
const MODE_BITS = { off: 0, "session-start": 1, "per-turn": 2, both: 3 };
const BITS_TO_MODE = { 0: "off", 1: "session-start", 2: "per-turn", 3: "both" };
const SENSITIVITY_PRESETS = {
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
  const normHarness = String(opts.harness ?? "openclaw").trim().toLowerCase();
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
    if (typeof layer.min_confidence === "number" && Number.isFinite(layer.min_confidence) && layer.min_confidence >= 0 && layer.min_confidence <= 1) {
      state.minConfidence = layer.min_confidence;
    }
    if (typeof layer.max_pointers === "number" && Number.isInteger(layer.max_pointers) && layer.max_pointers >= 1 && layer.max_pointers <= 5) {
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
      opts.repoSettingsPath !== undefined
        ? opts.repoSettingsPath
        : findRepoSettingsPath(opts.cwd);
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
    if (typeof inject.min_confidence === "number" && Number.isFinite(inject.min_confidence) && inject.min_confidence >= 0 && inject.min_confidence <= 1) {
      repoMc = repoMc === null ? inject.min_confidence : Math.max(repoMc, inject.min_confidence);
    }
    if (typeof inject.max_pointers === "number" && Number.isInteger(inject.max_pointers) && inject.max_pointers >= 1 && inject.max_pointers <= 5) {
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
  };
}

export function isCaptureEnabled(settingsPath) {
  const sp =
    settingsPath !== undefined
      ? settingsPath
      : process.env?.NODE_TEST_CONTEXT
        ? null
        : join(homedir(), ".tortoise", "settings.json");
  if (!sp) return true;
  const doc = readCachedJson(sp);
  const val = doc?.capture?.harnesses?.openclaw;
  return val === false ? false : true;
}

/** Normalize the plugin config block; never throws on malformed values.
 *
 * #2369 D1.1 / D1b / #10796 / #15816: vault-first (~/.tortoise/credentials.json,
 * co-sourced, git-tracked refused) then apiConfig.apiKey/apiUrl; bare env
 * TORTOISE_API_KEY / TORTOISE_API_URL are NOT read on this per-turn read seam.
 */
export function readConfig(apiConfig, env = process.env, opts = {}) {
  const raw = apiConfig && typeof apiConfig === "object" ? apiConfig : {};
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
      typeof raw.apiUrl === "string" && raw.apiUrl.trim()
        ? raw.apiUrl.trim()
        : DEFAULT_API_URL;
  }
  return {
    apiUrl: stripTrailingSlashes(apiUrl),
    apiKey,
    command:
      typeof raw.command === "string" && raw.command.trim()
        ? raw.command.trim()
        : env?.TORTOISE_COMMAND || "",
    timeoutMs: positiveInt(raw.timeoutMs, DEFAULT_TIMEOUT_MS),
    capture: raw.capture !== false,
  };
}

/**
 * The reflex stdin payload for one turn — the JSON contract `tortoise
 * volunteer` documents (a `{window, …}` dict), NOT a flag set.
 *
 * ``prior_context`` is the CONTINUITY input (#2120 scope "Cross-turn
 * dedupe"): the block
 * this seam injected on an earlier turn, which the reflex's own stage-5
 * re-mention suppression reads. ``session_id`` is carried (validated, sent)
 * but is NOT consulted by the decision — the suppression set comes from
 * ``prior_context`` alone, so a seam that passes only a session id suppresses
 * nothing.
 *
 * A dict on stdin (rather than `--prior-context` argv flags) is deliberate:
 * a `tortoise` older than this seam ignores an unknown payload key and still
 * runs, while an unknown FLAG is an argparse error — which `runCommand`'s
 * fail-open turns into no injection at all, silently, on every turn.
 */
const MAX_DELIVERED_IDS = 500;
const MAX_TURN1_COMBINED_CHARS = 7600;
const UNTRUSTED_CLOSE_MARKER = "<!-- end retrieved brain context -->";
const ENTITY_REF_RE = /^(?:(?:point|object|event|subject)\/)?[A-Za-z0-9_.:-]{4,128}$/;
const TYPED_REF_RE = /\b(point|object|event|subject)\/([A-Za-z0-9_.:-]{3,127}[A-Za-z0-9_-])/g;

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

export function combineTurn1Blocks(digestBlock, turnBlock, maxChars = MAX_TURN1_COMBINED_CHARS) {
  const d = typeof digestBlock === "string" ? digestBlock.trim() : "";
  const t = typeof turnBlock === "string" ? turnBlock.trim() : "";
  if (!d) return t && t.length <= maxChars ? t : "";
  if (!t) return d.length <= maxChars ? d : "";
  const combined = `${d}\n\n${t}`;
  if (combined.length <= maxChars) return combined;
  if (d.length <= maxChars && (d.includes(UNTRUSTED_CLOSE_MARKER) || !d.includes("<!-- retrieved brain context"))) {
    return d;
  }
  return "";
}

export function reflexPayload(
  prompt,
  { sessionId, priorContext, deliveredIds, turnIndex, sessionStartInjected, turnPolicy } = {},
) {
  const payload = {
    window: [{ role: "user", content: prompt }],
    session_id: boundedSessionId(sessionId),
    prior_context: priorContext ? String(priorContext) : null,
  };
  if (Array.isArray(deliveredIds)) {
    payload.delivered_ids = deliveredIds.map((id) => validEntityRef(id)).filter(Boolean).slice(-MAX_DELIVERED_IDS);
  }
  if (typeof turnIndex === "number" && Number.isInteger(turnIndex) && turnIndex >= 1 && turnIndex <= 10000) {
    payload.turn_index = turnIndex;
  }
  if (typeof sessionStartInjected === "boolean") {
    payload.session_start_injected = sessionStartInjected;
  }
  if (turnPolicy === "balanced" || turnPolicy === "guardrail_only") {
    payload.turn_policy = turnPolicy;
  }
  return JSON.stringify(payload);
}

function parseCommandOutput(stdout) {
  const raw = String(stdout ?? "");
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, block: "", surfacedIds: [], degradedReason: null, policyDisabled: false };
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      if (parsed.policy_disabled === true || parsed.status === "error") {
        return {
          ok: parsed.status !== "error",
          block: "",
          surfacedIds: [],
          degradedReason: null,
          policyDisabled: Boolean(parsed.policy_disabled),
        };
      }
      const degradedReason = typeof parsed.degraded_reason === "string" && parsed.degraded_reason.trim()
        ? parsed.degraded_reason.trim()
        : null;
      if (degradedReason) {
        process.stderr.write(`tortoise: volunteer degraded: ${degradedReason}\n`);
      }
      const block = typeof parsed.block === "string" ? parsed.block : "";
      return {
        ok: true,
        block,
        surfacedIds: refsFromResponseBody(parsed, block),
        degradedReason,
        policyDisabled: false,
      };
    }
  } catch {
    // Plain-text fallback for older CLIs / stubs.
  }
  return {
    ok: true,
    block: raw,
    surfacedIds: extractTypedRefs(raw),
    degradedReason: null,
    policyDisabled: false,
  };
}

function localCommandFailureDetail(error, timeoutMs) {
  const msg = String(error?.message || "");
  const timedOut =
    error?.killed === true ||
    error?.code === "ETIMEDOUT" ||
    /\btimed?\s*out\b/i.test(msg);
  if (timedOut) {
    return `local reflex command timed out after ${timeoutMs} ms and injected nothing — raise timeoutMs for the local command path or use the hosted apiKey`;
  }
  const reason = error?.code ?? error?.signal ?? (msg.trim() || "unknown error");
  return `local reflex command failed (${reason}) and injected nothing — check the command executable or use the hosted apiKey`;
}

function runCommandDetailed(command, prompt, timeoutMs, continuity = {}) {
  return new Promise((resolve) => {
    const child = execFile(
      command,
      ["volunteer", "--auto", "--harness", "openclaw", "--json"],
      { timeout: timeoutMs, maxBuffer: 1 << 20 },
      (error, stdout) => {
        if (error) {
          // A failed spawn/timeout is an inert seam: leave the #4314
          // install-inert breadcrumb instead of failing open silently.
          const detail = localCommandFailureDetail(error, timeoutMs);
          recordInstallInert(detail);
          process.stderr.write(`tortoise: volunteer ${detail}\n`);
          resolve({ ok: false, block: "", surfacedIds: [], degradedReason: null, policyDisabled: false });
          return;
        }
        resolve(parseCommandOutput(stdout));
      },
    );
    if (!child.stdin) {
      const detail = "local reflex command produced no stdin pipe and injected nothing";
      recordInstallInert(detail);
      process.stderr.write(`tortoise: volunteer ${detail}\n`);
      resolve({ ok: false, block: "", surfacedIds: [], degradedReason: null, policyDisabled: false });
      return;
    }
    child.stdin.on("error", () => {});
    child.stdin.end(reflexPayload(prompt, continuity));
  });
}

/** Run the ONE canonical reflex: `tortoise volunteer` over one turn's window. */
export async function runCommand(command, prompt, timeoutMs, continuity = {}) {
  const res = await runCommandDetailed(command, prompt, timeoutMs, continuity);
  return res.block;
}

async function fetchHostedSessionContext(apiUrl, apiKey, timeoutMs) {
  if (!apiKey) return { ok: false, digestBlock: "", surfacedIds: [], policyDisabled: false };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`${stripTrailingSlashes(apiUrl)}/v1/context?intent=auto`, {
      method: "GET",
      headers: { Authorization: `Bearer ${apiKey}` },
      signal: controller.signal,
    });
    if (!response.ok) return { ok: false, digestBlock: "", surfacedIds: [], policyDisabled: false };
    const body = await response.json().catch(() => null);
    if (!body || typeof body !== "object") return { ok: false, digestBlock: "", surfacedIds: [], policyDisabled: false };
    if (body.policy_disabled === true) {
      return { ok: true, digestBlock: "", surfacedIds: [], policyDisabled: true };
    }
    const digestBlock = typeof body.digest_block === "string" ? body.digest_block : "";
    return {
      ok: true,
      digestBlock,
      surfacedIds: refsFromResponseBody(body, digestBlock),
      policyDisabled: false,
    };
  } catch {
    return { ok: false, digestBlock: "", surfacedIds: [], policyDisabled: false };
  } finally {
    clearTimeout(timer);
  }
}

async function runHostedDetailed(
  apiUrl,
  apiKey,
  prompt,
  timeoutMs,
  continuity = {},
  thresholds = {},
) {
  if (!apiKey) return { ok: false, block: "", surfacedIds: [], degradedReason: null, policyDisabled: false };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const reqBody = {
      window: [{ role: "user", content: prompt }],
      session_id: boundedSessionId(continuity.sessionId),
      prior_context: continuity.priorContext
        ? String(continuity.priorContext)
        : null,
      intent: "auto",
    };
    if (Array.isArray(continuity.deliveredIds) && continuity.deliveredIds.length > 0) {
      const cleanIds = continuity.deliveredIds.map((id) => validEntityRef(id)).filter(Boolean).slice(-MAX_DELIVERED_IDS);
      if (cleanIds.length > 0) reqBody.delivered_ids = cleanIds;
    }
    if (
      typeof continuity.turnIndex === "number" &&
      Number.isInteger(continuity.turnIndex) &&
      continuity.turnIndex >= 1 &&
      continuity.turnIndex <= 10000
    ) {
      reqBody.turn_index = continuity.turnIndex;
    }
    if (typeof continuity.sessionStartInjected === "boolean") {
      reqBody.session_start_injected = continuity.sessionStartInjected;
    }
    if (continuity.turnPolicy === "balanced" || continuity.turnPolicy === "guardrail_only") {
      reqBody.turn_policy = continuity.turnPolicy;
    }
    if (thresholds?.minConfidence !== undefined) reqBody.min_confidence = thresholds.minConfidence;
    if (thresholds?.maxPointers !== undefined) reqBody.max_pointers = thresholds.maxPointers;
    const response = await fetch(`${stripTrailingSlashes(apiUrl)}/v1/context`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${apiKey}`,
      },
      body: JSON.stringify(reqBody),
      signal: controller.signal,
    });
    if (!response.ok) return { ok: false, block: "", surfacedIds: [], degradedReason: null, policyDisabled: false };
    const body = await response.json().catch(() => null);
    if (body?.policy_disabled === true) {
      return { ok: true, block: "", surfacedIds: [], degradedReason: null, policyDisabled: true };
    }
    const degradedReason = typeof body?.degraded_reason === "string" && body.degraded_reason.trim()
      ? body.degraded_reason.trim()
      : null;
    if (degradedReason) {
      process.stderr.write(`tortoise: volunteer degraded: ${degradedReason}\n`);
    }
    const block = body?.context ?? body?.block ?? "";
    const strBlock = typeof block === "string" ? block : "";
    return {
      ok: true,
      block: strBlock,
      surfacedIds: refsFromResponseBody(body, strBlock),
      degradedReason,
      policyDisabled: false,
    };
  } catch {
    return { ok: false, block: "", surfacedIds: [], degradedReason: null, policyDisabled: false };
  } finally {
    clearTimeout(timer);
  }
}

export async function runHosted(
  apiUrl,
  apiKey,
  prompt,
  timeoutMs,
  continuity = {},
  thresholds = {},
) {
  const res = await runHostedDetailed(apiUrl, apiKey, prompt, timeoutMs, continuity, thresholds);
  return res.block;
}

/** Cross-turn dedupe (#2120 scope "Cross-turn dedupe"): never re-inject the same block twice. */
export function createDedupe() {
  const seen = new Map();
  return (sessionKey, block) => {
    const digest = createHash("sha256").update(block).digest("hex");
    if (seen.get(sessionKey) === digest) return false;
    seen.set(sessionKey, digest);
    return true;
  };
}

/**
 * Cross-turn CONTINUITY (#2120 scope "Cross-turn dedupe").
 *
 * The digest dedupe above only catches an IDENTICAL block. A turn whose block
 * changes by one pointer (a second pointer clears the gate, or one drops out)
 * re-surfaces the pointers this session already saw — the false fire the reflex
 * itself suppresses, but only when it is handed `prior_context`. So remember
 * the last block per session key and pass it back as that input.
 */
export function createContinuity() {
  const sessions = new Map();
  const getOrInit = (sessionKey) => {
    let entry = sessions.get(sessionKey);
    if (!entry) {
      entry = { priorBlock: "", turnIndex: 0, sessionStartInjected: false, deliveredIds: new Set() };
      sessions.set(sessionKey, entry);
    }
    return entry;
  };
  const addIds = (entry, ids) => {
    for (const raw of ids || []) {
      const ref = validEntityRef(raw);
      if (ref) entry.deliveredIds.add(ref);
    }
    if (entry.deliveredIds.size > MAX_DELIVERED_IDS) {
      const keep = Array.from(entry.deliveredIds).slice(-MAX_DELIVERED_IDS);
      entry.deliveredIds = new Set(keep);
    }
  };
  return {
    prior: (sessionKey) => sessions.get(sessionKey)?.priorBlock ?? "",
    state: (sessionKey) => {
      const e = getOrInit(sessionKey);
      return {
        priorBlock: e.priorBlock,
        nextTurnIndex: Math.min(10000, e.turnIndex + 1),
        sessionStartInjected: e.sessionStartInjected,
        deliveredIds: Array.from(e.deliveredIds),
      };
    },
    remember: (sessionKey, block, extraIds = [], opts = {}) => {
      const e = getOrInit(sessionKey);
      if (block) e.priorBlock = block;
      addIds(e, extraIds);
      if (opts.sessionStartInjected) e.sessionStartInjected = true;
      if (opts.advanceTurn) e.turnIndex = Math.min(10000, e.turnIndex + 1);
    },
  };
}

function textOf(value) {
  return typeof value === "string" ? value : "";
}

/** Append captured turns to their session's spool; best-effort, never throws. */
export function appendTurn(record, env = process.env, home = homedir()) {
  try {
    const target = spoolFile(record?.session_key, record?.session_id, env, home);
    mkdirSync(dirname(target), { recursive: true });
    appendFileSync(target, `${JSON.stringify(record)}\n`, { mode: 0o600 });
    return true;
  } catch {
    return false;
  }
}

/**
 * Build the capture records for one model call.
 *
 * Exported so the seam's own `node --test` suite pins the spool contract the
 * Python parser reads (`tortoise/session_import/parsers.py::parse_openclaw`) —
 * the two halves of one file format must not drift.
 */
export function captureRecords(event, ctx, now = Date.now()) {
  const prompt = textOf(event?.prompt).trim();
  const replies = Array.isArray(event?.assistantTexts)
    ? event.assistantTexts.filter((text) => typeof text === "string" && text.trim())
    : [];
  if (!prompt && replies.length === 0) return [];
  const base = {
    session_key: textOf(ctx?.sessionKey) || null,
    session_id: textOf(event?.sessionId) || null,
    agent_id: textOf(ctx?.agentId) || null,
    ts: new Date(now).toISOString(),
  };
  const records = [];
  if (prompt) records.push({ ...base, role: "user", text: prompt });
  for (const reply of replies) {
    records.push({ ...base, role: "assistant", text: reply });
  }
  return records;
}

export default function register(api) {
  const config = readConfig(api?.config);
  const dedupe = createDedupe();
  const continuity = createContinuity();
  const ephemeralRamKey = `openclaw-ephemeral-${process.pid}-${Math.random().toString(36).slice(2, 10)}`;

  api.on("before_prompt_build", async (event, ctx) => {
    try {
      if (ctx?.trigger && ctx.trigger !== "user") return undefined;
      const settings = resolveInjectSettings({ harness: "openclaw" });
      const rawSessionKey = textOf(ctx?.sessionKey).trim();
      const ramKey = rawSessionKey || ephemeralRamKey;
      const curState = continuity.state(ramKey);
      const canEmulateSessionStart = settings.allowsSessionStart && !curState.sessionStartInjected;
      if (!settings.allowsPerTurn && !canEmulateSessionStart) return undefined;

      const prompt = boundedPrompt(textOf(event?.prompt));
      if (!prompt.trim()) return undefined;

      const nextTurn = curState.nextTurnIndex;
      const turnPolicy = nextTurn >= 2 || settings.sensitivity === "quiet"
        ? "guardrail_only"
        : "balanced";

      let finalBlock = "";
      let allNewIds = [];
      let didSessionStart = curState.sessionStartInjected;
      let completedCleanly = false;

      if (config.command) {
        // CLI transport: `tortoise volunteer --auto` owns Turn-1 SessionStart emulation.
        // When `rawSessionKey` is absent, pass `sessionId: ""` -> `session_id: null`
        // so we never write a shared `"openclaw"` ledger file across sessions.
        const cliRes = await runCommandDetailed(config.command, prompt, config.timeoutMs, {
          sessionId: rawSessionKey || "",
          priorContext: curState.priorBlock,
          deliveredIds: curState.deliveredIds,
          turnIndex: nextTurn,
          sessionStartInjected: curState.sessionStartInjected,
          turnPolicy,
        });
        if (cliRes.policyDisabled) return undefined;
        completedCleanly = cliRes.ok;
        finalBlock = cliRes.block;
        allNewIds = cliRes.surfacedIds;
        if (cliRes.ok && canEmulateSessionStart) didSessionStart = true;
      } else {
        // HTTP transport: fetch GET /v1/context?intent=auto on Turn 1, seed deliveredIds
        // BEFORE POST /v1/context, and combine delimiter-safely (`<= 7600` chars).
        let digestBlock = "";
        let deliveredIds = [...curState.deliveredIds];
        if (canEmulateSessionStart) {
          const ss = await fetchHostedSessionContext(config.apiUrl, config.apiKey, config.timeoutMs);
          if (ss.policyDisabled) return undefined;
          digestBlock = ss.digestBlock;
          if (ss.surfacedIds.length > 0) {
            allNewIds.push(...ss.surfacedIds);
            deliveredIds = Array.from(new Set([...deliveredIds, ...ss.surfacedIds])).slice(-MAX_DELIVERED_IDS);
          }
          if (ss.ok) didSessionStart = true;
          if (!settings.allowsPerTurn) {
            if (ss.ok) {
              continuity.remember(ramKey, digestBlock, allNewIds, {
                sessionStartInjected: true,
                advanceTurn: true,
              });
            }
            const ssText = textOf(digestBlock).trim();
            if (!ssText) return undefined;
            if (!dedupe(ramKey, ssText)) return undefined;
            return { prependContext: ssText };
          }
        }
        const hostedRes = await runHostedDetailed(
          config.apiUrl,
          config.apiKey,
          prompt,
          config.timeoutMs,
          {
            sessionId: rawSessionKey || "",
            priorContext: curState.priorBlock,
            deliveredIds,
            turnIndex: nextTurn,
            sessionStartInjected: didSessionStart,
            turnPolicy,
          },
          {
            minConfidence: settings.minConfidence,
            maxPointers: settings.maxPointers,
          },
        );
        if (hostedRes.policyDisabled) return undefined;
        completedCleanly = hostedRes.ok;
        allNewIds.push(...hostedRes.surfacedIds);
        finalBlock = digestBlock
          ? combineTurn1Blocks(digestBlock, hostedRes.block)
          : hostedRes.block;
      }

      const text = textOf(finalBlock).trim();
      if (!text) {
        if (completedCleanly) {
          continuity.remember(ramKey, "", allNewIds, {
            sessionStartInjected: didSessionStart,
            advanceTurn: true,
          });
        }
        return undefined;
      }
      if (!dedupe(ramKey, text)) {
        if (completedCleanly) {
          continuity.remember(ramKey, "", allNewIds, {
            sessionStartInjected: didSessionStart,
            advanceTurn: true,
          });
        }
        return undefined;
      }
      continuity.remember(ramKey, finalBlock, allNewIds, {
        sessionStartInjected: didSessionStart,
        advanceTurn: true,
      });
      return { prependContext: text };
    } catch {
      return undefined;
    }
  });

  if (config.capture) {
    api.on("llm_output", async (event, ctx) => {
      try {
        if (!isCaptureEnabled()) return;
        for (const record of captureRecords(event, ctx)) {
          appendTurn(record);
        }
      } catch {
        // Fail-open: a capture failure never breaks the turn.
      }
    });
  }
}
