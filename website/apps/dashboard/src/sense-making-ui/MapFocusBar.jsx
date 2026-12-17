import { useMemo } from 'react'
import { sanitizeDisplayText } from './vocabulary.js'

const DEFAULT_LIFECYCLES = [
  { value: 'active', label: 'Active' },
  { value: 'include_drafts', label: 'Include drafts' },
  { value: 'include_completed', label: 'Include completed' },
  { value: 'all', label: 'All items' },
]

function normalizeOptions(list) {
  if (!Array.isArray(list)) return []
  return list
    .filter((item) => item && (item.id || item.value))
    .map((item) => ({
      value: String(item.id ?? item.value),
      label: sanitizeDisplayText(item.label || item.title || String(item.id ?? item.value), 'Item'),
      source: item.source || null,
    }))
}

function ensureSelectedPresent(items, selectedValue) {
  if (!selectedValue) return items
  if (items.some((item) => item.value === selectedValue)) return items
  return [{ value: selectedValue, label: sanitizeDisplayText(selectedValue, selectedValue), source: null }, ...items]
}

export function MapFocusBar({
  options = null,
  filters = {},
  onChange = null,
  onClear = null,
  loading = false,
}) {
  const product = filters?.product || ''
  const segment = filters?.segment || ''
  const owner = filters?.owner || ''
  const lifecycle = filters?.lifecycle || 'active'

  const products = useMemo(
    () => ensureSelectedPresent(normalizeOptions(options?.products), product),
    [options?.products, product],
  )
  const segments = useMemo(
    () => ensureSelectedPresent(normalizeOptions(options?.segments), segment),
    [options?.segments, segment],
  )
  const owners = useMemo(
    () => ensureSelectedPresent(normalizeOptions(options?.owners), owner),
    [options?.owners, owner],
  )
  const lifecycles = useMemo(() => {
    const raw = Array.isArray(options?.lifecycles) && options.lifecycles.length > 0
      ? options.lifecycles.map((item) => ({
          value: String(item.value),
          label: item.value === 'active' ? 'Active' : sanitizeDisplayText(item.label || item.value, item.value),
        }))
      : DEFAULT_LIFECYCLES
    return ensureSelectedPresent(raw, lifecycle)
  }, [options?.lifecycles, lifecycle])

  const activeCount =
    (product ? 1 : 0) +
    (segment ? 1 : 0) +
    (owner ? 1 : 0) +
    (lifecycle && lifecycle !== 'active' ? 1 : 0)

  const handleField = (key, rawValue) => {
    if (typeof onChange !== 'function') return
    if (key === 'lifecycle') {
      onChange({ lifecycle: rawValue === 'active' ? null : rawValue })
      return
    }
    onChange({ [key]: rawValue || null })
  }

  return (
    <div className="sm-focus-bar" role="region" aria-label="Focus filters">
      <div className="sm-focus-fields">
        <label className="sm-focus-field">
          <span>Product / Area</span>
          <select
            className="sm-select"
            aria-label="Filter by product or area"
            value={product}
            disabled={loading && products.length === 0}
            onChange={(e) => handleField('product', e.target.value)}
          >
            <option value="">All products &amp; areas</option>
            {products.map((item) => (
              <option key={item.value} value={item.value}>
                {item.source === 'topic' ? `${item.label} (Topic)` : item.label}
              </option>
            ))}
          </select>
        </label>

        <label className="sm-focus-field">
          <span>Customer Segment</span>
          <select
            className="sm-select"
            aria-label="Filter by customer segment"
            value={segment}
            disabled={loading && segments.length === 0}
            onChange={(e) => handleField('segment', e.target.value)}
          >
            <option value="">All segments</option>
            {segments.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>

        <label className="sm-focus-field">
          <span>Owner / Team</span>
          <select
            className="sm-select"
            aria-label="Filter by owner or team"
            value={owner}
            disabled={loading && owners.length === 0}
            onChange={(e) => handleField('owner', e.target.value)}
          >
            <option value="">All owners &amp; teams</option>
            {owners.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>

        <label className="sm-focus-field">
          <span>Lifecycle</span>
          <select
            className="sm-select"
            aria-label="Filter by lifecycle"
            value={lifecycle}
            onChange={(e) => handleField('lifecycle', e.target.value)}
          >
            {lifecycles.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
      </div>

      {activeCount > 0 && (
        <div className="sm-focus-actions">
          <span className="sm-pill accent">
            {activeCount} {activeCount === 1 ? 'filter' : 'filters'}
          </span>
          {typeof onClear === 'function' && (
            <button type="button" className="sm-chip-btn sm-btn-xs" onClick={onClear}>
              Clear filters
            </button>
          )}
        </div>
      )}
    </div>
  )
}
