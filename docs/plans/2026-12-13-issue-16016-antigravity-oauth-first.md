---
title: "#16016 — Antigravity hosted setup starts on OAuth, local CLI/hooks stay an explicit opt-in"
type: engineering
domain: product
doc_status: live
created: 2026-12-13
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise-dashboard, tortoise-onboarding, tortoise-mcp-oauth
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16016#issuecomment-7683076322 -->
<!-- plan-review: cycles=3, status=capped, version=2.3.0 -->
<!-- ⛔ Written at PLAN-VERIFY close (task-workflow-standard §3). `status=capped` is plan-review's
     own word for the bound exit (`writing-plans/05` stops on it); the standard tier's cap is 3 and
     all 3 were spent, so neither `clean` nor `threat-surface-covered` would be true. See the
     PLAN-VERIFY cycle log at the end for what is fresh-confirmed (9 of 12) and what is not. -->

# #16016 — the Antigravity connect step starts with OAuth, and the local lane is a choice

**Goal:** a user whose only harness is Antigravity can finish the hosted MCP connection without
creating a key, pasting a secret, installing a CLI or installing hooks, and can still find the local
CLI, skills and session-capture install when they choose it.

**Path:** decided-ruling (`daniel-ospina/tortoise#16016` comment 7682671435). Research work is
replaced by the `<!-- research: v1 -->` artifact; PLAN, the Review Scope Contract, one verifier
round and PROVE are kept.

**Team:** epistemic-team (from the issue).

**Architecture:** one new vocabulary entry names OAuth-FIRST leaves and the optional local lane that
still needs a credential (`HARNESS_OAUTH_FIRST_LOCAL_LANE`), FOUR pure derivations (which leaf owns the key block, whether
the whole selection is keyless for the MCP connection, which leaf owns the capture block, and whether
this user explicitly enabled local features in this setup), plus the two connect-step lede
sentences as data (`WIZARD_LEDE`) so the OAuth sentence and the connector sentence cannot be
confused. The live connect step reads three pure
derivations instead of inline filters (which leaf owns the key block, whether the whole selection is
keyless, which leaf owns the capture block), so the new and returning cases can be tested without
rendering React. Antigravity gets an OAuth-first prompt plus one optional block; the key affordance
renders only inside that block and only when the user turns it on. `HARNESS_OAUTH` does not change,
so no other harness moves.

## 1. Confirmed problem

The Antigravity config module already writes the credential-free OAuth entry by default
(`tortoise/antigravity_config.py:45-48`), and the served instructions already carry an MCP-only,
zero-install path (`tortoise/onboarding/SKILL.md:527`). The dashboard is the surface that contradicts
both: its live "needs a key" list is `HARNESS_OAUTH` (`harnesses.js:1224`), Antigravity is absent, and
that list decides the key block's owner (`main.jsx:2003`) and the connect lede (`main.jsx:2619`). The
prompt then installs the CLI, the skills and the key in one step (`wizardPrompts.js:213-231`).

Confidence: high. Two independent code paths agree, the vendor page documents the CIMD/DCR OAuth
flow the server advertises, and the owner approved the diagnosis. Falsifier carried from the research
artifact: if our authorization-server metadata did not advertise CIMD or DCR, or registration refused
Antigravity's callback, the OAuth-first default would strand a user and the key block would have to
stay first. Both were checked and neither holds.

## 2. Alternatives considered

1. **Add `antigravity` to `HARNESS_OAUTH`.** One line, but it drops the key row everywhere for this
   leaf, so the local capture lane loses its only key entry point. Rejected: it trades one dead end
   for another.
2. **Keep the key block and reorder its copy.** Cheapest, and it is what #16038 already did. It still
   asks a user to mint a credential for a connection that does not use one. Rejected by the owner's
   ruling.
3. **Chosen: a separate OAuth-first vocabulary plus an optional local lane.** The hosted path is
   key-free by construction, the local path keeps its key handling, and `HARNESS_OAUTH` stays
   untouched so the other eight harnesses cannot move.
4. **Render the optional lane as a collapsed `<details>`.** No new state, but "selected" becomes
   invisible to the code, so the capture block cannot tell whether a recorder exists. Rejected in
   favour of an explicit switch, which is also what `HARNESS_RECORDER`'s owner already asks.

## 3. Complexity + domains

Standard (issue label). UX standard (one group's block order and copy), architecture standard (one
vocabulary entry plus four pure derivations), accessibility low (reuses the existing switch, toggle
row, and prompt-card patterns).

