import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './card.css'
import { DecisionRankingCard } from '../InlineCards.jsx'
import { safeWorkspaceUrl, subscribeHostToolResults } from './hostBridge.js'

function DecisionCardApp() {
  const [payload, setPayload] = useState(null)

  useEffect(() => subscribeHostToolResults(setPayload), [])

  if (!payload) {
    return (
      <div className="sm-inline-card">
        <span className="sm-dim">Waiting for Tortoise decision result…</span>
      </div>
    )
  }

  // The server emits the origin it built the deep link for (`TORTOISE_DASHBOARD_URL`
  // custom / self-host domains included); thread it as an explicit allowlist entry so
  // the URL guard keeps rejecting anything that is not an allowlisted or configured origin.
  const extraOrigins = [payload.workspaceOrigin ?? payload.workspace_origin].filter(Boolean)

  return (
    <DecisionRankingCard
      payload={payload}
      workspaceUrl={safeWorkspaceUrl(payload.workspaceUrl ?? payload.workspace_url, extraOrigins)}
    />
  )
}

createRoot(document.getElementById('root')).render(<DecisionCardApp />)
