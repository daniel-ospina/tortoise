/**
 * Server-side Supabase REST client — no SDK.
 *
 * Archive Gate 1 established that `@supabase/ssr` is both unadoptable here
 * (no package.json / node_modules / nodejs_compat) and unnecessary: every call
 * below is a plain `fetch`, mirroring the pattern `/admin` already uses.
 *
 * These functions run ONLY on the server. The browser never calls Supabase
 * directly for session-bearing operations — that is the entire point of the BFF.
 */

export interface SupabaseEnv {
  SUPABASE_URL?: string;
  SUPABASE_ANON_KEY?: string;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  expires_in: number;
  user: { id: string; email?: string };
}

export type SupabaseResult<T> =
  | { ok: true; data: T }
  | { ok: false; status: number; error: string; retryable: boolean }

/** The session-bearing fields a caller may act on, after shape validation. */
export interface VerifiedSession {
  userId: string;
  refreshToken: string;
  email: string | null;
}

/**
 * Narrow a provider token response to the fields the session path needs.
 *
 * `call()` classifies success by STATUS alone — any 2xx becomes `{ ok: true, data }`.
 * A call's declared `T` is a claim about the body, not a check of it, so a
 * malformed or partial 2xx (a proxy error page with a 200, a truncated body, an
 * upstream shape change) would reach `.user.id` / `.refresh_token` and throw a
 * TypeError. That surfaces as an unhandled **500**, which the auth routes' status
 * discipline (§8.2) reserves for nothing — an infrastructure fault must be a
 * **503**, indistinguishable by design from a route crash it is not (#4160).
 *
 * Returns `null` when the body cannot be trusted, so the caller answers 503
 * `provider_unavailable` and mints nothing. `/auth/password`, `/auth/signup` and
 * `/auth/api-key` each carry a hand-copied version of the same predicate;
 * `/auth/confirm` (rewritten in the PR that added them) and `/auth/callback`
 * were missed and are the two callers here. Collapsing those copies onto this
 * helper is deliberately NOT done in the same change.
 *
 * The refresh path is the same class but a DIFFERENT shape — the refresh grant's
 * response is the token set, and `user` is not required to act on it — so it
 * narrows through `requireTokenSet` below instead of this helper (#4632).
 */
export function requireUserSession(
  data: Partial<TokenResponse> | null | undefined,
): VerifiedSession | null {
  const userId = data?.user?.id;
  const refreshToken = data?.refresh_token;
  if (typeof userId !== "string" || !userId) return null;
  if (typeof refreshToken !== "string" || !refreshToken) return null;
  const email = data?.user?.email;
  return { userId, refreshToken, email: typeof email === "string" ? email : null };
};

/** The token-minting fields a caller may act on, after shape validation. */
export interface TokenSet {
  accessToken: string;
  refreshToken: string;
  expiresIn: number;
}

/**
 * Narrow a provider token response to the fields the REFRESH path needs (#4632).
 *
 * The refresh sibling of `requireUserSession`, kept separate because the shape it
 * needs is not the same: `refreshSession` acts on the token set alone, so it must
 * not be made to require a `user` the refresh grant has no use for.
 *
 * Same mechanism as #4160 and for the same reason: `call()` classifies success by
 * STATUS alone, so a malformed or partial 2xx — a proxy error page served with a
 * 200, a truncated body, an upstream shape change — arrives as `{ ok: true }`.
 * `_shared/auth/token.ts` dereferenced `.refresh_token` / `.access_token` /
 * `.expires_in` on it, which did not throw: the D1 write of the `undefined`
 * fields threw into a catch that deliberately swallows write failures ("the token
 * is valid"), so the function returned `{ ok: true, accessToken: undefined }` — a
 * failure reported as SUCCESS — while the session row kept its already-rotated
 * refresh token. `expires_in` absent turned the cached expiry into `NaN`.
 *
 * Returns `null` when the body cannot be trusted. `refreshSession` then answers a
 * RETRYABLE fault, so the caller fails closed with a 503 and does NOT read it as a
 * dead session (the #3485 class: an upstream fault must never sign the user out).
 */
export function requireTokenSet(
  data: Partial<TokenResponse> | null | undefined,
): TokenSet | null {
  const accessToken = data?.access_token;
  const refreshToken = data?.refresh_token;
  const expiresIn = data?.expires_in;
  if (typeof accessToken !== "string" || !accessToken) return null;
  if (typeof refreshToken !== "string" || !refreshToken) return null;
  if (typeof expiresIn !== "number" || !Number.isFinite(expiresIn) || expiresIn <= 0) return null;
  return { accessToken, refreshToken, expiresIn };
}

