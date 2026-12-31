/**
 * Bounded acquisition UTM handling for the auth surface (#17903).
 *
 * The five marketing parameters are the only values carried across the auth
 * flow. This module is the server-side twin of the dashboard page sanitizer
 * and of `tortoise/acquisition.py` — the same allowlist, the same 256-char
 * bound, the same printable campaign vocabulary. An unknown key, a control
 * character or a delimiter outside that vocabulary is DROPPED (fail-closed),
 * never stored or forwarded.
 */
export const UTM_KEYS = [
  "utm_source",
  "utm_medium",
  "utm_campaign",
  "utm_content",
  "utm_term",
] as const;

export type UtmKey = (typeof UTM_KEYS)[number];
export type UtmValues = Partial<Record<UtmKey, string>>;

export const UTM_VALUE_MAX = 256;

const UTM_VALUE_RE = /^[A-Za-z0-9._~+\-:=% ]+$/;

type UtmSource = URLSearchParams | Record<string, unknown> | null | undefined;

function readValue(input: UtmSource, key: UtmKey): string | null {
  if (!input) return null;
  if (input instanceof URLSearchParams) return input.get(key);
  if (typeof input !== "object") return null;
  const value = (input as Record<string, unknown>)[key];
  return typeof value === "string" ? value : null;
}

/** Allowlist + trim + bound + vocabulary check; returns only accepted keys. */
export function sanitizeUtm(input: UtmSource): UtmValues {
  const out: UtmValues = {};
  for (const key of UTM_KEYS) {
    const raw = readValue(input, key);
    if (typeof raw !== "string") continue;
    let value = raw.trim();
    if (!value) continue;
    if (value.length > UTM_VALUE_MAX) value = value.slice(0, UTM_VALUE_MAX);
    if (!UTM_VALUE_RE.test(value)) continue;
    out[key] = value;
  }
  return out;
}

export function emptyUtm(values: UtmValues): boolean {
  return UTM_KEYS.every((key) => !values[key]);
}

/** Serialize a sanitized set for the D1 `auth_flows.utm` column. */
export function serializeUtm(input: UtmSource): string | null {
  const values = sanitizeUtm(input);
  return emptyUtm(values) ? null : JSON.stringify(values);
}

/** Parse the D1 `auth_flows.utm` JSON; any malformed shape yields `{}`. */
export function parseUtmJson(raw: string | null | undefined): UtmValues {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    return sanitizeUtm(parsed as Record<string, unknown>);
  } catch {
    return {};
  }
}

/** Encode the sanitized set as URL query pairs (leading `&` when non-empty). */
export function utmQuery(input: UtmSource): string {
  const values = sanitizeUtm(input);
  const params = new URLSearchParams();
  for (const key of UTM_KEYS) {
    const value = values[key];
    if (value) params.set(key, value);
  }
  const raw = params.toString();
  return raw ? `&${raw}` : "";
}
