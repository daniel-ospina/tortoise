-- ============================================================================
-- Record SKOS Type Schemes, Entity Kind Columns & Idempotent Backfill (#15783)
-- ============================================================================
-- Ref: #15705 Phase 3 — unify all core & pack kinds onto SKOS Type Schemes.
-- Re-apply safe (idempotent DDL + COALESCE/WHERE-NULL/ON CONFLICT backfill):
--   1. Widen public.concept.status CHECK constraint to allow 'deprecated'
--      ('live', 'draft', 'deprecated', 'superseded').
--   2. Add nullable kind_concept_id text to public.object, public.subject,
--      public.point, public.event, public.source and genre_concept_id text to
--      public.source, with partial indexes.
--   3. Backfill kind_concept_id / genre_concept_id deterministically
--      ('cpt_' || sha256(scheme_slug || ':' || concept_slug)[:16]), routing
--      product-strategy:customer/competitor to core:subjectTypes and unknown
--      legacy strings to core:other ('core:objectTypes:core:other').
--   4. Insert HAS_KIND / HAS_GENRE rows into public.relation where the target
--      Concept row exists (FK-safe).
-- ============================================================================

-- ── 1. Widen public.concept.status CHECK to include 'deprecated' ────────────
DO $$
DECLARE
    _c record;
BEGIN
    FOR _c IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.concept'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE public.concept DROP CONSTRAINT %I', _c.conname);
    END LOOP;
END $$;

ALTER TABLE public.concept
    ADD CONSTRAINT concept_status_check
    CHECK (status IN ('live', 'draft', 'deprecated', 'superseded'));

-- ── 2. Add entity kind_concept_id / genre_concept_id columns & indexes ──────
ALTER TABLE public.object ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.subject ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.point ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.event ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.source ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.source ADD COLUMN IF NOT EXISTS genre_concept_id text;

CREATE INDEX IF NOT EXISTS idx_object_kind_concept
    ON public.object (org_id, graph_id, kind_concept_id)
    WHERE kind_concept_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_subject_kind_concept
    ON public.subject (org_id, graph_id, kind_concept_id)
    WHERE kind_concept_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_point_kind_concept
    ON public.point (org_id, graph_id, kind_concept_id)
    WHERE kind_concept_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_event_kind_concept
    ON public.event (org_id, graph_id, kind_concept_id)
    WHERE kind_concept_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_source_kind_concept
    ON public.source (org_id, graph_id, kind_concept_id)
    WHERE kind_concept_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_source_genre_concept
    ON public.source (org_id, graph_id, genre_concept_id)
    WHERE genre_concept_id IS NOT NULL;

-- ── 3. Idempotent backfill of kind_concept_id / genre_concept_id ────────────

