// demandCaptureRender.test.js — #15900: structural verification via Babel AST
// that the selected Organization and shared session reach both live mounts of
// MemorySources through memorySourcesProps, and App binds recordDemand /
// readDemand + resets the demand session on sign-out.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { stripComments } from './testSupport.js'
import { parseModule } from './wizardRenderedCopy.js'

const here = dirname(fileURLToPath(import.meta.url))
const code = stripComments(readFileSync(join(here, 'main.jsx'), 'utf8'))
const ast = parseModule(code)

function walkAst(node, visit) {
  if (!node || typeof node !== 'object') return
  visit(node)
  for (const key of Object.keys(node)) {
    if (key === 'loc' || key === 'start' || key === 'end' || key === 'extra') continue
    const val = node[key]
    if (Array.isArray(val)) {
      for (const item of val) walkAst(item, visit)
    } else if (val && typeof val.type === 'string') {
      walkAst(val, visit)
    }
  }
}

function propValueName(objExpr, propName) {
  for (const prop of objExpr.properties || []) {
    if (prop.type !== 'ObjectProperty') continue
    const key = prop.key && (prop.key.name ?? prop.key.value)
    if (key !== propName) continue
    return prop.value
  }
  return null
}

test('#15900: memorySourcesProps forwards Organization, member, session, and request seams', () => {
  let bundle = null
  walkAst(ast, (node) => {
    if (node.type === 'VariableDeclarator' && node.id?.name === 'memorySourcesProps'
      && node.init?.type === 'ObjectExpression') {
      bundle = node.init
    }
  })
  assert.ok(bundle, 'memorySourcesProps object literal exists in main.jsx')
  assert.equal(propValueName(bundle, 'demandOrgId')?.name, 'currentOrgId')
  assert.equal(propValueName(bundle, 'demandOrgName')?.name, 'currentOrgName')
  assert.ok(propValueName(bundle, 'demandMemberId'), 'demandMemberId is wired')
  for (const name of ['demandSession', 'loadDemandHistory', 'recordDemandClick']) {
    assert.equal(propValueName(bundle, name)?.name, name, `memorySourcesProps carries ${name}`)
  }

  let hasRecordDemandCall = false
  let hasReadDemandCall = false
  let resetsSessionOnLogout = false
  walkAst(ast, (node) => {
    if (node.type === 'CallExpression' && node.callee?.name === 'recordDemand') hasRecordDemandCall = true
    if (node.type === 'CallExpression' && node.callee?.name === 'readDemand') hasReadDemandCall = true
    if (node.type === 'IfStatement') {
      const testSlice = code.slice(node.test.start, node.test.end).trim()
      const consSlice = code.slice(node.consequent.start, node.consequent.end)
      if (testSlice === '!authed' && consSlice.includes('setDemandSession') && consSlice.includes('createDemandSession')) {
        resetsSessionOnLogout = true
      }
    }
  })
  assert.equal(hasRecordDemandCall, true, 'App wires recordDemandClick -> recordDemand')
  assert.equal(hasReadDemandCall, true, 'App wires loadDemandHistory -> readDemand')
  assert.equal(resetsSessionOnLogout, true, 'App resets demandSession when !authed')
})
