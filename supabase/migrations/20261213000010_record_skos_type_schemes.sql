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
          AND conname = 'concept_status_check'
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
-- Note (#15783): Historical pre-migration rows with unrecognized legacy kind
-- strings deliberately backfill to core:other ('core:objectTypes:core:other')
-- so every pre-existing row has a deterministic concept target. In contrast,
-- post-migration live writers use fallback_to_other=False so unrecognized
-- custom/runtime kinds stay NULL until their Concept is seeded or mapped.

UPDATE public.object
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE lower(btrim(object_kind))
        -- Core object kinds
        WHEN 'object' THEN 'core:objectTypes:core:Object'
        WHEN 'core:object' THEN 'core:objectTypes:core:Object'
        WHEN 'problem' THEN 'core:objectTypes:core:Problem'
        WHEN 'core:problem' THEN 'core:objectTypes:core:Problem'
        WHEN 'workitem' THEN 'core:objectTypes:core:WorkItem'
        WHEN 'core:workitem' THEN 'core:objectTypes:core:WorkItem'
        WHEN 'project' THEN 'core:objectTypes:core:Project'
        WHEN 'core:project' THEN 'core:objectTypes:core:Project'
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
        WHEN 'pullrequest' THEN 'core:objectTypes:dev:pullRequest'
        WHEN 'dev:pullrequest' THEN 'core:objectTypes:dev:pullRequest'
        WHEN 'bug' THEN 'core:objectTypes:dev:bug'
        WHEN 'dev:bug' THEN 'core:objectTypes:dev:bug'
        WHEN 'technicaldebt' THEN 'core:objectTypes:dev:technicalDebt'
        WHEN 'dev:technicaldebt' THEN 'core:objectTypes:dev:technicalDebt'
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
        WHEN 'dorametric' THEN 'core:objectTypes:dev:doraMetric'
        WHEN 'dev:dorametric' THEN 'core:objectTypes:dev:doraMetric'
        WHEN 'theme' THEN 'core:objectTypes:dev:theme'
        WHEN 'dev:theme' THEN 'core:objectTypes:dev:theme'
        -- portfolio (investment-portfolio-manager)
        WHEN 'mandate' THEN 'core:objectTypes:portfolio:mandate'
        WHEN 'portfolio:mandate' THEN 'core:objectTypes:portfolio:mandate'
        WHEN 'allocationtarget' THEN 'core:objectTypes:portfolio:allocationTarget'
        WHEN 'portfolio:allocationtarget' THEN 'core:objectTypes:portfolio:allocationTarget'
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
        WHEN 'competitorcontent' THEN 'core:objectTypes:marketing:competitorContent'
        WHEN 'marketing:competitorcontent' THEN 'core:objectTypes:marketing:competitorContent'
        -- product-strategy
        WHEN 'product' THEN 'core:objectTypes:product-strategy:product'
        WHEN 'product-strategy:product' THEN 'core:objectTypes:product-strategy:product'
        WHEN 'feature' THEN 'core:objectTypes:product-strategy:feature'
        WHEN 'product-strategy:feature' THEN 'core:objectTypes:product-strategy:feature'
        WHEN 'requirement' THEN 'core:objectTypes:product-strategy:requirement'
        WHEN 'product-strategy:requirement' THEN 'core:objectTypes:product-strategy:requirement'
        WHEN 'capability' THEN 'core:objectTypes:product-strategy:capability'
        WHEN 'product-strategy:capability' THEN 'core:objectTypes:product-strategy:capability'
        WHEN 'customerproblem' THEN 'core:objectTypes:product-strategy:customerProblem'
        WHEN 'product-strategy:customerproblem' THEN 'core:objectTypes:product-strategy:customerProblem'
        WHEN 'customersegment' THEN 'core:objectTypes:product-strategy:customerSegment'
        WHEN 'product-strategy:customersegment' THEN 'core:objectTypes:product-strategy:customerSegment'
        WHEN 'market' THEN 'core:objectTypes:product-strategy:market'
        WHEN 'product-strategy:market' THEN 'core:objectTypes:product-strategy:market'
        WHEN 'component' THEN 'core:objectTypes:product-strategy:component'
        WHEN 'product-strategy:component' THEN 'core:objectTypes:product-strategy:component'
        WHEN 'interface' THEN 'core:objectTypes:product-strategy:interface'
        WHEN 'product-strategy:interface' THEN 'core:objectTypes:product-strategy:interface'
        WHEN 'jobtobedone' THEN 'core:objectTypes:product-strategy:jobToBeDone'
        WHEN 'product-strategy:jobtobedone' THEN 'core:objectTypes:product-strategy:jobToBeDone'
        WHEN 'usecase' THEN 'core:objectTypes:product-strategy:useCase'
        WHEN 'product-strategy:usecase' THEN 'core:objectTypes:product-strategy:useCase'
        WHEN 'userjourney' THEN 'core:objectTypes:product-strategy:userJourney'
        WHEN 'product-strategy:userjourney' THEN 'core:objectTypes:product-strategy:userJourney'
        WHEN 'valueproposition' THEN 'core:objectTypes:product-strategy:valueProposition'
        WHEN 'product-strategy:valueproposition' THEN 'core:objectTypes:product-strategy:valueProposition'
        -- pm
        WHEN 'pm:issue' THEN 'core:objectTypes:pm:issue'
        WHEN 'card' THEN 'core:objectTypes:pm:card'
        WHEN 'pm:card' THEN 'core:objectTypes:pm:card'
        WHEN 'sprint' THEN 'core:objectTypes:pm:sprint'
        WHEN 'pm:sprint' THEN 'core:objectTypes:pm:sprint'
        WHEN 'kanbanboard' THEN 'core:objectTypes:pm:kanbanBoard'
        WHEN 'pm:kanbanboard' THEN 'core:objectTypes:pm:kanbanBoard'
        -- venture
        WHEN 'investment' THEN 'core:objectTypes:venture:investment'
        WHEN 'venture:investment' THEN 'core:objectTypes:venture:investment'
        WHEN 'program' THEN 'core:objectTypes:venture:program'
        WHEN 'venture:program' THEN 'core:objectTypes:venture:program'
        WHEN 'asset' THEN 'core:objectTypes:venture:asset'
        WHEN 'venture:asset' THEN 'core:objectTypes:venture:asset'
        WHEN 'fundingagreement' THEN 'core:objectTypes:venture:fundingAgreement'
        WHEN 'venture:fundingagreement' THEN 'core:objectTypes:venture:fundingAgreement'
        WHEN 'tranche' THEN 'core:objectTypes:venture:tranche'
        WHEN 'venture:tranche' THEN 'core:objectTypes:venture:tranche'
        WHEN 'condition' THEN 'core:objectTypes:venture:condition'
        WHEN 'venture:condition' THEN 'core:objectTypes:venture:condition'
        WHEN 'actionitem' THEN 'core:objectTypes:venture:actionItem'
        WHEN 'venture:actionitem' THEN 'core:objectTypes:venture:actionItem'
        ELSE 'core:objectTypes:core:other'
    END,
    'UTF8'
)), 'hex'), 16)
WHERE kind_concept_id IS NULL
  AND object_kind IS NOT NULL
  AND btrim(object_kind) <> '';

