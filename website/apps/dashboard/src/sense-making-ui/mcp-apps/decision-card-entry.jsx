import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import '../tokens.css'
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

  return (
    <DecisionRankingCard
      payload={payload}
      workspaceUrl={safeWorkspaceUrl(payload.workspaceUrl ?? payload.workspace_url)}
    />
  )
}

createRoot(document.getElementById('root')).render(<DecisionCardApp />)
