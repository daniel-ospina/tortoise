"""``#15629`` — the claim-relations eval drives the PRODUCTION path, mechanism as a param.

**What these pins protect.** The eval used to call its own controller, so it
measured a lookalike of the product: the mechanical band, the closed-choice rung
and the escalation rung were absent or re-implemented in the harness. Every claim
built on its numbers ("no model: 0 caught") was therefore a claim about a path the
capture never runs. These arms make that shape impossible to reintroduce quietly:

* **the production function is the one called** — a spy on
  ``connection_dispatch.triage_pairs`` sees every case, and a sentinel returned by
  the spy becomes the score, which proves the eval decides NOTHING by itself;
* **``--mechanism none`` reproduces the no-model baseline** — pinned counts, and
  the model modules are made to explode so a hidden model call cannot be the
  explanation;
* **a missing credential is a refusal, not a number** — both modules fail CLOSED
  on no key (``classify_tail`` counts ``unavailable``, ``llm_choice.ask`` returns
  ``None``), so without this arm a keyless run would reprint the no-model baseline
  under a model's name;
* **the capture side is one flag, ARMED BY DEFAULT with an explicit `=0` escape
  hatch** — armed, the escalate slot is supplied and an arming failure is audible;
  `=0` supplies neither rung, exactly as before, and an armed box with no chat-model
  key fails CLOSED (the pair stays `held`, nothing is written).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

REPO = Path(__file__).resolve().parent.parent
EVAL = REPO / "evals" / "claim-relations" / "run.py"

#: The no-model baseline. ⛔ The CORPUS counts are pinned EXACTLY (a case added or
#: removed changes what the eval measures and MUST red this); the OUTCOME counts are
#: pinned DIRECTIONALLY, because they are a measurement of the shipped mechanical band
#: and a better band must be allowed to improve them without a re-pin. That distinction
#: is the repo rule (`AGENTS.md`, "Tests prove the product works"): a test whose only
#: repair is re-pinning a number is pinning the design, not the behaviour. Measured at
#: the merged 83-case head: caught 12, replaced 10, false alarms 0, held 31 — the bounds
#: below are what must never regress. An earlier cut asserted equality on all three and
#: would have reddened the day the band learned `conflict-004`.
#: ⛔ The #15646 corpus (34 report/hedge cases) moved the corpus counts and RAISED the
#: caught floor from 5 to 12 (measured on ONE corpus: without the leg the `none` arm catches
#: 6 of the 17 conflict pairs, with it 12 — the floor's rise from the older 41-item corpus's
#: 5 is a different population, so the two figures are not added together). The leg decides
#: SIX pairs the band could not (report-002/003/007/009/010/020) and turns the report/hedge
#: `want: nothing` pairs from `held` into `neutral`, which is the improvement the issue asked
#: for — so the floor records it rather than leaving room to lose it again. (`report-006` is
#: NOT one of them:
#: the localised-refutation band decides it before the leg is reached, which is the band's
#: authority being intact.)
#: ⛔ The six cases added for the #15652 review (report-022…027) are the WRITE side of the
#: same rule — four spellings of ownership (a prepositional `by`, `from`, a role owner, a
#: relative clause) and two compatible-value pairs (containment, an alias). All six record
#: nothing, so they move `nothing` and the item count and NOT the outcome floors: the leg
#: already answered every one of them safely, which is exactly why the corpus had to pin
#: them — a regression there is a false NAND, the one direction a miss cannot compensate.
#: ⛔ AND THE CORPUS GREW TO 83 WHEN BOTH PACKS LANDED (`#15646` adds the 29
#: report/hedge cases, `#15645` the 13 continuity classes): the corpus counts below are
#: the MERGED pack's own arithmetic (17 + 10 + 56 = 83), and the outcome floors are the
#: merged run's — `caught 12`, `replaced 10`, `false alarms 0`, `held 31` — measured with
#: the attribution leg and the pre-#15645 guard BOTH in place (a pair the attribution leg
#: answers is never asked of the state leg, so the two legs' wins add).
#: ⛔ THE NO-MODEL FLOORS DROPPED WHEN THE DETERMINISTIC MATCHER WAS RETIRED (#14198), and
#: the drop is the point rather than a regression. The `scope` / `attribution` / state-leg
#: bands are gone: the triage verdict is now the seam's (exact-identity guard, the
#: arithmetic leg, then the model), so with NO model an ambiguous pair is HELD and writes
#: nothing. Measured on this corpus at the retired-matcher head: `none` catches 12 of 17;
#: measured after #14198: `none` catches 4 of 17 — the 4 the ARITHMETIC leg proves, which
#: is the only non-model decision left that is not a text match. ⛔ The recall the matcher
#: bought was not a recall the PRODUCT could use: on real captured pairs (the #14911
#: audit) it lost 27 of 30 legitimate contradictions, because it answers before the model
#: is asked. `llm-escalate` is the shipped configuration and its recall is measured in
#: `evals/claim-relations` against this same corpus; `none` is the fail-closed baseline a
#: box with no credential degrades to, and it must be SILENT rather than wrong.
#: ⛔ The floors stay DIRECTIONAL (an improvement must not force a re-pin), except the
#: three that are exact: the corpus counts (what `cases.json` declares), `false_alarms`,
#: the one direction a miss cannot compensate for — and `replaced`, which is exact in the
#: other direction (with no model it must be zero; a `>= 0` floor there could not fail).
BASELINE = {"caught_min": 4, "conflicts": 17, "replaced": 0, "replaces": 11,
            "false_alarms": 0, "nothing": 55, "held_max": 78}


def _load_eval():
    """Import the eval as a module (never as a re-implementation of it)."""
    spec = importlib.util.spec_from_file_location("claim_relations_15629", EVAL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def run():
    return _load_eval()


class TestTheEvalDrivesTheProductionPath:
    def test_every_case_is_decided_by_triage_pairs(self, run, monkeypatch):
        """A spy on the PRODUCTION function sees all 83 cases, with real scopes."""
        from tortoise import connection_dispatch

        seen: list[dict] = []
        real = connection_dispatch.triage_pairs

        #: ⛔ KEYWORDS ARE FORWARDED, not pinned: this spy asserts that the eval DECIDES
        #: through the production function, and pinning the keyword set would red on a
        #: legitimate new argument (`multi_source`, #16005) instead of on a bypass.
        def spy(scopes, **kwargs):
            seen.append({"scopes": scopes, **kwargs})
            return real(scopes, **kwargs)

        monkeypatch.setattr(connection_dispatch, "triage_pairs", spy)
        report = run.evaluate("none")

        assert len(seen) == report["items"] == 83
        for call in seen:
            # ⛔ AN EMPTY CANDIDATE SET IS A REAL PRODUCTION OUTCOME, not a defect: the
            # recall-first generators (`nand_candidates`) refuse a pair they cannot
            # justify, and `nothing-001` is THE SAME CLAIM TWICE
            # (`a == b`, `why: "the same claim twice"`), so it is dropped at the
            # content-duplicate skip before triage is asked. Nothing is asserted about
            # it, which is the correct answer for a `want: nothing` case. Pinning
            # "every case has a scope" was a shape-pin on the older
            # `question_scope`-only scope builder (a review finding on this PR).
            for scope in call["scopes"]:
                # ⛔ THE REAL SHAPE, not a hand-built stub: `answer`, `names` and
                # `token_seq` are what `_triage_one` reads, and a scope missing any of
                # them is the lookalike this issue removes.
                for assertion in scope["assertions"]:
                    assert {"answer", "names", "token_seq", "content"} <= set(assertion)
        # `none` hands the production function NO model on either rung.
        assert all(c["decider"] is None and c["escalate"] is None for c in seen)
        # ⛔ The discrimination that MATTERS: a case that wants a relation must have
        # been given a question to answer. A generator regression that stops forming
        # pairs would silently turn every conflict into "nothing asserted", and this
        # is the arm that reds for it.
        starved = [r["id"] for r in report["rows"]
                   if r["want"] in ("conflict", "replace") and not r["pairs"]]
        assert not starved, f"cases wanting a relation got no candidate pair: {starved}"

    def test_the_eval_decides_nothing_of_its_own(self, run, monkeypatch):
        """Replace the production answer and the SCORE must follow it.

        This is the arm that would have failed on the old harness: it computed a
        verdict from the case text itself, so its score could not move with
        ``triage_pairs``' output.
        """
        from tortoise import connection_dispatch

        monkeypatch.setattr(
            connection_dispatch, "triage_pairs",
            lambda *a, **k: ([{"verdict": connection_dispatch.NLI_CONTRADICTION,
                               "rung": "spy", "evidence": "from the spy"}],
                             {"pairs": 1}))
        report = run.evaluate("none")
        assert {row["rung"] for row in report["rows"]} == {"spy"}
        # every `want: conflict` is now caught and every `want: nothing` is a
        # false alarm — because the VERDICT came from the spy, for all 83.
        assert report["caught_count"] == BASELINE["conflicts"]
        assert report["false_alarm_count"] == BASELINE["nothing"]


class TestNoneReproducesTheNoModelBaseline:
    def test_the_pinned_baseline(self, run):
        report = run.evaluate("none")
        assert report["mode"] == "deterministic"
        # The CORPUS is exact: it is what `cases.json` declares, not a band reading.
        assert report["conflict_items"] == BASELINE["conflicts"]
        assert report["replace_items"] == BASELINE["replaces"]
        assert report["nothing_items"] == BASELINE["nothing"]
        # The BAND's reading is bounded, never pinned to a point: a regression reds,
        # an improvement does not force a re-pin (see `BASELINE`).
        assert report["caught_count"] >= BASELINE["caught_min"]
        # ⛔ NOT a `>= 0` floor, which cannot fail and is therefore a gate in name only
        # (`#14198` review): with no model the supersession direction must produce
        # EXACTLY ZERO, so it is asserted as the fail-closed invariant it is. A `>= 0`
        # reading of this direction is what `test_14924_nand_constraint` carries too.
        assert report["replaced_count"] == BASELINE["replaced"], (
            "the no-model baseline minted a supersession — a supersession is a model's "
            "judgement, so a box with no credential must hold, never replace")
        assert report["held_count"] <= BASELINE["held_max"]
        # A false alarm is the one direction that must never move: asserting
        # something about a `want: nothing` pair is a product defect, not a trade.
        assert report["false_alarm_count"] == BASELINE["false_alarms"]

    def test_none_builds_no_model_at_all(self, run, monkeypatch):
        """⛔ "No model" is proven, not assumed: both builders are made to explode."""
        from tortoise import llm_choice, s2_decision_seam

        def boom(*_a, **_k):
            raise AssertionError("the `none` mechanism built a model")

        monkeypatch.setattr(s2_decision_seam, "classify_decider", boom)
        monkeypatch.setattr(s2_decision_seam, "dispatch_decider", boom)
        monkeypatch.setattr(llm_choice, "as_decider", boom)
        monkeypatch.setattr(llm_choice, "as_escalate", boom)
        decider, escalate, label = run.build_mechanism("none")
        assert decider is None and escalate is None
        assert label == "no model"
        assert run.evaluate("none")["correct"] > 0


def test_the_evals_write_set_covers_everything_production_writes():
    """⛔ The eval must not hold a SECOND, narrower idea of "what writes".

    A verdict added to production's write path but missing from the eval's set would be
    scored as a correct abstention on every `want: nothing` case — a fabricated write
    invisible to the headline metric. Production already owns the NAND set; the eval's
    set is that plus `supersedes` (which rides the supersessions channel, not a NAND).
    """
    from tortoise import connection_dispatch

    run = _load_eval()
    assert connection_dispatch.NAND_WRITING_VERDICTS <= run.WRITE_VERDICTS
    assert connection_dispatch.NLI_SUPERSEDE in run.WRITE_VERDICTS


class TestTheMechanismParameterSelectsThePath:
    def test_jev_is_the_decider_and_jevllm_adds_the_escalate_slot(
            self, run, monkeypatch):
        from tortoise import llm_choice, s2_decision_seam

        monkeypatch.setattr(s2_decision_seam, "is_available", lambda: True)
        monkeypatch.setattr(llm_choice, "is_available", lambda: True)

        decider, escalate, label = run.build_mechanism("jev")
        assert decider is not None and escalate is None
        # ⛔ THE CENTRAL CLAIM OF THE #15834 EVAL, pinned at the object the harness
        # actually builds: reverting `run.py`'s `dispatch_decider()` back to the
        # retired `classify_decider()` (2-of-3, no confirm) leaves every other
        # assertion here green, so without this the README's post-fix/Arm-2 rows
        # become unreproducible from this tree with nothing red.
        assert getattr(decider, "nli_single_round", False) is True, (
            "the jev mechanism must build the 1-shot NLI decider, not the retired "
            "2-of-3 classify_decider")
        assert getattr(decider, "confirms_on_write", True) is False, (
            "the jev decider must propose unconfirmed, so the escalate rung owns "
            "Stage-2 confirm-on-write (#14198/#15834)")
        assert s2_decision_seam.MODEL in label

        # `llm` alone takes the SAME slot (so the two mechanisms are comparable),
        # and beside Jev it takes the escalate slot instead — one harness, both
        # rungs, no edit to the eval.
        decider, escalate, _ = run.build_mechanism("llm")
        assert decider is not None and escalate is None
        decider, escalate, _ = run.build_mechanism("jev+llm")
        assert decider is not None and escalate is not None

    def test_the_capture_flags_own_shape_is_measurable(self, run, monkeypatch):
        """⛔ `llm-escalate` is the shape the capture's escalate flag arms — the
        escalate slot, asked ONCE. It is the SHIPPED DEFAULT since `#15629` armed the
        rung (`TORTOISE_S3_DISPATCH_ESCALATE` unset), and it is NOT the `llm` row,
        which runs the model 3 rounds deep in the decider slot (#15633 review)."""
        from tortoise import llm_choice

        monkeypatch.setattr(llm_choice, "is_available", lambda: True)
        decider, escalate, label = run.build_mechanism("llm-escalate")
        assert decider is None and escalate is not None
        assert "llm-escalate" in label
        assert "llm-escalate" in run.MECHANISMS

    def test_an_unknown_mechanism_is_refused(self, run):
        with pytest.raises(run.MechanismUnavailable):
            run.build_mechanism("gpt")


class TestAMissingCredentialIsARefusalNotANumber:
    def test_the_jev_mechanism_refuses_without_a_credential(self, run, monkeypatch):
        """⛔ `classify_tail` fails CLOSED on no key, so without this refusal the run
        would reprint the no-model baseline and call it "jev"."""
        from tortoise import s2_decision_seam

        monkeypatch.setattr(s2_decision_seam, "is_available", lambda: False)
        with pytest.raises(run.MechanismUnavailable) as excinfo:
            run.build_mechanism("jev")
        assert "TYPESAFE_API_KEY" in str(excinfo.value)

    def test_the_cli_exits_non_zero_with_the_reason(self, tmp_path):
        """The reader's actual verb: `--mechanism llm` with no provider key.

        ``llm_choice.is_available`` reads ``model_adapters``' own provider-key
        registry and nothing else, so an emptied environment is a deterministic
        absence (the Jev seam's extra ``.env`` fallback is why that mechanism is
        covered in-process above instead).
        """
        env = {k: v for k, v in os.environ.items()
               if k not in ("DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
                            "VENICE_API_KEY", "TORTOISE_S3_ESCALATE_MODEL")}
        env["HOME"] = str(tmp_path)
        proc = subprocess.run(
            [sys.executable, str(EVAL), "--mechanism", "llm"],
            cwd=str(tmp_path), capture_output=True, text=True, timeout=300,
            env=env)
        assert proc.returncode != 0, (proc.returncode, proc.stdout[-2000:])
        assert "chat-model credential" in proc.stderr, proc.stderr[-2000:]
        assert "--mechanism none" in proc.stderr, proc.stderr[-2000:]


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


class TestARungThatNeverAnswersIsNotAScore:
    """The key-presence check is necessary and NOT sufficient (#15633 review)."""

    def test_a_rung_that_always_fails_refuses_instead_of_scoring(self, run,
                                                                 monkeypatch):
        class _Dead:
            last_cost_usd = None
            last_prompt_tokens = 0
            last_completion_tokens = 0
            last_route = None
            model = "dead-model"

            def complete(self, **_kwargs):
                raise RuntimeError("401 expired credential")

        from tortoise import llm_choice

        monkeypatch.setattr(llm_choice, "is_available", lambda: True)
        monkeypatch.setattr(llm_choice, "_build", lambda *a, **k: _Dead())
        with pytest.raises(run.MechanismUnavailable) as excinfo:
            run.evaluate("llm")
        assert "answered none" in str(excinfo.value)
        assert "401" in str(excinfo.value)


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


class TestTheShapeParameterIsTheOneThingThatDiffers:
    """⛔ Both shapes now state a source, and `--shape production` builds it the CAPTURE's way.

    Before `#15892` the eval stamped each point with a `source_ref` and the capture stamped
    nothing, so `_provenance_line` took its no-identity arm on the shipped path and Guard 5 was
    unreachable there — measured at `#15808` as `11/17` conflicts on `production` against
    `15-16/17` labelled. The capture now threads the identity at extraction time, and
    `--shape production` drives THAT code (turns → `_edus_from_conversation` →
    `stamp_batch_source_identity`). These arms are what stop the flag drifting back into a
    no-op in either direction: the shapes must keep agreeing about WHETHER the two sides differ
    (or the two rows measure different questions again), and they must keep differing in the
    SPELLING of the identity (or the flag silently becomes the labelled batch wearing another
    name, and the production row stops being a measurement of the shipped stamper at all).
    """

    def test_both_shapes_grade_the_same_provenance_question(self, run, monkeypatch):
        from tortoise import connection_dispatch
        scope = {"same_author": True}

        different = next(c for c in run.CASES["items"] if c.get("author") == "different")
        same = next(c for c in run.CASES["items"] if c.get("author") != "different")

        for shape in ("labelled", "production"):
            monkeypatch.setattr(run, "SHAPE", shape)
            for case, want_same in ((different, False), (same, True)):
                points = run.batch_for(case)["points"]
                assert all(p.get("source_ref") for p in points), (
                    f"the {shape} shape must stamp a source on BOTH sides — that is what "
                    "makes the provenance dimension non-inert; got "
                    f"{[p.get('source_ref') for p in points]}")
                assert (points[0]["source_ref"] == points[1]["source_ref"]) is want_same, (
                    f"{shape}/{case['id']} (author={case.get('author')!r}): the two sides "
                    "must be stamped as two DIFFERENT sources on an `author: different` "
                    "case and as ONE on an `author: same` case, or the cross-source ruling "
                    "and Guard 5 are not exercised where they belong")
                assert (connection_dispatch._same_source(
                    points[0], points[1], scope) is True) is want_same, (
                    f"{shape}/{case['id']}: `_same_source` must agree with the stamping")
                line = connection_dispatch._provenance_line(points[0], points[1], scope)
                if want_same:
                    assert line.startswith("SAME standing source/conversation."), (
                        f"{shape}/{case['id']}: {line[:90]!r}")
                else:
                    assert line.startswith("DIFFERENT authors/sources"), (
                        f"{shape}/{case['id']}: {line[:90]!r}")

        # ⛔ …and the SHIPPED sentence is reachable on `production` now, which is the whole
        # point: Guard 5's precondition holds on the capture's own batch shape.
        monkeypatch.setattr(run, "SHAPE", "production")
        production = run.batch_for(different)["points"]
        assert connection_dispatch._same_source(
            production[0], production[1], scope) is False, (
            "`--shape production` must now reach Guard 5's precondition — the capture "
            "threads the identity (#15892); if this reds, the stamper stopped reaching "
            "the batch and the production row is measuring the OLD unlabelled shape again")

    def test_the_shapes_spell_the_identity_differently(self, run, monkeypatch):
        """⛔ Same question, DIFFERENT STRINGS — so `production` is not a relabelled `labelled`.

        The two shapes must not collapse into one measurement. `labelled` writes
        `capture`/`capture-a`/`capture-b`; `production` writes what the CAPTURE's own code
        derived — `eval-<id>-a`/`-b` from the turns' `doc_id`s, and `session:eval-<id>` from
        the session for a one-author case. The session id in that string is the proof the
        value came through `stamp_batch_source_identity` rather than being copied from the
        labelled arm.
        """
        different = next(c for c in run.CASES["items"] if c.get("author") == "different")
        same = next(c for c in run.CASES["items"] if c.get("author") != "different")

        monkeypatch.setattr(run, "SHAPE", "labelled")
        labelled = [p["source_ref"] for p in run.batch_for(different)["points"]]
        assert labelled == ["capture-a", "capture-b"], labelled

        monkeypatch.setattr(run, "SHAPE", "production")
        produced = [p["source_ref"] for p in run.batch_for(different)["points"]]
        assert produced == [f"eval-{different['id']}-a", f"eval-{different['id']}-b"], (
            f"the production shape must carry the DOCUMENT ids its turns declare; got {produced}")
        same_sources = {p["source_ref"] for p in run.batch_for(same)["points"]}
        assert same_sources == {f"session:eval-{same['id']}"}, (
            "a one-author case must carry ONE source, derived from the session id by the "
            f"capture's own stamper; got {same_sources}")

    def test_the_flag_reaches_the_batch_it_names(self):
        """⛔ THE FLAG'S FIRST HOP — `SHAPE = args.shape` — pinned end-to-end through the CLI.

        The arm above pins `batch_for`'s USE of `SHAPE`; this one pins the WIRING that sets it.
        Both halves can regress independently, and the wiring half is the one that matters to a
        reader: `--shape production` is the command the README labels **THE SHIPPED MEASUREMENT**,
        and the published `11/17` is transcribed from its output. Measured before this arm
        existed — with `global SHAPE` / `SHAPE = args.shape` deleted from `main()`, everything
        was green and `--shape production` still exited 0 while reporting `"shape": "labelled"`,
        i.e. the labelled row published under a production request (#15808 review cycle 5, P2).

        A subprocess on purpose: `monkeypatch.setattr(run, "SHAPE", …)` in the arm above cannot
        see the CLI, so only the real entry point proves the flag arrives.
        """
        import json as _json

        proc = subprocess.run(
            [sys.executable, str(EVAL), "--mechanism", "none",
             "--shape", "production", "--json"],
            cwd=str(REPO), capture_output=True, text=True, timeout=300)
        assert proc.returncode == 0, proc.stderr[-2000:]
        report = _json.loads(proc.stdout)
        assert report["shape"] == "production", (
            "the flag must reach `batch_for`; a wiring regression measures the LABELLED batch "
            "while exiting 0 — which is a published number about a batch nobody asked for")
        # …and the DEFAULT is unchanged, so adding the flag did not silently re-point the gates
        # that read `run.py --json`.
        proc = subprocess.run(
            [sys.executable, str(EVAL), "--mechanism", "none", "--json"],
            cwd=str(REPO), capture_output=True, text=True, timeout=300)
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert _json.loads(proc.stdout)["shape"] == "labelled", (
            "the default shape must stay `labelled` — every published row and "
            "`tests/test_14924_nand_constraint.py`'s floor read it")
