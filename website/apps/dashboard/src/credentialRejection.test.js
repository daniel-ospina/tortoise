// credentialRejection.test.js — #8449 (the #3485 class, residual after #8448).
//
// `functions/auth/password.ts::isCredentialRejection` decides whether a 400/401
// from the password grant is a genuine credential rejection (401) or a fault
// (503). Its catch used to fall back to regexing the RAW body, so a non-JSON
// edge/WAF HTML page that happened to contain `invalid password` or
// `user_not_found` became a 401 "Incorrect email or password." — an
// infrastructure fault read as a credential verdict. The sibling
// `isRefreshTokenDead` was fixed the same way in #8448; this pins the password
// counterpart.
//
// This drives the REAL bundled TypeScript (esbuild is already a vite
// dependency), so a regression in the classifier itself fails HERE.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { buildSync } from 'esbuild'

const here = dirname(fileURLToPath(import.meta.url))
const dashboardRoot = join(here, '..')

/** Bundle a TypeScript entry to an importable ES module (data: URL). */
async function loadTs(entry) {
  const out = buildSync({
    entryPoints: [join(dashboardRoot, entry)],
    bundle: true,
    format: 'esm',
    platform: 'neutral',
    target: 'es2022',
    write: false,
  })
  const code = out.outputFiles[0].text
  return import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`)
}

const { isCredentialRejection } = await loadTs('functions/auth/password.ts')

test('#8449: a non-JSON or unreadable 400/401 body is never a credential rejection', () => {
  const faults = [
    [400, ''],
    [401, '   '],
    [401, '<html><body>WAF: invalid password attempt blocked</body></html>'],
    [400, '<html><body>user_not_found — see the edge rules</body></html>'],
    [401, 'invalid_credentials'],
    [400, '{"error_code":"invalid_credentials"'], // truncated JSON
    [400, 'null'],
    [401, '"invalid_credentials"'], // valid JSON, but a bare string
  ]
  for (const [status, body] of faults) {
    assert.equal(
      isCredentialRejection(status, body),
      false,
      `status=${status} body=${JSON.stringify(body)} must be a FAULT (503), not a credential rejection`,
    )
  }
})

test('#8449: a JSON envelope naming a credential failure is still a rejection', () => {
  const rejections = [
    [400, JSON.stringify({ error_code: 'invalid_credentials' })],
    [400, JSON.stringify({ error: 'invalid_grant' })],
    [400, JSON.stringify({ msg: 'Invalid login credentials' })],
    [400, JSON.stringify({ message: 'user_not_found' })],
    [401, JSON.stringify({ error_description: 'Invalid password' })],
  ]
  for (const [status, body] of rejections) {
    assert.equal(
      isCredentialRejection(status, body),
      true,
      `status=${status} body=${body} must be a credential rejection`,
    )
  }
  // Status discipline is unchanged: an edge/WAF 403 or a 5xx/429 is a fault
  // even when its envelope names a credential term.
  for (const [status, body] of [
    [403, JSON.stringify({ error_code: 'invalid_credentials' })],
    [500, JSON.stringify({ error_code: 'invalid_credentials' })],
    [429, JSON.stringify({ error_code: 'invalid_credentials' })],
    [401, JSON.stringify({ error_code: 'something_else' })],
  ]) {
    assert.equal(
      isCredentialRejection(status, body),
      false,
      `status=${status} body=${body} must be a FAULT (503)`,
    )
  }
})
