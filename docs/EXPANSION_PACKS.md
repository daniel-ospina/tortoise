# Expansion Packs — Authoring Guide

Expansion packs extend Tortoise's core ontology with domain-specific vocabularies, topic taxonomies, lifecycles, relationships, and extraction guidance. Packs are declarative YAML (`manifest.yaml`)—no code runs on load—and model every entity kind, document genre, and topic tag as a standard W3C SKOS concept.

For a starter file you can copy, see [`packs/_template/manifest.yaml`](../packs/_template/manifest.yaml). For the core entity and taxonomy specification, see [`docs/ONTOLOGY.md`](ONTOLOGY.md).

## What is an expansion pack?

Tortoise ships five core entity types (`Subject`, `Object`, `Point`, `Event`, `Source`) and a general-purpose core vocabulary. An expansion pack layers domain concepts on top of that core so extraction, search, and reasoning work in your domain's language.

Seven starter packs are enabled by default:

- `dev` — software engineering (epics, issues, pull requests, bugs, incidents, risks, DORA metrics, runbooks)
- `marketing` — campaigns, channels, audiences, content assets
- `product-strategy` — features, requirements, components, interfaces, customer segments, use cases
- `pm` (`packs/project-management/`) — project tracking (issues, sprints, cards, boards, estimates)
- `agent-ops` — agent operational workflows and rationales
- `finance` — revenue streams, commercial pricing tiers, and funding rounds
- `gtm` — commercial deals and ideal customer profiles

Two additional packs ship in the catalog for opt-in use:

- `venture` — funds, portfolio investments, programs, assets, funding agreements, tranches, gating conditions, disbursements, and action items
- `portfolio` (`packs/investment-portfolio-manager/`) — an overlay on `venture` for mandates, allocation targets, and valuation marks

You can enable or disable shipped packs per graph and upload your own custom packs alongside them.

## When to write a pack

- **Write a pack** when your domain has recurring entity types the core ontology does not name (for example `contract`, `patientCase`, or `tranche`), domain-specific topic hierarchies, stage lifecycles, structured numeric fields, or extraction rules for what to keep versus ignore.
- **Skip a pack** for one-off ideas. A `statement` Point about any core entity is always valid without a pack.

## Anatomy of a pack manifest

Every pack is defined by a `manifest.yaml` file with top-level metadata, an `ontology` section containing unified SKOS `concepts`, optional `relations`, `hierarchies`, `chains`, `guards`, `constraints`, and an `extraction` section.

```yaml
namespace: mydomain          # REQUIRED: camelCase, no colons or whitespace, not a reserved starter name
name: My Domain Pack         # REQUIRED: human-readable display name
version: "0.1.0"             # REQUIRED: semantic version
tier: free                   # REQUIRED: free | premium
description: Domain vocabulary for commercial contracts, reviews, and compliance topics.

ontology:
  extends: core              # always 'core'

  concepts:
    # 1. Domain entity kind (schemeRole: kind)
    - slug: mydomain:contract
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Contract
      altLabels:
        - commercial agreement
        - vendor deal
      definition: A binding commercial agreement between two or more parties.
      scopeNote: Use for signed or negotiated agreements; informal notes stay core:statement.
      broader:
        - core:agreement
      related:
        - core:standard
      behavior:
        examples:
          - MSA with Acme Cloud (2026)
        nearMisses:
          - standard
        enforcement: retry
        values:
          - name: committedAmountMinor
            valueKind: money
            required: true
            cardinality: one
        pipeline:
          defaultStage: stg_draft
          stages:
            - {id: stg_draft, label: Draft, order: 0, slot: entry}
            - {id: stg_active, label: Active, order: 1, slot: active}
            - {id: stg_closed, label: Closed, order: 2, slot: terminal, outcome: completed}
        folds:
          - event: contractSigned
            stage: stg_active

    # 2. Domain event kind (schemeRole: kind)
    - slug: mydomain:contractSigned
      scheme: core:eventTypes
      schemeRole: kind
      prefLabel: Contract Signed
      definition: A dated signing occurrence for a commercial contract.
      broader:
        - core:Event

    # 3. Topic taxonomy concepts (schemeRole: topic)
    - slug: mydomain:compliance
      scheme: mydomain:topics
      schemeRole: topic
      prefLabel: Compliance
      altLabels:
        - regulatory compliance
      definition: Regulatory and policy compliance topics across the organization.

    - slug: mydomain:gdpr
      scheme: mydomain:topics
      schemeRole: topic
      prefLabel: GDPR
      definition: EU General Data Protection Regulation requirements and reviews.
      broader:
        - mydomain:compliance

  relations:
    - predicate: governedBy
      mechanism: IMPL
      semantics: addresses
      fromKind: mydomain:contract
      toKind: core:standard
      cardinality: many_to_many

  hierarchies:
    - path: "Contract → WorkItem"
      type: hasPart

  chains:
    - id: contractFlow
      name: Contract Lifecycle
      description: How a contract moves through signing events.
      steps: [contract, contractSigned]
      enforcement: warn

  memory_granularity: >-
    Durable: contract terms, owners, renewal windows, and compliance obligations.
    Ephemeral: scheduling emails, draft redline chatter, and call logistics.

depends_on: []               # top-level list of pack namespaces this pack references

extraction:
  active: true
  sourceTypes: [conversation, document]
  enforcement:
    default: warn
    kinds:
      contract: retry
    relations: {}
    chains: {}

connectors: []
tools: []
```