async function call<T>(
  env: SupabaseEnv,
  path: string,
  body: unknown,
  // When present, the request authenticates AS THE USER. Without it the caller
  // is acting as the anon key (sign-in / verify / refresh, which are pre-session).
  // This parameter was missing, so `getUser`/`signOut` silently sent the ANON KEY
  // as the bearer token — authenticating as nobody. Any endpoint that claims to
  // act on a user's behalf MUST pass it.
  accessToken?: string,
  // 5xx and network faults are retryable; 4xx are not. Keeping these separate
  // is what lets a caller answer 503 ("ask again") instead of 401 ("you are
  // signed out") — the distinction #3485 turned on.
): Promise<SupabaseResult<T>> {
  if (!env.SUPABASE_URL || !env.SUPABASE_ANON_KEY) {
    // A MISCONFIGURATION is not "this user has no session".
    //
    // Marking this non-retryable made `getAccessTokenForSession` classify it as
    // `no_session`, so the proxy answered 401 AND cleared the session cookie —
    // while `/api/session` reported the SAME session as valid. The server was
    // asserting both "signed in" and "signed out", which is precisely the #3485
    // divergence. It is retryable: the session is fine, the server is broken.
    return { ok: false, status: 503, error: "supabase not configured", retryable: true };
  }
  try {
    const res = await fetch(`${env.SUPABASE_URL}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        apikey: env.SUPABASE_ANON_KEY,
        Authorization: `Bearer ${accessToken ?? env.SUPABASE_ANON_KEY}`,
      },
      body: JSON.stringify(body),
    });
    const text = await res.text();
    if (!res.ok) {
      return {
        ok: false,
        status: res.status,
        error: text.slice(0, 300),
        retryable: res.status >= 500 || res.status === 429,
      };
    }
    return { ok: true, data: JSON.parse(text || "{}") as T };
  } catch (e) {
    return {
      ok: false,
      status: 503,
      error: e instanceof Error ? e.message : "network error",
      retryable: true,
    };
  }
}

/** PKCE authorization-code exchange. Server-only: the verifier never sees a browser. */
export function exchangePkceCode(
  env: SupabaseEnv,
  authCode: string,
  codeVerifier: string,
): Promise<SupabaseResult<TokenResponse>> {
  return call<TokenResponse>(env, "/auth/v1/token?grant_type=pkce", {
    auth_code: authCode,
    code_verifier: codeVerifier,
  });
}

/**
 * Does this refresh failure mean the SESSION is dead, or that the SERVER is?
 *
 * Only the `invalid_grant` family is a dead session. A 403 (edge/WAF), a 404
 * (misconfigured SUPABASE_URL) or an unexpected 400 is a server or configuration
 * fault — classifying those as "dead" signs every user out during an
 * infrastructure problem. That is the #3485 class, one layer down.
 *
 * Kept as a separate exported predicate rather than folded into `call()`'s
 * boolean because the answer differs per grant type: `invalid_credentials` from a
 * password sign-in is a legitimate 400, not a dead session.
 */
export function isRefreshTokenDead(status: number, errorBody: string): boolean {
  if (status >= 500 || status === 429) return false;
  // ONLY a JSON error envelope can name a credential failure. A NON-JSON body is
  // — by construction — not a Supabase/GoTrue error, so it can never be
  // EVIDENCE that the refresh token was rejected: an HTML config or WAF page
  // that happens to contain `token has expired`, a truncated response, or an
  // empty body is a deployment fault, not a session verdict. Testing the RAW
  // text made a WAF page a sign-out (#3485) — the sibling `isUserTokenRejection`
  // below already refuses this for the same reason. Unparseable → fault (503).
  let parsed: {
    error_code?: string;
    error?: string;
    msg?: string;
    error_description?: string;
  };
  try {
    parsed = JSON.parse(errorBody) as typeof parsed;
  } catch {
    return false;
  }
  if (parsed === null || typeof parsed !== "object") return false;
  const text = [parsed.error_code, parsed.error, parsed.msg, parsed.error_description]
    .filter(Boolean)
    .join(" ");
  return /invalid_grant|refresh_token_not_found|refresh_token_already_used|session_not_found|token has expired|jwt expired/i.test(
    text,
  );
}

/**
 * Did an `is_admin()` rejection name a DEAD USER CREDENTIAL, or is it OUR fault?
 *
 * `is_admin()` is called with BOTH credentials at once: the project anon key as
 * `apikey` (the SERVICE's credential) and the user's minted access token as
 * `Authorization` (the USER's). A 401/403 from that call is therefore AMBIGUOUS
 * BY STATUS ALONE:
 *
 *   - the Supabase gateway answers **401** when `apikey` does not match a
 *     configured key at all — a rotated/wrong `SUPABASE_ANON_KEY`, i.e. an
 *     infrastructure/configuration fault; and
 *   - PostgREST answers **401/403** with a JWT error (`PGRST301` for an
 *     undecodable JWT, `PGRST302` for a rejected/absent bearer, `PGRST303` for
 *     a claims failure, a message like `JWT expired`, or a GoTrue code such as
 *     `invalid_jwt` / `unusable_credential`) when it is the USER's bearer that
 *     was rejected. A bare mention of `jwt` is NOT such a signal (see the
 *     message-fallback narrow below).
 *
 * Treating the first as "you are not an admin" (or as a re-auth bounce) is the
 * #3485 class: a deployment fault read as a session verdict. Status cannot tell
 * them apart, so the BODY decides — exactly the mechanism `isRefreshTokenDead`
 * (refresh grant) and `/auth/password`'s `isCredentialRejection` (password
 * grant) already use: only a POSITIVE credential signal is a rejection, and
 * everything else — including an unreadable or unexpected body — is a fault
 * (503, retryable). Failing toward "try again" is the safe direction; failing
 * toward "you are signed out" is the bug.
 */
export function isUserTokenRejection(status: number, errorBody: string): boolean {
  if (status >= 500 || status === 429) return false;
  // 403 from PostgREST is also `42501 insufficient privileges` — a permission
  // CONFIGURATION fault, not a credential verdict — so it only counts when the
  // body names a JWT failure, never by status alone.
  if (status !== 401 && status !== 403) return false;
  // ONLY a JSON error envelope can name a credential failure. A NON-JSON body is
  // — by construction — not a Supabase/PostgREST error, so it can never be
  // EVIDENCE that the USER's bearer was rejected: an HTML config or WAF error
  // page that happens to contain `jwt` / `invalid token`, a truncated response,
  // or an empty body is a deployment fault, not a session verdict. Testing the
  // RAW text made a WAF page a sign-out (#3485). Unparseable → fault (503).
  let parsed: {
    code?: string;
    error?: string;
    msg?: string;
    message?: string;
    error_description?: string;
  };
  try {
    parsed = JSON.parse(errorBody) as typeof parsed;
  } catch {
    return false;
  }
  if (parsed === null || typeof parsed !== "object") return false;
  // The CODE field FIRST: it is the provider's own identifier, and the message
  // wording is theirs to change. `\bjwt\b` could never match GoTrue's
  // `INVALID_JWT` — `_` is a word character, so there is no boundary before
  // `jwt` — and `PGRST302` / `UNUSABLE_CREDENTIAL` were missed entirely, so a
  // user whose bearer the gateway rejected was never signed out. Anything not
  // recognised here is NOT a credential verdict and stays a fault (503).
  const code = typeof parsed.code === "string" ? parsed.code : "";
  if (/^(?:pgrst30[123]|invalid_jwt|bad_jwt|unusable_credential)$/i.test(code)) return true;
  // The MESSAGE fallback. The envelope fields are INDEPENDENT statements, so a
  // JWT term and its rejection must appear in the SAME field: a term in one
  // field and a verb in another attests to nothing about the caller's bearer —
  // `{"message":"query selector jwt","error_description":"the request expired
  // while parsing"}` is a request-level parse fault (PGRST100), not a session
  // verdict. Likewise a `jwt` mention is not a verdict when it names SERVER
  // configuration: `jwt configuration`, `JWT secret` and `jwt settings`
  // describe our infrastructure, never the caller's token, so the term carries
  // a config exclusion. The rejection family covers the whole family gateways
  // actually emit — `failed`, `verif…`, `decod…`, `pars…`, `signature`,
  // `mismatch`, `unverifiab…`, `absent`, `not valid`, `not provided` and the
  // expiry/validity words. `pgrst30[123]`, `invalid token`, `invalid claim` and
  // `token expired` still stand alone, and anything unrecognised stays a fault
  // (503).
  const jwtTerm =
    /\bjson web tokens?\b|\bjwt\b(?!\s+(?:configuration|config|settings?|secret)\b)/i;
  const rejection =
    /\b(?:expired|invalid|missing|revoked|malformed|rejected|unverifiab\w*|verif\w*|decod\w*|pars\w*|signature|mismatch|fail\w*|absent)\b|\bnot\s+(?:valid|provided)\b/i;
  const bareCredentialVerdict = /pgrst30[123]|invalid (?:token|claim)|token (?:has )?expired/i;
  for (const field of [parsed.error, parsed.msg, parsed.message, parsed.error_description]) {
    if (typeof field !== "string") continue;
    if (bareCredentialVerdict.test(field)) return true;
    if (jwtTerm.test(field) && rejection.test(field)) return true;
  }
  return false;
}

export async function refreshSession(
  env: SupabaseEnv,
  refreshToken: string,
): Promise<SupabaseResult<TokenResponse>> {
  const result = await call<TokenResponse>(env, "/auth/v1/token?grant_type=refresh_token", {
    refresh_token: refreshToken,
  });
  if (!result.ok) return result;
  // A 2xx is not proof of a usable body — `call()` classifies by STATUS alone.
  // Validate at this boundary so `ok: true` from this function always means the
  // token set is real, and a malformed body becomes a RETRYABLE fault rather
  // than `undefined` written into the session row (#4632).
  if (!requireTokenSet(result.data)) {
    return { ok: false, status: 503, error: "malformed token response", retryable: true };
  }
  return result;
}

/**
 * Complete an email flow from a `token_hash`.
 *
 * `type` values are owned by SCOPE.md §5.2 and are NOT restated here:
 * `signup`/`magiclink` are DEPRECATED — the canonical values are `email`
 * (signup AND magic link), `recovery`, `invite`, `email_change`.
 */
export function verifyOtp(
  env: SupabaseEnv,
  tokenHash: string,
  type: string,
): Promise<SupabaseResult<TokenResponse>> {
  return call<TokenResponse>(env, "/auth/v1/verify", { token_hash: tokenHash, type });
}

export function signInWithPassword(
  env: SupabaseEnv,
  email: string,
  password: string,
): Promise<SupabaseResult<TokenResponse>> {
  return call<TokenResponse>(env, "/auth/v1/token?grant_type=password", { email, password });
}

export function signOut(env: SupabaseEnv, accessToken: string): Promise<SupabaseResult<unknown>> {
  return call<unknown>(env, "/auth/v1/logout", {}, accessToken);
}

export function getUser(
  env: SupabaseEnv,
  accessToken: string,
): Promise<SupabaseResult<{ id: string }>> {
  return call<{ id: string }>(env, "/auth/v1/user", {}, accessToken);
}

/**
 * Set a new password for the user the access token belongs to.
 *
 * Used by the recovery flow. For the BFF session the browser holds no session,
 * so the reset form cannot call `supabase.auth.updateUser()` — it POSTs to
 * /auth/update-password and the BFF makes this call on the user's behalf.
 */
export function updatePassword(
  env: SupabaseEnv,
  accessToken: string,
  newPassword: string,
): Promise<SupabaseResult<unknown>> {
  return call<unknown>(env, "/auth/v1/user", { password: newPassword }, accessToken);
}

/**
 * Fetch the user profile for a given access token (GET /auth/v1/user).
 *
 * Needed by /api/session because the D1 session row deliberately stores no
 * profile data (SCOPE.md §8.1 excludes user_metadata) — but the dashboard's
 * chrome needs email + display name. The BFF holds the token, so it can ask;
 * the browser cannot.
 */
export async function fetchUserProfile(
  env: SupabaseEnv,
  accessToken: string,
): Promise<{ id: string; email?: string; displayName?: string } | null> {
  if (!env.SUPABASE_URL || !env.SUPABASE_ANON_KEY) return null;
  try {
    const res = await fetch(`${env.SUPABASE_URL}/auth/v1/user`, {
      headers: {
        apikey: env.SUPABASE_ANON_KEY,
        Authorization: `Bearer ${accessToken}`,
        Accept: "application/json",
      },
    });
    if (!res.ok) return null;
    const u = (await res.json()) as {
      id?: string;
      email?: string;
      user_metadata?: { display_name?: string; full_name?: string; name?: string };
    };
    if (!u.id) return null;
    const md = u.user_metadata ?? {};
    return {
      id: u.id,
      email: u.email,
      displayName: md.display_name ?? md.full_name ?? md.name,
    };
  } catch {
    return null;
  }
}
