# Kind-menu ontology audit (#14936)

**48 kinds** declared across the installed packs. This is a mechanical inventory: it names what a
human must rule on. It does not decide.

## 1. The hypernym problem

| kind | description | why it always answers |
|---|---|---|
| `statement` | A durable belief, claim, or proposition — the extraction write kind | **true of every extracted item** — so it is always a defensible answer while the other 47 are only sometimes defensible. Offering a superordinate class as a peer choice is the ambiguity, not the model. |

## 2. Same concept, two names (across packs)

⚠️ The owner's ruling: cross-pack duplication is **intentional** (each pack must be self-sufficient) and is
**not to be deleted**. The question is only whether the two descriptions are consistent, and whether one
should declare the other as a synonym so a classifier is not punished for picking either.

| concept | kinds | descriptions consistent? |
|---|---|---|
| `issue` | `dev:issue`: A tracked unit of work (≡ pm:issue)<br>`pm:issue`: A tracked work item (GitHub Issue, Linear issue, Asana task) — ≡ dev:i | **differ — worth aligning** |

## 3. Near-duplicate descriptions (similarity ≥ 0.55)

Each row is a **human ruling**: merge (with synonyms), or disambiguate the description. Per the owner: if they
are only mildly ambiguous and used similarly, leaving them is acceptable.

