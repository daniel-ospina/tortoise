import { useEffect, useMemo, useState } from 'react'
import { SpatialCanvas } from './SpatialCanvas.jsx'
import {
  GoalWorkBranchPanel,
  InlineOwnerEditor,
  InlineTitleEditor,
} from './GraphInlineEditors.jsx'
import {
  computeLineage,
  layoutPeopleGoalsGraph,
  layoutPersonFocusMindMap,
} from './layoutEngine.js'
import { sanitizeDisplayText, statusBadgeForNode } from './vocabulary.js'

export function PeopleGoalsGraph({
  peopleData = null,
  canWrite = false,
  externalInspector = null,
  pickMode = null,
  includeDrafts = false,
  mutationRev = 0,
  loadingMoreDirectWork = false,
  onSelectPerson = null,
  onBackToOverview = null,
  onLoadMoreDirectWork = null,
  onGetGoalWorkItems = null,
  onZoomGoal = null,
  onOpenEntity = null,
  onOpenHistory = null,
  onOpenConnect = null,
  onPatchEntity = null,
  onLinkRelation = null,
  onUnlinkRelation = null,
  onSearch = null,
  onPromoteEntity = null,
  onRetractEntity = null,
}) {
  const isFocus = peopleData?.mode === 'focus' && Boolean(peopleData?.person?.id)
  const [hoveredNodeId, setHoveredNodeId] = useState(null)
  const [selectedGoal, setSelectedGoal] = useState(null)

  const focusKey = isFocus ? `focus:${peopleData.person.id}` : 'overview'
  useEffect(() => {
    setSelectedGoal(null)
    setHoveredNodeId(null)
  }, [focusKey])

  const people = useMemo(
    () => (Array.isArray(peopleData?.people) ? peopleData.people : []),
    [peopleData?.people],
  )
  const goals = useMemo(
    () => (Array.isArray(peopleData?.goals) ? peopleData.goals : []),
    [peopleData?.goals],
  )
  const ownershipEdges = useMemo(
    () => (Array.isArray(peopleData?.ownership_edges) ? peopleData.ownership_edges : []),
    [peopleData?.ownership_edges],
  )
  const goalEdges = useMemo(
    () => (Array.isArray(peopleData?.goal_edges) ? peopleData.goal_edges : []),
    [peopleData?.goal_edges],
  )
  const unownedGoalIds = useMemo(
    () => (Array.isArray(peopleData?.unowned_goal_ids) ? peopleData.unowned_goal_ids : []),
    [peopleData?.unowned_goal_ids],
  )
  const unattachedAgents = useMemo(
    () => (Array.isArray(peopleData?.unattached_agents) ? peopleData.unattached_agents : []),
    [peopleData?.unattached_agents],
  )
  const ownedGoals = useMemo(
    () => (Array.isArray(peopleData?.owned_goals) ? peopleData.owned_goals : []),
    [peopleData?.owned_goals],
  )
  const directWorkItems = useMemo(
    () => (Array.isArray(peopleData?.direct_work_items?.items) ? peopleData.direct_work_items.items : []),
    [peopleData?.direct_work_items?.items],
  )
  const delegatedAgents = useMemo(
    () => (Array.isArray(peopleData?.delegated_agents) ? peopleData.delegated_agents : []),
    [peopleData?.delegated_agents],
  )

  const layout = useMemo(() => {
    if (isFocus) {
      return layoutPersonFocusMindMap({
        person: peopleData.person,
        ownedGoals,
        directWorkItems,
        delegatedAgents,
      })
    }
    return layoutPeopleGoalsGraph({
      people,
      goals,
      ownershipEdges,
      goalEdges,
      unownedGoalIds,
      orientation: 'lr',
    })
  }, [isFocus, peopleData?.person, ownedGoals, directWorkItems, delegatedAgents, people, goals, ownershipEdges, goalEdges, unownedGoalIds])

  // The selected goal is held by id so a reload (retract/inline edit) cannot
  // leave the drill-down mounted on a goal that no longer exists.
  const selectedGoalNode = useMemo(
    () => (selectedGoal ? layout.nodes.find((n) => n.id === selectedGoal.id) || null : null),
    [selectedGoal, layout.nodes],
  )
  useEffect(() => {
    if (selectedGoal && !selectedGoalNode) setSelectedGoal(null)
  }, [selectedGoal, selectedGoalNode])

  const focusLineage = useMemo(() => {
    if (pickMode?.active) return null
    const activeId = hoveredNodeId || selectedGoalNode?.id || null
    if (!activeId) return null
    return computeLineage(activeId, layout.edges)
  }, [pickMode?.active, hoveredNodeId, selectedGoalNode?.id, layout.edges])

  const hasFocusDimming = Boolean(focusLineage && focusLineage.nodeIds.size > 0)
  const inspectorOpen = Boolean(externalInspector || selectedGoalNode)
  const availablePeople = isFocus ? [peopleData.person] : people

  function handleNodeKeyDown(ev, activate) {
    if (ev.target !== ev.currentTarget) return
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault()
      activate()
    }
  }

  function renderOverviewNode(node) {
    const isDimmed = hasFocusDimming && !focusLineage.nodeIds.has(node.id)
    const isSelected = Boolean(selectedGoalNode && selectedGoalNode.id === node.id)
    const pickDisabled = Boolean(pickMode?.active && pickMode.disabledIds?.has(node.id))
    const pickEligible = Boolean(pickMode?.active && !pickDisabled && !node.isUnownedGap)

    if (node.isUnownedGap) {
      return (
        <article
          key={node.id}
          className={`sm-node sm-node-unowned ${isDimmed ? 'sm-dimmed' : ''}`}
          aria-label="Unowned goals gap"
          style={{
            left: `${node.x}px`,
            top: `${node.y}px`,
            width: `${node.w}px`,
            minHeight: `${node.h}px`,
          }}
          onMouseEnter={() => !pickMode?.active && setHoveredNodeId(node.id)}
          onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
          onClick={(ev) => ev.stopPropagation()}
        >
          <div className="sm-node-top">
            <span className="sm-kicker">Ownership gap</span>
            <span className="sm-pill warn">{node.unowned_count}</span>
          </div>
          <h3 className="sm-node-title">Unowned</h3>
          <p className="sm-dim" style={{ margin: 0 }}>
            {node.unowned_count} {node.unowned_count === 1 ? 'goal needs' : 'goals need'} an accountable owner
          </p>
        </article>
      )
    }

    if (node.nodeKind === 'person') {
      const agents = Array.isArray(node.delegated_agents) ? node.delegated_agents : []
      const roleLabels = (Array.isArray(node.roles) ? node.roles : []).map((r) => r.title || r.name).filter(Boolean)
      const teamLabels = (Array.isArray(node.teams) ? node.teams : []).map((t) => t.title || t.name).filter(Boolean)
      const orgLine = [...roleLabels.slice(0, 1), ...teamLabels.slice(0, 1)].join(' · ')
      return (
        <article
          key={node.id}
          className={`sm-node sm-tone-accent ${isDimmed ? 'sm-dimmed' : ''} ${pickDisabled ? 'sm-pick-off' : ''} ${pickEligible ? 'sm-pick-target' : ''}`}
          aria-label={sanitizeDisplayText(node.title, 'Person')}
          tabIndex={0}
          style={{
            left: `${node.x}px`,
            top: `${node.y}px`,
            width: `${node.w}px`,
            minHeight: `${node.h}px`,
          }}
          onMouseEnter={() => !pickMode?.active && setHoveredNodeId(node.id)}
          onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
          onClick={(ev) => {
            ev.stopPropagation()
            if (pickMode?.active) {
              if (!pickDisabled) pickMode.onPick?.(node)
              return
            }
            onSelectPerson?.(node.id)
          }}
          onKeyDown={(ev) => handleNodeKeyDown(ev, () => {
            if (pickMode?.active) {
              if (!pickDisabled) pickMode.onPick?.(node)
              return
            }
            onSelectPerson?.(node.id)
          })}
        >
          <div className="sm-node-top">
            <span className="sm-kicker">{node.kind_label || 'Person'}</span>
            <span className="sm-pill dim">
              {Number(node.goal_count || 0)} {Number(node.goal_count || 0) === 1 ? 'goal' : 'goals'}
            </span>
          </div>
          <InlineTitleEditor
            entityId={node.id}
            title={node.title}
            canWrite={canWrite}
            onPatchEntity={onPatchEntity}
            headingTag="h3"
            className="sm-node-title"
          />
          {orgLine && <div className="sm-dim" style={{ fontSize: 10.5 }}>{orgLine}</div>}
          {agents.length > 0 && (
            <div className="sm-nested-agents" aria-label="Delegated AI agents">
              {agents.map((ag) => (
                <span key={ag.id} className="sm-agent-chip">
                  🤖 {sanitizeDisplayText(ag.title, 'AI agent')}
                </span>
              ))}
            </div>
          )}
          <div className="sm-node-foot">
            <span className="sm-dim" style={{ fontSize: 10.5 }}>
              {Number(node.direct_work_count || 0)} direct work
            </span>
            <span className="sm-pill accent">Focus →</span>
          </div>
          {canWrite && typeof onOpenConnect === 'function' && (
            <button
              type="button"
              className="sm-add-handle"
              aria-label={`Connect from ${sanitizeDisplayText(node.title, 'person')}`}
              title="Connect existing item or create a draft"
              onClick={(ev) => {
                ev.stopPropagation()
                onOpenConnect(node)
              }}
            >
              +
            </button>
          )}
        </article>
      )
    }

    const st = statusBadgeForNode(node)
    const openCnt = Number(node.open_work_count || 0)
    const closedCnt = Number(node.closed_work_count || 0)
    return (
      <article
        key={node.id}
        className={`sm-node sm-tone-dim ${node.is_draft ? 'sm-node-draft' : ''} ${isSelected ? 'selected' : ''} ${isDimmed ? 'sm-dimmed' : ''} ${pickDisabled ? 'sm-pick-off' : ''} ${pickEligible ? 'sm-pick-target' : ''}`}
        aria-label={sanitizeDisplayText(node.title, 'Goal')}
        tabIndex={0}
        style={{
          left: `${node.x}px`,
          top: `${node.y}px`,
          width: `${node.w}px`,
          minHeight: `${node.h}px`,
        }}
        onMouseEnter={() => !pickMode?.active && setHoveredNodeId(node.id)}
        onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
        onClick={(ev) => {
          ev.stopPropagation()
          if (pickMode?.active) {
            if (!pickDisabled) pickMode.onPick?.(node)
            return
          }
          setSelectedGoal((prev) => (prev?.id === node.id ? null : node))
        }}
        onKeyDown={(ev) => handleNodeKeyDown(ev, () => {
          if (pickMode?.active) {
            if (!pickDisabled) pickMode.onPick?.(node)
            return
          }
          setSelectedGoal((prev) => (prev?.id === node.id ? null : node))
        })}
      >
        <div className="sm-node-top">
          <span className="sm-kicker">{node.kind_label || 'Goal'}</span>
          {typeof onZoomGoal === 'function' && (
            <button
              type="button"
              className="sm-chip-btn sm-btn-xs"
              aria-label={`Zoom into ${sanitizeDisplayText(node.title, 'goal')}`}
              onClick={(ev) => {
                ev.stopPropagation()
                onZoomGoal(node.id)
              }}
            >
              Zoom ↗
            </button>
          )}
        </div>
        <InlineTitleEditor
          entityId={node.id}
          title={node.title}
          canWrite={canWrite}
          onPatchEntity={onPatchEntity}
          headingTag="h3"
          className="sm-node-title"
        />
        <InlineOwnerEditor
          entityId={node.id}
          owners={node.owners || []}
          canWrite={canWrite}
          availablePeople={availablePeople}
          onOpenPerson={onSelectPerson}
          onSearch={onSearch}
          onLinkRelation={onLinkRelation}
          onUnlinkRelation={onUnlinkRelation}
          compact
        />
        <div className="sm-node-foot">
          <div className="sm-pill-group">
            <span className={`sm-pill ${st.tone}`}>{st.label}</span>
            <span className="sm-pill sm-work-count-pill">
              {openCnt} open · {closedCnt} done
            </span>
          </div>
        </div>
        {canWrite && typeof onOpenConnect === 'function' && (
          <button
            type="button"
            className="sm-add-handle"
            aria-label={`Connect from ${sanitizeDisplayText(node.title, 'goal')}`}
            title="Connect existing item or create a draft"
            onClick={(ev) => {
              ev.stopPropagation()
              onOpenConnect(node)
            }}
          >
            +
          </button>
        )}
      </article>
    )
  }

  function renderFocusNode(node) {
    const isDimmed = hasFocusDimming && !focusLineage.nodeIds.has(node.id)
    const isSelected = Boolean(selectedGoalNode && selectedGoalNode.id === node.id)
    const pickActive = Boolean(pickMode?.active)
    const pickDisabled = Boolean(pickActive && pickMode.disabledIds?.has(node.id))
    const pickEligible = Boolean(pickActive && !pickDisabled)
    const st = statusBadgeForNode(node)
    const isGoal = node.nodeKind === 'goal'
    const isRoot = Boolean(node.isPersonRoot)
    const isAgent = Boolean(node.isAgentNode)
    const toneClass = isRoot ? 'sm-node-root focal sm-tone-accent' : isAgent ? 'sm-tone-warn' : isGoal ? 'sm-tone-good' : 'sm-tone-dim'
    const activateNode = () => {
      if (pickActive) {
        if (!pickDisabled) pickMode.onPick?.(node)
        return
      }
      if (isGoal) {
        setSelectedGoal((prev) => (prev?.id === node.id ? null : node))
      } else if (isAgent) {
        onSelectPerson?.(node.id)
      } else if (!isRoot && typeof onOpenEntity === 'function') {
        onOpenEntity(node.id)
      }
    }
    const keyboardInteractive = pickActive || isGoal || isAgent || (!isRoot && typeof onOpenEntity === 'function')

    return (
      <article
        key={node.id}
        className={`sm-node ${toneClass} ${isSelected ? 'selected' : ''} ${isDimmed ? 'sm-dimmed' : ''} ${pickDisabled ? 'sm-pick-off' : ''} ${pickEligible ? 'sm-pick-target' : ''}`}
        aria-label={isRoot ? 'Focused person' : sanitizeDisplayText(node.title, 'Item')}
        tabIndex={keyboardInteractive ? 0 : undefined}
        style={{
          left: `${node.x}px`,
          top: `${node.y}px`,
          width: `${node.w}px`,
          minHeight: `${node.h}px`,
        }}
        onMouseEnter={() => !pickActive && setHoveredNodeId(node.id)}
        onMouseLeave={() => setHoveredNodeId((cur) => (cur === node.id ? null : cur))}
        onClick={(ev) => {
          ev.stopPropagation()
          activateNode()
        }}
        onKeyDown={(ev) => handleNodeKeyDown(ev, activateNode)}
      >
        <div className="sm-node-top">
          <span className="sm-kicker">
            {isRoot ? (node.kind_label || 'Person') : isAgent ? 'AI Agent' : node.isSubGoal ? 'Sub-goal' : isGoal ? 'Goal' : 'Work item'}
          </span>
          {isGoal && typeof onZoomGoal === 'function' && (
            <button
              type="button"
              className="sm-chip-btn sm-btn-xs"
              aria-label={`Zoom into ${sanitizeDisplayText(node.title, 'goal')}`}
              onClick={(ev) => {
                ev.stopPropagation()
                onZoomGoal(node.id)
              }}
            >
              Zoom ↗
            </button>
          )}
        </div>
        <InlineTitleEditor
          entityId={node.id}
          title={node.title}
          canWrite={canWrite}
          onPatchEntity={onPatchEntity}
          headingTag={isRoot ? 'h2' : 'h3'}
          className="sm-node-title"
        />
        {isGoal && (
          <InlineOwnerEditor
            entityId={node.id}
            owners={node.owners || [peopleData.person]}
            canWrite={canWrite}
            availablePeople={availablePeople}
            onOpenPerson={onSelectPerson}
            onSearch={onSearch}
            onLinkRelation={onLinkRelation}
            onUnlinkRelation={onUnlinkRelation}
            compact
          />
        )}
        <div className="sm-node-foot">
          <div className="sm-pill-group">
            {isRoot ? (
              <>
                <span className="sm-pill accent">{Number(node.goal_count || 0)} goals</span>
                <span className="sm-pill dim">{Number(node.direct_work_count || 0)} direct</span>
                {Number(node.delegated_agent_count || 0) > 0 && (
                  <span className="sm-pill warn">{node.delegated_agent_count} agents</span>
                )}
              </>
            ) : isGoal ? (
              <>
                <span className={`sm-pill ${st.tone}`}>{st.label}</span>
                {(Number(node.open_work_count || 0) > 0 || Number(node.closed_work_count || 0) > 0) && (
                  <span className="sm-pill sm-work-count-pill">
                    {Number(node.open_work_count || 0)} open · {Number(node.closed_work_count || 0)} done
                  </span>
                )}
              </>
            ) : isAgent ? (
              <span className="sm-pill warn">{Number(node.active_work_count || 0)} active</span>
            ) : (
              <span className={`sm-pill ${st.tone}`}>{st.label}</span>
            )}
          </div>
        </div>
        {canWrite && typeof onOpenConnect === 'function' && (
          <button
            type="button"
            className="sm-add-handle"
            aria-label={`Connect from ${sanitizeDisplayText(node.title, 'item')}`}
            title="Connect existing item or create a draft"
            onClick={(ev) => {
              ev.stopPropagation()
              onOpenConnect(node)
            }}
          >
            +
          </button>
        )}
      </article>
    )
  }

  const orgLinks = peopleData?.related_people || {}
  const orgChips = [
    ...(orgLinks.teams || []).map((t) => ({ ...t, rel: 'Team' })),
    ...(orgLinks.roles || []).map((r) => ({ ...r, rel: 'Role' })),
    ...(orgLinks.reports_to || []).map((m) => ({ ...m, rel: 'Reports to' })),
    ...(orgLinks.reports || []).map((r) => ({ ...r, rel: 'Report' })),
  ].filter((c) => c?.id)

  return (
    <div className="sm-root">
      {!canWrite && (
        <div className="sm-banner" role="status">
          <span>Read-only view — edits and linking require a contributor or owner role.</span>
        </div>
      )}

      <div className="sm-toolbar">
        <div className="sm-breadcrumbs">
          {isFocus ? (
            <>
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={() => onBackToOverview?.()}
              >
                ← Full graph
              </button>
              <span className="sm-kicker">Person Focus Mind Map</span>
              <span className="sm-dim">· {sanitizeDisplayText(peopleData.person.title, 'Person')}</span>
            </>
          ) : (
            <>
              <span className="sm-kicker">People → Goals Graph</span>
              <span className="sm-dim">
                {people.length} people · {goals.length} goals
                {unownedGoalIds.length > 0 ? ` · ${unownedGoalIds.length} unowned` : ''}
              </span>
            </>
          )}
        </div>
        {isFocus && peopleData?.direct_work_items?.has_more && typeof onLoadMoreDirectWork === 'function' && (
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            disabled={loadingMoreDirectWork}
            onClick={() => onLoadMoreDirectWork()}
          >
            {loadingMoreDirectWork
              ? 'Loading…'
              : `Show more direct work (${Math.max(0, Number(peopleData.direct_work_items.total || 0) - directWorkItems.length)} left)`}
          </button>
        )}
      </div>

      {isFocus && orgChips.length > 0 && (
        <div className="sm-pill-group" role="region" aria-label="Organization links">
          {orgChips.map((chip) => (
            <button
              key={`${chip.rel}:${chip.id}`}
              type="button"
              className="sm-chip-btn sm-btn-xs"
              onClick={() => onSelectPerson?.(chip.id)}
            >
              <span className="sm-dim">{chip.rel}:</span> {sanitizeDisplayText(chip.title, chip.id)}
            </button>
          ))}
        </div>
      )}

      {!isFocus && unattachedAgents.length > 0 && (
        <div className="sm-unattached-agents-banner" role="region" aria-label="Unattached AI agents">
          <div>
            <strong>{unattachedAgents.length} unattached AI {unattachedAgents.length === 1 ? 'agent' : 'agents'}</strong>
            <span className="sm-dim"> — assign an accountable human or team owner</span>
          </div>
          <div className="sm-pill-group">
            {unattachedAgents.map((ag) => (
              <span key={ag.id} className="sm-agent-chip">
                🤖 {sanitizeDisplayText(ag.title, 'AI agent')}
                {canWrite && typeof onOpenConnect === 'function' && (
                  <button
                    type="button"
                    className="sm-chip-btn sm-btn-xs"
                    onClick={() => onOpenConnect(ag, { defaultPredicate: 'managedBy' })}
                  >
                    Assign
                  </button>
                )}
              </span>
            ))}
          </div>
        </div>
      )}

      <div className={`sm-workspace ${inspectorOpen ? 'has-inspector' : ''}`}>
        {layout.nodes.length === 0 ? (
          <div className="sm-card" role="region" aria-label="People empty state">
            <h3 className="sm-card-title">No people, teams, or owned goals yet</h3>
            <p className="sm-dim">
              Connect an accountable person, team, or role to a goal to map ownership here.
            </p>
          </div>
        ) : (
          <SpatialCanvas
            layout={layout}
            focalKey={isFocus ? `people-focus:${peopleData.person.id}:${directWorkItems.length}` : `people-overview:${people.length}:${goals.length}:${unownedGoalIds.length}`}
            focusLineage={focusLineage}
            pickMode={pickMode}
            canWrite={canWrite}
            onBackgroundClick={() => {
              if (!pickMode?.active && !externalInspector) setSelectedGoal(null)
            }}
            ariaLabel={isFocus ? 'Person Focus Mind Map' : 'People to Goals Graph'}
          >
            {!isFocus && (layout.lanes || []).map((lane) => (
              <div
                key={`lane-${lane.index}`}
                className="sm-lane-header"
                style={{ left: `${lane.x}px`, width: `${lane.width}px` }}
              >
                {lane.label}
              </div>
            ))}
            {layout.nodes.map((node) => (isFocus ? renderFocusNode(node) : renderOverviewNode(node)))}
          </SpatialCanvas>
        )}

        {inspectorOpen && (
          <aside className="sm-inspector" aria-label="Inspector panel">
            {externalInspector || (selectedGoalNode ? (
              <GoalWorkBranchPanel
                key={selectedGoalNode.id}
                goal={selectedGoalNode}
                canWrite={canWrite}
                availablePeople={availablePeople}
                mutationRev={mutationRev}
                includeDrafts={includeDrafts}
                onGetGoalWorkItems={onGetGoalWorkItems}
                onOpenPerson={onSelectPerson}
                onZoomGoal={onZoomGoal}
                onOpenEntity={onOpenEntity}
                onOpenHistory={onOpenHistory}
                onOpenConnect={onOpenConnect}
                onPatchEntity={onPatchEntity}
                onLinkRelation={onLinkRelation}
                onUnlinkRelation={onUnlinkRelation}
                onSearch={onSearch}
                onPromoteEntity={onPromoteEntity}
                onRetractEntity={onRetractEntity}
                onClose={() => setSelectedGoal(null)}
              />
            ) : null)}
          </aside>
        )}
      </div>
    </div>
  )
}