### UX Design Decisions

| # | Decision Type | User Choice | Rationale |
|---|---|---|---|
| 1 | Copy and messaging | Antigravity hosted setup starts on OAuth; no key block, no mint, no paste | Owner comment 7682671435, and the config module already defaults to the credential-free entry |
| 2 | Layout and hierarchy | Local CLI, skills and session capture are one optional block with a switch, off by default | Owner: "keep local setup optional and separate, requesting a key only when a selected local feature needs one" |
| 3 | Copy and messaging | Keep the word "harness"; keep the password-manager guidance for the separate-key mode; never a paste placeholder or a hardcoded shell profile | Owner comments 7660479365 and 7682671435; already pinned by the #16038 tests |
| 4 | Copy and messaging | Do not present Antigravity as a web connector, and do not promise a single redirect | Owner: "Do not conflate Antigravity with a web-only connector"; the vendor page documents an authorization-code paste inside Antigravity |
| 5 | Visual affordances | Local setup starts off until explicitly selected in this setup | The [revised owner decision](https://github.com/daniel-ospina/tortoise/issues/16016#issuecomment-7687382690) rules out using a team-wide install report as an individual choice |

**Pending:** none. The owner decided every item above.

## 4. Integration Surface Map

| Surface | Boundary | Test layer | Failure mode it must catch |
|---|---|---|---|
| Agent prompt copy (`wizardPrompts.js`) | dashboard render -> clipboard -> user's agent | `node --test` rendered-string + byte snapshot | a key, a CLI install, or a skills install reappears on the hosted path |
| Connect-step wiring (`main.jsx`) | React render of `renderHarnessGroup` | AST rendered-copy gate + source tripwires (residual: no executed group render) | a key block renders for an OAuth-first-only selection, or two key affordances in one group |
| Connect decisions (`harnesses.js` pure helpers) | leaf list -> block ownership | `node --test` pure functions | a mixed selection loses the single key block, or a recorder-less leaf owns the capture switch |
| Capture block | organization setting vs installed recorder | pure derivation + existing render tests | the switch promises capture for hooks that are not installed |
| Served onboarding doc (`tortoise/onboarding/SKILL.md` + mirror) | served URL -> agent reading it | Python byte-parity + false-promise audit | the doc tells an MCP-only user to install the recorder |
| Hosted OAuth contract (`tortoise/oauth.py`) | Antigravity client -> our AS metadata, DCR, authorize | read-only evidence (no change) | the OAuth-first premise is false (checked in the research artifact) |

### Journey Test Map

#### Connecting Antigravity without an API key

1. Pick Antigravity, open the connect step -> **Acceptance:** no "Get your API key" block, no mint CTA, the OAuth block is first, the local switch is off -> **Test:** `connectKeyBlockLeaf(['antigravity']) === null`, `wizardConnectTripwire` antigravity arm assertions.
2. Paste the prompt -> **Acceptance:** the prompt contains no key, no `--api-key`, no CLI or skills install, and names the config file plus the OAuth sign-in -> **Test:** `#16016: the hosted Antigravity prompt needs no key` (both modes, both key values).
3. Verify → **Acceptance:** Antigravity first checks the Organization in the new session, then renders the unchanged shared verification and first-memory instructions → **Test:** rendered prompt in both key modes and the browser journey with the selected Organization.

#### Choosing local setup

1. Turn the switch on -> **Acceptance:** the key affordance appears inside that block only -> **Test:** tripwire gate assertion + `wizardKeyAffordance` count.
2. Paste the local prompt -> **Acceptance:** it installs the CLI, hooks and skills, and carries the key only in the included mode -> **Test:** `#16016: the local Antigravity lane is separate` + byte snapshot of both modes.

#### Returning to setup

1. A teammate’s hooks reported, or capture has since been disabled → **Acceptance:** hosted only until the user selects local features. Opting out hides the key and capture controls. Exercise the rendered switch in both key modes.
2. Existing organization key, local lane off -> **Acceptance:** no key block, no mint, no slot burned -> **Test:** `connectKeyBlockLeaf` + the unchanged `connectKeyGate` derivation reuse.

#### Selecting multiple agents

1. Tick Antigravity and Cursor -> **Acceptance:** Cursor owns the one key block; Antigravity's optional block points at the same key without a second affordance; the lede does NOT claim no key is needed -> **Test:** `connectKeyBlockLeaf(['antigravity','cursor']) === 'cursor'`, `allMcpKeyless(['antigravity','cursor']) === false`, affordance-count tripwire, `WIZARD_LEDE` branch assertion.

#### Failure modes

- Antigravity marks the server unauthenticated -> **Expected:** the note names `Authenticate` and the reconnect path -> **Test:** snapshot of `ANTIGRAVITY_OAUTH_NOTE`.
- A user follows the served doc's capture section during an MCP-only setup -> **Expected:** the prompt scopes it out, and the doc says the MCP-only path stops before it -> **Test:** rendered-string assertion + doc parity test.
- A member with no key turns the local lane on -> **Expected:** paste row, never a mint that 403s -> **Test:** reuse of `wizardKeyAffordance` (`connectGate` derivation) + existing member tests.

**Tech Stack:** React 19 JSX (no build step for tests), `node --test`, esbuild + Babel AST probes, Python 3.12 pytest for the served-doc parity.

## 5. Research

The [research record](https://github.com/daniel-ospina/tortoise/issues/16016#issuecomment-7683076322) covers the hosted connector and local installer.
It supports four decisions: the OAuth-first default (internal config module + vendor OAuth section),
the config path and property (vendor page + `antigravity_config.py`), the key-free prompt (served doc
and the config module), and the copy's honesty about the authorization-code paste (vendor "Authenticate a
server" section).

## 6. Wiring

| Thing | Call sites / consumers | What it does there |
|---|---|---|
| `HARNESS_OAUTH_FIRST_LOCAL_LANE` (new) | `harnesses.js` exports, `main.jsx` group render | names the leaves whose hosted MCP needs no key and the local lane that does |
| `HARNESS_OAUTH_FIRST` / `harnessMcpKeyless` (new) | `main.jsx` key-block owner, lede choice, advance label; `harnesses.test.js` | one predicate for "does the MCP connection need a key". ⛔ It does NOT reach `wizardKeyless`, the Claude connector arm (that arm stays on `HARNESS_OAUTH`, pinned by #2865, and Antigravity can never reach it because `agentDriven2Step` is tested first) |
| `WIZARD_LEDE` (new) | `main.jsx` connect-step lede; `wizardPrompts.test.js`; `wizardConnectTripwire.test.js` | the two lede sentences as data, BOTH scoped by the WHOLE ticked set: the connector sentence when every leaf is `HARNESS_OAUTH`; the OAuth sentence when every leaf is keyless for the MCP connection and at least one is OAuth-FIRST; otherwise the existing key-centric arms. A mixed `[antigravity, cursor]` selection therefore keeps the key lede, matching the one derivation the lede and the advance label already share (`main.jsx:2614-2620`) |
| `connectKeyBlockLeaf` / `allMcpKeyless` / `recordingBlockLeaf` / `localLaneSelected` | `main.jsx` and integration tests | The active wizard owns an explicit, team-scoped selection. An installation report cannot activate it. |
| `antigravityLocalSetupText` (new) | `main.jsx` optional block; snapshot generator | the only agent prompt that carries a key for this leaf |
| `ANTIGRAVITY_OAUTH_NOTE` / `ANTIGRAVITY_LOCAL_NOTE` (new) | `main.jsx` notes; snapshot | human-facing copy, pinned as rendered strings |
| `wizardPromptText('antigravity', 1, …)` | `main.jsx` connect group, snapshot generator | becomes the OAuth-first hosted prompt; key/mode ignored |
| `recordingBlockLeaf` (was `wizardHarnesses.find(lh => HARNESS_RECORDER[lh])`) | `main.jsx` block 4 | skips an OAuth-first leaf whose local lane is off so a later recorder leaf still owns the switch |
| `HARNESS_RECORDER.antigravity`, `HARNESS_CAPTURE_REQUIRES_OPT_IN.antigravity` | unchanged | still describe the local lane's recorder and its `TORTOISE_CAPTURE=1` gate |
| `tortoise/onboarding/SKILL.md` Antigravity section | served at `app.premiselabs.co`, mirrored under `public/skills/` | adds one sentence: the dashboard's Antigravity default is the MCP-only path and the local lane is the opt-in |
| `website/apps/dashboard/public/skills/tortoise-onboarding/SKILL.md` | byte-identity gate | mirrored copy of the sentence |

## 7. Implementation steps

### Task 1: vocabulary and pure derivations (TDD)

**Intent:** make "does this connection need a key" one answer, and make the three connect decisions testable.
**Acceptance:** hosted Antigravity needs no key. Existing OAuth connectors and keyed agents keep their behavior. A team installation report cannot opt this user in.
**Files:** Modify `website/apps/dashboard/src/harnesses.js`; Test `website/apps/dashboard/src/harnesses.test.js`.

Step 1: exercise hosted, mixed and explicitly local choices, including return after cancellation and another team’s installation report.
Step 2: run `node --test src/harnesses.test.js`, expect `ERR_MODULE_NOT_FOUND`-style failure on the missing exports.
Step 3: add the vocabulary and the four helpers.
Step 4: re-run, expect pass.

### Task 2: Antigravity prompts and notes

**Intent:** the hosted prompt cannot carry a key or a local install; the local prompt is the only carrier.
**Acceptance:** `wizardPromptText('antigravity',1,KEY,'included')` and `…,'separate'` render identical, key-free text; `antigravityLocalSetupText(KEY,'separate')` ignores the key; the NINE assertions in the #16038 block (`wizardPrompts.test.js:243-283`) each have a stated disposition; the #16016 separate-mode loop (`:216`) moves its Antigravity case to the local prompt with its TEN assertions (`:218` no embedded key, `:219` no bare `Key:`, `:223` one shell-profile mention, `:225` the prohibition sentence, `:227` no profile-write command, `:229` no `~/.zshrc`, `:230` no `~/.bashrc`, `:231` password manager named, `:232` "already have access", `:233` no em/en dash).

Dispositions for the nine: [relocate to the local prompt] `:245` key on one line, `:255/:256` the MCP url named exactly once (hosted) and the key line is the credential writer `tortoise init --api-key … --global`, `:263` no `then`-ordering on the one-step line, `:281` no bare `Key:`. [obsolete by design, with a NEW assertion replacing each] `:266` `remove it first with …--uninstall`, `:271` `Then re-run the install command above`, `:273` no `--uninstall --scope global`, `:278` `--uninstall --dir` — these four describe refreshing a KEYED MCP entry, and this design never writes the entry with a key; their replacement asserts the hosted prompt replaces an existing entry with the credential-free one and the local prompt never passes `--api-key` to the MCP-entry writer.
**Files:** Modify `website/apps/dashboard/src/wizardPrompts.js`; Test `wizardPrompts.test.js`; snapshot `wizardPrompts.snapshot.json`.

Step 1: add the failing rendered-string tests (both modes, both key values; local prompt per mode), skip `HARNESS_OAUTH_FIRST` leaves in the #16016 separate-mode loop with a comment naming where their key-bearing prompt now lives, and re-assert all ten properties of `:218-233` on `antigravityLocalSetupText(KEY,'separate')`. Then move the #16038 assertions off `wizardPromptText('antigravity',1,KEY,'included')` onto `antigravityLocalSetupText(KEY,'included')`, re-expressing their intent: the key appears on ONE line and that line is `tortoise init --api-key … --global` (the credential writer), never `tortoise install antigravity --api-key` (the MCP-entry writer, which must keep the entry on OAuth and is the silent-no-op #16038 pinned).
Step 2: run, expect failure.
Step 3: implement the prompt, the notes and the local-setup function.
Step 4: run; then extend the snapshot generator and regenerate.

### Task 3: connect-step wiring

**Intent:** the live group renders the OAuth block first, no key block, and one optional block whose key affordance exists only when selected.
**Acceptance:** Antigravity reaches a return arm of its own (it stays on `agentDriven2Step` for the two-block handshake, and `wizardKeyless` keeps reading `HARNESS_OAUTH`), so it renders no key block; the group composes `wizardPromptText('antigravity',1,'','separate')`; the optional block is gated on the lane switch; the capture block follows the derivation; the lede never calls Antigravity a connector.
**Files:** Modify `website/apps/dashboard/src/main.jsx`; Test `wizardConnectTripwire.test.js`, `wizardRenderedCopy.test.js` (+ snapshot if the population moves), and `wizardArchived.test.js` (the `COPY_READ_CENSUS`).

Step 1: update the tripwires to the new derivations and add the antigravity arm assertions; run, expect red. Also update `wizardArchived.test.js`'s `COPY_READ_CENSUS`: it pins the exact import/read surface, so the seven new imports need a row each (classified live/archived, with the reason) and `HARNESS_OAUTH`'s live count moves from `[3, 1]` to `[1, 1]` (the `wizardKeyless` derivation at `:9955`; `:2003` and `:2620` now read through the helpers). Re-pin the measured counts, never a guess.
Step 2: implement the wiring (return arm, lede branch, optional block) and the derivation substitutions.
Step 3: run the three wizard suites.

### Task 4: served doc scope-out

**Intent:** the document the prompt tells the agent to read must not send an MCP-only user into the capture install.
**Acceptance:** one sentence in the Antigravity section; mirror byte-identical; false-promise audit clean.
**Files:** Modify `tortoise/onboarding/SKILL.md` and `website/apps/dashboard/public/skills/tortoise-onboarding/SKILL.md`.

Step 1: add the sentence to the canonical doc, copy to the mirror.
Step 2: run two invocations, because `-k` is a global filter and would deselect the second file's differently-named tests (measured: `2/878 tests collected (876 deselected)`):

```bash
uv run pytest tests/test_onboarding_variants.py -k mirror
uv run pytest tests/test_served_skill_byte_parity.py
uv run pytest tests/test_capture_disclosure_template.py
```

### Task 5: full verification

**Intent:** prove the change and nothing else moved.
**Acceptance:** every dashboard suite green, the python parity suites green, mutation proof for the key-free prompt and the recording derivation.
**Files:** none.

Step 1: `npm test` in `website/apps/dashboard` (`pretest` runs `npm run build`, which `distBundle.test.js` requires and which the touched `src/` makes necessary).
Step 2: mutation 1: put `Key: ${KEY}` back into the Antigravity hosted prompt, show the new test red, revert.
Step 3: mutation 2: drop the local-lane term from `recordingBlockLeaf`, show its test red, revert.
Step 4: paste results into the lane report.

## 8. Rounds

**Rounds:** 3 (verifiers: 1, class: code) — original review capped. Owner accepted the plan corrections. See the dated revision for the changed selection rule.

### Review Scope Contract

**Class:** code
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 an Antigravity-only selection renders no key block and no usable connect prompt (a new dead end) → rendered-string test + tripwire on the group's prompt call
- R2 a group renders two key affordances (`#wizard-paste-row` twice) → existing affordance-count tripwire, updated with its gate assertion
- R3 the local lane asks for a key while it is off, or the capture switch promises a recorder that is not installed → `recordingBlockLeaf` cases + the switch's state derivation
- R4 the hosted prompt reintroduces a key, `--api-key`, a CLI install or a skills install → rendered-string test across both modes and both key values; plus the RELOCATED #16038 assertions (nine dispositions above) and the RELOCATED #16016 separate-mode loop case (all TEN assertions of `wizardPrompts.test.js:218-233` re-asserted on `antigravityLocalSetupText(KEY,'separate')`, with `HARNESS_OAUTH_FIRST` skipped in the loop and the reason stated)
- R5 the other eight harnesses' copy or surfaces move → the untouched snapshot entries and the parity tests
- R6 a member, or an owner who already holds a key, gets a mint that 403s or burns a slot → reuse of the single `wizardKeyAffordance` derivation, plus the existing member/existing-key tests
- R7 the capture block's switch lands on a leaf that has no recorder installed → `recordingBlockLeaf` mixed-selection cases

**Threat classes** (gate-enforcement only) — (not adversarial).

**Class:** docs-product
**Risk surface:**

- R8 the prompt tells an MCP-only Antigravity user to install the recorder → the prompt's explicit scope-out, pinned as a rendered string. The doc sentence is an AUTHORED change with no test: byte parity is content-agnostic and the false-promise audit only greps the withdrawn 403 consent contract, so neither can go red on a wrong or missing sentence (stated as a residual, not claimed as a check)
- R9 a copy claim contradicts the vendor docs (single redirect, marketplace list, connector framing, config path) → snapshot pin of every new string, a rendered assertion that `WIZARD_LEDE.oauthFirst` never says "connector", a whole-set assertion that a mixed `[antigravity, cursor]` selection keeps the key lede, and the quoted vendor lines in the research artifact

**Out of scope — must NOT be raised** (note, file, do not chase):

- the repeated authorization-code copy/paste report (owner: keep open until independently reproduced or verified); the vendor page shows the paste step is Antigravity's own flow
- `onboardingEmptyStateKeyNote` naming Antigravity on the Overview cards (a different surface; its key requirement is stated conditionally and stays true)
- other harnesses, connector and extractor plans, model settings, production behaviour
- the archived `LEGACY_WIZARD_ARCHIVED` block (flag false, rollback path)
- pre-existing defects outside the diff, and test/fixture shape

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

## Limitations at the first implementation review

1. No live replay of the Antigravity authorization: live auth, credentials and customer actions are out of scope by dispatch. The OAuth-first path rests on the config module, the server metadata, the served doc, the vendor page and the recorded live verification in `__main__.py`.
2. The first implementation was verified through rendered strings and pure functions. The December 14 revision adds browser coverage with simulated accounts.
3. The served-doc sentence has no behavioural guard (see R8): it is reviewed copy, not a tested claim.
4. The authorization-code paste report stays open. This change reduces the *key* loop to zero on the hosted path; it does not claim to reduce the OAuth code paste, which the vendor documents as part of Antigravity's own flow.

## PLAN-VERIFY cycle log

**Cycle 1** (fresh verifier, standard tier: 1) — 5 findings, all verified against the source and all
on the declared surface or purpose-defeating:

1. P1 R9 — an Antigravity-only selection reached the `allKeyless` lede, which says "Add Tortoise as a
   custom connector": the owner's "do not conflate Antigravity with a web-only connector" reversed by
   a branch this change would broaden. Fixed: the connector sentence is scoped to a selection that is
   all `HARNESS_OAUTH`, a second sentence covers an OAuth-FIRST leaf, both live in `WIZARD_LEDE`, and
   the rendered assertion checks the OAuth sentence never says "connector".
2. P1 R4 — the six #16038 assertions pin `wizardPromptText('antigravity', 1, KEY, 'included')`, so the
   plan as written would have deleted the guard on the silent-no-op they exist for. Fixed: they move
   to the local prompt, re-expressed (key on one line, that line is the credential writer, never the
   MCP-entry writer, no add-then-install ordering).
3. P2 R1 — the wiring table claimed `harnessMcpKeyless` feeds "the keyless arm"; Antigravity is in
   `HARNESS_SELF_INSTALL`, so it never reaches that arm, and the arm is pinned by #2865. Fixed:
   Antigravity gets its own return arm; `wizardKeyless` keeps reading `HARNESS_OAUTH`;
   `harnessMcpKeyless` feeds the key-block owner, the lede and the advance label only.
4. P2 R8 — the doc-side check was wrong: byte parity is content-agnostic and the false-promise audit
   greps the withdrawn 403 consent contract, so neither reds on a wrong or missing sentence. Fixed:
   R8's evidence is now the prompt's rendered scope-out, and the doc sentence is recorded as an
   authored residual with no behavioural guard.
5. P2 (c: purpose-defeating) — the verification command could not run: `distBundle.test.js` needs a
   build and the touched `src/` makes `dist/` necessary. Fixed: `npm test` (its `pretest` builds).

**Cycle 2** (fresh verifier) — 4 findings, all verified against the source and all on the declared
surface:

1. P1 R4 — the plan moved the key off `wizardPromptText('antigravity', 1, …, 'separate')` without a
   disposition for the #16016 separate-mode loop (`wizardPrompts.test.js:216` iterates
   `HARNESS_SELF_INSTALL`), whose Antigravity case today satisfies the eight password-manager
   properties through `SEPARATE_KEY_GUIDANCE`. Deleting the case would be the same erosion as
   finding 2 of cycle 1. Fixed: the loop skips `HARNESS_OAUTH_FIRST` leaves with the reason stated,
   and the same ten properties (`:218-233`) are asserted on `antigravityLocalSetupText(KEY, 'separate')`.
2. P2 R9 — the lede's two sentences were scoped by different populations, so a mixed
   `[antigravity, cursor]` selection could have read "no key needed" above a group that opens with
   "Get your API key". Fixed: both sentences read the WHOLE ticked set (`allKeyless` for the
   connector sentence, `allMcpKeyless` plus at least one OAuth-FIRST leaf for the OAuth sentence), and
   the mixed case keeps the key lede; the Journey entry now pins it.
3. P2 R4 — the #16038 block is nine assertions (`:243-283`), not six, and the four entry-remedy ones
   had no disposition. Fixed: all nine are enumerated with a disposition, the four obsolete ones are
   replaced by assertions on the new behaviour (the hosted prompt replaces an existing entry; the
   local prompt never passes `--api-key` to the MCP-entry writer), and the citation is corrected to
   `:243-283`.
4. P2 R8 — Task 4's pytest command applied `-k mirror` globally, which deselects the second file's
   tests (measured `2/878 collected`). Fixed: two invocations plus the named audit test.

**Cycle 3** (fresh verifier, third and final cycle of the standard tier's cap) — 3 findings, all
verified against the source and all on the declared surface:

1. P2 R4 — the #16016 separate-mode loop asserts TEN properties (`wizardPrompts.test.js:218-233`),
   not eight as the plan said; a lane implementing "eight" would have dropped two guards. Fixed: the
   plan enumerates all ten and R4's evidence names them by line.
2. P2 R3 — the returning-user acceptance cited `recordingBlockLeaf`, which CONSUMES the lane state
   rather than deriving it, so the probe-to-default step (decision 5's fail-closed polarity) had no
   named check. Fixed: `oauthFirstLocalLaneDefault(leaf, probe)` is the fourth pure derivation, false
   for absent/null/unresolved probe, and R3 and the Journey entry point at it.
3. P2 (a: caused by this diff) — `wizardArchived.test.js`'s `COPY_READ_CENSUS` pins the exact
   import/read surface, so the new imports and the two moved `HARNESS_OAUTH` reads red it; the plan
   had not named the file. Fixed: Task 3 declares the file and the census movement, including
   `HARNESS_OAUTH` `[3, 1]` -> `[1, 1]` and a classified row per new import.

**Gate exit: CAPPED at 3 cycles (standard tier, `proportional-gates` §Review Cycles).** Cycles 1-3
found 5, 4 and 3 issues, with severity falling from 2 P1 + 3 P2 to 3 P2. The three cycle-3 findings
are plan-text precision (a count, a missing derivation name, a test file and its pin). They are
RESOLVED in the plan by the author and checked against the source, but the cap forbids a fourth fresh
round, so this is an ESCALATION exit, not `clean`: no fresh verifier has confirmed the cycle-3 fixes
as a set, and the merged acceptance is the PROVE-stage code review at the implementation head.
Disclosure for the lane report: `PLAN-VERIFY cycles=3, issues=12 (5+4+3), fixed=12, fresh-confirmed=9`.

## PROVE — evidence at the implementation head (`8d351f95934`)

**Commands and results** (run in this worktree, offline):

```text
cd website/apps/dashboard && npm test
  ℹ tests 1263   ℹ pass 1263   ℹ fail 0     (pretest builds; dist guards included)

uv run python tools/test_lane.py run -- tests/test_onboarding_variants.py -k mirror
  2 passed, 895 deselected                    (canonical <-> served mirror byte identity)
uv run python tools/test_lane.py run -- tests/test_served_skill_byte_parity.py tests/test_capture_disclosure_template.py
  85 passed                                   (deploy-gate pins + the withdrawn-contract audit)
uv run python tools/test_lane.py run -- tests/test_harness_mcp_config.py tests/test_onboarding_auto_complete.py \
    tests/test_served_skills.py tests/test_website_static.py tests/test_own_site_fragment_targets.py
  443 passed
```

**Mutation proof** (each applied to a copy of the file, observed red, restored):

| # | Mutation | Red |
|---|---|---|
| 1 | `Key: ${key}` back in the hosted Antigravity prompt | `#16016 hosted prompt` + snapshot |
| 2 | `recordingBlockLeaf` ignores the local lane | `#16016 capture switch` |
| 3 | the prompt's capture scope-out deleted | `#16016 hosted prompt` + snapshot |
| 4 | `connectKeyBlockLeaf` reverted to `!HARNESS_OAUTH.includes` | `#16016 key block / lede / capture owner` |
| 5 | the lane gate `{wizardLocalLaneOn(leaf) && (` removed | `#16016 lane asks for nothing while off` |
| 6 | the lane's `keyModePills` removed | `#2756/#2912` + `#16016 lane` |
| 7 | the local card's label reverted to `connectLabel` | `#16016 lane` |
| 8 | the key-bearing card moved AFTER the gate closes | `#16016 lane` (bounds) |
| 9 | the pills moved AFTER the gate closes | `#16016 lane` (bounds) |

**Code review — 3 cycles (the low-medium cap), escalation exit.** Cycles 1 and 2 ran three and two
fresh reviewers; cycle 3 ran one. Findings: R1 dead end (P1, 3 reviewers independently), the reused
connect label (P2), a mis-stated entry-shape comment (P2), a dropped #16038 remedy assertion (P2), an
unanchored #3218 order (P2), untested cancellation (P2), a dead ternary (P2), the lost password-manager
key-mode pills (P2), and an under-bounded containment assertion (P2). All are fixed and
mutation-verified. The cycle-3 fix has NOT been re-verified by a fresh reviewer: the cap forbids a
fourth round, so the gate exits at the ceiling, disclosed rather than reported clean.

### Original contract close-out before the December 14 revision

- R1: covered — `harnesses.test.js` `groupOwnsKeyAffordance` cases + mutation 4/5 → red
- R2: covered — `#15764` (3 mutually exclusive arms) + mutation 6/9 → red
- R3: covered — `localLaneSelected` both directions, `#16016 lane asks for nothing` (bounds) + mutations 2/5/8/9 → red
- R4: covered — `#16016 hosted prompt` across both modes and two key values, relocated #16038 + #3218 assertions, mutations 1/3 → red
- R5: covered — `HARNESS_OAUTH` deep-equal unchanged; snapshot diff is Antigravity-only
- R6: covered — the lane reuses the single `wizardKeyAffordance`; member/existing-key paths unchanged and pinned
- R7: covered — `recordingBlockLeaf` mixed/no-lane cases + mutation 2 → red
- R8: covered — the prompt's scope-out assertion + the doc sentence; the doc sentence itself is authored copy with no behavioural guard (residual, stated)
- R9: covered — snapshot pins every new string; the vendor claims are quoted in the research artifact; the label and entry-shape defects found in review are fixed and pinned
- OUT-OF-SCOPE: 2 (the pre-existing status strip rendering for Antigravity with the lane off; two key-capable groups each rendering pills on a mixed page — both pre-existing shapes, recorded not chased)

### Revision to decision 5 · 14 December 2026
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
Path: decided-ruling (<https://github.com/daniel-ospina/tortoise/issues/16016#issuecomment-7687382690>)

The original plan reached its cap after three rounds. Daniel accepted the corrections and later explicitly revised the initial selection. The [owner decision](https://github.com/daniel-ospina/tortoise/issues/16016#issuecomment-7687382690) governs this revision. Keep the earlier review record. A new setup starts with hosted OAuth only even when another person has installed hooks, a prior hook has reported, or capture was later disabled. Only an explicit choice in this setup enables local features. Preserve that choice while moving between steps, clear it on exit or identity change, and prevent reuse in another organization. Leave installed hooks, capture settings, key ownership, the existing OAuth prompt and the other harnesses unchanged.

### Wiring

The local switch in `main.jsx` owns this setup’s choice. `harnesses.js` answers whether the selected leaf can use it. The same answer controls local instructions, the local key request, recorder diagnostics and capture presentation. Organization install reports continue serving their existing diagnostic purpose. No device identifier, persistent preference or backend change.

### Review Scope Contract

**Class:** code

- R3 A shared or stale install report, a previous wizard or another team elicits a key request → exercise the rendered switch and key controls with a reported installation, disabled capture and no selection, explicit selection, cancellation and a different organization.
- R2/R6 A mixed setup loses the other harness’s key instructions, duplicates the prompt or offers an unauthorized key creation → verify the single key owner in mixed and hosted-only selection, member and owner paths, saved key and both key display modes.
- R4/R7 Optional key material reaches the OAuth prompt or recorder diagnostics appear without local opt-in → rerun the existing hosted prompt, continue and capture checks and mutate the default to prove failure.

**Threat classes:** (not adversarial).
**Out of scope:** authorization code handoff after login, changing authentication or capture settings, and catalog changes.
**Acceptance:** independent evidence against these risks with the full existing review history retained.

**Rounds:** 1 (verifiers: 1, class: code) for the approved change to decision 5. Independent decision review returned NO ISSUES FOUND. The original plan review remains capped at three and accepted by Daniel. Seven previous code-review rounds remain on record.

### Verification of the revised behavior

For R2 and R9, exercise the rendered page in the dashboard onboarding suite. Select Antigravity on its own and check the OAuth introduction. Select Claude Code and Codex Desktop together with Antigravity and check for a single usable key control. A member using a connector should see the connector sign-in instructions. These checks replace counts and positions of expressions in the source.

For R1, R3 and R6, exhaust the key allowance in the Keys tab, reopen setup and verify that hosted setup is still available. Choosing a keyed agent must retain the existing recovery choices. Change the local selection while a connection check is pending and verify the previous response can no longer move the wizard or reopen a warning. For R4 and R8, check both prompt modes and review the served instructions alongside the rendered text.

The restarted agent may have lost the context from step 1. Keep the shared verification text and every other harness unchanged. Precede it on Antigravity with a check against the selected Organization. The hosted `graphs` section filters names by exact Organization ID (`tortoise_list_graphs` in `tortoise/mcp_server.py`). Health alone cannot verify the Organization. Use only the generated 26-digit hexadecimal ID, accepting the current and legacy graph names. Ask for confirmation for an older ID format. A failed check or mismatched Organization stops the write. Never put credentials or a free-text Organization name into that prompt.