| similarity | kinds |
|---|---|
| 0.644 | `venture:actionItemCompleted` — The dated completion of an action item. An Event: it records <br> `venture:conditionMet` — The dated satisfaction of a gating condition. An Event: a fa |
| 0.605 | `dev:bug` — A technical defect — code deviates from expected behavior (p <br> `dev:incident` — A production problem — service deviates from its SLO/standar |
| 0.599 | `venture:actionItemCompleted` — The dated completion of an action item. An Event: it records <br> `venture:disbursement` — The dated movement of money against a tranche — a release of |
| 0.582 | `marketing:campaign` — A coordinated marketing effort that produces content for an <br> `marketing:channel` — The distribution surface through which content reaches an au |
| 0.578 | `product-strategy:useCase` — A concrete scenario in which a user achieves a goal using th <br> `product-strategy:userJourney` — The ordered steps a user takes to complete a goal with the p |

## 4. Kinds whose description names another kind (declared overlap in prose)

| kind | names | description |
|---|---|---|
| `dev:issue` | `pm:issue` | A tracked unit of work (≡ pm:issue) |
| `dev:theme` | `venture:investment` | A strategic investment area that groups epics (e.g. scalability, reliability, developer friction) |
| `dev:pullRequest` | `dev:code` | A proposed code change with a review lifecycle (GitHub PR / merge request) |
| `dev:bug` | `dev:code` | A technical defect — code deviates from expected behavior (problem family) |
| `dev:risk` | `dev:incident` | An identified hazard, before it becomes an incident. |
| `dev:technicalDebt` | `dev:incident` | A known shortcut that costs future velocity (register item with cost-of-delay framing: velocity tax, incident |
| `dev:technicalDebt` | `dev:risk` | A known shortcut that costs future velocity (register item with cost-of-delay framing: velocity tax, incident |
| `portfolio:allocationTarget` | `portfolio:mandate` | The weight the portfolio is steered toward for one asset class, sector or geography — and the benchmark weight |
| `portfolio:allocationTarget` | `venture:investment` | The weight the portfolio is steered toward for one asset class, sector or geography — and the benchmark weight |
| `portfolio:allocationTarget` | `venture:asset` | The weight the portfolio is steered toward for one asset class, sector or geography — and the benchmark weight |
| `portfolio:valuationMark` | `venture:investment` | The dated act of marking a position's value — a quarterly or annual mark, an impairment, a write-up. An Event: |
| `marketing:campaign` | `marketing:content` | A coordinated marketing effort that produces content for an audience |
| `marketing:campaign` | `marketing:audience` | A coordinated marketing effort that produces content for an audience |
| `marketing:content` | `marketing:campaign` | A piece of marketing material (post, article, video) produced by a campaign |
| `marketing:channel` | `marketing:content` | The distribution surface through which content reaches an audience |
| `marketing:channel` | `marketing:audience` | The distribution surface through which content reaches an audience |
| `marketing:audience` | `marketing:campaign` | The group of people a campaign targets |
| `product-strategy:feature` | `product-strategy:product` | A delivered increment of product behaviour a customer segment experiences |
| `product-strategy:feature` | `product-strategy:customer` | A delivered increment of product behaviour a customer segment experiences |
| `product-strategy:capability` | `product-strategy:feature` | A standing ability the organisation needs to serve a customer segment, distinct from the features that realise |
| `product-strategy:capability` | `product-strategy:customer` | A standing ability the organisation needs to serve a customer segment, distinct from the features that realise |
| `product-strategy:customer` | `product-strategy:product` | An organization or person who buys or uses the product |
| `product-strategy:customerSegment` | `product-strategy:product` | A group of customers with shared needs the product targets |
| `product-strategy:market` | `product-strategy:product` | The competitive arena the product operates in |
| `product-strategy:competitor` | `product-strategy:product` | An organization offering a product that competes with ours |
| `product-strategy:customerProblem` | `product-strategy:feature` | An unmet customer need — the problem a feature addresses (problem family) |
| `product-strategy:customerProblem` | `product-strategy:customer` | An unmet customer need — the problem a feature addresses (problem family) |
| `product-strategy:useCase` | `product-strategy:product` | A concrete scenario in which a user achieves a goal using the product |
| `product-strategy:userJourney` | `product-strategy:product` | The ordered steps a user takes to complete a goal with the product |
| `product-strategy:jobToBeDone` | `product-strategy:product` | The underlying job a customer hires the product to do |
| `product-strategy:jobToBeDone` | `product-strategy:customer` | The underlying job a customer hires the product to do |
| `product-strategy:valueProposition` | `product-strategy:product` | Why a customer segment should choose this product over alternatives |
| `product-strategy:valueProposition` | `product-strategy:customer` | Why a customer segment should choose this product over alternatives |
| `product-strategy:requirement` | `product-strategy:feature` | A stated need a feature must satisfy |
| `product-strategy:component` | `product-strategy:interface` | A unit of functionality that encapsulates related behaviour behind a well-defined interface, and is replaceabl |
| `product-strategy:interface` | `product-strategy:component` | A part of a component that exposes the component's services to consumers, carrying its own owner, type and spe |
| `pm:card` | `pm:issue` | A generic work unit on a board (supertype of issue) |
| `venture:program` | `product-strategy:product` | A multi-milestone initiative under an investment that produces deliverables — an R&D programme, product line, |
| `venture:program` | `venture:investment` | A multi-milestone initiative under an investment that produces deliverables — an R&D programme, product line, |
| `venture:asset` | `product-strategy:product` | A produced or protected thing a programme owns — a product, technology, dataset, patent family or other intell |
| `venture:tranche` | `venture:disbursement` | A scheduled parcel of the funds committed by a funding agreement — the release of each parcel is conditional. |
| `venture:condition` | `product-strategy:requirement` | A gating requirement attached to a tranche (or a funding agreement) that must be satisfied before it may advan |
| `venture:condition` | `venture:tranche` | A gating requirement attached to a tranche (or a funding agreement) that must be satisfied before it may advan |
| `venture:condition` | `venture:conditionMet` | A gating requirement attached to a tranche (or a funding agreement) that must be satisfied before it may advan |
| `venture:actionItem` | `venture:actionItemCompleted` | An owned, dated commitment produced by a meeting or a review — the "next steps" list. Lifecycle: open → in-pro |
| `venture:disbursement` | `venture:tranche` | The dated movement of money against a tranche — a release of funds. An Event: it records that the transfer hap |
| `venture:conditionMet` | `venture:condition` | The dated satisfaction of a gating condition. An Event: a fact about when the condition was met, carrying no s |

## 5. What the schema cannot express today

- `subclassOf` maps a pack kind to a **core entity type** (Project, WorkItem, Document, Subject, Object,
  Action, Event, Point, Source) — **not to a parent kind**. So "bug is a kind of incident" is currently
  **inexpressible**; all three problem kinds are forced to be siblings.
- `synonyms` exists (*"normalized aliases — deterministic near-miss catch"*) and is the right field for
  "these two labels are the same concept".
- `nearMisses` exists (*"confusable kinds"*) but the manifest states the engine does **not** render them into
  the extraction prompt — so a declared confusion is invisible to the model that makes the choice.

## 6. The rows where the model was RIGHT and the gold was WRONG

Owner rulings, recorded here because they change the ceiling the eval measures against:

| row | gold said | model said | owner |
|---|---|---|---|
| 15 | `core:decision` | `architecture` | **model right** — *"Routing is rule-based rather than LLM-based, chosen for determinism…"* is the **outcome** of a decision, and a decision is an **event of choosing between options**; here there is no act of choosing, only the result. |
| 1, 2 | `agent-ops:rule` | `architecture` | **model right** — *"The Coordinator never spawns an agent; it posts a Slack message…"* is a structural description. |

**⇒ At least 3 of the 25 gated "misses" are gold errors**, so the measured ceiling (15/25) is an **undercount**
of the model's real accuracy.
