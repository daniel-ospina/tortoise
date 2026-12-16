import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import '../tokens.css'
import { EntitySummaryCard, GoalCascadeCard } from '../InlineCards.jsx'
import { safeWorkspaceUrl, subscribeHostToolResults } from './hostBridge.js'

function GoalCascadeCardApp() {
  const [payload, setPayload] = useState(null)

  useEffect(() => subscribeHostToolResults(setPayload), [])

  if (!payload) {
    return (
      <div className="sm-inline-card">
        <span className="sm-dim">Waiting for Tortoise entity result…</span>
      </div>
    )
  }

  const workspaceUrl = safeWorkspaceUrl(payload.workspaceUrl ?? payload.workspace_url)
  if (payload.kind === 'goal_cascade' || payload.root) {
    return <GoalCascadeCard payload={payload} workspaceUrl={workspaceUrl} />
  }
  return <EntitySummaryCard payload={payload} workspaceUrl={workspaceUrl} />
}

createRoot(document.getElementById('root')).render(<GoalCascadeCardApp />)
