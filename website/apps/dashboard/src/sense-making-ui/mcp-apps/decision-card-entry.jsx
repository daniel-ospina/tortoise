import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './card.css'
import { DecisionRankingCard } from '../InlineCards.jsx'
import { configuredWorkspaceOrigins, safeWorkspaceUrl, subscribeHostToolResults } from './hostBridge.js'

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

  // The server injects its configured dashboard origin into this document's
  // <meta name="tortoise-workspace-origin">; the payload cannot authorize its own
  // origin (see hostBridge.js).
  const extraOrigins = configuredWorkspaceOrigins()

  return (
    <DecisionRankingCard
      payload={payload}
      workspaceUrl={safeWorkspaceUrl(payload.workspaceUrl ?? payload.workspace_url, extraOrigins)}
    />
  )
}

createRoot(document.getElementById('root')).render(<DecisionCardApp />)
