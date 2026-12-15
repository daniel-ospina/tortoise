// demandCaptureRender.test.js — #15900: the App wiring the DOM picker test
// cannot see (it renders MemorySources directly). Checks that the selected
// Organization and shared session reach BOTH live mounts through the one
// shared prop bundle, and that the App seams pin the requests.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const src = readFileSync(join(here, 'main.jsx'), 'utf8')

test('#15900: the shared bundle gives both mounts the selected Organization and demand session', () => {
  const start = src.indexOf('const memorySourcesProps = {')
  assert.ok(start > -1)
  const end = src.indexOf('\n  }\n', start)
  const bundle = src.slice(start, end)
  assert.match(bundle, /demandOrgId:\s*currentOrgId/)
  assert.match(bundle, /demandMemberId:\s*sessionMetaRef\.current\?\.id/)
  assert.match(bundle, /demandSession,/)
  assert.match(bundle, /loadDemandHistory,/)
  assert.match(bundle, /recordDemandClick,/)
  assert.match(src, /async function recordDemandClick\(\{[^}]*orgId[^}]*\}\)/)
  assert.match(src, /recordDemand\(\{[^}]*orgId[^}]*request: api/)
  assert.match(src, /async function loadDemandHistory\(\{[^}]*orgId[^}]*\}\)/)
  assert.match(src, /readDemand\(\{[^}]*orgId[^}]*request: api/)
  assert.match(src, /if \(!authed\) setDemandSession\(createDemandSession\(\)\)/)
})
