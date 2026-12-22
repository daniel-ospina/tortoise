import { expect, test } from 'vitest'
import { render } from '@testing-library/react'
import { OrganizationLoading } from './OrganizationLoading.jsx'

test('organization creation announces the real wait independently of its decorative animation', () => {
  const view = render(<OrganizationLoading />)
  const status = view.getByRole('status')
  expect(status.textContent).toContain('Creating your organization')
  expect(status.querySelector('svg[aria-hidden="true"]')).toBeTruthy()
  expect(view.queryByRole('progressbar')).toBeNull()

  view.rerender(<h1>Choose how you’ll use Tortoise</h1>)
  expect(view.queryByRole('status')).toBeNull()
  expect(view.container.querySelector('svg')).toBeNull()
  view.unmount()
})