UPDATE public.subject
SET kind_concept_id = 'cpt_' || left(encode(sha256(convert_to(
    CASE lower(btrim(subject_kind))
        WHEN 'subject' THEN 'core:subjectTypes:core:Subject'
        WHEN 'core:subject' THEN 'core:subjectTypes:core:Subject'
        WHEN 'naturalperson' THEN 'core:subjectTypes:core:naturalPerson'
        WHEN 'core:naturalperson' THEN 'core:subjectTypes:core:naturalPerson'
        WHEN 'person' THEN 'core:subjectTypes:core:naturalPerson'
        WHEN 'legalperson' THEN 'core:subjectTypes:core:legalPerson'
        WHEN 'core:legalperson' THEN 'core:subjectTypes:core:legalPerson'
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
    CASE lower(btrim(point_kind))
        WHEN 'point' THEN 'core:pointTypes:core:Point'
        WHEN 'core:point' THEN 'core:pointTypes:core:Point'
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
        WHEN 'contentperformance' THEN 'core:pointTypes:marketing:contentPerformance'
        WHEN 'marketing:contentperformance' THEN 'core:pointTypes:marketing:contentPerformance'
        WHEN 'estimate' THEN 'core:pointTypes:pm:estimate'
        WHEN 'pm:estimate' THEN 'core:pointTypes:pm:estimate'
        WHEN 'retrospective' THEN 'core:pointTypes:pm:retrospective'
        WHEN 'pm:retrospective' THEN 'core:pointTypes:pm:retrospective'
        WHEN 'technicaldebt' THEN 'core:objectTypes:dev:technicalDebt'
        WHEN 'dev:technicaldebt' THEN 'core:objectTypes:dev:technicalDebt'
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
    CASE lower(btrim(event_kind))
        WHEN 'event' THEN 'core:eventTypes:core:Event'
        WHEN 'core:event' THEN 'core:eventTypes:core:Event'
        WHEN 'milestone' THEN 'core:eventTypes:core:milestone'
        WHEN 'core:milestone' THEN 'core:eventTypes:core:milestone'
        WHEN 'friction' THEN 'core:eventTypes:core:friction'
        WHEN 'core:friction' THEN 'core:eventTypes:core:friction'
        WHEN 'documentcreated' THEN 'core:eventTypes:core:documentCreated'
        WHEN 'core:documentcreated' THEN 'core:eventTypes:core:documentCreated'
        WHEN 'extraction' THEN 'core:eventTypes:core:extraction'
        WHEN 'core:extraction' THEN 'core:eventTypes:core:extraction'
        WHEN 'decision' THEN 'core:eventTypes:core:decision'
        WHEN 'core:decision' THEN 'core:eventTypes:core:decision'
        WHEN 'review' THEN 'core:eventTypes:core:review'
        WHEN 'core:review' THEN 'core:eventTypes:core:review'
        WHEN 'sessioncaptured' THEN 'core:eventTypes:core:sessionCaptured'
        WHEN 'core:sessioncaptured' THEN 'core:eventTypes:core:sessionCaptured'
        WHEN 'agentsession' THEN 'core:eventTypes:core:AgentSession'
        WHEN 'core:agentsession' THEN 'core:eventTypes:core:AgentSession'
        WHEN 'deployment' THEN 'core:eventTypes:core:deployment'
        WHEN 'core:deployment' THEN 'core:eventTypes:core:deployment'
        WHEN 'dev:deployment' THEN 'core:eventTypes:core:deployment'
        WHEN 'humanapproval' THEN 'core:eventTypes:core:humanApproval'
        WHEN 'core:humanapproval' THEN 'core:eventTypes:core:humanApproval'
        WHEN 'pointadded' THEN 'core:eventTypes:core:pointAdded'
        WHEN 'core:pointadded' THEN 'core:eventTypes:core:pointAdded'
        WHEN 'occurrence' THEN 'core:eventTypes:core:occurrence'
        WHEN 'core:occurrence' THEN 'core:eventTypes:core:occurrence'
        WHEN 'turn' THEN 'core:eventTypes:core:turn'
        WHEN 'core:turn' THEN 'core:eventTypes:core:turn'
        WHEN 'rolecreated' THEN 'core:eventTypes:core:roleCreated'
        WHEN 'core:rolecreated' THEN 'core:eventTypes:core:roleCreated'
        WHEN 'meeting' THEN 'core:eventTypes:core:meeting'
        WHEN 'core:meeting' THEN 'core:eventTypes:core:meeting'
        WHEN 'experiment' THEN 'core:eventTypes:core:experiment'
        WHEN 'core:experiment' THEN 'core:eventTypes:core:experiment'
        WHEN 'rulerevised' THEN 'core:eventTypes:agent-ops:ruleRevised'
        WHEN 'agent-ops:rulerevised' THEN 'core:eventTypes:agent-ops:ruleRevised'
        WHEN 'propened' THEN 'core:eventTypes:dev:prOpened'
        WHEN 'dev:propened' THEN 'core:eventTypes:dev:prOpened'
        WHEN 'prreviewed' THEN 'core:eventTypes:dev:prReviewed'
        WHEN 'dev:prreviewed' THEN 'core:eventTypes:dev:prReviewed'
        WHEN 'prmerged' THEN 'core:eventTypes:dev:prMerged'
        WHEN 'dev:prmerged' THEN 'core:eventTypes:dev:prMerged'
        WHEN 'prclosed' THEN 'core:eventTypes:dev:prClosed'
        WHEN 'dev:prclosed' THEN 'core:eventTypes:dev:prClosed'
        WHEN 'incidentdeclared' THEN 'core:eventTypes:dev:incidentDeclared'
        WHEN 'dev:incidentdeclared' THEN 'core:eventTypes:dev:incidentDeclared'
        WHEN 'incidentresolved' THEN 'core:eventTypes:dev:incidentResolved'
        WHEN 'dev:incidentresolved' THEN 'core:eventTypes:dev:incidentResolved'
        WHEN 'valuationmark' THEN 'core:eventTypes:portfolio:valuationMark'
        WHEN 'portfolio:valuationmark' THEN 'core:eventTypes:portfolio:valuationMark'
        WHEN 'cardcreated' THEN 'core:eventTypes:pm:cardCreated'
        WHEN 'pm:cardcreated' THEN 'core:eventTypes:pm:cardCreated'
        WHEN 'cardmoved' THEN 'core:eventTypes:pm:cardMoved'
        WHEN 'pm:cardmoved' THEN 'core:eventTypes:pm:cardMoved'
        WHEN 'sprintstarted' THEN 'core:eventTypes:pm:sprintStarted'
        WHEN 'pm:sprintstarted' THEN 'core:eventTypes:pm:sprintStarted'
        WHEN 'sprintcompleted' THEN 'core:eventTypes:pm:sprintCompleted'
        WHEN 'pm:sprintcompleted' THEN 'core:eventTypes:pm:sprintCompleted'
        WHEN 'stepstarted' THEN 'core:eventTypes:pm:stepStarted'
        WHEN 'pm:stepstarted' THEN 'core:eventTypes:pm:stepStarted'
        WHEN 'stepcompleted' THEN 'core:eventTypes:pm:stepCompleted'
        WHEN 'pm:stepcompleted' THEN 'core:eventTypes:pm:stepCompleted'
        WHEN 'gatepassed' THEN 'core:eventTypes:pm:gatePassed'
        WHEN 'pm:gatepassed' THEN 'core:eventTypes:pm:gatePassed'
        WHEN 'gateblocked' THEN 'core:eventTypes:pm:gateBlocked'
        WHEN 'pm:gateblocked' THEN 'core:eventTypes:pm:gateBlocked'
        WHEN 'disbursement' THEN 'core:eventTypes:venture:disbursement'
        WHEN 'venture:disbursement' THEN 'core:eventTypes:venture:disbursement'
        WHEN 'conditionmet' THEN 'core:eventTypes:venture:conditionMet'
        WHEN 'venture:conditionmet' THEN 'core:eventTypes:venture:conditionMet'
        WHEN 'actionitemcompleted' THEN 'core:eventTypes:venture:actionItemCompleted'
        WHEN 'venture:actionitemcompleted' THEN 'core:eventTypes:venture:actionItemCompleted'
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
    CASE lower(btrim(source_kind))
        WHEN 'source' THEN 'core:sourceTypes:core:Source'
        WHEN 'core:source' THEN 'core:sourceTypes:core:Source'
        WHEN 't0' THEN 'core:sourceTypes:core:T0'
        WHEN 'core:t0' THEN 'core:sourceTypes:core:T0'
        WHEN 't1' THEN 'core:sourceTypes:core:T1'
        WHEN 'core:t1' THEN 'core:sourceTypes:core:T1'
        WHEN 't2' THEN 'core:sourceTypes:core:T2'
        WHEN 'core:t2' THEN 'core:sourceTypes:core:T2'
        WHEN 't3' THEN 'core:sourceTypes:core:T3'
        WHEN 'core:t3' THEN 'core:sourceTypes:core:T3'
        WHEN 't4' THEN 'core:sourceTypes:core:T4'
        WHEN 'core:t4' THEN 'core:sourceTypes:core:T4'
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
        WHEN 'agentsession' THEN 'core:sourceTypes:core:agentSession'
        WHEN 'core:agentsession' THEN 'core:sourceTypes:core:agentSession'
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
    CASE lower(btrim(document_kind))
        WHEN 'document' THEN 'core:documentGenres:core:Document'
        WHEN 'core:document' THEN 'core:documentGenres:core:Document'
        WHEN 'research' THEN 'core:documentGenres:core:research'
        WHEN 'core:research' THEN 'core:documentGenres:core:research'
        WHEN 'brief' THEN 'core:documentGenres:core:brief'
        WHEN 'core:brief' THEN 'core:documentGenres:core:brief'
        WHEN 'spec' THEN 'core:documentGenres:core:spec'
        WHEN 'core:spec' THEN 'core:documentGenres:core:spec'
        WHEN 'plandoc' THEN 'core:documentGenres:core:planDoc'
        WHEN 'core:plandoc' THEN 'core:documentGenres:core:planDoc'
        WHEN 'decisiondoc' THEN 'core:documentGenres:core:decisionDoc'
        WHEN 'core:decisiondoc' THEN 'core:documentGenres:core:decisionDoc'
        WHEN 'experimentresults' THEN 'core:documentGenres:core:experimentResults'
        WHEN 'core:experimentresults' THEN 'core:documentGenres:core:experimentResults'
        WHEN 'strategydoc' THEN 'core:documentGenres:core:strategyDoc'
        WHEN 'core:strategydoc' THEN 'core:documentGenres:core:strategyDoc'
        WHEN 'reflectpostmortem' THEN 'core:documentGenres:core:reflectPostmortem'
        WHEN 'core:reflectpostmortem' THEN 'core:documentGenres:core:reflectPostmortem'
        WHEN 'transcript' THEN 'core:documentGenres:core:transcript'
        WHEN 'core:transcript' THEN 'core:documentGenres:core:transcript'
        WHEN 'visiondoc' THEN 'core:documentGenres:core:visionDoc'
        WHEN 'core:visiondoc' THEN 'core:documentGenres:core:visionDoc'
        WHEN 'evidencelog' THEN 'core:documentGenres:core:evidenceLog'
        WHEN 'core:evidencelog' THEN 'core:documentGenres:core:evidenceLog'
        WHEN 'roadmap' THEN 'core:documentGenres:core:roadmap'
        WHEN 'core:roadmap' THEN 'core:documentGenres:core:roadmap'
        WHEN 'handoff' THEN 'core:documentGenres:core:handoff'
        WHEN 'core:handoff' THEN 'core:documentGenres:core:handoff'
        WHEN 'meetingnotes' THEN 'core:documentGenres:core:meetingNotes'
        WHEN 'core:meetingnotes' THEN 'core:documentGenres:core:meetingNotes'
        WHEN 'runbook' THEN 'core:documentGenres:dev:runbook'
        WHEN 'dev:runbook' THEN 'core:documentGenres:dev:runbook'
        WHEN 'deployrunbook' THEN 'core:documentGenres:dev:deployRunbook'
        WHEN 'dev:deployrunbook' THEN 'core:documentGenres:dev:deployRunbook'
        WHEN 'architecturedoc' THEN 'core:documentGenres:dev:architectureDoc'
        WHEN 'dev:architecturedoc' THEN 'core:documentGenres:dev:architectureDoc'
        WHEN 'apispec' THEN 'core:documentGenres:dev:apiSpec'
        WHEN 'dev:apispec' THEN 'core:documentGenres:dev:apiSpec'
        WHEN 'contentbrief' THEN 'core:documentGenres:marketing:contentBrief'
        WHEN 'marketing:contentbrief' THEN 'core:documentGenres:marketing:contentBrief'
        WHEN 'contentcalendar' THEN 'core:documentGenres:marketing:contentCalendar'
        WHEN 'marketing:contentcalendar' THEN 'core:documentGenres:marketing:contentCalendar'
        WHEN 'performancereport' THEN 'core:documentGenres:marketing:performanceReport'
        WHEN 'marketing:performancereport' THEN 'core:documentGenres:marketing:performanceReport'
        WHEN 'brandguide' THEN 'core:documentGenres:marketing:brandGuide'
        WHEN 'marketing:brandguide' THEN 'core:documentGenres:marketing:brandGuide'
        WHEN 'competitiveanalysis' THEN 'core:documentGenres:product-strategy:competitiveAnalysis'
        WHEN 'product-strategy:competitiveanalysis' THEN 'core:documentGenres:product-strategy:competitiveAnalysis'
        WHEN 'marketresearch' THEN 'core:documentGenres:product-strategy:marketResearch'
        WHEN 'product-strategy:marketresearch' THEN 'core:documentGenres:product-strategy:marketResearch'
        WHEN 'productspec' THEN 'core:documentGenres:product-strategy:productSpec'
        WHEN 'product-strategy:productspec' THEN 'core:documentGenres:product-strategy:productSpec'
        WHEN 'featurespec' THEN 'core:documentGenres:product-strategy:featureSpec'
        WHEN 'product-strategy:featurespec' THEN 'core:documentGenres:product-strategy:featureSpec'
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