### Required top-level fields

| Field | Requirement | Notes |
|---|---|---|
| `namespace` | Required | Short identifier prefix (for example `acme`, `legal`). Must be camelCase without whitespace or colons. `tortoise pack new` additionally refuses a namespace that reuses a core kind, a reserved starter namespace, or a namespace the shipped catalog already declares (for example `venture`, `finance`, `gtm`, `portfolio`), and the hosted upload rejects those reserved namespaces too. |
| `name` | Required | Human-readable name displayed in the Dashboard and CLI. |
| `version` | Required | Semantic version string (for example `"0.1.0"`). |
| `tier` | Required | `free` or `premium`. |
| `description` | Optional | Short summary of what the pack covers. |
| `depends_on` | Optional | Top-level list of other pack namespaces referenced by your concepts, relations, or guards (place at the root of the file, not under `ontology:`). |

## Unified SKOS concepts (`ontology.concepts`)

Every kind, document genre, and topic tag in Tortoise is a first-class SKOS `:Concept` organized inside a `:ConceptScheme`.

### Scheme roles: `kind` vs `topic`

- **`schemeRole: kind`** defines entity types and document genres. Concepts with `schemeRole: kind` must belong to one of the six core type schemes:
  - `core:objectTypes` — persistent domain nouns (`Object`)
  - `core:subjectTypes` — actors such as customers, vendors, or roles (`Subject`)
  - `core:pointTypes` — specialized belief claims (`Point`)
  - `core:eventTypes` — timestamped occurrences (`Event`)
  - `core:sourceTypes` — provenance source types (`Source`)
  - `core:documentGenres` — genres applied to document sources (`sourceKind: document`)
- **`schemeRole: topic`** defines hierarchical subject tags backed by `TAGGED` edges. Topic concepts use a custom scheme slug (such as `mydomain:topics`) and organize knowledge by subject area independently of entity type.

### Concept fields

| Field | Required | Meaning |
|---|---|---|
| `slug` | Required | Unique concept identifier. Use `{namespace}:{kind}` (or bare camelCase, which resolves to your namespace). Use `core:{kind}` only when extending an existing core concept. |
| `scheme` | Required | Owning `ConceptScheme` slug (one of the six `core:*` schemes for `kind`, or your custom topic scheme for `topic`). |
| `schemeRole` | Optional | `kind` (default) or `topic`. |
| `prefLabel` | Recommended | Canonical human display label (unique per scheme among live concepts). |
| `altLabels` | Optional | List of synonyms, surface aliases, and alternative spellings for classification and search. |
| `definition` | Recommended | Concise definition of what the concept represents; fed directly into extraction prompts. |
| `scopeNote` | Optional | Usage boundary and disambiguation note distinguishing this concept from sibling concepts. |
| `broader` | Optional | List of parent concept slugs (`skos:broader`). Forms an acyclic hierarchy. |
| `related` | Optional | List of associative concept slugs (`skos:related`). Associative only—never widens read filters or inherits behavior. |
| `exactMatch` | Optional | List of equivalent concept slugs across packs or schemes (`skos:exactMatch`, for example `dev:issue` ↔ `pm:issue`). Symmetric at read time. |
| `status` | Optional | `live` (default), `deprecated`, or `superseded`. Deprecated concepts stay readable for existing data but leave active extraction menus. |
| `behavior` | Optional | Operational hooks for extraction, pipelines, values, and credibility tiers (see below). |

