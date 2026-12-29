# Archived sdk-method `write_question` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
# source:  tortoise/sdk.py @ 047afff6939f648ed500c70b70a9d48ac376c075
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'sdk-method'
ARCHIVED_SYMBOL = 'write_question'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def write_question(self, options: list[str], evidence: list[str],
                       choice: int | None = None,
                       option_entities: list[str] | None = None,
                       criteria_entities: list[str] | None = None) -> dict:
        """File a QUESTION with its options and the evidence behind them (#4282 row 20).

        ``beta-sdk-surface.md`` row 20: *"**File a question with its options and the
        evidence behind them.** Not a decision — a decision happens later, or not at
        all"*. The old name was ``file_decision``, and it filed a *question* while
        calling it a decision (row 20's own note: "It was filing a question and
        calling it a decision").

        ⛔ #15147 S6 — WHAT IT WRITES IS THE DECISION MODEL, not the retired one.
        A decision is an ``:Event {eventKind: decision}`` carrying a lifecycle, and
        its SELECTION is a ``selectedIn`` edge per chosen option
        (`docs/plans/2026-12-03-decision-process-and-options.md` §1; #15195
        replaced the single-valued ``outcome`` slot with those edges); an option is
        an ordinary ENTITY playing that role, never a `pointKind: option` Point
        (#14910). So the call writes:

          * the decision **Event**, created OPEN — the table's row 2, ``status
            'live'`` and NO ``endedAt`` — and CONCLUDED by the ``selectedIn`` write
            below, which stamps ``endedAt`` (row 3). ⛔ The end is left to that
            door, not stamped at creation: an exception anywhere between the two
            used to leave an ended decision with no selection, which
            ``participation_roles`` reads as *weighed and passed over* for every
            option — a decision recorded as having rejected its whole menu, minted
            by a failure (#15147 S10 review cycle 2);
          * one ``consideredIn`` participation edge per option → the decision
            (the declared predicate S4 landed; the ROLE is derived from the
            ``selectedIn`` edges and never stored);
          * one ``selectedIn`` edge, chosen option → the decision (#15195's
            selection predicate — the ONE write door for a selection, which also
            self-heals the menu edge and stamps ``endedAt``);
          * one entity per option description — a **``WorkItem``** — or, when
            ``option_entities`` is passed, NOTHING new: those existing ids are the
            options;
          * one ``statement`` Point per evidence string, with an IMPL edge to the
            chosen option — reasons hang off the OPTION, never off the decision
            (``ONTOLOGY.md`` §2; design §4).

        The selected option is promoted ``draft`` → ``live`` (design §3: *selection
        is a trigger at close*). Everything else keeps its own word, and nothing is
        deprecated on loss.

        Args:
            options: list of option descriptions (e.g. ["JSON", "YAML"]). When
                ``option_entities`` is also given these are its LABELS and the two
                lists must be the same length; they may be omitted, and then the
                entities' own names label the decision.
            evidence: list of evidence statements behind the choice. An entry may
                be a plain string (attached to the chosen option, or to the sole
                option of an open one-option decision) or a dict. A dict may
                carry ``text``/``id`` plus an optional per-option target
                ``{"option_index": i, "text": "...", "polarity": "refutes"}``
                or ``{"option_id": "..."}`` so arguments can attach to specific
                options before a winner exists.
            choice: 0-indexed index into the options (the preferred option), or
                ``None`` to file an OPEN decision (``status='live'``, no
                ``endedAt``, zero ``selectedIn`` edges).
            option_entities: ids of EXISTING entities to use as the options. Use
                this to decide between things the graph already knows; omit it and
                one draft ``WorkItem`` is minted per description.
            criteria_entities: ids of EXISTING entities to use directly as the
                decision's criteria (D4 Option A, #16673) — a Goal, Rule,
                Standard, Requirement or CustomerProblem is wired to the chosen
                option by an IMPL operator without minting a duplicate shadow
                ``statement`` Point. An ``evidence`` entry may likewise be a dict
                ``{"id": "<existing entity id>"}``.

        Returns {decision_id, outcome, selected_option_id, status, option_ids:
        [...], evidence_ids: [...], criteria_ids: [...]} —
        ``decision_id`` is the decision **Event**'s id, ``option_ids`` names the
        option ENTITIES, and ``outcome`` is the reply ECHO of the selected option's
        id (``None`` for an open decision, whose ``status`` is ``"open"``;
        a concluded decision reports ``status="concluded"`` and echoes
        ``selected_option_id``). ⛔ The echo is not a stored field: since #15195 the record's selection
        IS the ``selectedIn`` edge, and ``outcome`` survives in this reply only as
        the answer to "which one did you choose" (removing the key would be a
        breaking contract change for no benefit).

        ⛔ #15147 S10 adds two ADDITIVE keys — ``close_readings`` (the numbers the
        ranking saw, written at the close: ``{written, skipped, as_of, reason,
        unlinked, provenance_unlinked}``, or ``{written: None, error, basis}`` if
        that separate write failed part-way) and, when the door supplied them,
        ``concluded`` / ``added_to_menu``. They are echoes of what the selection
        DOOR did, propagated rather than discarded: a failed close write used to
        be invisible from this door, which is the one every caller uses.
        """
        return self._file_decision(options, evidence, choice,
                                   option_entities=option_entities,
                                   criteria_entities=criteria_entities)
