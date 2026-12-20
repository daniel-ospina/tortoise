export function projectionStatusBannerCopy(status) {
  if (!status) return null
  if (status.cache_degraded) {
    return 'Live graph view is catching up — recent changes are safely saved and will appear shortly.'
  }
  if (status.partial_cache) {
    return 'Showing active working memory — older archived items remain safely saved and will load on demand.'
  }
  return null
}

export function ProjectionStatusBanner({ status }) {
  const copy = projectionStatusBannerCopy(status)
  if (!copy) return null
  const kind = status.cache_degraded ? 'cache_degraded' : 'partial_cache'
  return (
    <div
      className="sm-banner"
      role="status"
      aria-live="polite"
      data-projection-status={kind}
    >
      <span>{copy}</span>
    </div>
  )
}
