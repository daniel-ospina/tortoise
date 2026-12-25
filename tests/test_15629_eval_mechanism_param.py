"""``#15629`` — production contract pins for the hybrid contradiction/supersession seam.

These arms pin the shipped dispatch path itself (no private eval harness): the
escalate flag defaults ON with an explicit ``=0`` escape hatch, the armed rung
fails closed when it has no credential, labels must be offered labels, the prompt
is selected by question shape, and spend reaches the dispatch stats.
"""
from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest


class TestADeniedLabelIsNotAnAnswer:
    """⛔ A reply that DENIES a label must not become that label (#15633 review).

    Measured on the first cut: `_offered_in("no contradiction here", …)` returned
    `contradiction` — a NAND the model had just refused, from the module whose
    contract is "the model labels".
    """

    def test_a_negated_label_returns_no_answer(self):
        from tortoise.llm_choice import _offered_in

        labels = ["entailment", "contradiction", "neutral"]
        assert _offered_in("contradiction", labels) == "contradiction"
        assert _offered_in("no contradiction here", labels) is None
        assert _offered_in("not neutral", labels) is None

    @pytest.mark.parametrize("reply", [
        "Contradiction isn't supported",
        "contradiction doesn't follow",
        "contradiction, can't be",
    ])
    def test_a_contracted_negation_returns_no_answer(self, reply):
        """⛔ A bare `[a-z]+` splits `isn't` into `isn` + `t`, which left every
        CONTRACTED member of the negation set unmatchable — the commonest spelling a
        model produces (#15633 cycle-6 review, measured)."""
        from tortoise.llm_choice import _offered_in

        assert _offered_in(reply, ["entailment", "contradiction", "neutral"]) is None

    def test_a_label_that_is_itself_a_negation_stays_answerable(self):
        from tortoise.llm_choice import _offered_in

        # `none` is the closed-choice ladder's own escape label.
        assert _offered_in("none of these", ["entailment", "none"]) == "none"


class TestTheCapturePathIsArmedByDefaultWithAnEscapeHatch:
    def test_the_flag_defaults_on_and_the_explicit_zero_disarms_it(self, monkeypatch):
        """⛔ The default is ON (owner decision, `#14924` option B executed here).

        The escape hatch is the EXPLICIT ``=0``, resolved through the declared
        tristate contract (`env_flag`), so the three states are distinct: unset →
        armed, ``0`` → the pre-`#15629` behaviour, garbage → the default (never
        coerced).
        """
        import tortoise.extractor_v2 as ev2

        monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
        assert ev2._s3_dispatch_escalate_enabled() is True
        for falsy in ("0", "false", "no", "off", "OFF"):
            monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", falsy)
            assert ev2._s3_dispatch_escalate_enabled() is False, falsy
        for truthy in ("1", "true", "yes", "on"):
            monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", truthy)
            assert ev2._s3_dispatch_escalate_enabled() is True, truthy
        # A typo reads as the DEFAULT, never as a silent disarm.
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "2")
        assert ev2._s3_dispatch_escalate_enabled() is True
        # ⛔ The Jev flag's meaning is UNCHANGED — arming escalate must not arm the
        # decider, or every existing armed configuration changes behaviour.
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_JEV", raising=False)
        assert ev2._s3_dispatch_jev_enabled() is False

    def test_the_escape_hatch_configures_neither_rung(self, monkeypatch):
        from tortoise import connection_dispatch

        captured: list[dict] = []
        real = connection_dispatch.dispatch_connections

        def spy(embed_list, **kwargs):
            captured.append(kwargs)
            return real(embed_list, **kwargs)

        monkeypatch.setattr(connection_dispatch, "dispatch_connections", spy)
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_JEV", raising=False)
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "0")
        self._capture(monkeypatch)
        assert captured, "the capture never reached the dispatch"
        assert captured[0].get("decider") is None
        assert captured[0].get("escalate") is None

    def test_the_default_supplies_the_escalate_slot_and_the_capture_succeeds(
            self, monkeypatch):
        """Unset is ARMED: the shipped configuration supplies the rung."""
        from tortoise import connection_dispatch

        captured: list[dict] = []
        real = connection_dispatch.dispatch_connections

        def spy(embed_list, **kwargs):
            captured.append(kwargs)
            return real(embed_list, **kwargs)

        monkeypatch.setattr(connection_dispatch, "dispatch_connections", spy)
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
        res = self._capture(monkeypatch)
        assert res.get("errors") == [], res.get("errors")
        assert callable(captured[0].get("escalate"))
        # …and arming it explicitly is the same configuration, not a second one.
        monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "1")
        captured.clear()
        self._capture(monkeypatch)
        assert callable(captured[0].get("escalate"))

    def test_a_supplied_escalate_rung_that_cannot_answer_writes_nothing(
            self, monkeypatch):
        """⛔ FAILS CLOSED, proven on the production path rather than assumed.

        Both rungs fail closed on a missing key — ``llm_choice.ask`` returns ``None``
        and ``connection_dispatch._ask`` reads that as "this rung did not answer" —
        so a capture whose escalate rung cannot answer HOLDS the pair and writes
        nothing. The alternative (a rung that cannot answer becoming a verdict) is the
        one failure a default-ON model call must never have.

        ⛔ WHAT THIS PROVES AND WHAT IT DOES NOT, stated because the first cut of this
        docstring overclaimed it. It proves the RUNG's fail-closed contract on the
        production decision path, with the rung supplied and no credential resolving;
        it builds the rung itself rather than going through ``_capture``, so it does
        not additionally prove the wiring. The wiring half — the shipped DEFAULT
        supplies this rung, and an explicit ``=0`` supplies neither — is
        ``test_the_default_supplies_the_escalate_slot_and_the_capture_succeeds`` and
        ``test_the_escape_hatch_configures_neither_rung`` above. The flag is asserted
        ON here so the pair of tests cannot drift apart.

        The pair is one the mechanical band cannot settle (a taste against a taste), so
        the verdict under test is the rung's, not the band's. ``attempted``/``failed``
        are asserted so a silent "never asked" cannot pass as "answered nothing".
        """
        import tortoise.extractor_v2 as ev2
        from tortoise import connection_dispatch, llm_choice
        from tortoise.connection_dispatch import writes_nand
        from tortoise.model_adapters import _PROVIDER_KEY_ENV

        for env_name in _PROVIDER_KEY_ENV.values():
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.delenv(llm_choice.MODEL_ENV, raising=False)
        monkeypatch.delenv("TORTOISE_ASK_MODEL", raising=False)
        assert llm_choice.is_available() is False

        # The shipped configuration: the var is UNSET, which is ARMED.
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
        assert ev2._s3_dispatch_escalate_enabled() is True
        meter: dict = {}
        escalate = llm_choice.as_escalate(stats=meter)
        points = ["The dashboard palette is elegant.",
                  "The dashboard palette is cluttered."]
        batch = {
            "points": [{"content": text, "about_entities": ["dashboard palette"],
                        "source_ref": "capture"} for text in points],
            "events": [], "entities": [{"name": "dashboard palette", "kind": ""}],
            "operators": [], "relations": [],
        }
        scopes = connection_dispatch.nand_candidates(batch, batch["entities"],
                                                   constraints=[])
        verdicts, stats = connection_dispatch.triage_pairs(
            scopes, escalate=escalate, constraints=[])
        assert verdicts, "the production generators formed no pair — nothing is proven"
        assert stats["escalated"] == 0, stats
        assert stats["held"] == len(verdicts), (
            "an armed rung with no credential answered something: "
            f"{[(v['verdict'], v['rung']) for v in verdicts]}")
        assert not any(writes_nand(v) for v in verdicts), (
            "an armed capture on a keyless box WROTE: fail-open")
        assert meter.get("attempted") == len(verdicts), meter
        assert meter.get("failed") == len(verdicts), meter
        assert meter.get("error"), "an asked-and-failed rung must say why"

    def test_an_arming_failure_reaches_the_captures_warnings(self, monkeypatch):
        """⛔ The arming warning used to be appended to a dict REBOUND a few lines
        later, so an armed-but-broken rung was silent (#15633 review)."""
        from tortoise import llm_choice

        def boom(*_a, **_k):
            raise RuntimeError("no builder today")

        monkeypatch.setattr(llm_choice, "as_escalate", boom)
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
        res = self._capture(monkeypatch)
        warnings = res["connection_dispatch"]["warnings"]
        assert any("escalate rung could not be armed" in w for w in warnings), warnings

    def test_the_escalate_rungs_spend_reaches_the_dispatch_stats(self, monkeypatch):
        """⛔ The `escalate` contract returns only the ANSWER — no stats.

        So the rung is handed a caller-owned dict and the caller MUST fold it, or an
        armed capture makes one network call per ambiguous pair whose cost and tokens
        appear in no receipt at all (silently understated spend). Proved here by
        making the rung record a charge into the dict it is given and asserting the
        capture's own dispatch stats carry it.
        """
        from tortoise import llm_choice

        seen: list[dict] = []

        def fake_as_escalate(model=None, *, model_id_override=None, stats=None):
            assert isinstance(stats, dict), (
                "as_escalate was called without a stats dict — the rung's spend "
                "would be recorded nowhere")
            seen.append(stats)
            # Stand in for what `ask()` accumulates, without spending anything.
            stats["calls"] = 1
            stats["cost_usd"] = 0.25
            return lambda item_id, text, offered: None

        monkeypatch.setattr(llm_choice, "as_escalate", fake_as_escalate)
        monkeypatch.delenv("TORTOISE_S3_DISPATCH_ESCALATE", raising=False)
        res = self._capture(monkeypatch)
        assert seen, "the escalate rung was never armed"
        cd_stats = (res.get("connection_dispatch") or {}).get("stats") or {}
        assert cd_stats.get("cost_usd") == 0.25, (
            "the escalate rung's charge did not reach the dispatch stats")
        assert (cd_stats.get("escalate") or {}).get("calls") == 1

    # ── the capture fixture (#14910's own shape: mock the model, real SDK door) ──
    def _capture(self, monkeypatch):
        import json as _json

        import tortoise.sdk as sdk_mod
        from tortoise.sdk import TortoiseSDK

        embed = {
            "entities": [{"name": "Tortoise", "kind": "product-strategy:product"},
                         {"name": "memory re-injection",
                          "kind": "product-strategy:feature"}],
            "events": [],
            "points": [{"content": "Tortoise ships memory re-injection.",
                        "pointKind": "statement",
                        "about_entities": ["Tortoise", "memory re-injection"],
                        "quote": "Tortoise ships memory re-injection."}],
            "operators": [], "chain_notes": [], "link_before_create": [],
            "relations": [],
        }

        class _Model:
            route = "mock"

            def complete(self, *, system, user, max_tokens=None):
                if "STORY SUMMARIZER" in system:
                    return "Tortoise ships memory re-injection."
                if "ENTITY RESOLUTION" in system:
                    tail = user.split("NEW ENTITY NAMES:", 1)[-1]
                    names = [ln.strip()[2:].strip() for ln in tail.splitlines()
                             if ln.strip().startswith("- ")]
                    return _json.dumps({"resolutions": [],
                                        "new": [n for n in names if n and n != "(none)"]})
                return _json.dumps(embed)

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
            monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
            sdk = TortoiseSDK(db_path=str(Path(tmp) / "t.db"))
            return sdk._capture_session(
                [{"role": "user", "content": "Tortoise ships memory re-injection."}])


