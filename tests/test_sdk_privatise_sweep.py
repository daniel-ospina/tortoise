"""#13899 — the privatisation sweep's verifier must be able to say NO.

`tools/sdk_privatise.py` took 66 off-surface `TortoiseSDK` methods off the public surface
and rewrote every reference it could prove. Two review findings were about the VERIFIER,
not the sweep, and both are the fail-open shape a sweep cannot afford:

  * **F3 — the vacuous check.** `--check` derived the rename map from
    `git merge-base HEAD origin/main`. On this branch that resolves to a commit whose
    class still holds the 66 public names, so the map was populated and the check looked
    meaningful. The moment this branch MERGES, the merge-base is a commit whose class
    holds the 39 approved names, the map is `{}`, and `--check` prints
    `typed references still pointing at a public name: 0` and exits 0 — over any tree at
    all, swept or not. A verifier whose answer cannot vary is not a verifier.
  * **F2 — the file-wide typing.** `sdk_bound_names` built a PER-FILE set of SDK-typed
    names. `tortoise/hosted_api.py` binds `reg` from `_registry_sdk()` (a real
    `TortoiseSDK`) in one function and from `sdk._get_registry()` (a FalkorDB `Graph`) in
    ~78 others, so the file-wide set typed every `reg.` in the file and 80 graph-handle
    calls were rewritten `reg.query(` → `reg._query(` — the control plane now depends on
    a third-party PRIVATE method. That is exactly the "ordinary word another object also
    answers to" sabotage the tool's own docstring warns about, and the tool performed it.

Every test below asks a question the tool answered WRONGLY at the review head, so each is
a mutation the fix has to keep red. Nothing here runs the tree-wide walk: the pins are
read from the map and from the typing, and the two synthetic modules carry the shape.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_tool():
    """Load `tools/sdk_privatise.py` as a module (`tools/` is a namespace package here)."""
    spec = importlib.util.spec_from_file_location(
        "sdk_privatise_under_test", ROOT / "tools" / "sdk_privatise.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolves its module through sys.modules
    spec.loader.exec_module(module)
    return module


privatise = _load_tool()


def _module(tmp_path: Path, src: str) -> Path:
    path = tmp_path / "subject.py"
    path.write_text(src, encoding="utf-8")
    return path


def _base_is_readable(rev: str) -> bool:
    """Is `rev`'s `tortoise/sdk.py` readable in THIS clone?

    ⛔ The `test` job checks out at the default `fetch-depth: 1` (no `with:` block on
    `actions/checkout`, and no `unshallow` anywhere under `.github/`), so a historical
    `SWEEP_BASE` is ABSENT by construction there and `_sdk_source()` exits the session
    (`SystemExit`, not a skip) — which reds the very job that runs this file. The arm
    below therefore asks the question first and skips on ABSENCE, the same idiom the
    since-deleted `tests/test_7949_capstone_measure.py` used (`git show <sha>:…` → `pytest.skip`) and
    `tests/test_11739_quote_population_probe.py` (which names `fetch-depth: 1` for it).
    The real measurement is carried at depth 0 by the `surface-guard` job's
    `python3 tools/sdk_privatise.py --check` step, which resolves `SWEEP_BASE` through
    `git show` — so a shallow clone reports UNCHECKED here, never a pass.
    """
    try:
        shown = subprocess.run(
            ["git", "show", f"{rev}:tortoise/sdk.py"],
            cwd=ROOT, capture_output=True, text=True)
    except FileNotFoundError:  # no `git` on this host at all
        return False
    return shown.returncode == 0


# ── F3: the pin, and the refusal that makes it a verifier ───────────────────────


def test_the_pinned_base_still_derives_the_whole_batch():
    """The map is derived from `SWEEP_BASE`, so it cannot drift with `origin/main`.

    A grep-able count, not a vibe: 66 off-surface methods was the batch at the rev the sweep was
    applied, and it is what `tortoise/__all__.py` records ("off-surface 66 -> 0", "Those 66
    off-surface methods") and what the PR body quotes. It reads 66 again because #15860's
    reconciliation kept the FIRST-landed mechanism (both halves of the map read at `SWEEP_BASE`,
    #15886 / `35e7eddebf30`) and dropped the SECOND-landed half (a 67 re-pin written for a
    working-tree declaration read, #15869 / `aa31e7de365b`) — keeping both re-reds the vacuity
    guard `--check` enforces. See the pin's own comment.
    """
    if not _base_is_readable(privatise.SWEEP_BASE):
        pytest.skip(
            f"{privatise.SWEEP_BASE[:12]} is not carried by this clone — a `fetch-depth: 1` "
            "checkout lacks it by construction, so the map is UNCHECKED here, not empty. "
            "The depth-0 `surface-guard` step runs `tools/sdk_privatise.py --check`, which "
            "resolves the same pinned base; re-arm locally with "
            f"`git fetch origin {privatise.SWEEP_BASE}`.")
    entries = privatise.rename_map(rev=privatise.SWEEP_BASE)
    assert [e.name for e in entries], "the pinned base derived an EMPTY map — `--check` is vacuous"
    assert len(entries) == privatise.SWEEP_NAMES
    assert privatise.SWEEP_NAMES == 66, (
        "SWEEP_NAMES is the non-vacuity floor; changing it is a deliberate re-pin, not drift — "
        "66 is what a map whose two halves are BOTH read at SWEEP_BASE derives (#15860)")
    assert len({e.private for e in entries}) == len(entries), "two names share a private spelling"
    # #15860: `rename_map(rev=SWEEP_BASE)` must pair `SWEEP_BASE`'s sdk.py with
    # `SWEEP_BASE`'s `tortoise/__all__.py` — a later surface rename on `main`
    # (like #15842 replacing `mine_knowledge_from_session` with `ingest_knowledge`)
    # must never retroactively inject an approved historical method into the 66-entry
    # sweep map.
    assert "mine_knowledge_from_session" in privatise.approved_methods(rev=privatise.SWEEP_BASE)
    assert "mine_knowledge_from_session" not in {e.name for e in entries}


#: A three-line `TortoiseSDK` for the coupling arm below: valid for `ast`, no imports, no git.
_COUPLING_SDK_SRC = "class TortoiseSDK:\n    def update(self):\n        pass\n"


def test_the_map_derives_the_approved_set_at_the_SAME_revision_as_the_sdk(monkeypatch):
    """⛔ THE COUPLING (#15860): a base-derived map must not be half-baseline, half-working-tree.

    `rename_map(SWEEP_BASE)` asks what the sweep was applied WITH. It therefore reads the SDK
    `TortoiseSDK` source at the pinned base — and it must read the DECLARED approved set there
    too. Pairing the pinned source with the WORKING TREE's set makes the map's SIZE a function
    of unrelated merges: `#15842` renamed one approved name
    (`mine_knowledge_from_session` -> `ingest_knowledge`, row 16), the base's 66 became 67, and
    `--check` refused `VACUOUS CHECK` (exit 2) on `main` and on every open PR — while
    `SWEEP_NAMES == 66` was still the right number. A re-pin to 67 doubles the re-pin treadmill;
    the constant was correct and the derivation was not.

    Discrimination: the approved set is stubbed REVISION-SENSITIVELY — `update` is approved at
    the base and not in the working tree — so the map's CONTENT says which revision it was read
    at. Before the fix `off_surface_names` asked for the set with NO revision, took the
    working-tree answer, and reported `update` as off-surface at the base: RED. After it the
    base-derived map is empty, because the base approved the only public method it has.
    Hermetic on purpose (stubbed source, stubbed declaration): no git object, no network, no
    shallow-clone skip. ⛔ Asserts the MAP, never the spy's recorded argument: unapproved names
    are the output this guards, and a refactor that resolves the set once in `rename_map` and
    threads it down must not red a behavioural test.
    """
    monkeypatch.setattr(privatise, "_sdk_source", lambda rev=None: _COUPLING_SDK_SRC)
    monkeypatch.setattr(
        privatise, "approved_methods", lambda rev=None: {"update"} if rev else set()
    )
    assert privatise.rename_map(rev="deadbeefcafe") == [], (
        "the base approved `update`, so a base-derived map is EMPTY; a non-empty one read the "
        "approved set from the working tree — a cross-time difference")
    assert [e.name for e in privatise.rename_map()] == ["update"], (
        "the working tree approves nothing here, so `update` IS off-surface and the map must "
        "report it — otherwise this arm cannot tell the two revisions apart")
    assert privatise.off_surface_names(rev="deadbeefcafe") == [], (
        "`rev` ALONE must read both halves there: with `src` omitted the SDK source must come "
        "from the same revision, not from the working tree — otherwise the half-baseline answer "
        "this arm exists to forbid is still one argument away")


def test_a_COMPUTED_historical_all_is_refused_not_reported_as_a_sweep_verdict(monkeypatch):
    """⛔ THE MALFORMED-TREE ARM: a computed `__all__` at a historical rev is UNREADABLE, not red.

    `approved_methods(rev)` PARSES the declaration at that revision, so `ast.literal_eval` meets
    whatever the historical file happens to hold. A non-literal `__all__` (a call, a name, a
    comprehension) raises `ValueError` — and exit 1 is this check's FAILURE VERDICT, the same code
    the "typed references still point at a public name" arm returns. Letting the exception escape
    would report a tree that cannot be READ as a sweep that FOUND something, which is the worst
    confusion available to a gate whose other arms are cheap to satisfy: the operator sees a
    privatisation verdict and the truth is that nothing was ever measured.

    Hermetic: `_declaration_source` is the git seam and it is stubbed, so no object is read and no
    clone depth is required.

    ⛔ THE ASSERTION IS THE EXCEPTION TYPE, NOT THE SENTENCE (#15860, #15862 — merged into this
    branch). The wording belongs to whichever reader is in the tree, and this branch's copy of
    that reader is GONE: `main` landed a hardened one whose message is a different sentence. A
    test keyed on the sentence reds on every legitimate reword of a refusal nobody disputes, so
    it measures the documentation rather than the behaviour. What is load-bearing is that the
    CHECK's failure path is a `SystemExit` — its own CANNOT-ANSWER verdict — and never a bare
    `ValueError` escaping from `ast.literal_eval`, which would hand the required `surface-guard`
    step a traceback with no verdict framing at all. `_literal` owns the wording; this owns the
    contract.
    """
    monkeypatch.setattr(privatise, "_declaration_source", lambda rev: "__all__ = compute()\n")
    with pytest.raises(SystemExit):
        privatise.approved_methods("deadbeefcafe")


def test_reading_the_approved_set_does_not_shadow_the_package_star_import():
    """⛔ THE IMPORT-SHAPE ARM: the declaration is read BY PATH, never as `tortoise.__all__`.

    A dotted import sets the `__all__` ATTRIBUTE on the `tortoise` package, and from then on
    `from tortoise import *` raises `TypeError: 'module' object is not iterable` for the rest of
    the process. MEASURED, not asserted from memory: with the dotted import restored, the three
    files in this family in one pytest process give
    `test_loading_the_declaration_by_path_does_not_shadow_star_import` RED whenever THIS file is
    collected first (`1 failed, 48 passed`) and green when it is not — an order-dependent red
    that lives in the process's module state, so the arm belongs beside the reader that caused
    it. It is deliberately a SEPARATE arm, not a tail on the pinned-base arm above: that one
    SKIPS on a shallow checkout, and an assertion parked there would skip with it.
    """
    import tortoise

    assert "__all__" not in vars(tortoise), "the package already carries a shadowing attribute"
    approved = privatise.approved_methods()
    assert approved, "the reader returned nothing, so this proves nothing"
    assert "__all__" not in vars(tortoise), (
        "reading the declaration left `__all__` on the `tortoise` package — a dotted import is "
        "back, and `from tortoise import *` now raises TypeError for the rest of the process")


def test_the_static_declaration_reader_answers_what_exec_would_and_refuses_the_rest():
    """#15860: the historical-declaration reader must agree with the module it stands for.

    `approved_methods(rev=…)` reads a past `tortoise/__all__.py` WITHOUT executing it, so
    the one thing that can silently go wrong is that it answers a DIFFERENT surface than
    `exec` would. Measured against `exec` on each shape this asserts, rather than against a
    transcribed expectation — so the arm survives the declaration being legitimately edited.
    A declaration it cannot replay must be REFUSED with this tool's `SystemExit` shape, never
    answered with a stale binding and never left as a bare `ValueError` traceback: the caller
    is the required `surface-guard` step, which can only report what the tool tells it.
    """

    def _exec_names(src: str) -> set[str]:
        namespace: dict[str, object] = {}
        exec(compile(src, "<assert>", "exec"), namespace)
        return set(namespace["__all__"]) - {"Tortoise"}

    replayable = [
        '__all__ = ["a", "b"]',
        '__all__ = ["a", "b"]\n__all__ = ["c"]',  # last binding wins, exactly as exec does
        '__all__ = ["a"]\n__all__ += ["b"]',
        '__all__ = ["Tortoise", "a"]',  # the class entry point is never a method
        # an annotation alone binds no value, so `exec` keeps the LATER assignment —
        # refusing this was a false RED on the required `surface-guard` job
        '__all__: list[str]\n__all__ = ["a", "b"]',
        '__all__ = ["a"]\n__all__: list[str]',
    ]
    for src in replayable:
        assert privatise._declaration_names_from_source(src, origin="<assert>") == _exec_names(src), (
            f"the replay disagrees with exec on {src!r} — the reader would answer a surface the "
            "declaration does not hold"
        )

    unreadable = [
        # a computed value
        '_BASE = ["a"]\n__all__ = _BASE + ["b"]',
        # mutations: item assignment, remove, pop, insert, del, setitem, and the
        # method forms — including the COUNT-PRESERVING ones, which the
        # `SWEEP_NAMES == 66` floor is blind to, so a stale answer would be a
        # false PASS rather than a loud re-pin red.
        '__all__ = ["a"]\n__all__[0] = "z"',
        '__all__ = ["a", "b"]\n__all__[1] = "c"',
        '__all__ = ["a", "b"]\n__all__.remove("b")',
        '__all__ = ["a", "b"]\n__all__.pop()',
        '__all__ = ["a", "b"]\n__all__.insert(0, "c")',
        '__all__ = ["a", "b"]\ndel __all__[0]',
        '__all__ = ["a"]\n__all__.append("b")',
        '__all__ = ["a"]\n__all__.extend(["b"])',
        # ⛔ THE `+=` CONTAINER PAIRS `exec` REJECTS. A replay that only added the operand's
        # names answered here where executing raises, so the map would carry a surface the
        # declaration cannot produce — the false PASS this reader exists to prevent. Both are
        # count-preserving shapes, which the `SWEEP_NAMES == 66` floor cannot see.
        '__all__ = ("a",)\n__all__ += ["b"]',
        '__all__ = {"a"}\n__all__ += ["b"]',
        # a binding this reader never sees at top level
        '__all__ = ["a"]\nif True:\n    __all__ = ["a", "b"]',
        '__all__ = ["a"]\ntry:\n    __all__ += ["b"]\nexcept Exception:\n    pass',
        '__all__ = ["a"]\nfor _n in ["b"]:\n    __all__.append(_n)',
        '__all__ = ["a"]\ndef _f():\n    __all__.append("b")\n_f()',
        # a read
        '__all__ = ["a"]\n__all__ = __all__ + ["b"]',
        # bindings that produce NO `ast.Name` node at all — the round-2 allow-list matched
        # only Name references, so every one of these was silently answered from the stale
        # binding, count-preservingly
        '__all__ = ["a", "b"]\nfrom _surface import __all__',
        '__all__ = ["a", "b"]\nfrom _surface import x as __all__',
        '__all__ = ["a"]\ntry:\n    pass\nexcept Exception as __all__:\n    pass',
        '__all__ = ["a"]\ndef __all__():\n    pass',
        '__all__ = ["a"]\nclass __all__:\n    pass',
        # ⛔ NOT a stale-binding row: a star import is refused because WHICH names it binds is
        # undecidable here (only this file is parsed) — CPython binds the target's `__all__`
        # name only when the target exports `"__all__"`, so on a target that does not, the
        # replay's own answer is the correct one. The refusal is about indeterminacy.
        '__all__ = ["a"]\nfrom _surface import *',
        '__all__ = ["a"]\ndef _f():\n    global __all__\n    __all__ = ["a", "b"]',
        # the dynamic family: the exact string literal is refused wholesale
        '__all__ = ["a", "b"]\nglobals()["__all__"] = ["a", "c"]',
        '__all__ = ["a", "b"]\nsetattr(None, "__all__", ["a", "c"])',
        '__all__ = ["a", "b"]\nexec("__all__ = [\\"a\\", \\"c\\"]")',
        '__all__ = ["a", "b"]\neval("__all__")[1] = "c"',
        '__all__ = ["a", "b"]\ngetattr(None, "__all__")[1] = "c"',
        # the ONLY case where `getattr`'s membership in `_DYNAMIC_NAMES` is load-bearing: its
        # name argument is ASSEMBLED, so it is not an exact-string Constant and no other arm
        # catches it. Without this row, deleting `getattr` from `_DYNAMIC_NAMES` leaves the
        # whole suite green (#15860 round-6 review).
        '__all__ = ["a", "b"]\ngetattr(None, "__al" + "l__").append("z")',
        # one hop of aliasing around the dynamic family — an `ast.alias` or a Name is the same
        # escape as the direct callee, and each was measured answering a stale set that is
        # count-preserving against the right one
        '__all__ = ["a", "b"]\n_e = exec',
        '__all__ = ["a", "b"]\nfrom builtins import exec as _e',
        '__all__ = ["a", "b"]\nimport builtins\n_f = builtins.exec',
        # the family reached through a plainly-spelled SUBSCRIPT key — decidable, and it was
        # measured answering a stale, count-preserving set; only a runtime-COMPUTED key
        # (`["e" + "xec"]`) is the residual no static reader can close
        '__all__ = ["a"]\nimport builtins\n_e = builtins.__dict__["exec"]',
        '__all__ = ["a"]\n_e = __builtins__["exec"]',
        # ⛔ THESE TWO ARMS ARE LOAD-BEARING and had NO row before this one: delete either and the
        # shape below is ACCEPTED (answering the stale `['a']`) while the whole suite stays green.
        # Found by mutation attribution, not by a failing test.
        #
        # Do NOT read this as "the walk is now fully pinned". It is NOT: measured at the same
        # head, the `MatchAs` / `MatchStar` / `MatchMapping` / `arg` / `keyword` arms also have
        # no row (low value — each needs a shape a declaration would never contain), and
        # `ast.Attribute` had none until the third row below, which is the one that mattered:
        # `sys.modules[__name__].__all__ = […]` is the direct sibling of the `__setattr__`
        # spelling and was silently answered from a stale binding. Remaining ungraded arms:
        # #15881.
        '__all__ = ["a"]\n_d = {}\n_d["__all__"] = ["z"]',
        '__all__ = ["a"]\nimport sys\nsys.modules[__name__].__setattr__("__all__", ["z"])',
        '__all__ = ["a"]\nimport sys\nsys.modules[__name__].__all__ = ["z"]',
        # a chained assignment leaves a SECOND handle on the same list, which this reader
        # cannot follow: `_alias[0] = "z"` gives exec `{"z"}` where the replay answers `{"a"}`
        '__all__ = _alias = ["a"]',
    ]
    for src in unreadable:
        with pytest.raises(SystemExit) as excinfo:
            privatise._declaration_names_from_source(src, origin="<assert>")
        message = str(excinfo.value)
        assert "__all__" in message and "<assert>" in message, excinfo.value

    # ⛔ THE ONE ARM THAT MATTERS FOR THE REAL FILE: every case above is synthetic, so
    # nothing yet proves the static reader stands in for `exec` on the declaration it was
    # written for. It is not a transcription — the two readers must agree on the LIVE
    # declaration whatever it says, which is exactly the property `approved_methods(rev=…)`
    # silently depends on. Needs no `git`, so unlike the pinned-base arm it cannot skip.
    assert privatise._declaration_names_from_source(
        privatise.DECLARATION.read_text(encoding="utf-8"), origin="live"
    ) == privatise.approved_methods(), (
        "the static reader disagrees with `exec` on the real tortoise/__all__.py — "
        "`approved_methods(rev=…)` would answer a surface the declaration does not hold")


def test_the_refusal_names_what_the_offending_line_actually_holds():
    """⛔ THE DIAGNOSTIC IS THE PRODUCT on the required `surface-guard` step: it is all the
    operator gets, and a wrong noun sends them to the wrong line.

    One noun ("a binding") was reported for every arm, which is false for the shapes this
    reader exists to refuse: a star import binds nothing this file can name, the dynamic family
    is refused at a CALLEE or a READ, and a bare `__all__` STRING is not a binding either.
    MEASURED before the fix: `exec("x")` and `print(exec)` each reported "line 2 holds a
    binding". The assertions are on the noun, not on the wording around it (#15860 review).
    """
    for src, expected in (
        ('__all__ = ["a"]\nfrom _surface import *', "a star import"),
        ('__all__ = ["a"]\nfrom _surface import __all__', "an import alias"),
        ('__all__ = ["a"]\nprint(exec)', "a call to or read of the dynamic builtin `exec`"),
        # ⛔ THE TWO ARM-KIND ROWS: the walk refuses these through an `ast.Attribute` and an
        # `ast.Constant`, so a noun derived from the NODE TYPE alone named `__all__` on a line that
        # contains only `exec` — the wrong token in the wrong place, which is the whole defect
        # this arm exists to prevent (#15860 review).
        ('__all__ = ["a"]\n_f = builtins.exec', "a reference to the dynamic builtin `exec`"),
        (
            '__all__ = ["a"]\n_e = builtins.__dict__["exec"]',
            "the string literal `exec` naming a dynamic builtin",
        ),
        ('__all__ = ["a"]\n_y = m.__all__', "an attribute read of `__all__`"),
        ('__all__ = ["a"]\nf(__all__=1)', "a keyword argument named `__all__`"),
    ):
        with pytest.raises(SystemExit) as excinfo:
            privatise._declaration_names_from_source(src, origin="<noun>")
        message = str(excinfo.value)
        assert expected in message, (src, message)
        assert "holds a binding" not in message, (
            "the one-noun message is back: these lines do not bind `__all__`", src, message)


def test_check_refuses_a_base_whose_map_is_empty(monkeypatch, capsys):
    """⛔ THE F3 REGRESSION ARM: an empty map is a RED (exit 2), never a passing zero.

    `HEAD` is the swept tree, so `off_surface_names` there is empty — the exact state
    `--check` used to read as "0 references left" after this branch merges. Before the fix
    this returned 0 (after a two-minute tree walk); the assertion is on the exit code, so
    it stays honest either way.
    """
    monkeypatch.setattr(
        sys, "argv", ["sdk_privatise.py", "--check", "--base", "HEAD"]
    )
    assert privatise.rename_map(rev="HEAD") == [], (
        "premise: the swept class holds no off-surface name, so a HEAD-derived map is empty")
    assert privatise.main() == 2, "an empty rename map must refuse, not report a vacuous 0"
    assert "VACUOUS CHECK" in capsys.readouterr().err


def test_the_residue_pin_is_a_reading_of_the_whole_set():
    """F6: the residue is still pinned as `(rows, digest)`, a READING of the whole SET.

    ⛔ The COUNT is the gate (the ratchet) and a shape change is REPORTED, not graded — gating on
    the digest would rebuild the re-pin treadmill, since renaming an innocent receiver moves it
    without adding a call. What this arm still grades is that the reading exists and that the
    digest is a function of the SET, so `shape_notes` can name what appeared or vanished: two
    different shapes with the same number of rows are the case a count cannot see.
    """
    rows, digest = privatise.SWEEP_RESIDUE
    assert rows > 0, "an unpinned (0, …) residue means the drift arm is a no-op"
    assert re.fullmatch(r"[0-9a-f]{16}", digest), digest
    assert privatise.residue_digest(Counter({"x.query": 1})) != privatise.residue_digest(
        Counter({"x.update": 1})
    ), "the digest must distinguish shapes, or the pin only counts"
    assert privatise.residue_digest(Counter({"x.query": 2})) != privatise.residue_digest(
        Counter({"x.query": 1})
    ), "the digest must carry the counts, or a new site is invisible"


# ── F2: typing is per SCOPE; ambiguity is not rewritten ─────────────────────────


def test_a_typed_receiver_reference_is_still_detected(tmp_path):
    """Non-vacuity of the detection arm itself: the sweep must SEE a proved reference."""
    src = (
        "def make():\n"
        "    sdk = TortoiseSDK()\n"
        "    return sdk.create_point('statement', 'a claim')\n"
    )
    edits = privatise.edits_for(_module(tmp_path, src), {"create_point": "_create_point"})
    assert [repl for *_span, repl in edits.attrs] == ["._create_point"]
    assert not edits.residue


def test_the_typing_follows_the_scope_not_the_file(tmp_path):
    """⛔ THE F2 REGRESSION ARM: `reg` is an SDK in one function and a graph handle in the next.

    This is `tortoise/hosted_api.py` in miniature, and it is the shape that produced
    `reg._query(` at 80 sites. A per-FILE typing rewrites BOTH calls; the fix rewrites only
    the one whose own function binds `reg` from an SDK, and reports the other as residue.
    """
    src = (
        "def registry_handle():\n"
        "    reg = _registry_sdk()\n"
        "    return reg.query('k')\n"
        "\n"
        "def graph_handle():\n"
        "    reg = sdk._get_registry()\n"
        "    return reg.query('MATCH (n) RETURN n')\n"
    )
    edits = privatise.edits_for(_module(tmp_path, src), {"query": "_query"})
    rewritten = [line for line, *_rest in edits.attrs]
    assert rewritten == [3], (
        "only the function that binds `reg` from an SDK may be rewritten; a file-wide "
        f"typing rewrote {rewritten} and that is F2")
    assert edits.residue["reg.query"] == 1, (
        "the untyped graph-handle call must be RESIDUE (reported, never guessed at)")


def test_a_name_bound_both_ways_in_one_scope_is_not_rewritten(tmp_path):
    """Ambiguity inside ONE scope resolves to "do not touch it", not to the first match."""
    src = (
        "def handle(flag):\n"
        "    reg = _registry_sdk()\n"
        "    if flag:\n"
        "        reg = sdk._get_registry()\n"
        "    return reg.query('MATCH (n) RETURN n')\n"
    )
    edits = privatise.edits_for(_module(tmp_path, src), {"query": "_query"})
    assert edits.attrs == [], "a name bound from an SDK AND a graph handle is ambiguous"
    assert edits.residue["reg.query"] == 1




def test_a_tool_only_diff_selects_this_suite(tmp_path):
    """A diff to `tools/sdk_privatise.py` ALONE must select the arms that grade its pin.

    ⛔ WITHOUT THIS THE PIN'S OWN GUARDS SLEEP ON THE ONLY DIFF THAT CAN BREAK THEM. `tools/`
    is a flat `NON_PYTHON_PREFIXES` entry in `tools/ci_selection.py`, and this tool has no
    `SOURCE_PATTERNS` bridge, so the changed-file filter answers `surfaces: []` — and a PR that
    edits ONLY `SWEEP_RESIDUE` or its `#:` record then runs none of this suite's arms. Measured
    before the `CORE_ALSO` row: `--changed-files tools/sdk_privatise.py` → `surfaces: []`,
    `full: false`, and the tier-1 smoke set selected, THIS FILE ABSENT. (That selected set is
    `manifest["tier1"] - slow - uri_requiring - on_demand` — the subtraction chain the docs-only
    return at `tools/ci_selection.py`'s `if not changed:` applies; its size today equals
    `len(manifest["tier1"])` but is NOT that population; it moves with every registration and is
    deliberately not typed — the arm's own failure message prints `len(files)`, the size of the
    list the selector returned.) `--check` (the required `surface-guard`
    step) is not a substitute: it grades the `(rows, digest)` pair against the tree and the
    count of typed references that survive, never this suite's arms.

    ⛔ WHAT THAT LEAVES UNGRADED — the loose version of this paragraph is
    false: the pin's SHAPE (rows > 0, and a digest separating SHAPES and COUNTS), the
    vacuous-map REFUSAL (an empty map must exit 2 with its own diagnosis — without it a map
    that silently derived nothing still exits 1, but reported as `the residue SET moved off
    its pin`, which sends the reader to the pin instead of to the map), the
    import-shape arm
    `test_reading_the_approved_set_does_not_shadow_the_package_star_import`, the
    scope-local typing arms and the refspec arms — the WHOLE suite is unselected, so the
    list is illustrative rather than exhaustive. ⛔ `--check` covers only PART of the floor:
    it compares the DERIVED map's size against `SWEEP_NAMES` (`VACUOUS CHECK`, exit 2, on every
    PR), so a re-pin that moved `SWEEP_BASE` and `SWEEP_NAMES` together (66 -> 60) stays green
    there. The literal `SWEEP_NAMES == 66` assertion, and the map/private-spelling assertions of
    `test_the_pinned_base_still_derives_the_whole_batch`, are NOT recovered by this row — that
    arm is `_base_is_readable`-gated on `SWEEP_BASE`, so it SKIPS on the `fetch-depth: 1`
    `test` job the row selects, and those assertions run only at depth 0.
    ⛔ THE COST OF THE GAP IS THE GRADED PROSE ITSELF: `_residue_block()`'s own walk is asserted
    against the figure its docstring publishes, so a re-cut that grows or shrinks the `#:` run
    reds that arm — and nothing else does. Without this row the first diff to notice a stale
    figure is whichever `core`-selecting PR comes next, on rows its author never wrote. The
    claim is written against the suite AS IT IS — the block and its extent arm are present
    today — rather than against any episode of them being cut and restored, because naming the
    wrong commits for such an episode is the ungraded-prose defect this row exists to catch.

    The `CORE_ALSO` row is what fixes it, and both of its failure directions are graded here:
    the row is removed (surfaces collapse), and the row is made DECORATIVE by adding this file
    to `tier1`. ⛔ THE MECHANISM IS A UNION, NOT A SKIP: `tier1` is unioned into EVERY PR
    selection (`files = set(tier1)` in `select()`), and THIS SUITE then survives the later
    subtractions — `slow`, `carve`, `uri_requiring_files`, `on_demand_files` — because none of
    them contains it, so a tier-1 membership selects this suite unconditionally. ⛔ NOT
    "`tier1` is never subtracted": `carve` does remove tier-1 members (`test_config.py`,
    `test_guard.py`, `test_reaper_orphan.py` are in both), which is irrelevant here only
    because this file is in neither set. The scoping is the claim; the universal is not. ⛔ AND WHAT THAT COSTS IS THE
    SUITE-SELECTION ASSERT ONLY: with the row
    deleted the `core`-surface assert still reds, so the row's removal is still caught; what a
    tier-1 join takes away is this arm's discrimination on the selection side — the suite assert
    would pass over a row that no longer selects anything. Measured: with this file injected
    into `tier1` the selection is unchanged (`surfaces ['core']`, suite selected) and the suite
    is STILL selected after the `CORE_ALSO` row is also removed, while `surfaces` collapses to
    `[]`.

    Runs the selector's own CLI rather than re-deriving its rules, so it grades the wiring the
    CI job actually uses, and it is object-free (no `fetch-depth` dependence).
    """
    import json
    import subprocess as _sp
    import sys as _sys

    sel = ROOT / "tools" / "ci_selection.py"
    # ⛔ THE SELECTOR WRITES AN AUDIT ARTIFACT ON EVERY RUN, and without this redirect it
    # lands in the CHECKOUT (`<repo>/.ci-selection/selection.json`, `tools/ci_selection.py`
    # `main()` — the env var is the only override). Point it at `tmp_path`, the way the
    # sibling CLI suites do (`tests/test_run_affected.py::_run`), and assert on the landing
    # site: with the redirect gone the file goes to the repo instead, so the assert — not
    # the comment — is what keeps the redirection honest.
    artifact = tmp_path / ".ci-selection"
    done = _sp.run([_sys.executable, str(sel), "--changed-files", "tools/sdk_privatise.py"],
                   cwd=ROOT, capture_output=True, text=True,
                   env={**os.environ, "CI_SELECTION_ARTIFACT_DIR": str(artifact)})
    assert done.returncode == 0, f"the selector failed on a one-file diff: {done.stderr[-800:]}"
    assert (artifact / "selection.json").is_file(), (
        "the selector's audit artifact is not in CI_SELECTION_ARTIFACT_DIR — the override was "
        "dropped or shadowed, so this arm writes `.ci-selection/selection.json` into the "
        f"checkout on every run (expected {artifact / 'selection.json'})")
    got = json.loads(done.stdout)
    surfaces = got.get("surfaces") or []
    files = got.get("test_files") or []

    assert "core" in surfaces, (
        "a diff to tools/sdk_privatise.py selects no `core` surface — the `CORE_ALSO` row in "
        f"tools/ci_selection.py is gone or shadowed; measured surfaces={surfaces}, full={got.get('full')}")
    assert not got.get("full"), (
        "the diff escalated to the FULL matrix — that costs the whole suite for a one-file change")
    assert "test_sdk_privatise_sweep.py" in files, (
        "a diff to tools/sdk_privatise.py no longer selects its own pins: "
        f"{len(files)} test files, this one absent — the selection gap #14062 describes")

    # ⛔ NON-VACUITY, FROM THE OTHER SIDE: `tier1` is unioned into EVERY PR selection, so if
    # this file joined `tier1` it would be selected unconditionally and the SUITE-SELECTION
    # assert above would pass with the `CORE_ALSO` row deleted. The `core`-surface assert would
    # still red, so this is not a lost removal check — it is a lost selection check.
    _assert_not_tier1(_load_manifest_for_test())


def _load_manifest_for_test():
    """The real manifest, through the selector's own loader — never a re-typed copy."""
    import importlib.util as _iu
    import sys as _sys

    path = ROOT / "tools" / "ci_selection.py"
    spec = _iu.spec_from_file_location("_ci_selection_for_tier1_guard", path)
    assert spec is not None and spec.loader is not None
    mod = _iu.module_from_spec(spec)
    _sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.load_manifest()


def _assert_not_tier1(manifest):
    """The `CORE_ALSO` row must remain what selects this suite, and the guard must not lose its
    subject."""
    assert "tier1" in manifest, (
        "not a defect of this file: the manifest no longer carries 'tier1', so this non-vacuity "
        "guard has lost its subject and would pass for the wrong reason")
    tier1 = manifest["tier1"] or []
    # `tier1:` holds bare FILENAMES, not `tests/`-prefixed paths — asserting the prefixed form
    # would test nothing at all.
    assert "test_sdk_privatise_sweep.py" not in tier1, (
        "this file joined 'tier1' — `tier1` is UNIONED into every PR selection, so this suite "
        "is now selected unconditionally and the suite-selection assert above no longer tests "
        "the `CORE_ALSO` row: it would pass with the row deleted. The row is no longer what "
        "selects it, so this pin must be RE-DERIVED rather than assumed still load-bearing")



def _git_repo(path: Path) -> Path:
    """A throwaway repo the baseline reconstruction can be measured against."""
    path.mkdir(parents=True, exist_ok=True)
    # ⛔ `init` only: an empty `commit` exits non-zero (`nothing to commit`), so the fixture
    # leaves the first commit to the caller that has actually written the base tree.
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    return path


def _commit_all(path: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "-m", message],
        cwd=path, check=True, capture_output=True, text=True)



def _stub_walk(monkeypatch, root, files, names=()):
    """Point `--check` at a fixture tree: a ROOT, the files to walk, and a rename map.

    ⛔ THIS IS THE WIRING THE RATCHET LIVES IN, and for three cycles nothing graded it: the arms
    above grade `ratchet_verdict` and `baseline_rows` as functions, so `main()` could always take
    the degraded pin path (or never refuse a named baseline) with every arm green.
    """
    monkeypatch.setattr(privatise, "ROOT", root)
    monkeypatch.setattr(privatise, "py_files", lambda: list(files))
    entries = [privatise.Entry(name, private, False) for name, private in names]
    monkeypatch.setattr(privatise, "rename_map", lambda rev=None: list(entries))
    monkeypatch.setattr(privatise, "SWEEP_NAMES", len(entries))


def test_check_refuses_a_named_baseline_that_does_not_resolve(tmp_path, monkeypatch, capsys):
    """A baseline the caller NAMED and the tool cannot resolve is a REFUSAL, not the pin."""
    _stub_walk(monkeypatch, tmp_path, [], names=(("update", "_update"),))
    monkeypatch.setattr(sys, "argv", ["sdk_privatise.py", "--check", "--baseline", "no-such-rev"])
    assert privatise.main() == 2, "an unresolvable NAMED baseline must refuse (exit 2)"
    assert "CANNOT ANSWER" in capsys.readouterr().err



def test_check_refuses_a_file_it_cannot_parse(tmp_path, monkeypatch, capsys):
    """⛔ A file that stops parsing is ONE `<<syntax-error>>` row instead of its real many, so it
    LOWERS the count and would mask growth elsewhere. That is a refusal, never a pass."""
    # ⛔ It must MENTION a swept name: `edits_for` short-circuits (soundly) on a file holding none
    # of them, so a broken file that never mentions one is not even parsed.
    (tmp_path / "broken.py").write_text(
        "def broken(:\n    reg.update(1)\n", encoding="utf-8")
    _stub_walk(monkeypatch, tmp_path, [tmp_path / "broken.py"], names=(("update", "_update"),))
    monkeypatch.setattr(sys, "argv", ["sdk_privatise.py", "--check"])
    assert privatise.main() == 1, "an unparseable file must red, not silently reduce the count"
    err = capsys.readouterr().err
    assert "CANNOT ANSWER" in err and "broken.py" in err, err



def test_the_sdk_class_body_is_read_from_the_same_bytes_as_the_blob(tmp_path, monkeypatch):
    """`class_body(src)`, not `class_body()`: the body is enumerated from the BLOB too.

    The no-argument form re-reads `SDK_SRC` from DISK, so for the SDK file's own baseline blob the
    bodies came from the working tree while the spans came from the blob — the same two-sources
    defect `_def_name_span(..., lines)` closes for the stand-in arm, on the branch that enumerates
    the SDK's own class. Residue-neutral today (every `def` this file carries is already private),
    wrong by construction, and it is exactly the read that makes `edits_for`'s `src=` contract
    unkeepable the moment a public `def` returns.

    ⛔ The arm `e4c5c62` wrote for its own fix; the fix is carried in `e68f4487163`, so its arm is
    carried too rather than re-invented.
    """
    repo = _git_repo(tmp_path / "r")
    sdk = repo / "sdk.py"
    blob = "class TortoiseSDK:\n    def update(self, x):\n        return x\n"
    sdk.write_text(blob, encoding="utf-8")
    _commit_all(repo, "base")
    monkeypatch.setattr(privatise, "ROOT", repo)
    monkeypatch.setattr(privatise, "SDK_SRC", sdk)
    rmap = {"update": "_update"}
    # the WORKING TREE no longer holds that `def` at all; the blob does.
    sdk.write_text(
        "class TortoiseSDK:\n    def renamed(self, x):\n        return x\n", encoding="utf-8")

    e = privatise.edits_for(sdk, rmap, src=blob)
    assert [d[3] for d in e.defs] == ["_update"], (
        "the blob's `def update` must be an EDIT, enumerated from the bytes it was parsed from — "
        f"reading the body off disk found the working tree's `renamed` instead: {e.defs}")


def test_a_zero_file_walk_is_refused_not_passed(tmp_path, monkeypatch, capsys):
    """⛔ A FAILED `git ls-files` MEASURES NOTHING, and a ratchet passes any shrink.

    Under the equality pin an empty walk was RED by construction (`(0, digest) != pin`). A ratchet
    passes `0 now vs 0 on the baseline`, so the measurement itself has to be refused — and
    `py_files()` must fail loudly on a git error rather than returning `[]`.
    """
    _stub_walk(monkeypatch, tmp_path, [], names=(("update", "_update"),))
    monkeypatch.setattr(privatise, "baseline_rev", lambda explicit=None: ("deadbeefcafe", "fixture"))
    monkeypatch.setattr(
        privatise, "baseline_rows", lambda rev, rmap, measured, sites=None: (Counter(), {}, {}))
    monkeypatch.setattr(sys, "argv", ["sdk_privatise.py", "--check"])
    assert privatise.main() == 1, "a zero-file walk must red, never grade `0 vs 0` as a pass"
    assert "measured no Python files" in capsys.readouterr().err


def test_an_empty_baseline_string_is_a_refusal_not_an_absent_flag(tmp_path, monkeypatch, capsys):
    """`--baseline "$REV"` with `REV` unset expands to an EMPTY string, which must still refuse.

    Truthiness (`if explicit:`) cannot tell that from "the flag was not given", so the run would
    answer about the merge base instead — at exit 0.
    """
    rev, why = privatise.baseline_rev("")
    assert rev is None, f"an empty --baseline must not resolve to a tree: {(rev, why)}"
    assert "does not name a commit" in why, why

    (tmp_path / "growth.py").write_text(
        "def probe(reg):\n    reg.update({'a': 1})\n", encoding="utf-8")
    _stub_walk(monkeypatch, tmp_path, [tmp_path / "growth.py"], names=(("update", "_update"),))
    monkeypatch.setattr(sys, "argv", ["sdk_privatise.py", "--check", "--baseline", ""])
    assert privatise.main() == 2, "an EMPTY named baseline must refuse with exit 2"
    assert "CANNOT ANSWER" in capsys.readouterr().err


def test_py_files_refuses_a_failed_ls_files(tmp_path, monkeypatch):
    """The OTHER half of cycle 5's fix: a FAILED `git ls-files` must raise, not return `[]`.

    ⛔ `walked == 0` cannot see a PARTIAL failure: if the tracked walk succeeds and the untracked
    one alone fails, `walked > 0`, the refusal never fires, and every un-added `.py` file silently
    leaves `now` — exactly the state a lane is in when it runs `--check` before committing. The
    `check=True` on both reads is what turns that into an error; this arm executes the REAL
    `py_files()` (the zero-walk arm next door stubs it out) against a directory that is not a repo.
    """
    monkeypatch.setattr(privatise, "ROOT", tmp_path)  # not a git repo: `ls-files` exits 128
    with pytest.raises(subprocess.CalledProcessError):
        privatise.py_files()


def test_py_files_asks_both_git_reads_to_fail_loudly(monkeypatch):
    """Graded on the CALL, because the partial-failure shape is one boolean away from silent.

    A stub that raises proves nothing about `check=True` (it would propagate either way), so the
    kwargs are asserted directly: BOTH `git ls-files` invocations must carry `check=True`.
    """
    seen = []

    def fake(args, **kwargs):
        seen.append((list(args), kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    assert privatise.py_files() == [], "the fixture lists nothing, so nothing is measured"
    assert len(seen) == 2, f"py_files must run exactly two git reads: {seen}"
    assert all(kwargs.get("check") is True for _args, kwargs in seen), (
        f"every git read must be check=True, or a failed one measures nothing: {seen}")



def test_a_forward_rename_is_not_a_privatisation(tmp_path, monkeypatch):
    """⛔ The approved side must be read from the SAME TREE as the class (#15886).

    The map is `public methods at SWEEP_BASE` minus `approved names`, and the second side used
    to come from the WORKING TREE. A surface RENAME then reads as a new off-surface method: PR
    #15842 renamed the approved row `mine_knowledge_from_session` -> `ingest_knowledge`, so the
    OLD spelling — still public at the pinned base, gone from today's approval list — entered
    the map as a 67th name, and `--check`'s non-vacuity guard failed EVERY invocation (on
    `main` as much as on a PR) with exit 2. The sweep would then have rewritten surviving
    references to a private spelling that no tree ever defined.

    Both halves are driven here: the same-tree derivation (the fix) and the mixed-tree
    derivation the same seam produces without it, so a revert reds this arm rather than
    silently reintroducing the phantom name.
    """
    wrong_decl = tmp_path / "__all__.py"
    wrong_decl.write_text('__all__ = ("Tortoise", "keep", "new_name")\n', encoding="utf-8")
    monkeypatch.setattr(privatise, "DECLARATION", wrong_decl)
    base_sdk = (
        "class TortoiseSDK:\n"
        "    def keep(self):\n        pass\n"
        "    def old_name(self):\n        pass\n"
    )
    monkeypatch.setattr(privatise, "_sdk_source", lambda rev=None: base_sdk)
    monkeypatch.setattr(
        privatise, "_declaration_source",
        lambda rev: '__all__ = ("Tortoise", "keep", "old_name")\n')

    assert [e.name for e in privatise.rename_map(rev="BASE")] == [], (
        "the base's own approval list names `old_name`, so nothing was privatised there — a "
        "map entry here is the phantom name that reds every `--check`")
    assert "old_name" in privatise.off_surface_names(rev=None), (
        "this is the pre-fix shape: the base CLASS against today's approval list invents "
        "`old_name` as off-surface. If this stops holding, this arm can no longer tell the "
        "two derivations apart")
    # ⛔ THE MIXED DERIVATION IS NOT SPELLABLE AS ARGUMENTS ANY MORE, and that is the fix: the
    # signature takes `rev` alone, so `off_surface_names(src=<base>, rev=None)` — the call this
    # arm used to make — is a TypeError rather than a silent two-era comparison. The shape remains
    # REACHABLE only through the working-tree path (`rev=None`), which is what the assert above
    # drives: the patched `_sdk_source` is the base class while `approved_methods()` executes the
    # patched `DECLARATION`, exactly the two-era input that produced row 67 on `main` (#15886).


def test_check_fails_on_typed_sdk_call_and_passes_on_untyped_non_sdk_calls(
    tmp_path, monkeypatch, capsys
):
    """`--check` gates typed TortoiseSDK calls to privatised names, not dict.update/graph.query."""
    benign = tmp_path / "benign.py"
    benign.write_text(
        "def probe(d, proj):\n"
        "    d.update({'a': 1})\n"
        "    return proj.g.query('MATCH (n) RETURN n')\n",
        encoding="utf-8",
    )
    _stub_walk(
        monkeypatch, tmp_path, [benign],
        names=(("update", "_update"), ("query", "_query")),
    )
    monkeypatch.setattr(sys, "argv", ["sdk_privatise.py", "--check"])
    assert privatise.main() == 0, "ordinary non-SDK receivers must not fail --check"
    out = capsys.readouterr().out
    assert "typed references still pointing at a public name: 0" in out
    assert "informational" in out

    bad = tmp_path / "bad.py"
    bad.write_text(
        "def oops():\n"
        "    sdk = TortoiseSDK()\n"
        "    return sdk.update({'a': 1})\n",
        encoding="utf-8",
    )
    _stub_walk(
        monkeypatch, tmp_path, [benign, bad],
        names=(("update", "_update"), ("query", "_query")),
    )
    monkeypatch.setattr(sys, "argv", ["sdk_privatise.py", "--check"])
    assert privatise.main() == 1, "typed TortoiseSDK call to a privatised name must fail --check"
    out_bad = capsys.readouterr().out
    assert "typed references still pointing at a public name: 1" in out_bad
