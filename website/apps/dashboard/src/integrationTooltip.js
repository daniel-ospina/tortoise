// integrationTooltip.js — the integration-tile tooltip AFFORDANCE extracted from
// `MemorySources` (#16045).
//
// WHY A MODULE. The tooltip dismiss/association behaviour (hover/leave,
// focus/blur, and the document-level Escape that satisfies WCAG 2.1 SC 1.4.13
// "dismissible") used to live as three inline statements in `main.jsx`'s
// `MemorySources` — two `useState`s and one `useEffect`. `main.jsx` is the whole
// application, and `node --test` cannot execute it, so the only guard was a
// STATIC source pin (`integrationsGridRender.test.js`'s `#16013` row), which can
// see the STRUCTURE (`role="tooltip"`, the `aria-describedby` id binding, the
// sibling placement) but never the BEHAVIOUR — the handlers and the
// re-arm-on-leave state machine. Rounds 1 and 2 of the #16037 review each
// shipped a green suite with broken tooltip behaviour, so the structure pin
// alone was measured twice to be blind here.
//
// This hook IS the behaviour, in a module the DOM lane can import and render.
// `integrationTooltipDom.test.jsx` renders `MemorySources` (which consumes this
// hook) and exercises hover-dismiss-rearm and focus-dismiss-rearm, plus the
// JSX↔CSS `data-tooltip-dismissed` contract that `index.css`'s
// `:not([data-tooltip-dismissed='true'])` reveal rules gate on.
import * as React from 'react'

// The shared dismiss/rearm state machine for every integration tile's tooltip.
// ONE hover/focus episode at a time (the pointer can hover one cell; the
// keyboard focus sits on one tile), so the dismissed/hovered tile key is a
// single value, exactly as it was when it lived inline in `MemorySources`.
export function useIntegrationTooltip() {
  const [dismissed, setDismissed] = React.useState(null)
  const [hovered, setHovered] = React.useState(null)

  // SC 1.4.13 "dismissible", HOVER path: the tile's own `onKeyDown` fires only
  // when the tile has keyboard FOCUS, and hovering a button does not focus it —
  // so Escape would do nothing for the pointer user, who is exactly the one a
  // hover tooltip is shown to. While a tooltip tile is hovered, listen at the
  // document and close it there. (The source modal's own Escape listener is
  // separate and is registered only while `sourceModalArmed`, and no tile is
  // hoverable then.)
  React.useEffect(() => {
    if (!hovered || typeof document === 'undefined') return undefined
    const onKeyDown = (e) => { if (e.key === 'Escape') setDismissed(hovered) }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [hovered])

  return {
    // The `data-tooltip-dismissed` attribute value for one cell: `'true'` while
    // THIS tile is dismissed, else `undefined` (the attribute is omitted, so the
    // cell reads as re-armed and `index.css`'s reveal rules apply). The name of
    // the attribute is a literal in `main.jsx`, and `index.css` gates the reveal
    // on `:not([data-tooltip-dismissed='true'])`; `integrationTooltipDom.test.jsx`
    // pins BOTH sides of that name so a one-sided rename reddens the DOM lane.
    dismissedAttr: (key, hasTooltip) => (hasTooltip && dismissed === key ? 'true' : undefined),
    hover: (key) => { setHovered(key) },
    // Re-arm on leave: a tooltip is dismissed for THIS hover/focus episode, not
    // forever — WCAG 2.1's "persistent" requirement is that it stays until
    // dismissed or the trigger is no longer hovered/focused.
    leave: (key) => {
      setHovered((cur) => (cur === key ? null : cur))
      setDismissed((cur) => (cur === key ? null : cur))
    },
    dismiss: (key) => { setDismissed(key) },
    // Re-arm on the next focus: re-focusing the tile shows the tooltip again.
    clear: (key) => { setDismissed((cur) => (cur === key ? null : cur)) },
  }
}