class TestTheClosedChoiceLabelMatch:
    """⛔ `_offered_in` must match a label that is not a single lowercase token.

    `connection_dispatch` offers raw ENTITY NAMES for the `part_of` family, which are
    exactly the multi-word shape. The previous implementation tokenised the reply with
    `[a-z_]+` and tested token-set membership, so a label containing a space, a digit or
    a hyphen could NEVER match and the armed rung was silently inert for that family.
    Fail-closed, so not a false PASS — but unanswered all the same.
    """

    @pytest.mark.parametrize("reply,label", [
        ("memory re-injection", "memory re-injection"),   # multi-word
        ("20", "20"),                                     # digits
        ("delivery-date", "delivery-date"),               # hyphen
        ("Tortoise", "Tortoise"),                         # camelCase, single token
        ("MEMORY RE-INJECTION", "memory re-injection"),   # case-insensitive
    ])
    def test_a_label_that_is_not_a_bare_lowercase_token_matches(self, reply, label):
        from tortoise.llm_choice import _offered_in

        assert _offered_in(reply, [label, "none"]) == label

    def test_a_label_inside_a_longer_word_does_not_match(self):
        from tortoise.llm_choice import _offered_in

        assert _offered_in("nonetheless", ["none", "x"]) is None
        assert _offered_in("supporter", ["support", "x"]) is None

    def test_a_nested_pair_of_offered_labels_resolves_to_the_longer(self):
        """⛔ `"Acme"` and `"Acme EMEA"` are two entities, not an ambiguity.

        A reply naming the longer label necessarily matches the shorter as well, so
        the two-hit abstention used to fire on an unambiguous reply — inert again for
        the `part_of` family, whose offered set is raw entity names.
        """
        from tortoise.llm_choice import _offered_in

        offered = ["Acme", "Acme EMEA", "none"]
        assert _offered_in("Acme EMEA", offered) == "Acme EMEA"
        assert _offered_in("Acme", offered) == "Acme"

    def test_a_regex_metacharacter_in_a_label_is_matched_literally(self):
        from tortoise.llm_choice import _offered_in

        assert _offered_in("a.b(c", ["a.b(c", "none"]) == "a.b(c"
        assert _offered_in("axb", ["a.b(c", "none"]) is None

    def test_two_stated_labels_is_ambiguous(self):
        from tortoise.llm_choice import _offered_in

        assert _offered_in("Tortoise or none", ["Tortoise", "none"]) is None


