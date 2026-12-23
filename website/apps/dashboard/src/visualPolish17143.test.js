import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const indexCss = readFileSync(join(here, 'index.css'), 'utf8')
const tokensCss = readFileSync(join(here, 'sense-making-ui/tokens.css'), 'utf8')

test('#17143: compact Data Model cards stack the kicker and pack badge on two lines', () => {
  const rule = tokensCss.match(/\.sm-node\.sm-node-compact \.sm-node-top\s*\{([^}]*)\}/)
  assert.ok(rule, 'compact card header rule must exist')
  assert.match(rule[1], /flex-direction:\s*column/, 'kicker and badge must stack so neither clips mid-letter')
})

test('#17143: narrow dashboard nav fades its clipped right edge to signal horizontal scroll', () => {
  const media = indexCss.match(/@media \(max-width: 1180px\)\s*\{([\s\S]*?)\n\}/)
  assert.ok(media, 'the <=1180px header layout must exist')
  assert.match(media[1], /header\.dash-header nav\s*\{[^}]*mask-image:\s*linear-gradient\(to right/,
    'the scrollable nav needs a right-edge fade cue')
})