UPDATE public.object
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE btrim(object_kind)
        -- Core object kinds
        WHEN 'Object' THEN 'core:objectTypes:core:Object'
        WHEN 'core:Object' THEN 'core:objectTypes:core:Object'
        WHEN 'Problem' THEN 'core:objectTypes:core:Problem'
        WHEN 'core:Problem' THEN 'core:objectTypes:core:Problem'
        WHEN 'WorkItem' THEN 'core:objectTypes:core:WorkItem'
        WHEN 'core:WorkItem' THEN 'core:objectTypes:core:WorkItem'
        WHEN 'Project' THEN 'core:objectTypes:core:Project'
        WHEN 'core:Project' THEN 'core:objectTypes:core:Project'
        WHEN 'agreement' THEN 'core:objectTypes:core:agreement'
        WHEN 'core:agreement' THEN 'core:objectTypes:core:agreement'
        WHEN 'standard' THEN 'core:objectTypes:core:standard'
        WHEN 'core:standard' THEN 'core:objectTypes:core:standard'
        WHEN 'budget' THEN 'core:objectTypes:core:budget'
        WHEN 'core:budget' THEN 'core:objectTypes:core:budget'
        WHEN 'indicator' THEN 'core:objectTypes:core:indicator'
        WHEN 'core:indicator' THEN 'core:objectTypes:core:indicator'
        WHEN 'target' THEN 'core:objectTypes:core:target'
        WHEN 'core:target' THEN 'core:objectTypes:core:target'
        WHEN 'goal' THEN 'core:objectTypes:core:goal'
        WHEN 'core:goal' THEN 'core:objectTypes:core:goal'
        WHEN 'outcome' THEN 'core:objectTypes:core:outcome'
        WHEN 'core:outcome' THEN 'core:objectTypes:core:outcome'
        WHEN 'plan' THEN 'core:objectTypes:core:plan'
        WHEN 'core:plan' THEN 'core:objectTypes:core:plan'
        WHEN 'strategy' THEN 'core:objectTypes:core:strategy'
        WHEN 'core:strategy' THEN 'core:objectTypes:core:strategy'
        WHEN 'skill' THEN 'core:objectTypes:core:skill'
        WHEN 'core:skill' THEN 'core:objectTypes:core:skill'
        WHEN 'tool' THEN 'core:objectTypes:core:tool'
        WHEN 'core:tool' THEN 'core:objectTypes:core:tool'
        WHEN 'user' THEN 'core:objectTypes:core:user'
        WHEN 'core:user' THEN 'core:objectTypes:core:user'
        WHEN 'workflow' THEN 'core:objectTypes:core:workflow'
        WHEN 'core:workflow' THEN 'core:objectTypes:core:workflow'
        WHEN 'product-strategy:workflow' THEN 'core:objectTypes:core:workflow'
        WHEN 'tag' THEN 'core:objectTypes:core:tag'
        WHEN 'core:tag' THEN 'core:objectTypes:core:tag'
        WHEN 'other' THEN 'core:objectTypes:core:other'
        WHEN 'core:other' THEN 'core:objectTypes:core:other'
        -- Owner Ruling 3: customer/competitor routed to core:subjectTypes
        WHEN 'customer' THEN 'core:subjectTypes:product-strategy:customer'
        WHEN 'product-strategy:customer' THEN 'core:subjectTypes:product-strategy:customer'
        WHEN 'competitor' THEN 'core:subjectTypes:product-strategy:competitor'
        WHEN 'product-strategy:competitor' THEN 'core:subjectTypes:product-strategy:competitor'
        -- core:rule + retired agent-ops:rule alias (#14936)
        WHEN 'rule' THEN 'core:objectTypes:core:rule'
        WHEN 'core:rule' THEN 'core:objectTypes:core:rule'
        WHEN 'agent-ops:rule' THEN 'core:objectTypes:core:rule'
        -- dev
        WHEN 'epic' THEN 'core:objectTypes:dev:epic'
        WHEN 'dev:epic' THEN 'core:objectTypes:dev:epic'
        WHEN 'issue' THEN 'core:objectTypes:dev:issue'
        WHEN 'dev:issue' THEN 'core:objectTypes:dev:issue'
        WHEN 'pullRequest' THEN 'core:objectTypes:dev:pullRequest'
        WHEN 'dev:pullRequest' THEN 'core:objectTypes:dev:pullRequest'
        WHEN 'bug' THEN 'core:objectTypes:dev:bug'
        WHEN 'dev:bug' THEN 'core:objectTypes:dev:bug'
        WHEN 'technicalDebt' THEN 'core:objectTypes:dev:technicalDebt'
        WHEN 'dev:technicalDebt' THEN 'core:objectTypes:dev:technicalDebt'
        WHEN 'incident' THEN 'core:objectTypes:dev:incident'
        WHEN 'dev:incident' THEN 'core:objectTypes:dev:incident'
        WHEN 'risk' THEN 'core:objectTypes:dev:risk'
        WHEN 'dev:risk' THEN 'core:objectTypes:dev:risk'
        WHEN 'code' THEN 'core:objectTypes:dev:code'
        WHEN 'dev:code' THEN 'core:objectTypes:dev:code'
        WHEN 'infrastructure' THEN 'core:objectTypes:dev:infrastructure'
        WHEN 'dev:infrastructure' THEN 'core:objectTypes:dev:infrastructure'
        WHEN 'database' THEN 'core:objectTypes:dev:database'
        WHEN 'dev:database' THEN 'core:objectTypes:dev:database'
        WHEN 'api' THEN 'core:objectTypes:dev:api'
        WHEN 'dev:api' THEN 'core:objectTypes:dev:api'
        WHEN 'software' THEN 'core:objectTypes:dev:software'
        WHEN 'dev:software' THEN 'core:objectTypes:dev:software'
        WHEN 'doraMetric' THEN 'core:objectTypes:dev:doraMetric'
        WHEN 'dev:doraMetric' THEN 'core:objectTypes:dev:doraMetric'
        WHEN 'theme' THEN 'core:objectTypes:dev:theme'
        WHEN 'dev:theme' THEN 'core:objectTypes:dev:theme'
        -- portfolio (investment-portfolio-manager)
        WHEN 'mandate' THEN 'core:objectTypes:portfolio:mandate'
        WHEN 'portfolio:mandate' THEN 'core:objectTypes:portfolio:mandate'
        WHEN 'allocationTarget' THEN 'core:objectTypes:portfolio:allocationTarget'
        WHEN 'portfolio:allocationTarget' THEN 'core:objectTypes:portfolio:allocationTarget'
        -- marketing
        WHEN 'campaign' THEN 'core:objectTypes:marketing:campaign'
        WHEN 'marketing:campaign' THEN 'core:objectTypes:marketing:campaign'
        WHEN 'content' THEN 'core:objectTypes:marketing:content'
        WHEN 'marketing:content' THEN 'core:objectTypes:marketing:content'
        WHEN 'channel' THEN 'core:objectTypes:marketing:channel'
        WHEN 'marketing:channel' THEN 'core:objectTypes:marketing:channel'
        WHEN 'audience' THEN 'core:objectTypes:marketing:audience'
        WHEN 'marketing:audience' THEN 'core:objectTypes:marketing:audience'
        WHEN 'keyword' THEN 'core:objectTypes:marketing:keyword'
        WHEN 'marketing:keyword' THEN 'core:objectTypes:marketing:keyword'
        WHEN 'competitorContent' THEN 'core:objectTypes:marketing:competitorContent'
        WHEN 'marketing:competitorContent' THEN 'core:objectTypes:marketing:competitorContent'
        -- product-strategy
        WHEN 'product' THEN 'core:objectTypes:product-strategy:product'
        WHEN 'product-strategy:product' THEN 'core:objectTypes:product-strategy:product'
        WHEN 'feature' THEN 'core:objectTypes:product-strategy:feature'
        WHEN 'product-strategy:feature' THEN 'core:objectTypes:product-strategy:feature'
        WHEN 'requirement' THEN 'core:objectTypes:product-strategy:requirement'
        WHEN 'product-strategy:requirement' THEN 'core:objectTypes:product-strategy:requirement'
        WHEN 'capability' THEN 'core:objectTypes:product-strategy:capability'
        WHEN 'product-strategy:capability' THEN 'core:objectTypes:product-strategy:capability'
        WHEN 'customerProblem' THEN 'core:objectTypes:product-strategy:customerProblem'
        WHEN 'product-strategy:customerProblem' THEN 'core:objectTypes:product-strategy:customerProblem'
        WHEN 'customerSegment' THEN 'core:objectTypes:product-strategy:customerSegment'
        WHEN 'product-strategy:customerSegment' THEN 'core:objectTypes:product-strategy:customerSegment'
        WHEN 'market' THEN 'core:objectTypes:product-strategy:market'
        WHEN 'product-strategy:market' THEN 'core:objectTypes:product-strategy:market'
        WHEN 'component' THEN 'core:objectTypes:product-strategy:component'
        WHEN 'product-strategy:component' THEN 'core:objectTypes:product-strategy:component'
        WHEN 'interface' THEN 'core:objectTypes:product-strategy:interface'
        WHEN 'product-strategy:interface' THEN 'core:objectTypes:product-strategy:interface'
        WHEN 'jobToBeDone' THEN 'core:objectTypes:product-strategy:jobToBeDone'
        WHEN 'product-strategy:jobToBeDone' THEN 'core:objectTypes:product-strategy:jobToBeDone'
        WHEN 'useCase' THEN 'core:objectTypes:product-strategy:useCase'
        WHEN 'product-strategy:useCase' THEN 'core:objectTypes:product-strategy:useCase'
        WHEN 'userJourney' THEN 'core:objectTypes:product-strategy:userJourney'
        WHEN 'product-strategy:userJourney' THEN 'core:objectTypes:product-strategy:userJourney'
        WHEN 'valueProposition' THEN 'core:objectTypes:product-strategy:valueProposition'
        WHEN 'product-strategy:valueProposition' THEN 'core:objectTypes:product-strategy:valueProposition'
        -- pm
        WHEN 'pm:issue' THEN 'core:objectTypes:pm:issue'
        WHEN 'card' THEN 'core:objectTypes:pm:card'
        WHEN 'pm:card' THEN 'core:objectTypes:pm:card'
        WHEN 'sprint' THEN 'core:objectTypes:pm:sprint'
        WHEN 'pm:sprint' THEN 'core:objectTypes:pm:sprint'
        WHEN 'kanbanBoard' THEN 'core:objectTypes:pm:kanbanBoard'
        WHEN 'pm:kanbanBoard' THEN 'core:objectTypes:pm:kanbanBoard'
        -- venture
        WHEN 'investment' THEN 'core:objectTypes:venture:investment'
        WHEN 'venture:investment' THEN 'core:objectTypes:venture:investment'
        WHEN 'program' THEN 'core:objectTypes:venture:program'
        WHEN 'venture:program' THEN 'core:objectTypes:venture:program'
        WHEN 'asset' THEN 'core:objectTypes:venture:asset'
        WHEN 'venture:asset' THEN 'core:objectTypes:venture:asset'
        WHEN 'fundingAgreement' THEN 'core:objectTypes:venture:fundingAgreement'
        WHEN 'venture:fundingAgreement' THEN 'core:objectTypes:venture:fundingAgreement'
        WHEN 'tranche' THEN 'core:objectTypes:venture:tranche'
        WHEN 'venture:tranche' THEN 'core:objectTypes:venture:tranche'
        WHEN 'condition' THEN 'core:objectTypes:venture:condition'
        WHEN 'venture:condition' THEN 'core:objectTypes:venture:condition'
        WHEN 'actionItem' THEN 'core:objectTypes:venture:actionItem'
        WHEN 'venture:actionItem' THEN 'core:objectTypes:venture:actionItem'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE kind_concept_id IS NULL
  AND object_kind IS NOT NULL
  AND btrim(object_kind) <> '';

UPDATE public.subject
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE btrim(subject_kind)
        WHEN 'Subject' THEN 'core:subjectTypes:core:Subject'
        WHEN 'core:Subject' THEN 'core:subjectTypes:core:Subject'
        WHEN 'naturalPerson' THEN 'core:subjectTypes:core:naturalPerson'
        WHEN 'core:naturalPerson' THEN 'core:subjectTypes:core:naturalPerson'
        WHEN 'person' THEN 'core:subjectTypes:core:naturalPerson'
        WHEN 'legalPerson' THEN 'core:subjectTypes:core:legalPerson'
        WHEN 'core:legalPerson' THEN 'core:subjectTypes:core:legalPerson'
        WHEN 'organization' THEN 'core:subjectTypes:core:organization'
        WHEN 'core:organization' THEN 'core:subjectTypes:core:organization'
        WHEN 'org' THEN 'core:subjectTypes:core:organization'
        WHEN 'team' THEN 'core:subjectTypes:core:team'
        WHEN 'core:team' THEN 'core:subjectTypes:core:team'
        WHEN 'role' THEN 'core:subjectTypes:core:role'
        WHEN 'core:role' THEN 'core:subjectTypes:core:role'
        WHEN 'agent' THEN 'core:subjectTypes:core:agent'
        WHEN 'core:agent' THEN 'core:subjectTypes:core:agent'
        WHEN 'customer' THEN 'core:subjectTypes:product-strategy:customer'
        WHEN 'product-strategy:customer' THEN 'core:subjectTypes:product-strategy:customer'
        WHEN 'competitor' THEN 'core:subjectTypes:product-strategy:competitor'
        WHEN 'product-strategy:competitor' THEN 'core:subjectTypes:product-strategy:competitor'
        WHEN 'other' THEN 'core:objectTypes:core:other'
        WHEN 'core:other' THEN 'core:objectTypes:core:other'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE kind_concept_id IS NULL
  AND subject_kind IS NOT NULL
  AND btrim(subject_kind) <> '';

UPDATE public.point
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE btrim(point_kind)
        WHEN 'Point' THEN 'core:pointTypes:core:Point'
        WHEN 'core:Point' THEN 'core:pointTypes:core:Point'
        WHEN 'statement' THEN 'core:pointTypes:core:statement'
        WHEN 'core:statement' THEN 'core:pointTypes:core:statement'
        WHEN 'vision' THEN 'core:pointTypes:core:vision'
        WHEN 'core:vision' THEN 'core:pointTypes:core:vision'
        WHEN 'goal' THEN 'core:pointTypes:core:goal'
        WHEN 'core:goal' THEN 'core:pointTypes:core:goal'
        WHEN 'plan' THEN 'core:pointTypes:core:plan'
        WHEN 'core:plan' THEN 'core:pointTypes:core:plan'
        WHEN 'strategy' THEN 'core:pointTypes:core:strategy'
        WHEN 'core:strategy' THEN 'core:pointTypes:core:strategy'
        WHEN 'target' THEN 'core:pointTypes:core:target'
        WHEN 'core:target' THEN 'core:pointTypes:core:target'
        WHEN 'decision' THEN 'core:pointTypes:core:decision'
        WHEN 'core:decision' THEN 'core:pointTypes:core:decision'
        WHEN 'observation' THEN 'core:pointTypes:core:observation'
        WHEN 'core:observation' THEN 'core:pointTypes:core:observation'
        WHEN 'hypothesis' THEN 'core:pointTypes:core:hypothesis'
        WHEN 'core:hypothesis' THEN 'core:pointTypes:core:hypothesis'
        WHEN 'rationale' THEN 'core:pointTypes:agent-ops:rationale'
        WHEN 'agent-ops:rationale' THEN 'core:pointTypes:agent-ops:rationale'
        WHEN 'contentPerformance' THEN 'core:pointTypes:marketing:contentPerformance'
        WHEN 'marketing:contentPerformance' THEN 'core:pointTypes:marketing:contentPerformance'
        WHEN 'estimate' THEN 'core:pointTypes:pm:estimate'
        WHEN 'pm:estimate' THEN 'core:pointTypes:pm:estimate'
        WHEN 'retrospective' THEN 'core:pointTypes:pm:retrospective'
        WHEN 'pm:retrospective' THEN 'core:pointTypes:pm:retrospective'
        WHEN 'technicalDebt' THEN 'core:objectTypes:dev:technicalDebt'
        WHEN 'dev:technicalDebt' THEN 'core:objectTypes:dev:technicalDebt'
        WHEN 'other' THEN 'core:objectTypes:core:other'
        WHEN 'core:other' THEN 'core:objectTypes:core:other'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE kind_concept_id IS NULL
  AND point_kind IS NOT NULL
  AND btrim(point_kind) <> '';

UPDATE public.event
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE btrim(event_kind)
        WHEN 'Event' THEN 'core:eventTypes:core:Event'
        WHEN 'core:Event' THEN 'core:eventTypes:core:Event'
        WHEN 'milestone' THEN 'core:eventTypes:core:milestone'
        WHEN 'core:milestone' THEN 'core:eventTypes:core:milestone'
        WHEN 'friction' THEN 'core:eventTypes:core:friction'
        WHEN 'core:friction' THEN 'core:eventTypes:core:friction'
        WHEN 'documentCreated' THEN 'core:eventTypes:core:documentCreated'
        WHEN 'core:documentCreated' THEN 'core:eventTypes:core:documentCreated'
        WHEN 'extraction' THEN 'core:eventTypes:core:extraction'
        WHEN 'core:extraction' THEN 'core:eventTypes:core:extraction'
        WHEN 'decision' THEN 'core:eventTypes:core:decision'
        WHEN 'core:decision' THEN 'core:eventTypes:core:decision'
        WHEN 'review' THEN 'core:eventTypes:core:review'
        WHEN 'core:review' THEN 'core:eventTypes:core:review'
        WHEN 'sessionCaptured' THEN 'core:eventTypes:core:sessionCaptured'
        WHEN 'core:sessionCaptured' THEN 'core:eventTypes:core:sessionCaptured'
        WHEN 'AgentSession' THEN 'core:eventTypes:core:AgentSession'
        WHEN 'core:AgentSession' THEN 'core:eventTypes:core:AgentSession'
        WHEN 'deployment' THEN 'core:eventTypes:core:deployment'
        WHEN 'core:deployment' THEN 'core:eventTypes:core:deployment'
        WHEN 'dev:deployment' THEN 'core:eventTypes:core:deployment'
        WHEN 'humanApproval' THEN 'core:eventTypes:core:humanApproval'
        WHEN 'core:humanApproval' THEN 'core:eventTypes:core:humanApproval'
        WHEN 'pointAdded' THEN 'core:eventTypes:core:pointAdded'
        WHEN 'core:pointAdded' THEN 'core:eventTypes:core:pointAdded'
        WHEN 'occurrence' THEN 'core:eventTypes:core:occurrence'
        WHEN 'core:occurrence' THEN 'core:eventTypes:core:occurrence'
        WHEN 'turn' THEN 'core:eventTypes:core:turn'
        WHEN 'core:turn' THEN 'core:eventTypes:core:turn'
        WHEN 'roleCreated' THEN 'core:eventTypes:core:roleCreated'
        WHEN 'core:roleCreated' THEN 'core:eventTypes:core:roleCreated'
        WHEN 'meeting' THEN 'core:eventTypes:core:meeting'
        WHEN 'core:meeting' THEN 'core:eventTypes:core:meeting'
        WHEN 'experiment' THEN 'core:eventTypes:core:experiment'
        WHEN 'core:experiment' THEN 'core:eventTypes:core:experiment'
        WHEN 'ruleRevised' THEN 'core:eventTypes:agent-ops:ruleRevised'
        WHEN 'agent-ops:ruleRevised' THEN 'core:eventTypes:agent-ops:ruleRevised'
        WHEN 'prOpened' THEN 'core:eventTypes:dev:prOpened'
        WHEN 'dev:prOpened' THEN 'core:eventTypes:dev:prOpened'
        WHEN 'prReviewed' THEN 'core:eventTypes:dev:prReviewed'
        WHEN 'dev:prReviewed' THEN 'core:eventTypes:dev:prReviewed'
        WHEN 'prMerged' THEN 'core:eventTypes:dev:prMerged'
        WHEN 'dev:prMerged' THEN 'core:eventTypes:dev:prMerged'
        WHEN 'prClosed' THEN 'core:eventTypes:dev:prClosed'
        WHEN 'dev:prClosed' THEN 'core:eventTypes:dev:prClosed'
        WHEN 'incidentDeclared' THEN 'core:eventTypes:dev:incidentDeclared'
        WHEN 'dev:incidentDeclared' THEN 'core:eventTypes:dev:incidentDeclared'
        WHEN 'incidentResolved' THEN 'core:eventTypes:dev:incidentResolved'
        WHEN 'dev:incidentResolved' THEN 'core:eventTypes:dev:incidentResolved'
        WHEN 'valuationMark' THEN 'core:eventTypes:portfolio:valuationMark'
        WHEN 'portfolio:valuationMark' THEN 'core:eventTypes:portfolio:valuationMark'
        WHEN 'cardCreated' THEN 'core:eventTypes:pm:cardCreated'
        WHEN 'pm:cardCreated' THEN 'core:eventTypes:pm:cardCreated'
        WHEN 'cardMoved' THEN 'core:eventTypes:pm:cardMoved'
        WHEN 'pm:cardMoved' THEN 'core:eventTypes:pm:cardMoved'
        WHEN 'sprintStarted' THEN 'core:eventTypes:pm:sprintStarted'
        WHEN 'pm:sprintStarted' THEN 'core:eventTypes:pm:sprintStarted'
        WHEN 'sprintCompleted' THEN 'core:eventTypes:pm:sprintCompleted'
        WHEN 'pm:sprintCompleted' THEN 'core:eventTypes:pm:sprintCompleted'
        WHEN 'stepStarted' THEN 'core:eventTypes:pm:stepStarted'
        WHEN 'pm:stepStarted' THEN 'core:eventTypes:pm:stepStarted'
        WHEN 'stepCompleted' THEN 'core:eventTypes:pm:stepCompleted'
        WHEN 'pm:stepCompleted' THEN 'core:eventTypes:pm:stepCompleted'
        WHEN 'gatePassed' THEN 'core:eventTypes:pm:gatePassed'
        WHEN 'pm:gatePassed' THEN 'core:eventTypes:pm:gatePassed'
        WHEN 'gateBlocked' THEN 'core:eventTypes:pm:gateBlocked'
        WHEN 'pm:gateBlocked' THEN 'core:eventTypes:pm:gateBlocked'
        WHEN 'disbursement' THEN 'core:eventTypes:venture:disbursement'
        WHEN 'venture:disbursement' THEN 'core:eventTypes:venture:disbursement'
        WHEN 'conditionMet' THEN 'core:eventTypes:venture:conditionMet'
        WHEN 'venture:conditionMet' THEN 'core:eventTypes:venture:conditionMet'
        WHEN 'actionItemCompleted' THEN 'core:eventTypes:venture:actionItemCompleted'
        WHEN 'venture:actionItemCompleted' THEN 'core:eventTypes:venture:actionItemCompleted'
        WHEN 'other' THEN 'core:objectTypes:core:other'
        WHEN 'core:other' THEN 'core:objectTypes:core:other'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE kind_concept_id IS NULL
  AND event_kind IS NOT NULL
  AND btrim(event_kind) <> '';

UPDATE public.source
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE btrim(source_kind)
        WHEN 'Source' THEN 'core:sourceTypes:core:Source'
        WHEN 'core:Source' THEN 'core:sourceTypes:core:Source'
        WHEN 'T0' THEN 'core:sourceTypes:core:T0'
        WHEN 'core:T0' THEN 'core:sourceTypes:core:T0'
        WHEN 'T1' THEN 'core:sourceTypes:core:T1'
        WHEN 'core:T1' THEN 'core:sourceTypes:core:T1'
        WHEN 'T2' THEN 'core:sourceTypes:core:T2'
        WHEN 'core:T2' THEN 'core:sourceTypes:core:T2'
        WHEN 'T3' THEN 'core:sourceTypes:core:T3'
        WHEN 'core:T3' THEN 'core:sourceTypes:core:T3'
        WHEN 'T4' THEN 'core:sourceTypes:core:T4'
        WHEN 'core:T4' THEN 'core:sourceTypes:core:T4'
        WHEN 'document' THEN 'core:sourceTypes:core:document'
        WHEN 'core:document' THEN 'core:sourceTypes:core:document'
        WHEN 'github_issue' THEN 'core:sourceTypes:core:github_issue'
        WHEN 'core:github_issue' THEN 'core:sourceTypes:core:github_issue'
        WHEN 'github_pr' THEN 'core:sourceTypes:core:github_pr'
        WHEN 'core:github_pr' THEN 'core:sourceTypes:core:github_pr'
        WHEN 'slack_message' THEN 'core:sourceTypes:core:slack_message'
        WHEN 'core:slack_message' THEN 'core:sourceTypes:core:slack_message'
        WHEN 'linear_card' THEN 'core:sourceTypes:core:linear_card'
        WHEN 'core:linear_card' THEN 'core:sourceTypes:core:linear_card'
        WHEN 'linear_cycle' THEN 'core:sourceTypes:core:linear_cycle'
        WHEN 'core:linear_cycle' THEN 'core:sourceTypes:core:linear_cycle'
        WHEN 'agentSession' THEN 'core:sourceTypes:core:agentSession'
        WHEN 'core:agentSession' THEN 'core:sourceTypes:core:agentSession'
        WHEN 'meeting_summary' THEN 'core:sourceTypes:core:meeting_summary'
        WHEN 'core:meeting_summary' THEN 'core:sourceTypes:core:meeting_summary'
        WHEN 'meeting_transcript' THEN 'core:sourceTypes:core:meeting_transcript'
        WHEN 'core:meeting_transcript' THEN 'core:sourceTypes:core:meeting_transcript'
        WHEN 'meeting_minutes' THEN 'core:sourceTypes:core:meeting_minutes'
        WHEN 'core:meeting_minutes' THEN 'core:sourceTypes:core:meeting_minutes'
        WHEN 'conversation' THEN 'core:sourceTypes:core:conversation'
        WHEN 'core:conversation' THEN 'core:sourceTypes:core:conversation'
        WHEN 'other' THEN 'core:objectTypes:core:other'
        WHEN 'core:other' THEN 'core:objectTypes:core:other'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE kind_concept_id IS NULL
  AND source_kind IS NOT NULL
  AND btrim(source_kind) <> '';

UPDATE public.source
SET genre_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE btrim(document_kind)
        WHEN 'Document' THEN 'core:documentGenres:core:Document'
        WHEN 'core:Document' THEN 'core:documentGenres:core:Document'
        WHEN 'research' THEN 'core:documentGenres:core:research'
        WHEN 'core:research' THEN 'core:documentGenres:core:research'
        WHEN 'brief' THEN 'core:documentGenres:core:brief'
        WHEN 'core:brief' THEN 'core:documentGenres:core:brief'
        WHEN 'spec' THEN 'core:documentGenres:core:spec'
        WHEN 'core:spec' THEN 'core:documentGenres:core:spec'
        WHEN 'planDoc' THEN 'core:documentGenres:core:planDoc'
        WHEN 'core:planDoc' THEN 'core:documentGenres:core:planDoc'
        WHEN 'decisionDoc' THEN 'core:documentGenres:core:decisionDoc'
        WHEN 'core:decisionDoc' THEN 'core:documentGenres:core:decisionDoc'
        WHEN 'experimentResults' THEN 'core:documentGenres:core:experimentResults'
        WHEN 'core:experimentResults' THEN 'core:documentGenres:core:experimentResults'
        WHEN 'strategyDoc' THEN 'core:documentGenres:core:strategyDoc'
        WHEN 'core:strategyDoc' THEN 'core:documentGenres:core:strategyDoc'
        WHEN 'reflectPostmortem' THEN 'core:documentGenres:core:reflectPostmortem'
        WHEN 'core:reflectPostmortem' THEN 'core:documentGenres:core:reflectPostmortem'
        WHEN 'transcript' THEN 'core:documentGenres:core:transcript'
        WHEN 'core:transcript' THEN 'core:documentGenres:core:transcript'
        WHEN 'visionDoc' THEN 'core:documentGenres:core:visionDoc'
        WHEN 'core:visionDoc' THEN 'core:documentGenres:core:visionDoc'
        WHEN 'evidenceLog' THEN 'core:documentGenres:core:evidenceLog'
        WHEN 'core:evidenceLog' THEN 'core:documentGenres:core:evidenceLog'
        WHEN 'roadmap' THEN 'core:documentGenres:core:roadmap'
        WHEN 'core:roadmap' THEN 'core:documentGenres:core:roadmap'
        WHEN 'handoff' THEN 'core:documentGenres:core:handoff'
        WHEN 'core:handoff' THEN 'core:documentGenres:core:handoff'
        WHEN 'meetingNotes' THEN 'core:documentGenres:core:meetingNotes'
        WHEN 'core:meetingNotes' THEN 'core:documentGenres:core:meetingNotes'
        WHEN 'runbook' THEN 'core:documentGenres:dev:runbook'
        WHEN 'dev:runbook' THEN 'core:documentGenres:dev:runbook'
        WHEN 'deployRunbook' THEN 'core:documentGenres:dev:deployRunbook'
        WHEN 'dev:deployRunbook' THEN 'core:documentGenres:dev:deployRunbook'
        WHEN 'architectureDoc' THEN 'core:documentGenres:dev:architectureDoc'
        WHEN 'dev:architectureDoc' THEN 'core:documentGenres:dev:architectureDoc'
        WHEN 'apiSpec' THEN 'core:documentGenres:dev:apiSpec'
        WHEN 'dev:apiSpec' THEN 'core:documentGenres:dev:apiSpec'
        WHEN 'contentBrief' THEN 'core:documentGenres:marketing:contentBrief'
        WHEN 'marketing:contentBrief' THEN 'core:documentGenres:marketing:contentBrief'
        WHEN 'contentCalendar' THEN 'core:documentGenres:marketing:contentCalendar'
        WHEN 'marketing:contentCalendar' THEN 'core:documentGenres:marketing:contentCalendar'
        WHEN 'performanceReport' THEN 'core:documentGenres:marketing:performanceReport'
        WHEN 'marketing:performanceReport' THEN 'core:documentGenres:marketing:performanceReport'
        WHEN 'brandGuide' THEN 'core:documentGenres:marketing:brandGuide'
        WHEN 'marketing:brandGuide' THEN 'core:documentGenres:marketing:brandGuide'
        WHEN 'competitiveAnalysis' THEN 'core:documentGenres:product-strategy:competitiveAnalysis'
        WHEN 'product-strategy:competitiveAnalysis' THEN 'core:documentGenres:product-strategy:competitiveAnalysis'
        WHEN 'marketResearch' THEN 'core:documentGenres:product-strategy:marketResearch'
        WHEN 'product-strategy:marketResearch' THEN 'core:documentGenres:product-strategy:marketResearch'
        WHEN 'productSpec' THEN 'core:documentGenres:product-strategy:productSpec'
        WHEN 'product-strategy:productSpec' THEN 'core:documentGenres:product-strategy:productSpec'
        WHEN 'featureSpec' THEN 'core:documentGenres:product-strategy:featureSpec'
        WHEN 'product-strategy:featureSpec' THEN 'core:documentGenres:product-strategy:featureSpec'
        WHEN 'other' THEN 'core:objectTypes:core:other'
        WHEN 'core:other' THEN 'core:objectTypes:core:other'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE genre_concept_id IS NULL
  AND document_kind IS NOT NULL
  AND btrim(document_kind) <> '';

-- ── 4. Idempotent HAS_KIND / HAS_GENRE relation backfill (where Concept exists) ─

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Object', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.object e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Subject', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.subject e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Point', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.point e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Event', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.event e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Source', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.source e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_GENRE', 'Source', e.node_key, 'Concept', e.genre_concept_id, 0, '{}'::jsonb
FROM public.source e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.genre_concept_id
WHERE e.genre_concept_id IS NOT NULL
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;