class TestThePromptIsChosenByShape:
    """⛔ `connection_dispatch` poses FOUR shapes to this rung, not one.

    The pair wording ("two statements, labelled A and B") is right for `nli`/`impl`
    and WRONG for `part_of`/`declared`, whose question is a closed choice over entity
    names or predicates and whose answer is written as an edge. A single
    shape-agnostic prompt was tried and measured WORSE on the one shape the eval
    covers (`nli` false alarms 3 → 4, `report-001` flipping to a contradiction),
    which is why the selection exists rather than one wording.
    """

    @pytest.mark.parametrize("item_id,pair", [
        ("nli:points:0-1", True),
        ("impl:0->1", True),
        ("part_of:Acme", False),          # entity-name choice
        ("declared:a->b", False),         # predicate choice
        ("unrecognised-shape", False),    # safe default: state the contract only
    ])
    def test_the_shape_prefix_selects_the_wording(self, item_id, pair):
        from tortoise.llm_choice import _SYSTEM_PAIR, system_for

        assert (system_for(item_id) is _SYSTEM_PAIR) is pair

    def test_every_shape_connection_dispatch_emits_is_known(self):
        """⛔ THE MAPPING IS TIED TO PRODUCTION, not to this file's own literals.

        A renamed (or newly added) shape prefix in `connection_dispatch` would make a
        STATEMENT PAIR silently take the CHOICE wording — the measured regression is
        `report-001` flipping to a contradiction, i.e. a fabricated write — while every
        hand-written id above stayed green. So the ids are read out of the production
        module itself.
        """
        import ast
        from pathlib import Path as _Path

        from tortoise import connection_dispatch, llm_choice

        # ⛔ PARSED, never regexed: a `f"constraint:{…}"` warning string elsewhere in
        # the module is NOT a question id, and an over-broad text match reds on those
        # (measured on the first cut of this arm).
        tree = ast.parse(_Path(connection_dispatch.__file__).read_text(encoding="utf-8"))
        # ⛔ EVERY `_ask` CALL MUST BE READ. A site whose id is computed (`_ask(qid, …)`,
        # `_ask(question_id=…)`, an attribute call) would otherwise be SKIPPED silently
        # and the arm would stay green for exactly the edit that adds a shape — the
        # vacuity the reviewer measured (#15633 cycle-7). Count the calls, read them
        # all, and name the line of any that cannot be read.
        # ⛔ `Name` AND `Attribute`: `connection_dispatch._ask(...)` / `some._ask(...)`
        # is a call site this arm must see too, or "an attribute call" in the comment
        # below would be a claim the code does not keep.
        sites = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and (getattr(n.func, "id", None) == "_ask"
                      or getattr(n.func, "attr", None) == "_ask")]
        assert sites, "no `_ask` call found — this arm would be vacuous"
        shapes = set()
        unreadable = []
        for node in sites:
            if not node.args:
                unreadable.append(node.lineno)
                continue
            first = node.args[0]
            if isinstance(first, ast.JoinedStr) and first.values:
                head = first.values[0]
                if isinstance(head, ast.Constant) and isinstance(head.value, str):
                    shapes.add(head.value.split(":", 1)[0])
                    continue
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                shapes.add(str(first.value).split(":", 1)[0])
                continue
            unreadable.append(node.lineno)
        assert not unreadable, (
            "these `_ask` call sites carry a question id this arm cannot read "
            f"(connection_dispatch.py lines {unreadable}) — a shape added there would "
            "go unchecked")
        assert shapes, "every `_ask` site was readable but none named a shape"
        known = llm_choice._PAIR_SHAPES | llm_choice._CHOICE_SHAPES
        assert shapes <= known, (
            f"production poses shape(s) this module has not been taught: "
            f"{sorted(shapes - known)} — they would get the CHOICE prompt")

    def test_ask_passes_the_shape_through(self, monkeypatch):
        """⛔ PAIR-shaped ids, so removing the wiring REDS these.

        An earlier cut of this arm asked with a choice-shaped id and asserted the
        choice prompt — which is also what an UN-wired ``ask()`` produces (the
        default IS the choice wording), so deleting ``item_id=item_id`` left it
        green. The pair id is the discriminating choice, and the mirror leg on
        ``as_decider`` covers the slot that keeps the published `llm` row on the
        pair wording.
        """
        from tortoise import llm_choice

        seen: list[str] = []

        class _Model:
            model = "mock"

            def complete(self, *, system, user, max_tokens=None):
                seen.append(system)
                return "none"

        escalate = llm_choice.as_escalate(model=_Model())
        escalate("nli:points:0-1", "A: x\nB: y", ["none", "contradiction"])
        assert seen and seen[0] is llm_choice._SYSTEM_PAIR, (
            "as_escalate dropped item_id, so a statement pair got the choice prompt")

        seen.clear()
        decide = llm_choice.as_decider(model=_Model())
        decide([("nli:points:0-1", "A: x\nB: y", ["none", "contradiction"])])
        assert seen and seen[0] is llm_choice._SYSTEM_PAIR, (
            "as_decider dropped item_id — this is the slot the README's `llm` row "
            "is measured under")


class TestTheReplyMustBeAnOfferedLabel:
    """⛔ The rung's contract is "the model labels" — so the reply must BE a label.

    Four cuts tried to INTERPRET free text (a token scan, then a `-n't` shape, then a
    deny-list, then that plus the shape) and every one failed the same way: a negation
    phrasing nobody had enumerated matched the label and was returned as the answer.
    Measured through the production path with a model that refuses, that writes the
    NAND edge the model had just denied — the single failure this module exists to
    prevent. An open-ended deny-list cannot close an open-ended language, so the
    contract is now ENFORCED at the boundary instead: the reply must equal an offered
    label (after folding case, whitespace and sentence punctuation), or it is no
    answer and the pair stays `held`, writing nothing.

    These arms are the accumulate of every phrasing that failed open. They all pass for
    ONE reason now, which is why there is no deny-list left to regress.
    """

    LABELS: ClassVar[tuple[str, ...]] = ("entailment", "contradiction", "neutral")

    @pytest.mark.parametrize("reply", [
        # a denial, in every shape the earlier cuts each missed in turn
        "no contradiction here",
        "it isn't a contradiction",
        "this wasn't a contradiction",
        "isnt a contradiction",
        "contradiction doesn't hold",
        "contradiction: false",
        "contradiction is wrong",
        "contradiction is untrue",
        "contradiction is impossible",
        "contradiction is unfounded",
        "contradiction has been refuted",
        "contradiction denied",
        "contradiction is unlikely",
        "it is doubtful this is a contradiction",
        "nope, contradiction",
        "hardly a contradiction",
        "I disagree: contradiction",
        "non-contradiction",
        "non\u2013contradiction",          # en dash, which a hyphen list missed
        "zzzxn't a contradiction",       # a stem no list would ever carry
        # a sentence AROUND the label — chatty, not contractual
        "I would say contradiction",
        "the answer is contradiction.",
        # nothing at all
        "",
    ])
    def test_anything_that_is_not_a_label_is_no_answer(self, reply):
        from tortoise.llm_choice import _offered_in

        assert _offered_in(reply, self.LABELS) is None

    @pytest.mark.parametrize("reply,expected", [
        ("contradiction", "contradiction"),
        ("CONTRADICTION", "contradiction"),
        ("  contradiction. ", "contradiction"),   # case / whitespace / punctuation
        ("neutral", "neutral"),
        ("entailment", "entailment"),
    ])
    def test_a_bare_label_answers(self, reply, expected):
        from tortoise.llm_choice import _offered_in

        assert _offered_in(reply, self.LABELS) == expected

    def test_a_label_that_is_itself_a_denial_word_stays_answerable(self):
        """The contract has no deny-list, so a label like `negative` needs no exemption."""
        from tortoise.llm_choice import _offered_in

        assert _offered_in("negative", ["negative", "contradiction"]) == "negative"

    def test_the_escape_label_may_be_spoken_as_a_phrase(self):
        from tortoise.llm_choice import _offered_in

        assert _offered_in("none", ["entailment", "none"]) == "none"
        assert _offered_in("none of these", ["entailment", "none"]) == "none"

    def test_multi_word_and_contraction_shaped_labels_survive(self):
        from tortoise.llm_choice import _offered_in

        assert _offered_in("memory re-injection", ["memory re-injection", "none"]) == (
            "memory re-injection")
        assert _offered_in("Don't Panic Ltd", ["Don't Panic Ltd", "none"]) == (
            "Don't Panic Ltd")
        assert _offered_in("Acme EMEA", ["Acme", "Acme EMEA", "none"]) == "Acme EMEA"