### Hierarchy and search expansion

- **Parentage (`broader` / narrower):** Membership and `behavior` resolution walk upward along `broader` links.
- **Query filtering:** Filtering by a concept expands **downward only** to its narrower descendants plus symmetric `exactMatch` concepts—never upward to parents and never across `related` links. For example, querying `core:WorkItem` returns `dev:issue`, `pm:issue`, and `venture:actionItem`, while querying `dev:issue` returns `dev:issue` and `pm:issue` without pulling sibling `core:WorkItem` kinds.
- **Confidence isolation:** Taxonomy nodes and SKOS edges (`BROADER`, `RELATED`, `EXACT_MATCH`, `HAS_KIND`, `HAS_GENRE`, `TAGGED`) never carry or propagate Evidence Propagation (EP) confidence.

## Per-concept `behavior` options

Add operational rules inside a concept's `behavior:` block:

| Key | Applies to | Meaning |
|---|---|---|
| `examples` | Any `kind` | Concrete instance names that help the classifier recognize the kind. |
| `nearMisses` | Any `kind` | Easily confused kinds (own namespace, `ns:kind`, or core) used to sharpen disambiguation. |
| `enforcement` | Any `kind` | `warn` (default) or `retry` (re-check on near-miss). Overrides `extraction.enforcement`. |
| `extractable` | Any `kind` | Boolean (default `true`). Set `false` to register a kind without letting automatic extraction mint it. |
| `storeAs` | Any `kind` | Storage routing hint (`entity`, `claim`, `decision`, `event`, `tag`). |
| `pipeline` | `core:objectTypes` | Per-kind stage lifecycle with default stages and canonical slots. |
| `folds` | `core:objectTypes` | Event-to-stage transitions mapping pack event kinds onto pipeline stages. |
| `values` | Any `kind` | Structured numeric value fields carried by entities of this kind. |
| `credibilityTier` | `core:sourceTypes` | Source evidence tier (`T0`–`T4`) inherited by claims extracted from this source kind. |

### Stage pipelines and folds (`behavior.pipeline`, `behavior.folds`)

Stage-driven kinds (deals, investments, tranches, contracts) can declare a default lifecycle using `behavior.pipeline`:

```yaml
- slug: mydomain:tranche
  scheme: core:objectTypes
  schemeRole: kind
  prefLabel: Tranche
  broader: [core:Object]
  behavior:
    pipeline:
      defaultStage: pending
      stages:
        - {id: pending, label: Pending, order: 0, slot: entry}
        - {id: conditions-met, label: Conditions met, order: 1, slot: entry}
        - {id: released, label: Released, order: 2, slot: terminal, outcome: won}
        - {id: denied, label: Denied, order: 3, slot: terminal, outcome: lost}
    folds:
      - event: disbursement
        stage: released
```

Pipeline stage rules:

- `stages[].id` is the stable stage identifier (renaming `label` never moves existing objects).
- `stages[].order` must be unique, non-negative integers defining forward progression.
- `stages[].slot` must be one of `entry`, `active`, `suspended`, or `terminal`.
- `stages[].outcome` is required when `slot: terminal` (`won`, `lost`, `withdrawn`, or `completed`) and omitted on non-terminal stages.
- `folds` maps event kinds declared by the same pack onto stages in `pipeline.stages`. Terminal stages are sticky—later casual mentions do not reopen a closed object unless explicitly reopened.

### Structured value fields (`behavior.values`)

Declare closed numeric fields on a concept when extraction should preserve exact figures:

```yaml
behavior:
  values:
    - name: committedAmountMinor
      valueKind: money        # money | percent | multiple | duration | quantity
      required: true
      cardinality: one        # one (default) | many
```

Property names must be bare identifiers (no namespace prefix, colons, or spaces). Each `valueKind` refers to a standard value shape (for example `money` uses ISO 4217 minor units plus currency, and `percent` uses basis points).

