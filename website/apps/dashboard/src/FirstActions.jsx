import { useId, useRef, useState, useEffect } from 'react'
import { InlineSpinner } from './LoadingIndicator.jsx'
import { buildMapHash } from './workspaceRoute.js'

const mapDescription = {
  idle: 'Explore your products and features, or add your website to get started.',
  loading: 'We’re reading your website. Open the map now to see it take shape.',
  done: 'We’ve read your website. Explore what’s on your map so far.',
  error: 'We couldn’t confirm the website import. Open the map to see what’s there.',
}

export function FirstActions({ orgId, websiteStatus, options, selected, onSelect, children }) {
  const [expanded, setExpanded] = useState(false)
  const panel = useId()
  const questions = useRef(null)
  useEffect(() => {
    if (expanded) questions.current?.scrollIntoView?.({ block: 'nearest' })
  }, [expanded])
  const mapHref = '/' + buildMapHash({ kind: 'spine', orgId })
  function promptButton(opt) {
    return (
      <button key={opt.id} type="button"
        className={'decide-prompt-chip' + (selected === opt.id ? ' active' : '')}
        aria-pressed={selected === opt.id} onClick={() => onSelect(opt.id)}>
        {opt.label}
      </button>
    )
  }
  return (
    <>
      <div className="first-actions">
        <button type="button" aria-label="Make a decision" aria-expanded={expanded}
          aria-controls={panel} onClick={() => setExpanded(!expanded)}>
          <svg viewBox="0 0 48 36" aria-hidden="true">
            <path d="M9 18C24 18 18 6 34 6M9 18C24 18 18 30 34 30" />
            <circle cx="6" cy="18" r="3"/><circle cx="38" cy="6" r="4"/><circle cx="38" cy="30" r="4"/>
          </svg>
          <strong>Make a decision</strong>
          <span>Weigh options with your agent and save your reasoning in Tortoise Decide.</span>
          <small>{expanded ? 'Hide prompts ↑' : 'Choose a prompt ↓'}</small>
        </button>
        <a href={mapHref} target="_blank" rel="noopener noreferrer"
          aria-label="See the map of my business (opens in a new tab)" aria-describedby={panel + '-status'}>
          <svg viewBox="0 0 48 36" aria-hidden="true">
            <path d="M8 13L22 5 40 13 33 30 14 30ZM8 13L24 18 40 13M22 5L24 18 33 30M14 30L24 18" />
            {[[8,13],[22,5],[40,13],[33,30],[14,30],[24,18]].map(([x,y]) =>
              <circle key={x} cx={x} cy={y} r="3"/>)}
          </svg>
          <strong>See the map of my business</strong>
          <span id={panel + '-status'} role="status">
            {websiteStatus === 'loading' && <InlineSpinner />}
            {mapDescription[websiteStatus]}
          </span>
          <small>Opens in a new tab ↗</small>
        </a>
      </div>
      <div id={panel} hidden={!expanded}>
        <p className="dim">Choose a question to update the prompt below. Copy the prompt into your agent and make it your own.</p>
        <div ref={questions} className="decide-prompt-switcher" role="group" aria-label="Starter prompts">
          {options.filter(opt => opt.id !== 'seed').map(promptButton)}
          <span className="dim small">Or start with context from your repository</span>
          {options.filter(opt => opt.id === 'seed').map(promptButton)}
        </div>
        {expanded && children}
      </div>
    </>
  )
}
