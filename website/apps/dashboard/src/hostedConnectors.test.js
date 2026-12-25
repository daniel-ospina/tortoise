import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildPreviewSignature,
  canConfirmConnectorConfig,
  connectorStatusLabel,
  connectorTileStatus,
  consumeHostedOAuthTx,
  formatConnectorMetricValue,
  initialMethodId,
  isMethodFormComplete,
  isUnsupportedCatalogFailure,
  oauthTxStorageKey,
  parseHostedConnectorReturn,
  peekHostedOAuthTx,
  safeConnectorApiPath,
  safeExternalRedirect,
  saveHostedOAuthTx,
  stripHostedConnectorHash,
  stripHostedConnectorParams,
} from './hostedConnectors.js'

function createMemoryStorage() {
  const map = new Map()
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)) },
    removeItem: (k) => { map.delete(k) },
  }
}

test('parseHostedConnectorReturn validates slug and status and strips params cleanly', () => {
  assert.deepEqual(
    parseHostedConnectorReturn('?hosted_connector=alpha_feed&status=connected&tab=settings'),
    { sourceType: 'alpha_feed', status: 'connected', reason: null },
  )
  assert.deepEqual(
    parseHostedConnectorReturn('?hosted_connector=beta_feed&status=error&reason=access_denied'),
    { sourceType: 'beta_feed', status: 'error', reason: 'access_denied' },
  )
  assert.equal(parseHostedConnectorReturn('?hosted_connector=BAD!&status=connected'), null)
  assert.equal(parseHostedConnectorReturn('?hosted_connector=alpha_feed&status=unknown'), null)
  assert.equal(
    stripHostedConnectorParams('?hosted_connector=alpha_feed&status=connected&tab=settings'),
    '?tab=settings',
  )
  assert.equal(stripHostedConnectorParams('?hosted_connector=alpha_feed&status=connected'), '')
  const packed = encodeURIComponent('source_type=alpha_feed&code=c1&state=s1')
  assert.deepEqual(
    parseHostedConnectorReturn('', `#hosted_oauth_return=${packed}`),
    { sourceType: 'alpha_feed', status: 'oauth_callback', code: 'c1', state: 's1' },
  )
  assert.equal(stripHostedConnectorHash(`#hosted_oauth_return=${packed}`), '')
})

test('status, default method, and form completeness helpers', () => {
  assert.equal(connectorTileStatus({ connected: false }), 'not-connected')
  assert.equal(connectorStatusLabel({ connected: false }), 'Set up')
  assert.equal(connectorTileStatus({ connected: true, configured: false }), 'needs-setup')
  assert.equal(connectorStatusLabel({ connected: true, configured: false }), 'Complete setup')
  assert.notEqual(connectorStatusLabel({ connected: true, configured: false }), 'Finish setup')
  assert.equal(connectorTileStatus({ connected: true, configured: true }), 'connected')
  assert.equal(connectorStatusLabel({ connected: true, configured: true }), 'Connected')

  const c = {
    connection_methods: [
      { id: 'self_hosted', recommended: false, available: true },
      { id: 'cloud', recommended: true, available: true },
    ],
  }
  assert.equal(initialMethodId(c), 'cloud')

  const m = { fields: [{ name: 'host', required: true }, { name: 'note', required: false }] }
  assert.equal(isMethodFormComplete(m, { host: '   ' }), false)
  assert.equal(isMethodFormComplete(m, { host: 'https://example.com' }), true)
})

test('confirm gate requires explicit choice, nothing_saved preview, preview_ticket, and matching signature', () => {
  const fields = [{ name: 'project_id', required: true }, { name: 'anchor', required: true }]
  const values = { project_id: '42', anchor: null }
  const sig = buildPreviewSignature(values)
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values,
      preview: { nothing_saved: true, preview_ticket: 't1' },
      previewSignature: sig,
    }),
    false,
  )
  const complete = { project_id: '42', anchor: 'entry' }
  const completeSig = buildPreviewSignature(complete)
  assert.equal(
    canConfirmConnectorConfig({ fields, values: complete, preview: null, previewSignature: completeSig }),
    false,
  )
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values: complete,
      preview: { nothing_saved: false, preview_ticket: 't1' },
      previewSignature: completeSig,
    }),
    false,
  )
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values: complete,
      preview: { nothing_saved: true },
      previewSignature: completeSig,
    }),
    false,
  )
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values: complete,
      preview: { nothing_saved: true, preview_ticket: '   ' },
      previewSignature: completeSig,
    }),
    false,
  )
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values: complete,
      preview: { nothing_saved: true, preview_ticket: 't1' },
      previewSignature: completeSig,
    }),
    true,
  )
  // Changing any field invalidates preview
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values: { ...complete, anchor: 'completion' },
      preview: { nothing_saved: true, preview_ticket: 't1' },
      previewSignature: completeSig,
    }),
    false,
  )
})

