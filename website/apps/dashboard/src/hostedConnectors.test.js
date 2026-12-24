import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildPreviewSignature,
  canConfirmConnectorConfig,
  connectorStatusLabel,
  connectorTileStatus,
  formatConnectorMetricValue,
  initialMethodId,
  isMethodFormComplete,
  isUnsupportedCatalogFailure,
  parseHostedConnectorReturn,
  safeConnectorApiPath,
  safeExternalRedirect,
  stripHostedConnectorHash,
  stripHostedConnectorParams,
} from './hostedConnectors.js'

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
  assert.equal(connectorStatusLabel({ connected: true, configured: false }), 'Finish setup')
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

test('confirm gate requires explicit choice, nothing_saved preview, and matching signature', () => {
  const fields = [{ name: 'project_id', required: true }, { name: 'anchor', required: true }]
  const values = { project_id: '42', anchor: null }
  const sig = buildPreviewSignature(values)
  assert.equal(
    canConfirmConnectorConfig({ fields, values, preview: { nothing_saved: true }, previewSignature: sig }),
    false,
  )
  const complete = { project_id: '42', anchor: 'entry' }
  const completeSig = buildPreviewSignature(complete)
  assert.equal(
    canConfirmConnectorConfig({ fields, values: complete, preview: null, previewSignature: completeSig }),
    false,
  )
  assert.equal(
    canConfirmConnectorConfig({ fields, values: complete, preview: { nothing_saved: false }, previewSignature: completeSig }),
    false,
  )
  assert.equal(
    canConfirmConnectorConfig({ fields, values: complete, preview: { nothing_saved: true }, previewSignature: completeSig }),
    true,
  )
  // Changing any field invalidates preview
  assert.equal(
    canConfirmConnectorConfig({
      fields,
      values: { ...complete, anchor: 'completion' },
      preview: { nothing_saved: true },
      previewSignature: completeSig,
    }),
    false,
  )
})

test('formatting, HTTPS redirect safety, and unsupported catalog check', () => {
  assert.match(formatConnectorMetricValue({ value: 4410, currency: 'GBP', exponent: 2 }), /44\.10/)
  assert.equal(formatConnectorMetricValue({ value: 6250, unit: 'bp' }), '62.50%')
  assert.equal(formatConnectorMetricValue({ value: null, status: 'pending' }), 'Pending')
  assert.equal(safeExternalRedirect('https://example.com/oauth'), 'https://example.com/oauth')
  assert.equal(safeExternalRedirect('http://example.com/oauth'), null)
  assert.equal(safeExternalRedirect('javascript:alert(1)'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/alpha/preview'), '/v1/connectors/alpha/preview')
  assert.equal(safeConnectorApiPath('https://evil.example/v1/connectors/alpha'), null)
  assert.equal(safeConnectorApiPath('//evil.example/v1/connectors/alpha'), null)
  assert.equal(safeConnectorApiPath('/v1/connectors/../secrets'), null)
  assert.equal(safeConnectorApiPath('/v1/other/endpoint'), null)
  assert.equal(isUnsupportedCatalogFailure({ status: 404 }), true)
  assert.equal(isUnsupportedCatalogFailure({ upstreamStatus: 501 }), true)
  assert.equal(isUnsupportedCatalogFailure({ status: 500 }), false)
})