## The enforcement ladder (warn | retry)

`warn` and `retry` are the operative levels (a hard `block` is reserved for future per-pack opt-in):

- **warn** (default) — the extractor emits a structured warning and proceeds. Use for soft constraints (chain bypasses, near-misses).
- **retry** — the kind classifier retries (bounded) on a near-miss before accepting a fallback classification. Use for kinds that are important and confusable (for example `rule` vs `standard`).

Resolution order for a kind: per-concept `behavior.enforcement` → `extraction.enforcement.kinds` → `extraction.enforcement.default` → `warn`.

## Memory granularity (`ontology.memory_granularity`)

Place `memory_granularity` directly under `ontology:` (not at the top level of the manifest) to tell extraction what to keep as durable memory and what to strip as ephemeral noise:

```yaml
ontology:
  extends: core
  memory_granularity: >-
    Durable: architecture decisions, root causes, and chosen mitigations.
    Ephemeral: CI status noise, temporary workarounds, and scheduling logistics.
```

## Relations, hierarchies, and chains

### Relations (`ontology.relations`)

Declare domain edges between kinds:

```yaml
depends_on: [product-strategy]  # top-level: required when a relation targets another pack's kind

ontology:
  relations:
    - predicate: implements
      mechanism: IMPL          # IMPL (supports) | NAND (contradicts)
      semantics: addresses     # core Layer-2 meaning from docs/ONTOLOGY.md §8
      fromKind: mydomain:task
      toKind: product-strategy:feature
      cardinality: many_to_many
      nearMisses: [related]
```

A `fromKind`/`toKind` in another pack's namespace requires that namespace in the top-level `depends_on` list; `core` and your own namespace always resolve.

- **Endpoint-kind binding (`#11656`):** Declared relations bind endpoint kinds at write time via `tortoise/kind_pair_binding.py` (Option A + Explicit Cross-Pack Enforcement):
  - **Core ↔ Core** rules live in `CORE_RELATIONS` (`tortoise/pack_registry.py`) and bind on every graph.
  - **Same-pack and Pack ↔ Core** rules bind whenever that pack is installed on the graph (`pack ∪ core`).
  - **Cross-pack** rules declared by pack `P` naming foreign pack `Q` require an explicit, acyclic `depends_on` entry for `Q` and bind **only when both `P` and `Q` are installed** (or under the unconfigured catalog union).
  - **Verdicts:** `ok` (endpoints match a declared pair's downward/equivalence closure), `mismatch` (pair contradicts an active rule inside its vocabulary or reverses it — **blocks by default** under D1 unless `extraction.enforcement.relations.<predicate>: warn`), `unknown_kind` (missing, blank, or `unclassified` endpoint kind — fails open and writes), and `unbound` (no active rule owns the predicate and both endpoints' vocabularies — writes unchanged). Replay folds classify and count without raising or skipping writes.
- **Writable vs declaration-only:** Declaring `mechanism: IMPL` or `NAND` binds the verb to the epistemic operator write path (`tortoise_link_entities`). Structural core predicates (such as `hasPart`, `dependsOn`, `ownedBy`, `managedBy`, `authoredBy`, `participatesIn`, `related`, `wasDerivedFrom`, `references`, `realises`, `serves`, `access`) bind to the structural edge path. If a relation is meant purely for documentation with no write mechanism, add `declarationOnly: true` to silence validation warnings.
- **Warn-not-block for undeclared labels:** Predicate-declaredness validation reports relation write verdicts (`writable`, `declaration-only`, or `predicate-not-in-allowlist`) as warnings rather than blocking pack load. Declared-pair endpoint mismatches default to `block`; override per predicate with `extraction.enforcement.relations.<predicate>: warn`.
- **Qualified `access`:** When `semantics: access`, also declare `qualifier: read | write | read-write`.

### Hierarchies and chains

- **`ontology.hierarchies`** documents compositional parent-child paths for UIs (for example `path: "Investment → Program"`, `type: hasPart`).
- **`ontology.chains`** declares ordered kind sequences (for example `[fundingAgreement, tranche, condition, disbursement]`) with `enforcement: warn` or `retry` so extraction wires entities in the right direction.

## Chains