test('oauth tx storage helpers bind org and surface with single-use removal', () => {
  const storage = createMemoryStorage()
  assert.equal(oauthTxStorageKey('alpha_feed'), 'hosted_oauth_tx:alpha_feed')
  assert.equal(oauthTxStorageKey('BAD!'), null)

  assert.equal(saveHostedOAuthTx(storage, { sourceType: 'BAD!', tx: 'tx1', orgId: 'org_1' }), false)
  assert.equal(saveHostedOAuthTx(storage, { sourceType: 'alpha_feed', tx: '  ', orgId: 'org_1' }), false)
  assert.equal(saveHostedOAuthTx(storage, { sourceType: 'alpha_feed', tx: 'tx1', orgId: '' }), false)
  assert.equal(
    saveHostedOAuthTx(storage, { sourceType: 'alpha_feed', tx: 'tx_abc', orgId: 'org_1', surface: 'wizard' }),
    true,
  )

  // Peek is non-destructive
  assert.deepEqual(peekHostedOAuthTx(storage, 'alpha_feed'), {
    tx: 'tx_abc',
    orgId: 'org_1',
    surface: 'wizard',
  })
  // Consume succeeds once and removes entry
  assert.deepEqual(
    consumeHostedOAuthTx(storage, { sourceType: 'alpha_feed', expectedOrgId: 'org_1' }),
    { ok: true, tx: 'tx_abc', orgId: 'org_1', surface: 'wizard' },
  )
  assert.equal(storage.getItem(oauthTxStorageKey('alpha_feed')), null)
  assert.deepEqual(
    consumeHostedOAuthTx(storage, { sourceType: 'alpha_feed', expectedOrgId: 'org_1' }),
    { ok: false, reason: 'missing' },
  )

  // Wrong org refuses and still removes entry
  saveHostedOAuthTx(storage, { sourceType: 'alpha_feed', tx: 'tx_xyz', orgId: 'org_1', surface: 'settings' })
  assert.deepEqual(
    consumeHostedOAuthTx(storage, { sourceType: 'alpha_feed', expectedOrgId: 'org_2' }),
    { ok: false, reason: 'org_mismatch', expectedOrgId: 'org_2', actualOrgId: 'org_1' },
  )
  assert.equal(storage.getItem(oauthTxStorageKey('alpha_feed')), null)

  // Wrong surface refuses and still removes entry
  saveHostedOAuthTx(storage, { sourceType: 'alpha_feed', tx: 'tx_surf', orgId: 'org_1', surface: 'wizard' })
  assert.deepEqual(
    consumeHostedOAuthTx(storage, { sourceType: 'alpha_feed', expectedOrgId: 'org_1', expectedSurface: 'settings' }),
    { ok: false, reason: 'surface_mismatch', expectedSurface: 'settings', actualSurface: 'wizard' },
  )
  assert.equal(storage.getItem(oauthTxStorageKey('alpha_feed')), null)

  // Corrupt JSON is rejected and removed
  storage.setItem(oauthTxStorageKey('alpha_feed'), '{not-json')
  assert.equal(peekHostedOAuthTx(storage, 'alpha_feed'), null)
  assert.deepEqual(
    consumeHostedOAuthTx(storage, { sourceType: 'alpha_feed', expectedOrgId: 'org_1' }),
    { ok: false, reason: 'missing' },
  )
  assert.equal(storage.getItem(oauthTxStorageKey('alpha_feed')), null)
})

test('formatting, HTTPS redirect safety, encoded traversal rejection, and unsupported catalog check', () => {
  assert.match(formatConnectorMetricValue({ value: 4410, currency: 'GBP', exponent: 2 }), /44[.,]10/)
  assert.equal(formatConnectorMetricValue({ value: 6250, unit: 'bp' }), '62.50%')
  assert.equal(formatConnectorMetricValue({ value: null, status: 'pending' }), 'Pending')
  assert.equal(safeExternalRedirect('https://example.com/oauth'), 'https://example.com/oauth')
  assert.equal(safeExternalRedirect('http://example.com/oauth'), null)
  assert.equal(safeExternalRedirect('javascript:alert(1)'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/alpha/preview'), '/v1/connectors/alpha/preview')
  assert.equal(safeConnectorApiPath('/v1/connectors/alpha/preview?limit=10'), '/v1/connectors/alpha/preview?limit=10')
  assert.equal(safeConnectorApiPath('https://evil.example/v1/connectors/alpha'), null)
  assert.equal(safeConnectorApiPath('//evil.example/v1/connectors/alpha'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/../secrets'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/%2e%2e/secrets'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/%2E%2E/%2E%2E/admin'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/alpha%2f..%2fsecrets'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/alpha%5c..'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/alpha#frag'), null)
  assert.equal(safeConnectorApiPath('/v1/other/endpoint'), null)
  assert.equal(isUnsupportedCatalogFailure({ status: 404 }), true)
  assert.equal(isUnsupportedCatalogFailure({ upstreamStatus: 501 }), true)
  assert.equal(isUnsupportedCatalogFailure({ status: 500 }), false)
})