class TestGroundedChoiceStage2Confirm14910:
    """Stage-2 reasoned write confirmation for `part_of:` and `declared:`."""

    @staticmethod
    def _model(replies):
        class _SeqModel:
            model = "fake-flash"
            last_cost_usd = None
            last_prompt_tokens = 10
            last_completion_tokens = 4
            last_route = "fake"

            def __init__(self, items):
                self._items = list(items)
                self.calls = []

            def complete(self, *, system: str, user: str, max_tokens: int) -> str:
                self.calls.append({"system": system, "user": user, "max_tokens": max_tokens})
                return self._items.pop(0) if self._items else ""

        return _SeqModel(replies)

    @pytest.mark.parametrize("item_id,offered", [
        ("part_of:SSO", ["Basic", "Pro", "none"]),
        ("declared:A->B", ["addresses", "targets", "none"]),
    ])
    def test_none_costs_one_call_and_write_triggers_stage2_confirm(self, item_id, offered):
        from tortoise import llm_choice

        m_none = self._model(["none"])
        s_none: dict = {}
        assert llm_choice.ask("passage", offered, model=m_none, stats=s_none, item_id=item_id) == "none"
        assert len(m_none.calls) == 1
        assert s_none.get("confirm_calls", 0) == 0

        proposed = offered[0]
        m_ok = self._model([proposed, f"REASON: explicitly stated.\nLABEL: {proposed}"])
        s_ok: dict = {}
        assert llm_choice.ask("passage", offered, model=m_ok, stats=s_ok, item_id=item_id) == proposed
        assert len(m_ok.calls) == 2
        assert s_ok["confirm_calls"] == 1
        assert s_ok.get("confirm_overrides", 0) == 0

        m_override = self._model([proposed, "REASON: conditional add-on.\nLABEL: none"])
        s_ov: dict = {}
        assert llm_choice.ask("passage", offered, model=m_override, stats=s_ov, item_id=item_id) == "none"
        assert len(m_override.calls) == 2
        assert s_ov["confirm_calls"] == 1
        assert s_ov["confirm_overrides"] == 1
        assert s_ov.get("confirm_held", 0) == 0

        m_bad = self._model([proposed, "unparseable reply without label line"])
        s_bad: dict = {}
        assert llm_choice.ask("passage", offered, model=m_bad, stats=s_bad, item_id=item_id) is None
        assert len(m_bad.calls) == 2
        assert s_bad["confirm_calls"] == 1
        assert s_bad["confirm_overrides"] == 1
        assert s_bad["confirm_held"] == 1

        # Finding 10 / R2 Finding 7 / R3 Finding 10: duplicate LABEL, bare LABEL,
        # trailing extra lines, empty bold reason, and blank-line splits fail closed.
        for bad_reply in (
            f"REASON: it is excluded.\nLABEL: none\nLABEL: {proposed}",
            f"LABEL: {proposed}",
            f"REASON: excluded.\nLABEL: {proposed}\nFINAL LABEL: none",
            f"**REASON:**\n**LABEL:** {proposed}",
            f"REASON: ok.\n\nLABEL: {proposed}",
        ):
            m_mal = self._model([proposed, bad_reply])
            s_mal: dict = {}
            assert llm_choice.ask("passage", offered, model=m_mal, stats=s_mal, item_id=item_id) is None
            assert len(m_mal.calls) == 2
            assert s_mal["confirm_calls"] == 1
            assert s_mal["confirm_overrides"] == 1
            assert s_mal["confirm_held"] == 1

        for bad_reply in (
            f"REASON: excluded.\nLABEL: {proposed}\nFINAL LABEL: none",
            f"**REASON:**\n**LABEL:** {proposed}",
            f"REASON: ok.\n\nLABEL: {proposed}",
        ):
            assert llm_choice._parse_choice_confirm(bad_reply, offered) is None

    def test_choice_shape_precedes_nli_vocabulary_in_ask_and_confirm(self):
        from tortoise import llm_choice

        nli_labels = ["contradiction", "entailment", "neutral", "replacement", "none"]
        m = self._model(["neutral", "REASON: clearly stated.\nLABEL: neutral"])
        s: dict = {}
        ans = llm_choice.ask("passage", nli_labels, model=m, stats=s, item_id="part_of:SSO")
        assert ans == "neutral"
        assert len(m.calls) == 2
        assert m.calls[0]["system"] is llm_choice._SYSTEM_PART_OF
        assert m.calls[1]["system"] is llm_choice._SYSTEM_PART_OF_CONFIRM
        assert s["confirm_calls"] == 1

    def test_dispatch_ask_confirms_unconfirmed_decider_choice_only_when_wired(self):
        from tortoise.connection_dispatch import _ask

        def decider(_items):
            return {"part_of:SSO": "Basic"}, {"calls": 1}

        # Standalone decider without confirm_fn returns Stage-1 answer directly.
        ans, rung, _stats = _ask(
            "part_of:SSO", "passage", ["Basic", "none"],
            decider=decider, escalate=None,
        )
        assert ans == "Basic" and rung == "jev"

        # Wired confirm_fn can override to `none` or fail closed on error/unoffered.
        ans_ov, rung_ov, stats_ov = _ask(
            "part_of:SSO", "passage", ["Basic", "none"],
            decider=decider, escalate=None,
            confirm=lambda _iid, _txt, _off, _prop: "none",
        )
        assert ans_ov == "none" and rung_ov == "jev"
        assert stats_ov["stage2_confirmed"] is True and stats_ov["stage2_overridden"] is True

        ans_err, rung_err, stats_err = _ask(
            "part_of:SSO", "passage", ["Basic", "none"],
            decider=decider, escalate=None,
            confirm=lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert ans_err is None and rung_err == "held" and stats_err["confirm_held"] is True

        # R2 Finding 8: explicitly unconfirmed decider without confirmer holds fail-closed.
        from tortoise import llm_choice

        unconfirmed_decider = llm_choice.as_decider(
            self._model(["Basic"] * 3 + ["addresses"] * 3),
            confirm_on_write=False,
        )
        for item_id, offered in (
            ("part_of:SSO", ["Basic", "none"]),
            ("declared:A->B", ["addresses", "none"]),
        ):
            u_ans, u_rung, u_stats = _ask(
                item_id, "passage", offered, decider=unconfirmed_decider, escalate=None,
            )
            assert u_ans is None and u_rung == "held"
            assert u_stats["decider_declined_confirm"] is True

    @pytest.mark.parametrize("bad_reason", [
        "\u3164",
        "\u115f",
        "\u1160",
        "\uffa0",
        "\u2800",
        "\u034f",
        "\u200b",
    ])
    def test_parse_choice_confirm_rejects_non_rendering_reason_chars(self, bad_reason):
        from tortoise import llm_choice

        assert llm_choice._parse_choice_confirm(
            f"REASON: {bad_reason}\nLABEL: Basic", ["Basic", "none"]
        ) is None

    def test_parse_choice_confirm_enforces_physical_line_framing(self):
        from tortoise import llm_choice

        assert llm_choice._parse_choice_confirm(
            "REASON: explicitly stated.\nLABEL: Basic\n", ["Basic", "none"]
        ) == "Basic"
        for bad in (
            "\nREASON: explicitly stated.\nLABEL: Basic",
            "REASON: explicitly stated.\nLABEL: Basic\n\n",
            "REASON: explicitly stated.\u2028LABEL: Basic",
            "REASON: explicitly stated.\x0bLABEL: Basic",
        ):
            assert llm_choice._parse_choice_confirm(bad, ["Basic", "none"]) is None, bad

    def test_dispatch_decider_uses_shape_precedence_over_nli_vocabulary(self):
        import json

        from tortoise import llm_choice
        from tortoise.s2_decision_seam import dispatch_decider

        seen: list[dict] = []

        def fake_transport(payload: dict) -> dict:
            seen.append(payload)
            answers = {}
            for qname, qdef in payload["questions"].items():
                criteria = qdef.get("criteria") or {}
                pick = next(
                    (k for k, v in criteria.items() if "neutral" in str(v).lower() or k == "neutral"),
                    list(criteria)[-1],
                )
                answers[qname] = {"type": "choice", "choice": pick}
            return {
                "model": "jev-test",
                "answers": answers,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            }

        nli_labels = ["contradiction", "entailment", "neutral", "replacement", "none"]
        dec = dispatch_decider(transport=fake_transport)
        assign, _stats = dec([
            ("part_of:SSO", "passage A", nli_labels),
            ("declared:SSO->Banks", "passage B", nli_labels),
            ("nli:pair", "A: x\nB: y", nli_labels),
        ])
        assert set(assign.keys()) == {"part_of:SSO", "declared:SSO->Banks", "nli:pair"}
        nli_payloads = [p for p in seen if any(k.startswith("rel_") for k in p["questions"])]
        choice_payloads = [p for p in seen if not any(k.startswith("rel_") for k in p["questions"])]
        assert len(nli_payloads) == 1, seen
        assert len(choice_payloads) == 1, seen
        assert len(choice_payloads[0]["questions"]) == 2, choice_payloads[0]
        joined = json.dumps(choice_payloads)
        assert llm_choice.PART_OF_QUESTION in joined
        assert llm_choice.DECLARED_RELATION_QUESTION in joined
        assert "rel_c0" not in joined

    def test_confirm_budget_nested_isolation_and_worker_thread_propagation(self):
        from concurrent.futures import ThreadPoolExecutor

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            MAX_ESCALATE_CALLS_PER_CAPTURE,
            dispatch_connections,
        )

        def sixteen_batch() -> tuple[dict, str]:
            feats = [f"Feat{i}" for i in range(16)]
            text = "Basic mentions " + ", ".join(feats) + "."
            return {
                "entities": [{"name": "Basic", "kind": "product-strategy:product"}]
                + [{"name": f, "kind": "product-strategy:feature"} for f in feats],
                "points": [{"content": text, "quote": text,
                            "about_entities": ["Basic", *feats]}],
                "events": [], "operators": [], "relations": [],
            }, text

        inner_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }

        # 1. Nested dispatch with unconfirmed decider + explicit confirmer does not double-charge outer.
        inner_receipts: list[dict] = []

        class _OuterNestModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self, trigger_on: set[int]) -> None:
                self.calls = 0
                self._trigger_on = trigger_on

            def complete(self, **_kw):
                self.calls += 1
                if self.calls in self._trigger_on:
                    m_in = self_model(["Basic", "Basic", "Basic", "REASON: stated.\nLABEL: Basic"])
                    res = dispatch_connections(
                        inner_batch, source_turns=["Basic mentions SSO."],
                        decider=llm_choice.as_decider(m_in, confirm_on_write=False),
                        confirm=llm_choice.as_confirm(m_in),
                    )
                    inner_receipts.append({
                        **res["stats"],
                        "inner_edges": len(res["relations"]),
                        "inner_model_calls": len(m_in.calls),
                    })
                return "Basic" if self.calls % 2 == 1 else "REASON: ok.\nLABEL: Basic"

        self_model = self._model
        outer_batch, outer_text = sixteen_batch()
        m_nest = _OuterNestModel(set(range(1, 20)))
        outer_out = dispatch_connections(
            outer_batch, source_turns=[outer_text],
            escalate=llm_choice.as_escalate(model=m_nest),
        )
        assert m_nest.calls == MAX_ESCALATE_CALLS_PER_CAPTURE, m_nest.calls
        assert outer_out["stats"]["escalate"]["ceiling"]["attempts"] == MAX_ESCALATE_CALLS_PER_CAPTURE
        assert len(outer_out["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2

        # 2. Nesting on the 16th outer call still confirms inside the inner capture.
        inner_receipts.clear()
        m_last = _OuterNestModel({16})
        dispatch_connections(
            outer_batch, source_turns=[outer_text],
            escalate=llm_choice.as_escalate(model=m_last),
        )
        assert len(inner_receipts) == 1
        assert inner_receipts[0]["escalate"]["ceiling"]["attempts"] == 1
        assert inner_receipts[0]["escalate"]["ceiling"]["exhausted"] is False
        assert inner_receipts[0]["inner_edges"] == 1
        assert inner_receipts[0]["inner_model_calls"] == 4

        # 3. Single-worker ThreadPoolExecutor forwarding via explicit context handoff enforces the 16-call ceiling.
        import contextvars

        m_pool = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 20)
        raw_esc = llm_choice.as_escalate(model=m_pool)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool_out = dispatch_connections(
                outer_batch, source_turns=[outer_text],
                escalate=lambda i, t, o: pool.submit(
                    contextvars.copy_context().run, raw_esc, i, t, o
                ).result(),
            )
        assert len(m_pool.calls) == MAX_ESCALATE_CALLS_PER_CAPTURE, len(m_pool.calls)
        assert len(pool_out["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2
        assert pool_out["stats"]["escalate"]["ceiling"]["attempts"] == MAX_ESCALATE_CALLS_PER_CAPTURE

        # 4. Four concurrent dispatch threads remain isolated.
        def run_one(_idx: int) -> tuple[int, int]:
            m_t = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 20)
            o_t = dispatch_connections(
                outer_batch, source_turns=[outer_text],
                escalate=llm_choice.as_escalate(model=m_t),
            )
            return len(m_t.calls), len(o_t["relations"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(run_one, range(4)))
        assert results == [(16, 8)] * 4, results

    @pytest.mark.parametrize(
        "sep",
        ["\x1c", "\x1d", "\x1e", "\x1f", "\r", "\x00", "\x01", "\x08", "\u200b", "\ufeff", "\u2066", "\u2028", "\u2029", "\x7f"],
    )
    def test_parse_choice_confirm_rejects_control_separators(self, sep):
        from tortoise import llm_choice

        assert llm_choice._parse_choice_confirm(
            f"REASON: yes.{sep}LABEL: Basic", ["Basic", "none"]
        ) is None
        assert llm_choice._parse_choice_confirm(
            f"REASON: a{sep}b\nLABEL: Basic", ["Basic", "none"]
        ) is None

    def test_round5_budget_copy_stale_context_timeout_and_isolation(self):
        import contextvars
        import functools
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            MAX_ESCALATE_CALLS_PER_CAPTURE,
            dispatch_connections,
        )

        feats = [f"Feat{i}" for i in range(16)]
        outer_text = "Basic mentions " + ", ".join(feats) + "."
        outer_batch = {
            "entities": [{"name": "Basic", "kind": "product-strategy:product"}]
            + [{"name": f, "kind": "product-strategy:feature"} for f in feats],
            "points": [{"content": outer_text, "quote": outer_text,
                        "about_entities": ["Basic", *feats]}],
            "events": [], "operators": [], "relations": [],
        }
        inner_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }

        # 1. Worker thread forwarding via explicit context handoff enforces 16/8 cap and passes plain str.
        seen_types: list[tuple[type, type, tuple[type, ...]]] = []
        m_copy = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 20)
        raw_esc = llm_choice.as_escalate(model=m_copy)
        with ThreadPoolExecutor(max_workers=1) as pool:
            def _ctx_esc(i, t, o):
                seen_types.append((type(i), type(t), tuple(type(x) for x in o)))
                ctx = contextvars.copy_context()
                return pool.submit(ctx.run, raw_esc, i, t.encode().decode(), o).result()

            copy_out = dispatch_connections(
                outer_batch, source_turns=[outer_text],
                escalate=_ctx_esc,
            )
        assert seen_types and all(
            it is str and tt is str and all(ot is str for ot in ots)
            for it, tt, ots in seen_types
        ), seen_types
        assert all(
            type(r["src"]) is str and type(r["dst"]) is str
            for r in copy_out["relations"]
        ), copy_out["relations"]
        assert len(m_copy.calls) == MAX_ESCALATE_CALLS_PER_CAPTURE, len(m_copy.calls)
        assert len(copy_out["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2
        assert copy_out["stats"]["escalate"]["ceiling"]["exhausted"] is True

        # 2. run_in_confirm_budget_context shares the enclosing confirm_budget_gate synchronously
        #    and llm_choice.confirm(..., proposed=...) honors the active confirm_budget_gate.
        m_stale = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 20)
        raw_stale = llm_choice.as_escalate(model=m_stale)
        stale_out = dispatch_connections(
            outer_batch, source_turns=[outer_text],
            escalate=lambda i, t, o: llm_choice.run_in_confirm_budget_context(
                raw_stale, i, t, o,
            ),
        )
        assert len(m_stale.calls) == MAX_ESCALATE_CALLS_PER_CAPTURE, len(m_stale.calls)
        assert len(stale_out["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2
        assert stale_out["stats"]["escalate"]["ceiling"]["exhausted"] is True

        # 2b. bind_confirm_budget_context captures caller context once on the submitting
        #     thread and supports concurrent reuse across a ThreadPoolExecutor without
        #     "cannot enter context", enforcing the shared 16/8 cap.
        m_bound = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 20)
        raw_bound = llm_choice.as_escalate(model=m_bound)
        with ThreadPoolExecutor(max_workers=4) as pool:
            def _bound_esc(i, t, o):
                bound = llm_choice.bind_confirm_budget_context(raw_bound)
                futs = [pool.submit(bound, i, t.encode().decode(), o) for _ in range(1)]
                return futs[0].result()

            bound_out = dispatch_connections(
                outer_batch, source_turns=[outer_text], escalate=_bound_esc,
            )
        assert len(m_bound.calls) == MAX_ESCALATE_CALLS_PER_CAPTURE, len(m_bound.calls)
        assert len(bound_out["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2
        assert bound_out["stats"]["escalate"]["ceiling"]["exhausted"] is True

        # Reusing a single bound callable concurrently across 4 worker threads shares the gate.
        conf_calls = 0
        conf_lock = threading.Lock()
        allowed_max = 3

        def _reserve() -> bool:
            nonlocal conf_calls
            with conf_lock:
                if conf_calls >= allowed_max:
                    return False
                conf_calls += 1
                return True

        m_conc = self._model(["REASON: ok.\nLABEL: Basic"] * 12)
        barrier = threading.Barrier(4)
        barrier_done = False

        def _conc_fn():
            nonlocal barrier_done
            if not barrier_done:
                barrier.wait(timeout=5.0)
                barrier_done = True
            return llm_choice.confirm(
                "Basic mentions SSO.", ["Basic", "none"], "Basic",
                model=m_conc, item_id="part_of:SSO",
            )

        with llm_choice.confirm_budget_gate(_reserve):
            shared_confirm = llm_choice.bind_confirm_budget_context(_conc_fn)
            with ThreadPoolExecutor(max_workers=4) as pool:
                conc_results = list(pool.map(lambda _: shared_confirm(), range(4)))
        assert sum(1 for r in conc_results if r == "Basic") == allowed_max, conc_results
        assert len(m_conc.calls) == allowed_max, len(m_conc.calls)
        # Post-exit call through the captured wrapper is cancelled by _InvocationReservation.
        assert shared_confirm() is None
        assert len(m_conc.calls) == allowed_max

        # Unexhausted reservation (allow 3, consume 1, exit) is still cancelled post-exit.
        unex_calls = 0

        def _reserve_unex() -> bool:
            nonlocal unex_calls
            if unex_calls >= 3:
                return False
            unex_calls += 1
            return True

        m_unex = self._model(["REASON: ok.\nLABEL: Basic"] * 4)
        with llm_choice.confirm_budget_gate(_reserve_unex):
            unex_confirm = llm_choice.bind_confirm_budget_context(
                lambda: llm_choice.confirm(
                    "Basic mentions SSO.", ["Basic", "none"], "Basic",
                    model=m_unex, item_id="part_of:SSO",
                )
            )
            assert unex_confirm() == "Basic"
        assert len(m_unex.calls) == 1
        assert unex_confirm() is None
        assert len(m_unex.calls) == 1

        m_conf = self._model(["REASON: ok.\nLABEL: Basic"])
        with llm_choice.confirm_budget_gate(lambda: False):
            assert llm_choice.confirm(
                "Basic mentions SSO.", ["Basic", "none"], "Basic",
                model=m_conf, item_id="part_of:SSO",
            ) is None
        assert len(m_conf.calls) == 0

        # 3. Independent inline `as_decider` inside outer `.complete()` leaves outer with full 16/8.
        self_model = self._model

        class _InlineDeciderModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def __init__(self) -> None:
                self.calls = 0

            def complete(self, **_kw):
                self.calls += 1
                m_dec = self_model(["Basic", "Basic", "Basic", "REASON: ok.\nLABEL: Basic"])
                dec = llm_choice.as_decider(m_dec, confirm_on_write=True)
                dec([("part_of:SSO", "Basic mentions SSO.", ["Basic", "none"])])
                return "Basic" if self.calls % 2 == 1 else "REASON: ok.\nLABEL: Basic"

        m_outer = _InlineDeciderModel()
        out_inline = dispatch_connections(
            outer_batch, source_turns=[outer_text],
            escalate=llm_choice.as_escalate(model=m_outer),
        )
        assert m_outer.calls == MAX_ESCALATE_CALLS_PER_CAPTURE, m_outer.calls
        assert len(out_inline["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2

        # 4. Late confirmation after opaque wrapper timeout is cancelled and does not write.
        entered = threading.Event()
        release = threading.Event()
        late_result: dict = {}

        class _GateModel:
            model = "fake"
            last_cost_usd = None
            last_prompt_tokens = 1
            last_completion_tokens = 1
            last_route = "fake"

            def complete(self, **_kw):
                if not release.is_set():
                    entered.set()
                    release.wait(timeout=2.0)
                    return "Basic"
                return "REASON: ok.\nLABEL: Basic"

        m_slow = _GateModel()
        raw_slow = llm_choice.as_escalate(model=m_slow)
        worker_done = threading.Event()

        def timeout_wrapper(i, t, o):
            ctx = contextvars.copy_context()

            def run():
                late_result["ans"] = ctx.run(raw_slow, i, t.encode().decode(), o)
                worker_done.set()

            th = threading.Thread(target=run, daemon=True)
            th.start()
            assert entered.wait(timeout=2.0)
            return None

        dispatch_connections(
            inner_batch, source_turns=["Basic mentions SSO."], escalate=timeout_wrapper,
        )
        release.set()
        assert worker_done.wait(timeout=2.0)
        assert late_result.get("ans") is None, late_result

        # 5. Explicit confirmer isolation under an exhausted or counting ambient gate (kills mutator 9).
        from tortoise.connection_dispatch import _bounded_confirm

        outer_calls = 0

        def outer_reserve() -> bool:
            nonlocal outer_calls
            outer_calls += 1
            return False

        with llm_choice.confirm_budget_gate(outer_reserve):
            m_cf = self._model(["Basic", "Basic", "Basic", "REASON: stated.\nLABEL: Basic"])
            res_cf = dispatch_connections(
                inner_batch, source_turns=["Basic mentions SSO."],
                decider=llm_choice.as_decider(m_cf, confirm_on_write=False),
                confirm=llm_choice.as_confirm(m_cf),
            )
            bc_calls = 0

            def _direct_confirm(item_id, text, offered, proposed):
                nonlocal bc_calls
                bc_calls += 1
                return llm_choice.confirm(
                    text, offered, proposed, model=self._model(["REASON: ok.\nLABEL: Basic"]),
                    item_id=item_id,
                )

            wrapped_cf = _bounded_confirm(_direct_confirm, {"calls": 0})
            assert wrapped_cf is not None
            assert wrapped_cf("part_of:SSO", "Basic mentions SSO.", ["Basic", "none"], "Basic") == "Basic"
            assert bc_calls == 1
        assert len(res_cf["relations"]) == 1, res_cf["decisions"]
        assert outer_calls == 0, outer_calls

        # 6. Dispatch isolation under an exhausted ambient gate using raw ask-calling decider (kills mutator 10).
        with llm_choice.confirm_budget_gate(lambda: False):
            m_di = self._model(["Basic", "REASON: stated.\nLABEL: Basic"] * 3)

            def custom_decider(items):
                out_map = {}
                for iid, txt, off in items:
                    ans = llm_choice.ask(txt, off, model=m_di, item_id=iid)
                    if ans is not None:
                        out_map[iid] = ans
                return out_map, {"calls": len(m_di.calls)}

            res_di = dispatch_connections(
                inner_batch, source_turns=["Basic mentions SSO."],
                decider=custom_decider,
            )
        assert len(res_di["relations"]) == 1, res_di["decisions"]

        # 7. Exception inside wrapper cancels cleanly without leaking state.
        def boom_wrapper(_i, _t, _o):
            raise RuntimeError("boom")

        dispatch_connections(
            inner_batch, source_turns=["Basic mentions SSO."], escalate=boom_wrapper,
        )

        # 8. @functools.wraps(raw_esc) denying callback is honored, never bypassed via _call_with_confirm_budget.
        m_wrap = self._model(["Basic", "REASON: ok.\nLABEL: Basic"])
        raw_wrap = llm_choice.as_escalate(model=m_wrap)
        entered_wrap: list[str] = []

        @functools.wraps(raw_wrap)
        def do_not_send(i, _t, _o):
            entered_wrap.append(i)
            return None

        out_wrap = dispatch_connections(
            inner_batch, source_turns=["Basic mentions SSO."], escalate=do_not_send,
        )
        assert entered_wrap == ["part_of:SSO"], entered_wrap
        assert m_wrap.calls == [], m_wrap.calls
        assert out_wrap["relations"] == [], out_wrap["decisions"]

        # 9. Simultaneous identical-input worker dispatches:
        #    (a) uncopied distinct str objects charge each dispatch's own budget accurately;
        #    (b) copied str objects fail closed with zero cross-charging.
        for use_copy in (False, True):
            both_in = threading.Barrier(2, timeout=5.0)
            both_entered = threading.Barrier(2, timeout=5.0)

            class _BarrierModel:
                model = "fake"
                last_cost_usd = None
                last_prompt_tokens = 1
                last_completion_tokens = 1
                last_route = "fake"

                def __init__(self, barrier) -> None:
                    self.calls: list[dict] = []
                    self._barrier = barrier

                def complete(self, **kw):
                    self.calls.append(kw)
                    if len(self.calls) == 1:
                        self._barrier.wait()
                        return "Basic"
                    return "REASON: ok.\nLABEL: Basic"

            m_a = _BarrierModel(both_entered)
            m_b = _BarrierModel(both_entered)
            raw_a = llm_choice.as_escalate(model=m_a)
            raw_b = llm_choice.as_escalate(model=m_b)
            seen_texts: list[str] = []
            seen_lock = threading.Lock()
            with ThreadPoolExecutor(max_workers=2) as pool:
                def _run_sim(
                    idx: int,
                    _ra=raw_a,
                    _rb=raw_b,
                    _sl=seen_lock,
                    _st=seen_texts,
                    _bi=both_in,
                    _uc=use_copy,
                    _p=pool,
                ):
                    raw_fn = _ra if idx == 0 else _rb

                    def _esc(i, t, o):
                        with _sl:
                            _st.append(t)
                        _bi.wait()
                        arg_t = t.encode().decode() if _uc else t
                        ctx = contextvars.copy_context()
                        return _p.submit(ctx.run, raw_fn, i, arg_t, o).result()

                    return dispatch_connections(
                        inner_batch, source_turns=["Basic mentions SSO."], escalate=_esc,
                    )

                with ThreadPoolExecutor(max_workers=2) as captures:
                    res_a, res_b = list(captures.map(_run_sim, (0, 1)))
            if not use_copy:
                assert seen_texts[0] is not seen_texts[1]
            assert len(res_a["relations"]) == 1 and len(res_b["relations"]) == 1
            assert res_a["stats"]["escalate"]["ceiling"]["attempts"] == 2
            assert res_b["stats"]["escalate"]["ceiling"]["attempts"] == 2

        # 10. Single worker normalizing CRLF, trailing newline, and reordered offered still enforces cap.
        for norm_kind in ("crlf", "space", "sorted"):
            m_n = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 20)
            raw_n = llm_choice.as_escalate(model=m_n)
            with ThreadPoolExecutor(max_workers=1) as pool:
                def _norm_esc(i, t, o, _nk=norm_kind, _rn=raw_n, _p=pool):
                    nt = (
                        t.replace("\n", "\r\n") if _nk == "crlf"
                        else (t + "\n" if _nk == "space" else t)
                    )
                    no = list(reversed(o)) if _nk == "sorted" else o
                    ctx = contextvars.copy_context()
                    return _p.submit(ctx.run, _rn, i, nt, no).result()

                out_n = dispatch_connections(
                    outer_batch, source_turns=[outer_text], escalate=_norm_esc,
                )
            assert len(m_n.calls) == MAX_ESCALATE_CALLS_PER_CAPTURE, (norm_kind, len(m_n.calls))
            assert len(out_n["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2
            assert out_n["stats"]["escalate"]["ceiling"]["exhausted"] is True

        # 11. Blocked executor with 16 queued timed-out escalations executes 0 model calls after release.
        m_q = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 40)
        raw_q = llm_choice.as_escalate(model=m_q)
        rel_q = threading.Event()
        q_futs = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(rel_q.wait, 5.0)

            def _queue_timeout(i, t, o, _rq=raw_q, _p=pool):
                ctx = contextvars.copy_context()
                fut = _p.submit(ctx.run, _rq, i, t.encode().decode(), o)
                q_futs.append(fut)
                try:
                    return fut.result(timeout=0.01)
                except TimeoutError:
                    return None

            out_q = dispatch_connections(
                outer_batch, source_turns=[outer_text], escalate=_queue_timeout,
            )
            rel_q.set()
            q_results = [f.result(timeout=5.0) for f in q_futs]
        assert q_results == [None] * len(q_futs)
        assert len(m_q.calls) == 0, len(m_q.calls)
        assert out_q["relations"] == []

        # 12. Delayed Capture A worker released during identical Capture B causes 0 calls and 0 cross-charges.
        for use_copy in (False, True):
            m_da = self._model(["Basic", "REASON: ok.\nLABEL: Basic"])
            m_db = self._model(["Basic", "REASON: ok.\nLABEL: Basic"])
            raw_da = llm_choice.as_escalate(model=m_da)
            raw_db = llm_choice.as_escalate(model=m_db)
            rel_da = threading.Event()
            delayed_futs = []
            with ThreadPoolExecutor(max_workers=1) as pool_a:
                pool_a.submit(rel_da.wait, 5.0)

                def _timeout_a(i, t, o, _ra=raw_da, _p=pool_a, _uc=use_copy, _df=delayed_futs):
                    arg_t = t.encode().decode() if _uc else t
                    ctx = contextvars.copy_context()
                    f = _p.submit(ctx.run, _ra, i, arg_t, o)
                    _df.append(f)
                    try:
                        return f.result(timeout=0.01)
                    except TimeoutError:
                        return None

                res_da = dispatch_connections(
                    inner_batch, source_turns=["Basic mentions SSO."], escalate=_timeout_a,
                )

                def _esc_b(i, t, o, _rb=raw_db, _uc=use_copy, _rel=rel_da, _df=delayed_futs):
                    _rel.set()
                    da_res = [f.result(timeout=5.0) for f in _df]
                    assert da_res == [None], da_res
                    arg_t = t.encode().decode() if _uc else t
                    return _rb(i, arg_t, o)

                res_db = dispatch_connections(
                    inner_batch, source_turns=["Basic mentions SSO."], escalate=_esc_b,
                )
            assert res_da["stats"]["escalate"]["ceiling"]["attempts"] == 1
            assert res_db["stats"]["escalate"]["ceiling"]["attempts"] == 2
            assert len(m_da.calls) == 0, len(m_da.calls)
            assert len(m_db.calls) == 2, len(m_db.calls)
            assert len(res_db["relations"]) == 1

        # 13. Nested same-input dispatch using raw ask decider inside outer escalate charges outer only once.
        m_nest_outer = self._model(["Basic", "REASON: ok.\nLABEL: Basic"])
        m_nest_inner = self._model(["Basic", "REASON: ok.\nLABEL: Basic"])

        def _nested_esc(_i, _t, _o):
            def _raw_ask_decider(items):
                out_map = {}
                for iid, txt, off in items:
                    ans = llm_choice.ask(txt, off, model=m_nest_inner, item_id=iid)
                    if ans is not None:
                        out_map[iid] = ans
                return out_map, {"calls": len(m_nest_inner.calls)}

            _raw_ask_decider.confirms_on_write = True

            dispatch_connections(
                inner_batch, source_turns=["Basic mentions SSO."], decider=_raw_ask_decider,
            )
            return None

        out_nest = dispatch_connections(
            inner_batch, source_turns=["Basic mentions SSO."], escalate=_nested_esc,
        )
        assert out_nest["stats"]["escalate"]["ceiling"]["attempts"] == 1
        assert len(m_nest_outer.calls) == 0
        assert len(m_nest_inner.calls) == 4

    def test_round8_budget_conversions_ambient_override_copy_and_atomicity(self):
        import contextvars
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from tortoise import llm_choice
        from tortoise.connection_dispatch import (
            MAX_ESCALATE_CALLS_PER_CAPTURE,
            _bounded_confirm,
            dispatch_connections,
        )

        feats = [f"Feat{i}" for i in range(16)]
        outer_text = "Basic mentions " + ", ".join(feats) + "."
        outer_batch = {
            "entities": [{"name": "Basic", "kind": "product-strategy:product"}]
            + [{"name": f, "kind": "product-strategy:feature"} for f in feats],
            "points": [{"content": outer_text, "quote": outer_text,
                        "about_entities": ["Basic", *feats]}],
            "events": [], "operators": [], "relations": [],
        }
        inner_batch = {
            "entities": [
                {"name": "Basic", "kind": "product-strategy:product"},
                {"name": "SSO", "kind": "product-strategy:feature"},
            ],
            "points": [{"content": "Basic mentions SSO.", "quote": "Basic mentions SSO.",
                        "about_entities": ["Basic", "SSO"]}],
            "events": [], "operators": [], "relations": [],
        }

        # Option 2A (D2): explicit contextvars handoff preserves ownership across worker threads
        # and ordinary string/sequence conversions (plain str/list/tuple, zero hidden subclasses).
        for mode in ("str_strip_tuple", "fstr_list", "plain_copy"):
            m_cv = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 24)
            raw_cv = llm_choice.as_escalate(model=m_cv)
            with ThreadPoolExecutor(max_workers=1) as pool:
                def _esc_cv(i, t, o, _m=mode, _raw=raw_cv, _p=pool):
                    assert type(i) is str and type(t) is str
                    assert all(type(x) is str for x in o)
                    if _m == "str_strip_tuple":
                        args = (str(i), t.strip(), tuple(o))
                    elif _m == "fstr_list":
                        args = (f"{i}", f"{t}", list(o))
                    else:
                        args = (i.encode().decode(), t.encode().decode(), list(o))
                    ctx = contextvars.copy_context()
                    return _p.submit(ctx.run, _raw, *args).result()

                out_cv = dispatch_connections(
                    outer_batch, source_turns=[outer_text], escalate=_esc_cv,
                )
            assert len(m_cv.calls) == MAX_ESCALATE_CALLS_PER_CAPTURE, (mode, len(m_cv.calls))
            assert len(out_cv["relations"]) == MAX_ESCALATE_CALLS_PER_CAPTURE // 2, mode
            assert out_cv["stats"]["escalate"]["ceiling"]["exhausted"] is True, mode

        # Queued timed-out worker submitted with caller's context executes 0 model calls after release.
        m_qt = self._model(["Basic", "REASON: ok.\nLABEL: Basic"] * 40)
        raw_qt = llm_choice.as_escalate(model=m_qt)
        rel_qt = threading.Event()
        qt_futs = []
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(rel_qt.wait, 5.0)

            def _qt_esc(i, t, o, _raw=raw_qt, _p=pool):
                ctx = contextvars.copy_context()
                fut = _p.submit(ctx.run, _raw, str(i), t.strip(), tuple(o))
                qt_futs.append(fut)
                try:
                    return fut.result(timeout=0.01)
                except TimeoutError:
                    return None

            out_qt = dispatch_connections(
                outer_batch, source_turns=[outer_text], escalate=_qt_esc,
            )
            rel_qt.set()
            assert [f.result(timeout=5.0) for f in qt_futs] == [None] * len(qt_futs)
        assert len(m_qt.calls) == 0, len(m_qt.calls)
        assert out_qt["relations"] == []

        # isolate=True killer: ambient reservation is isolated by _bounded_confirm.
        iso_outer_calls = 0

        def _iso_outer() -> bool:
            nonlocal iso_outer_calls
            iso_outer_calls += 1
            return False

        iso_res = llm_choice._InvocationReservation(_iso_outer)
        with llm_choice.confirm_budget_gate(iso_res):
            wrapped_iso = _bounded_confirm(
                lambda ii, tt, oo, pp: llm_choice.confirm(
                    tt, oo, pp, model=self._model(["REASON: ok.\nLABEL: Basic"]), item_id=ii,
                ),
                {"calls": 0},
            )
            assert wrapped_iso is not None
            assert wrapped_iso("part_of:SSO", "Basic mentions SSO.", ["Basic", "none"], "Basic") == "Basic"
        assert iso_outer_calls == 0

        # Active Capture A carrier executed inside Capture B charges Capture B's active contextvars gate
        # (no hidden string wrapper); stale saved carrier called directly after A exits under A's
        # captured context executes 0 model calls.
        saved_a: list = []
        m_ca = self._model(["Basic", "REASON: ok.\nLABEL: Basic"])
        raw_ca = llm_choice.as_escalate(model=m_ca)

        def _save_and_cancel(i, t, o):
            saved_a.append((contextvars.copy_context(), i, t, o))
            return None

        dispatch_connections(inner_batch, source_turns=["Basic mentions SSO."], escalate=_save_and_cancel)
        assert len(saved_a) == 1
        ctx_a, sa_i, sa_t, sa_o = saved_a[0]
        assert ctx_a.run(raw_ca, sa_i, sa_t, sa_o) is None
        assert len(m_ca.calls) == 0, m_ca.calls

        # Deterministic lock-contention check: cancel waits for in-flight _reserve and blocks subsequent calls.
        entered_res = threading.Event()
        release_res = threading.Event()
        cancel_done = threading.Event()
        res_calls = 0

        def _blocking_reserve() -> bool:
            nonlocal res_calls
            res_calls += 1
            entered_res.set()
            release_res.wait(timeout=5.0)
            return True

        r_atom = llm_choice._InvocationReservation(_blocking_reserve)
        t_call = threading.Thread(target=r_atom, daemon=True)
        t_call.start()
        assert entered_res.wait(timeout=5.0)

        def _do_cancel() -> None:
            r_atom.cancel()
            cancel_done.set()

        t_cancel = threading.Thread(target=_do_cancel, daemon=True)
        t_cancel.start()
        assert not cancel_done.wait(timeout=0.05)
        release_res.set()
        assert cancel_done.wait(timeout=5.0)
        t_call.join(timeout=5.0)
        t_cancel.join(timeout=5.0)
        assert r_atom() is False
        assert res_calls == 1
