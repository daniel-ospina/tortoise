import { test } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const uiDir = join(here, 'sense-making-ui')

function walkFiles(dir) {
  if (!existsSync(dir)) return []
  const out = []
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, ent.name)
    if (ent.isDirectory()) out.push(...walkFiles(full))
    else if (/\.(js|jsx|css)$/.test(ent.name)) out.push(full)
  }
  return out
}

const FORBIDDEN_DOM_SINKS = [
  /dangerouslySetInnerHTML\b/,
  /\.innerHTML\s*=/,
  /\.outerHTML\s*=/,
  /document\.write\s*\(/,
]

const FORBIDDEN_UI_JARGON = [
  'measuredBy',
  'hasTarget',
  'hasPart',
  'dependsOn',
  'consideredIn',
  'selectedIn',
  'opposes',
  'challenges',
  'workspace',
]

test('sense-making-ui modules exist and contain zero raw HTML DOM injection sinks', () => {
  const files = walkFiles(uiDir).filter((f) => /\.(js|jsx)$/.test(f))
  assert.ok(files.length >= 6, `expected sense-making-ui component files under ${uiDir}, found ${files.length}`)
  for (const file of files) {
    const src = readFileSync(file, 'utf8')
    for (const pattern of FORBIDDEN_DOM_SINKS) {
      assert.doesNotMatch(src, pattern, `${file} must never use unsafe HTML injection (${pattern})`)
    }
  }
})

test('MCP App card entries read the allowed origin from the served <meta>, never from the payload', () => {
  for (const name of ['decision-card-entry.jsx', 'goal-cascade-card-entry.jsx']) {
    const src = readFileSync(join(uiDir, 'mcp-apps', name), 'utf8')
    assert.doesNotMatch(
      src,
      /workspaceOrigin|workspace_origin/,
      `${name} must not authorize a workspace origin from the message payload`,
    )
    assert.match(
      src,
      /configuredWorkspaceOrigins\s*\(/,
      `${name} must read the server-injected configured origins`,
    )
  }
})

test('sense-making-ui vocabulary emits user-facing labels free of backend jargon and banned words', () => {
  const vocabPath = join(uiDir, 'vocabulary.js')
  assert.ok(existsSync(vocabPath), 'vocabulary.js must exist')
  const vocabSrc = readFileSync(vocabPath, 'utf8')
  const stringLiterals = [...vocabSrc.matchAll(/:\s*['"`]([^'"`]+)['"`]/g)].map((m) => m[1])
  assert.ok(stringLiterals.length >= 5, 'expected canonical label entries in vocabulary.js')
  for (const label of stringLiterals) {
    for (const bad of FORBIDDEN_UI_JARGON) {
      assert.ok(
        !new RegExp(`\\b${bad}\\b`, 'i').test(label),
        `user-facing vocabulary label ${JSON.stringify(label)} must not contain banned term ${JSON.stringify(bad)}`,
      )
    }
  }
})
