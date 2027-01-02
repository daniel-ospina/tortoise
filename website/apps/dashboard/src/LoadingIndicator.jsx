// #18083: shared inline loading indicator for async onboarding/wizard actions.
//
// The graphic is decorative (aria-hidden) — the surrounding button or region
// carries aria-busy / role="status" so the wait is announced once, not twice.
// The animation lives in index.css and is removed under
// `@media (prefers-reduced-motion: reduce)`, matching OrganizationLoading.css.
export function InlineSpinner({ className = '' } = {}) {
  return (
    <span
      className={'inline-spinner' + (className ? ` ${className}` : '')}
      aria-hidden="true"
    />
  )
}