A chain is an ordered kind path the extractor respects when connecting `about_entities`. Example: the agent-ops `ruleLifecycle` chain `[rule, rationale, ruleRevised]` — a rule must be grounded in its rationale. The chain enforcer rewires reverse-order pairs deterministically (never invents, never drops) and warns on violations. Steps resolve to your pack's kinds, core kinds, or exactly one other pack's kinds (ambiguous bare names are validation errors — use `ns:kind`).

## Write guards (`ontology.guards`)

A write guard is an optional, deterministic, zero-LLM redirect rule that catches misfiled entity names and routes them to the right kind and layer without ever rejecting a write:

```yaml
ontology:
  guards:
    - kind: contract
      layer: object
      onConfusion:
        - when: nameMatches            # nameMatches (regex) | nameStartsWith (literal)
          pattern: '^CONTRACT-[0-9]+$'
          redirect: contract           # core, this pack's namespace, or a pack in depends_on
          fallback: core:WorkItem      # REQUIRED: must be a core kind
          reason: 'CONTRACT-<n> handles belong to mydomain:contract'
```

- Every `redirect` target must live in `core`, your own namespace, or a namespace declared in `depends_on`.
- Every rule must include a core `fallback` kind used if the target pack is not enabled on the destination graph.
- Guards never block writes: they redirect with structured metadata (`kind_redirect`), degrade to `fallback` or abstain if a target is unavailable (`kind_redirect_skipped`), and can always be overridden per call with `intent="as_declared"`.

## Business-logic constraints (`ontology.constraints`)

Constraints declare quantitative or exclusivity rules so Tortoise can detect incompatibilities across claims even when their wording does not directly contradict:

```yaml
ontology:
  constraints:
    - id: allocation-targets
      type: sumBound
      "on": mydomain:allocationTarget   # quote "on" in YAML so it is not parsed as boolean true
      bound: 100
      unit: pct
      comparator: "<="
      scope: [period]
      description: Allocation targets in one mandate share one 100% budget.
    - id: licence-seats
      type: capacity
      "on": mydomain:licence
      bound: 20
      unit: seat
      capacityByUnit: {seat: person}
      description: A seat licence admits one person per seat.
```

Supported constraint types: `sumBound`, `capacity`, `exclusive`, and `singleOwner`. Valid quantitative units are `pct`, `seat`, `person`, `hour`, `fte`, `day`, and `slot`. Valid `scope` dimensions are `[period]`.

⚠️ `sumBound` and `capacity` are computed and gated today. `exclusive` and `singleOwner` are accepted and validated, but their cardinality check is not yet consulted by the capture path or evals, so declaring one changes nothing in the pipeline yet.

## Authoring, validating, and enabling packs

### 1. Scaffold and validate with the CLI

```bash
# Create a new pack directory from packs/_template/manifest.yaml
tortoise pack new mydomain

# Validate schema, cross-pack references, guards, constraints, and relation verdicts
tortoise pack validate packs/mydomain

# Machine-readable JSON output for CI
tortoise pack validate packs/mydomain --json
```

### 2. Enable packs per graph

#### Hosted (Tortoise Cloud)

- **Dashboard UI:** Open **Settings → Configured packs** (or the pack menu on any graph row in **Graphs**) to enable, disable, or remove packs per graph, or to upload a custom `manifest.yaml`.
- **Upload a custom pack via REST:**

  ```bash
  curl -X POST https://api.premiselabs.co/v1/packs/manifests \
    -H "Authorization: Bearer $TORTOISE_API_KEY" \
    -H "Content-Type: application/json" \
    -d "{\"manifest_yaml\": $(jq -Rs . < packs/mydomain/manifest.yaml)}"
  ```

- **Inspect or update a graph's active packs via REST:**
  - `GET /v1/packs` — list active packs for the default graph
  - `GET /v1/graphs/{graph_id}/packs?org_id={org_id}` — list configured packs, available catalog packs, and current `revision`
  - `PUT /v1/graphs/{graph_id}/packs?org_id={org_id}` — replace the desired active/disabled pack set for a graph; the body requires `packs` and the current `expected_revision` (a mismatch returns `409` with the current revision; omit a namespace to remove it)
  - `POST /v1/graphs` — requires `org_id` and `name` in the body; optionally pass `packs: [{namespace, status}]` when creating a new graph (signed-in Dashboard session, `owner` or `admin` role for `packs`; key-driven provisioning uses `POST /v1/organizations/{org_id}/graphs` with a `graphs:create` key)

#### Self-hosted

Place your pack directory under the folder configured in `TORTOISE_PACKS_DIR` (for example `packs/mydomain/manifest.yaml`) and restart the Tortoise daemon. All valid packs in `TORTOISE_PACKS_DIR` are loaded at startup.

### Hosted vs self-hosted capabilities

Both surfaces run the same shared manifest validator. Two differences apply to hosted custom pack uploads (`POST /v1/packs/manifests`):

| Capability | Self-hosted (`TORTOISE_PACKS_DIR`) | Hosted custom upload (`POST /v1/packs/manifests`) |
|---|---|---|
| SKOS `concepts`, `behavior.pipeline`, `behavior.values`, `relations`, `chains`, `constraints`, `memory_granularity` | Supported | Supported |
| `connectors` and `tools` entrypoints | Supported | Not supported (ontology-only) |
| `ontology.guards` and event-driven `folds` | Supported | Rejected at upload time (compiled from filesystem catalog only) |
| Reserved starter namespaces (`dev`, `pm`, `marketing`, `product-strategy`, `agent-ops`) and shipped catalog namespaces (`venture`, `finance`, `gtm`, `portfolio`) | Rejected by `tortoise pack new` (hand-placed manifests are not rejected by the loader) | Rejected at upload time |

## Testing a pack

1. **Validate** — `tortoise pack validate <dir>` (or `--json` for machines). Runs the same schema + cross-pack validation as the daemon and prints the relation write-path verdict table (`writable` / `declaration-only` / `predicate-not-in-allowlist`). The exit code covers both registry buckets and unresolved `depends_on` references, scoped to your pack's namespace.
2. **Extract** — mine a representative transcript with the offline/mock model and check the minted kinds (`tortoise list-kinds`, queries on the graph).
3. **Iterate** — fix near-misses by adding `nearMisses` and `altLabels`; tighten chains with `enforcement: warn`; declare `retry` where the classifier hesitates.

**The offline testing recipe:** run extraction with a deterministic model (the test suite's `MockModel` / the CLI's offline default) — no network, no cost — and assert the kinds and edges the pack requires.

## Portable W3C SKOS export

Because pack kinds, document genres, and topic tags are stored as W3C SKOS `ConceptScheme` and `Concept` nodes, you can export your graph together with its complete taxonomy in standard RDF formats:

- **CLI (self-hosted / local):**

  ```bash
  # JSON-LD 1.1 with offline @context
  tortoise export --no-encrypt --db ~/.tortoise/tortoise.db --format jsonld --output graph.jsonld

  # RDF Turtle
  tortoise export --no-encrypt --db ~/.tortoise/tortoise.db --format turtle --output graph.ttl
  ```

  ⚠️ `tortoise export` encrypts by default: without `--no-encrypt` the document is wrapped in an encrypted `tortoise-export-v1` envelope, which an RDF/JSON-LD consumer cannot parse.

- **Hosted REST API (owner session):**
  - `GET /v1/organizations/{org_id}/export?format=jsonld` (or `format=turtle`)
  - `GET /v1/graphs/{graph_id}/export?org_id={org_id}&format=jsonld` (or `format=turtle`)

Exports serialize `skos:ConceptScheme`, `skos:Concept`, `skos:prefLabel`, `skos:altLabel`, `skos:definition`, `skos:scopeNote`, `skos:broader`, `skos:related`, `skos:exactMatch`, and entity links (`tortoise:hasKind`, `tortoise:hasGenre`, `tortoise:tagged`), and automatically redact credential-shaped values.

## Reference

- Starter template: [`packs/_template/manifest.yaml`](../packs/_template/manifest.yaml)
- Canonical ontology: [`docs/ONTOLOGY.md`](ONTOLOGY.md)
- Shipped examples: [`packs/dev/manifest.yaml`](../packs/dev/manifest.yaml), [`packs/venture/manifest.yaml`](../packs/venture/manifest.yaml), [`packs/project-management/manifest.yaml`](../packs/project-management/manifest.yaml)
