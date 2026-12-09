"""The gate `evals/mcp-selection/README.md` promises, for the two properties that can rot.

`evals/mcp-selection/run.py` is a measurement instrument: it labels tool-selection cases and
scores which door an agent reaches for. Two things about it can silently stop being true, and
both are the failures an instrument must not have:

1. **The self-checks can stop running.** They assert that every live door is labelled, that
   every item has >=2 wordings, that the distractor set is fixed, and that the scorer CAN
   report a miss. A figure nothing runs is a measurement wearing the language of a gate
   (`tests/test_14924_nand_constraint.py::TestTheDeterministicEvalIsAGateNotAMeasurementInProse`).

2. **A failed model call can be printed as 0% accuracy.** The graded transport shells out to a
   model; before this gate, a `pi` that exited non-zero produced a full table of misses and
   exit 0 — indistinguishable from a real graded run that scored nothing.

Deliberately a handful of tests, nearly all driving the CLI as a user does, so the assertions
are about outputs and behaviours rather than about the scorer's internals. The one exception
(`test_the_two_grades_that_decide_a_number_are_the_ones_the_docs_claim`) drives two functions
directly for GRAIN, not reachability: the CLI exposes both inputs (`--batch`, and a fake that
writes the reply's `args`), but it reports `arg_hits` SUMMED over every trial, so one
synthetic case's credit cannot be isolated there — and `check(batch)` is driven both ways
(below, and through `--batch`) so the call site is covered too. The scripted run is the cheap
one (`--transport pi` costs money and is never invoked here).
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN = REPO / "evals" / "mcp-selection" / "run.py"
CASES = REPO / "evals" / "mcp-selection" / "cases.py"


def _cases():
    """The table itself, so a denominator can be DERIVED rather than re-typed.

    `evals/` is a directory, not a package (the same loader the mcp-surface eval uses),
    and `cases.py` is pure data — importing it costs nothing and touches no network.
    """
    spec = importlib.util.spec_from_file_location("mcp_selection_cases", CASES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module



def _module():
    """`run.py` as a module, for the two figures that are pure functions of its inputs.

    The CLI is still driven for every behaviour a user sees; these two are the ones a fake
    transport cannot reach without also faking the convention it is meant to test.
    """
    spec = importlib.util.spec_from_file_location("mcp_selection_run", RUN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wordings(band) -> int:
    """Trial count per band, with `arguable` items excluded — `run.py::trials`' own rule."""
    return sum(len(c["queries"]) for c in band if not c.get("arguable"))


def _has_condition_row(stdout: str) -> bool:
    """Did a SCORED condition row get printed? Structural on purpose.

    ⛔ A literal denominator (`"/24" not in stdout`) is vacuous the moment the easy band grows
    to 25 wordings — the documented way to extend this table — because a regressed row would
    read `long 0/25` and the guard would pass green with the scored table back.
    """
    return any(ln.startswith(("long ", "long+", "short ", "short+"))
               for ln in stdout.splitlines())


def _run(*args: str, path_prefix: Path | None = None) -> subprocess.CompletedProcess:
    import os

    env = dict(os.environ)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run([sys.executable, str(RUN), *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=600)


def test_the_self_checks_run_and_pass():
    """The properties the README says are gated: live coverage, wording count, fixed
    distractors, and a scorer that can report a miss."""
    proc = _run("--check")
    assert proc.returncode == 0, f"self-checks failed:\n{proc.stdout}\n{proc.stderr}"
    assert "self-checks OK" in proc.stdout


def test_the_table_builds_all_four_conditions():
    """The scripted transport is the mode CI can always afford; if it cannot build the table,
    nothing downstream means anything."""
    proc = _run()
    assert proc.returncode == 0, f"the scripted run failed:\n{proc.stdout}\n{proc.stderr}"
    long_row = next(ln for ln in proc.stdout.splitlines() if ln.startswith("long "))
    # The denominators are DERIVED: adding an item is the documented way to extend the
    # table, and a literal `/24` would red on an improvement and be repaired by editing
    # the constant — the treadmill the repo's test rule names.
    cases = _cases()
    assert f"/{_wordings(cases.EASY)}" in long_row, long_row
    assert f"/{_wordings(cases.CONFUSABLE)}" in long_row, long_row
    # Both variants and both distractor conditions must appear, or a comparison is missing.
    for condition in ("long", "long+distractors", "short", "short+distractors"):
        assert any(ln.startswith(condition) for ln in proc.stdout.splitlines()), condition
    # The scripted number must never be presented as a selection accuracy.
    assert "NOT a selection accuracy" in proc.stdout


def test_a_dead_or_misaligned_transport_is_not_reported_as_a_score(tmp_path):
    """A transport that answers nothing must not render as 0% accuracy at exit 0.

    Two shapes, both plausible: the model call FAILS (non-zero exit), and the model answers
    with 0-based indices so every answer falls outside the 1-based batch range. Neither may
    produce a table a reader could quote.
    """
    failing = tmp_path / "pi"
    failing.write_text("#!/bin/sh\necho 'provider auth failed' >&2\nexit 1\n")
    failing.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=tmp_path)
    assert proc.returncode != 0, f"a dead transport exited 0:\n{proc.stdout}"
    assert "TRANSPORT FAILED" in proc.stderr
    assert not _has_condition_row(proc.stdout), "a dead transport still printed a scored table"
    # The README states this shape writes NOTHING to stdout (`r.json` is an EMPTY file, not a
    # `complete: false` report), so the claim is asserted rather than described: a future
    # `{"complete": false}` here would red `json.loads(open('r.json').read())` in a consumer.
    assert proc.stdout.strip() == "", f"a hard transport failure wrote to stdout: {proc.stdout!r}"

    off_by_one = tmp_path / "zero-based" / "pi"
    off_by_one.parent.mkdir()
    # ⛔ ONE escaping level, not two: the emitted file must contain `r'^\d+\. '`. An extra
    # level writes `r'^\\d+\\. '`, a regex for a literal backslash, which matches nothing —
    # the fake then sent ZERO answers and this test passed on the dead-transport path it
    # already covers, never exercising the 0-based misalignment it names.
    off_by_one.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        "n = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        "print(json.dumps({'answers': [{'i': i, 'tool': 'tortoise_search_knowledge',"
        " 'args': {}} for i in range(n)]}))\n"
    )
    off_by_one.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=off_by_one.parent)
    assert proc.returncode != 0, f"dropped answers exited 0:\n{proc.stdout}"
    assert "INCOMPLETE" in proc.stderr
    # ⛔ No scored table on THIS shape either: round 3 measured it printing one
    # (`long 0/24 … 2/38`), and a caller capturing stdout quotes the table, not the code.
    assert not _has_condition_row(proc.stdout), (
        f"a misaligned transport still printed a scored table:\n{proc.stdout}")
    # `--json > r.json` still carries the numbers (only the TEXT table is suppressed), so the
    # self-describing flag is what makes that path safe — and nothing else asserts it.
    js = _run("--transport", "pi", "--json", path_prefix=off_by_one.parent)
    assert js.returncode != 0
    assert json.loads(js.stdout)["complete"] is False, "an incomplete --json run claimed completeness"
    assert json.loads(js.stdout)["gaps"], "an incomplete --json run named no gaps"
    # The premise: a 0-based reply answers SOME trials (the ones whose 1-based reading still
    # lands in range), so a positive count proves this ran the misalignment path. Zero would
    # mean the fake saw no requests — the vacuity this assertion exists to catch.
    counted = re.search(r"'long': \{[^}]*'answered': (\d+)", proc.stderr)
    assert counted, f"the refusal named no per-condition count:\n{proc.stderr}"
    assert int(counted.group(1)) > 0, (
        f"the fake sent no usable answers, so this never tested the 0-based path:\n{proc.stderr}")

    # THIRD shape, and the one a real model is likeliest to emit: a schema-drifted reply using
    # the function-calling convention (`tool_name`/`arguments`) instead of the prompt's
    # `tool`/`args`. Every entry carries a VALID `i`, so an `answered == expected` check alone
    # would pass it straight through and score the whole table 0 — the same false measurement
    # one key along.
    drifted = tmp_path / "drifted" / "pi"
    drifted.parent.mkdir()
    drifted.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        "n = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        "print(json.dumps({'answers': [{'i': i, 'tool_name': 'tortoise_search_knowledge',"
        " 'arguments': {}} for i in range(1, n + 1)]}))\n"
    )
    drifted.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=drifted.parent)
    assert proc.returncode != 0, (
        f"a schema-drifted reply was scored as a table at exit 0:\n{proc.stdout}")
    assert "INCOMPLETE" in proc.stderr, proc.stderr
    # The same no-scored-table guarantee as the other two shapes: a `render()` regression that
    # emitted rows on an all-rejected reply is the round-3 defect one key along.
    assert not _has_condition_row(proc.stdout), (
        f"a schema-drifted reply still printed a scored table:\n{proc.stdout}")


def test_a_bad_short_file_is_refused_rather_than_ignored():
    """`--short-file` is where lane E1's authored descriptions enter. A path that does not
    exist must fail with the tool's OWN refusal (`exit 2` + a message), not merely crash — an
    uncaught traceback also exits non-zero and would satisfy a bare "not 0" check."""
    proc = _run("--short-file", "/nonexistent.json")
    assert proc.returncode == 2, f"expected the tool's refusal, got {proc.returncode}:\n{proc.stderr}"
    assert "--short-file unreadable" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_a_short_file_with_a_non_string_description_is_refused_not_crashed(tmp_path):
    """⛔ The KEYS were validated and the VALUES were not: `{"tortoise_choices": 5}` passed
    `--check` (exit 0) and then died in `"".join(...)` with a TypeError — a traceback where this
    tool promises exit 2. An uncaught traceback also exits non-zero, so a bare "not 0" check
    would call that refusal."""
    bad = tmp_path / "short.json"
    bad.write_text(json.dumps({"tortoise_choices": 5}))
    proc = _run("--short-file", str(bad), "--check")
    assert proc.returncode == 2, f"expected the tool's refusal, got {proc.returncode}:\n{proc.stderr}"
    assert "must be strings" in proc.stderr, proc.stderr
    assert "Traceback" not in proc.stderr


def test_the_two_grades_that_decide_a_number_are_the_ones_the_docs_claim():
    """The call-plan guard and the `arg_hits` rule, driven as functions — both are figures.

    ⛔ Both were UNASSERTED when this gate was written (measured by mutation: reverting either
    left all three tests green), and both change what the delivered table says:

    * the plan guard reasoned about `DEFAULT_BATCH` while the run batches by `--batch`, so
      `--batch 62` put all four clusters in ONE call and every instrument stayed green;
    * `arg_hits` credited a prose echo (`"args": "limit=10"`) because `k in "limit=10"` is a
      SUBSTRING match — inflating the one column that is already name recall, not arguments.
    """
    run = _module()

    # A batch the plan cannot survive is REFUSED, at the batch it is given — not at 24.
    assert run.check() == [], f"the shipped plan is refused at the default batch: {run.check()}"
    refused = run.check(62)
    assert refused and any("entirely inside one model call" in b for b in refused), (
        f"--batch 62 puts all four clusters in one call and was not refused: {refused}")
    assert run.check(0), "--batch 0 divides the call plan by zero and was not refused"
    # ⛔ The FUNCTION honouring its parameter is not the fix: the defect was the CALL SITE
    # (`check(args.batch)` vs `check()`), one level up, and mutation measured that reverting
    # it left this whole file green while `--batch 62` printed "self-checks OK". So the flag
    # is driven through the CLI, which is where a reader meets it.
    cli_batch = _run("--batch", "62", "--check")
    assert cli_batch.returncode == 1, f"--batch 62 passed the CLI self-check:\n{cli_batch.stdout}"
    assert "sits entirely inside one model call" in cli_batch.stdout, cli_batch.stdout
    cli_zero = _run("--batch", "0", "--check")
    assert cli_zero.returncode == 1, "--batch 0 passed the CLI self-check"
    assert "--batch must be >= 1" in cli_zero.stdout, cli_zero.stdout

    # An argument echo that is not an OBJECT is not an argument hit; the same call as an
    # object is. Both directions, so a `{}`-always scorer cannot pass this.
    case, query = {"tool": "tortoise_poll_events", "args": {"limit": 10}}, "recent events"
    prose = run.score([(case, query)], {1: {"tool": "tortoise_poll_events", "args": "limit=10"}})
    as_obj = run.score([(case, query)], {1: {"tool": "tortoise_poll_events", "args": {"limit": 10}}})
    assert prose["hits"] == as_obj["hits"] == 1, "the door was not credited in both shapes"
    assert prose["arg_hits"] == 0, f"a prose `args` echo was credited as an argument hit: {prose}"
    assert as_obj["arg_hits"] == 1, f"a real `args` object was not credited: {as_obj}"


def test_check_reports_on_an_empty_case_set_and_gates_only_what_the_variant_measures(
        monkeypatch, capsys):
    """Two ways `check()` failed to be the reporter it claims to be.

    ⛔ (a) AN EMPTY CASE SET RAISED instead of reporting. `_plan()` -> `[]` reached `max()` with
    no argument, so a truncated `cases.py` produced a ValueError traceback where `check()`
    already had the diagnosis ("both bands must be populated"). `check()` gates EVERY run,
    including the free scripted one, so the crash REPLACED the message.

    ⛔ (b) THE `shorten()` CORPUS ARMS GATED A VARIANT THAT NEVER CALLS IT. `--variants clusters`
    scores `long` / the merged projection / its authored text and never runs `shorten()`, so
    with the last `⛔` manual removed from the descriptions it was refused — exit 1, no table —
    over a projection it does not use. The synthetic `shorten()` PROPERTY probes stay
    unconditional on purpose: they are facts about the function, not about this corpus.
    """
    run = _module()
    # (a) the truncated-case-set shape.
    monkeypatch.setattr(run.C, "EASY", [])
    monkeypatch.setattr(run.C, "CONFUSABLE", [])
    monkeypatch.setattr(run.C, "CLUSTERS", {n: [] for n in run.C.CLUSTERS})
    bad = run.check()
    assert any("both bands must be populated" in b for b in bad), bad
    assert any("round-robin plan is empty" in b for b in bad), bad
    monkeypatch.undo()
    # (a1) the band message must name the band that is ACTUALLY short — it asserted the
    #      confusable one unconditionally, so a `cases.py` truncated of its easy band sent the
    #      reader to the band that was intact.
    monkeypatch.setattr(run.C, "EASY", [])
    bad = run.check()
    short = [b for b in bad if "both bands must be populated" in b]
    assert short and "EASY" in short[0] and "CONFUSABLE" not in short[0], short
    monkeypatch.undo()
    # (a2) a cluster declared FIRST with a door but an EMPTY membership: the tiling arms pass,
    #      so `next()` had no candidate and raised a message-less StopIteration over the very
    #      door-count diagnosis `check()` had already appended.
    #      ⛔ Asserted ALONE: a fallback on the unrelated door-count finding is satisfied by a
    #      `check()` that silently skips the both-directions fairness probes entirely.
    monkeypatch.setattr(run.C, "CLUSTER_DOORS", {"draft": "tortoise_draft", **run.C.CLUSTER_DOORS})
    monkeypatch.setattr(run.C, "CLUSTER_MEMBERS", {"draft": (), **run.C.CLUSTER_MEMBERS})
    for wording in run.C.CLUSTER_DESC.values():
        monkeypatch.setitem(wording, "draft", "a draft door")
    bad = run.check()
    assert any("no cluster has BOTH" in b for b in bad), bad
    monkeypatch.undo()
    # (a3) a NON-STRING `CLUSTER_DESC` value raised `argument of type 'int' is not iterable` in
    #      the `op not in descs.get(...)` arm — a traceback where `check()` must report.
    monkeypatch.setitem(run.C.CLUSTER_DESC["projected"], "write", 5)
    bad = run.check()
    assert any("non-string descriptions" in b for b in bad), bad
    monkeypatch.undo()
    # (b) a corpus with no `⛔` manual left: `descriptions` must still refuse (its `short` arm
    #     would measure `long` against itself), and `clusters` — which never calls `shorten()` —
    #     must run. Driven through `main()` so the CALL SITE is pinned, not just the parameter.
    manual = {n: re.sub(r"⛔.*", "", d).strip() for n, d in run.live_descriptions().items()}
    monkeypatch.setattr(run, "live_descriptions", lambda: dict(manual))
    monkeypatch.setattr(sys, "argv", ["run.py", "--variants", "clusters"])
    assert run.main() == 0, capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["run.py"])
    assert run.main() == 1, "the descriptions variant stopped refusing a corpus it cannot project"
    assert "SELF-CHECK FAILED" in capsys.readouterr().out


def test_the_short_variant_guard_can_fail_on_each_arm_it_asserts(monkeypatch):
    """The non-vacuity arms are PINNED, not merely observed green (#15595 review P2).

    `check()` returning `[]` on today's tree proves the guard PASSES. It does not prove the
    guard can FAIL, and every arm here is reachable only through `shorten()`'s behaviour — so
    deleting an arm, or deriving the manual set from the SHORTENED text (which has no `⛔` left,
    so the set is empty by construction), would leave this whole file green. That is the "an
    instrument that cannot report a miss is not a measurement" rule this file already applies to
    `--batch` and `arg_hits`, so it is applied here too.

    ⛔ Driven by mutating `run.shorten`, never the shipped descriptions: the point is the
    GUARD's reachability, and mutating product text to prove it would red the table itself.
    """
    # 0. THE PRECONDITION FIRST. Every mutation below presumes a door carries a ⛔ manual; the
    #    guard now asserts that itself, and this pins the assertion rather than assuming it —
    #    a surface with zero manuals is the direction #15563 travels, and under a manual set
    #    derived from the shortened text `check()` goes back to returning `[]` (measured,
    #    #15595 review cycle 2). A list comprehension plus a message, not `next(...)`, so the
    #    zero case FAILS rather than raising `StopIteration` with no explanation.
    _moved, manuals, _ml, _ms = _module()._variant_reach()
    assert manuals, (
        "no door carries a ⛔ manual on the shipped surface — the 'left the manual in place' "
        "arm is vacuously empty, so the mutations below cannot prove it is reachable")

    # 1. A projection that cuts NOTHING. Both arms must fire — and they are separate claims:
    #    "no door moved" and "a door carrying a ⛔ manual was not moved".
    ident = _module()
    monkeypatch.setattr(ident, "shorten", lambda d: d.strip())
    bad = ident.check()
    assert any("removes nothing from any door" in b for b in bad), bad
    assert any("left the ⛔ manual in place" in b for b in bad), bad

    # 2. The manual arm must fire ALONE when a ⛔-bearing door stops being cut while other
    #    doors still move. This is the case a corpus-level ratio cannot see — the other doors
    #    carry the number — so it has to be proven independently reachable.
    one_manual = _module()
    manual_texts = [d for d in one_manual.live_descriptions().values()
                    if one_manual._MANUAL.search(d)]
    assert manual_texts, "no ⛔-bearing description to stop cutting"
    manual_text = manual_texts[0]
    real = one_manual.shorten
    monkeypatch.setattr(
        one_manual, "shorten",
        lambda d, _real=real, _manual=manual_text: d.strip() if d == _manual else _real(d))
    bad_one = one_manual.check()
    assert any("left the ⛔ manual in place" in b for b in bad_one), bad_one
    assert not any("removes nothing from any door" in b for b in bad_one), (
        f"the manual arm did not isolate — the empty-`moved` arm fired too: {bad_one}")

    # 3. Doors that move, but barely: the SAME 95% materiality bound must still bite, so a
    #    projection cannot pass by shaving one character off every door.
    shave = _module()
    monkeypatch.setattr(shave, "shorten", lambda d: d.strip()[:-1])
    bad_shave = shave.check()
    assert any("barely shrinks the doors it treats" in b for b in bad_shave), bad_shave

    # 4. A surface carrying NO ⛔ manual at all — the state #15563's rewrite travels toward.
    #    Drive the surface into it, because block 0 above only asserts a fact about TODAY's
    #    doors and therefore passes even if the vacuity arm is deleted (measured, #15595 review
    #    cycle 3). This block is what makes the arm itself load-bearing: removing the `if not
    #    manuals:` arm leaves no message, so the assertion fails.
    no_manual = _module()
    stripped = {n: no_manual._MANUAL.split(d, maxsplit=1)[0].rstrip()
                for n, d in no_manual.live_descriptions().items()}
    monkeypatch.setattr(no_manual, "live_descriptions", lambda: dict(stripped))
    bad_none = no_manual.check()
    assert any("vacuously empty" in b for b in bad_none), (
        f"a surface with no ⛔ manual left the vacuity arm silent: {bad_none}")
    # It ISOLATES: stripping the manuals is not the same event as `shorten()` failing, so none
    # of the three projection-arm messages may fire. ⛔ Asserted as "no projection-arm message",
    # NOT as a global message count: a count of 1 held only incidentally — the four non-manual
    # doors still shrank via `Returns {…}`, and a copy edit dropping those shapes would have
    # made this a test about description copy that repairs by relaxing the number (#15595
    # review cycle 4).
    for other_arm in ("left the ⛔ manual in place", "removes nothing from any door",
                      "barely shrinks the doors it treats"):
        assert not any(other_arm in b for b in bad_none), (
            f"the vacuity arm did not isolate — {other_arm!r} fired too: {bad_none}")

    # 5. A FULLY AUTHORED short file means `build_catalogue` never calls `shorten()`, so the
    #    projection's vacuity has no bearing on that run and must not refuse it. Measured
    #    before this: a complete authored file on a zero-manual surface exited 1 with no table
    #    (#15595 review cycle 4). Pinned here because it is the eval's stated end state —
    #    `--short-file` is where lane E1's authored descriptions enter.
    all_authored = _module()
    stripped_all = {n: all_authored._MANUAL.split(d, maxsplit=1)[0].rstrip()
                    for n, d in all_authored.live_descriptions().items()}
    monkeypatch.setattr(all_authored, "live_descriptions", lambda: dict(stripped_all))
    authored = {n: "authored short text" for n in stripped_all}
    assert all_authored.check(24, authored) == [], (
        "a fully authored short file was refused because the PROJECTION it does not use has no "
        f"manual to cut: {all_authored.check(24, authored)}")
    # ...and the projection's arms are still live for the doors it does resolve, so scoping did
    # not switch them off wholesale.
    assert all_authored.check(24, {}), "a zero-manual surface passed once NO file was authored"

    # 6. The INTERIOR of the scoping, which block 5 above does not reach: block 5 pins the two
    #    endpoints (no file, full file) and both interior mechanisms measured GREEN under it
    #    (#15595 review cycle 5):
    #      M5  `projection_used = not short`  — any file, however partial, disables all three
    #                                            arms; suite green.
    #      M6  `_variant_reach(short)` scoring authored doors — the reach line then claims the
    #                                            projection resolves a door `--short-file` replaced.
    #    Both are pinned here.
    #
    #    Pinning the ARMS: a PARTIAL file must not switch them off. The arms measure `shorten()`
    #    over every door it can cut — `shorten()`'s integrity does not depend on what the file
    #    authored — so on a zero-manual surface ONE authored door still leaves 27 resolved by the
    #    projection and the vacuity arm must fire.
    partial = _module()
    monkeypatch.setattr(partial, "live_descriptions", lambda: dict(stripped_all))
    one_door = {next(iter(stripped_all)): "authored short text"}
    bad_partial = partial.check(24, one_door)
    assert any("vacuously empty" in b for b in bad_partial), (
        "a PARTIAL file switched the projection's arms off — they must gate while the projection "
        f"still resolves a door: {bad_partial}")

    #    Pinning the REACH LINE's scope: a door the file authored is NOT the projection's, so it
    #    must not appear among the doors the reach derivation says the projection moved.
    reach_mod = _module()
    authored_moved = next(n for n, _, _ in reach_mod._variant_reach()[0])
    scoped = reach_mod._variant_reach({authored_moved: "authored short text"})
    assert authored_moved not in {n for n, _, _ in scoped[0]}, (
        f"`_variant_reach(short)` still scored {authored_moved!r}, which `--short-file` authored")


def test_check_refuses_an_unreadable_short_file_and_labels_the_authored_doors(tmp_path):
    """`--check` now loads `--short-file` first, so it refuses `--check --short-file <bad>`
    with the tool's own exit 2 — before this it exited 0 while printing a reach for a
    projection the run would not have used (#15595 review cycles 1 and 5). Driving by CLI
    because the behaviour is the CLI's, not `check()`'s: `check()` takes the map, never a path.
    """
    proc = _run("--check", "--short-file", str(tmp_path / "missing.json"))
    assert proc.returncode == 2, f"`--check` did not fail closed on an unreadable file: {proc}"
    assert "--short-file unreadable" in proc.stderr and "Traceback" not in proc.stderr

    # A VALID file is accepted, and the reach line names how many doors it authored — the
    # reader must be able to tell the projection's share from the file's.
    good = tmp_path / "short.json"
    good.write_text(json.dumps({"tortoise_choices": "pick a tool"}))
    ok = _run("--check", "--short-file", str(good))
    assert ok.returncode == 0, ok.stderr
    assert "1 door(s) authored by `--short-file`" in ok.stdout, ok.stdout
    # ⛔ DERIVED, not literalled: a literalled `27/28` is exactly the shape this file forbids
    # elsewhere (:72-76, :104-107) — it reds the day a 29th door lands and its cheapest repair
    # is editing a constant. The surface grew to 28 in #15540, so that is a live treadmill.
    doors = len(_module().live_descriptions())
    assert f"resolves {doors - 1}/{doors} doors" in ok.stdout, ok.stdout

    # And the ENDPOINT of that numerator: a file that authors EVERY door leaves the projection
    # nothing to resolve, so `not projected` fires and there is no ratio to divide by. That arm
    # was in `main()` with no assertion behind it (measured: `grep -rn "no reach to report"
    # tests/` empty), so a regression there would have printed `0.0% — the ratio the 95% bound
    # compares` — the plausible-looking wrong number this whole clause exists to stop — with the
    # suite green. Also pins that the run still PASSES: authoring everything is a legitimate use.
    every = tmp_path / "short-all.json"
    every.write_text(json.dumps({n: "authored" for n in _module().live_descriptions()}))
    all_auth = _run("--check", "--short-file", str(every))
    assert all_auth.returncode == 0, all_auth.stderr
    assert "resolves NO door" in all_auth.stdout, all_auth.stdout
    assert "95% bound compares" not in all_auth.stdout, all_auth.stdout


def test_the_merge_experiment_reports_three_surfaces_and_three_levels():
    """#15521: merged-13 is a SECOND VARIANT of this runner, not a second harness.

    Every surface and every level must reach the page; one blended number is the failure the
    brief names. Scripted: the table's SHAPE, never a selection number.
    """
    proc = _run("--variants", "clusters", "--json")
    assert proc.returncode == 0, f"the merged table did not build:\n{proc.stdout}\n{proc.stderr}"
    report = json.loads(proc.stdout)
    cases = _cases()
    clustered = _wordings(cases.CONFUSABLE) + sum(
        len(c["queries"]) for c in cases.EASY if c["tool"] in cases.OPS)
    total = _wordings(cases.EASY) + _wordings(cases.CONFUSABLE)
    assert 0 < clustered < total, f"{clustered} of {total} wordings are clustered"
    for surface in ("shipped", "clusters", "clusters-authored"):
        assert set(report["conditions"]) >= {surface, surface + "+distractors"}
        for arm in ("", "+distractors"):
            cond = report["conditions"][surface + arm]
            # SEPARATE objects with their own denominators: an averaged scorer has no such shape.
            assert cond["levels"]["cluster"]["n"] == clustered, (surface + arm, cond["levels"])
            assert cond["levels"]["exact"]["n"] == total - clustered, (surface + arm, cond["levels"])
            # ...and the levels are not the confusable band: the easy band carries members too.
            assert cond["levels"]["cluster"]["n"] != cond["confusable"]["n"]
    # The merge drops exactly the doors the projection collapses, and the token claim is real.
    dropped = len(cases.OPS) - len(cases.CLUSTER_DOORS)
    assert (report["conditions"]["shipped"]["tools_offered"]
            - report["conditions"]["clusters"]["tools_offered"]) == dropped
    toks = {s: report["conditions"][s]["tokens"]["ours"]
            for s in ("shipped", "clusters", "clusters-authored")}
    assert toks["clusters"] < toks["clusters-authored"] < toks["shipped"], toks
    # The TEXT table must carry the levels as columns, and say they are not averaged.
    text = _run("--variants", "clusters")
    assert text.returncode == 0, text.stderr
    assert "never averaged" in text.stdout and "op (of cluster)" in text.stdout, text.stdout
    # ⛔ The merged rows must print `—` for the bands on this transport, not a numeric score. The
    # ranker emits no `op`, so its clustered trials are STRUCTURAL misses; printing them as a score
    # read as "merging destroys selection" where the merge was never measured — and the note two
    # lines later says exactly that the row shows `—`, so the false number also contradicted its
    # own caption.
    #
    # ⛔ Assert the ROWS, not a literal `"0/38"`: that string is a SUBSTRING of a perfectly
    # legitimate shipped score (`10/38`, the confusable band on the scripted transport), so the
    # literal reddened on the band's DENOMINATOR rather than on the defect it was written for.
    # Scoped to the band table — the per-cluster and merge tables below carry real numbers.
    band_table = text.stdout.partition("⛔ merged rows show")[0].rsplit("condition", 1)[-1]
    merged_band_rows = [ln for ln in band_table.splitlines()
                        if ln.split() and ln.split()[0].startswith("clusters")]
    assert len(merged_band_rows) == 4, text.stdout  # shipped is not one; the 4 merged arms are
    for row in merged_band_rows:
        cells = row.split()
        # surface · easy · confusable · args ok · our tok · share
        assert cells[1] == "—" and cells[2] == "—", row
    assert "merged rows show `—`" in text.stdout, text.stdout
    # ...and the JSON must not ship the same structural zeros as measurements. `graded: false`
    # does not say it: the shipped scripted rows carry that flag and ARE ranker readings, so the
    # unmeasurable merged cells are null and NAME why.
    merged_cond = report["conditions"]["clusters"]
    assert merged_cond["bands_measured"] is False, merged_cond
    assert merged_cond["easy"]["hits"] is None and merged_cond["confusable"]["hits"] is None
    assert merged_cond["bands_why"], merged_cond
    assert report["conditions"]["shipped"]["bands_measured"] is True
    assert isinstance(report["conditions"]["shipped"]["confusable"]["hits"], int)
    # ⛔ ...and the `op` LEVEL is the same structural zero — the column the README calls "the
    # cost of merging, made visible". The ranker emits no `args`, so it can never be credited;
    # `{hits: 0, n: 5}` in the JSON read as "0% op accuracy" from a run that refuses to measure
    # it, while the text table printed `—` for the same cell.
    assert merged_cond["levels"]["op"]["hits"] is None, merged_cond["levels"]["op"]
    assert merged_cond["levels"]["op"]["measured"] is False
    assert isinstance(report["conditions"]["shipped"]["levels"]["op"]["hits"], int)
    # ⛔ TEXT AND JSON MUST AGREE about which op cells exist. On `shipped` the op comes from the
    # member NAME, so it is a real ranker reading and the table printed `—` anyway, hiding a
    # value the JSON of the same run carried beside the equally name-derived cluster/exact cells.
    shipped_op = report["conditions"]["shipped"]["levels"]["op"]
    assert f"{shipped_op['hits']}/{shipped_op['n']}" in text.stdout, text.stdout
    assert "0/5" not in text.stdout and "0/7" not in text.stdout, text.stdout
    # ⛔ The JSON miss lists carry the same rule as the text: a row declared unmeasured ships no
    # BAND defect list (its clustered trials are structural), and no op-only CLUSTER entry — but
    # its genuinely-wrong-cluster misses are MEASURED there and must survive, or a consumer
    # holding "clusters 5/44" gets an empty defect list for the 39 that missed.
    for cond in report["conditions"].values():
        if not cond["bands_measured"]:
            assert cond["confusable"]["misses"] == [], cond["confusable"]["misses"][:2]
            assert all(band["misses"] == [] for band in cond["clusters"].values())
            assert all(not m["cluster_ok"] for m in cond["levels"]["misses"])
            assert cond["levels"]["misses"], "a row reporting 5/44 shipped an empty defect list"
    # ...and the printed total is the deduped union of exactly what may be listed.
    expect = {(m["want"], m["got"], m["query"])
              for cond in report["conditions"].values()
              for m in cond["levels"]["misses"]
              if cond["bands_measured"] or not m["cluster_ok"]}
    assert f"cluster/op misses ({len(expect)} distinct" in text.stdout, text.stdout
    # ...and `--check --variants clusters` must not report the SHORT-DESCRIPTION projection's
    # reach: that variant scores long / merged / authored and never calls `shorten()`.
    chk = _run("--check", "--variants", "clusters")
    assert chk.returncode == 0, chk.stderr
    assert "NOT measured by this variant" in chk.stdout, chk.stdout
    assert "doors this run leaves to the projection" not in chk.stdout, chk.stdout


def test_an_advertised_distractor_is_not_counted_as_an_invented_door():
    """`foreign` and `off-catalogue` are two events, and the CONDITION is what separates them.

    ⛔ A model that answers `github_list_issues` in the `+distractors` arm is not hallucinating:
    it was HANDED that name and told to choose only from the catalogue. That reach is the tax the
    arm exists to measure. The SAME reply in the paired arm names a door never shown, which is
    the invented case — so the split is keyed on what the condition offered, never on the name.
    """
    run = _module()
    cases = _cases()
    conf = run.trials(cases.CONFUSABLE)
    distractor = cases.DISTRACTORS[0][0]
    invented = "tortoise_a_door_nobody_offers"

    foreign = run.score_levels(
        conf, {i: {"tool": distractor} for i in range(1, len(conf) + 1)}, "clusters",
        with_distractors=True)
    assert foreign["foreign"] == len(conf), foreign
    assert foreign["off_catalogue"] == 0, foreign
    assert distractor in foreign["misses"][0]["got"], foreign["misses"][0]

    # ⛔ AND IN THE PAIRED ARM THE SAME REPLY IS AN INVENTED DOOR: that catalogue did not
    # contain the name, so keying the split on the distractor LIST alone booked a hallucination
    # as a reach and reported `off-catalogue 0` for a run that named doors it was never shown.
    unshown = run.score_levels(
        conf, {i: {"tool": distractor} for i in range(1, len(conf) + 1)}, "clusters",
        with_distractors=False)
    assert unshown["off_catalogue"] == len(conf), unshown
    assert unshown["foreign"] == 0, unshown

    hall = run.score_levels(
        conf, {i: {"tool": invented} for i in range(1, len(conf) + 1)}, "clusters",
        with_distractors=False)
    assert hall["off_catalogue"] == len(conf), hall
    assert hall["foreign"] == 0, hall
    assert invented in hall["misses"][0]["got"], hall["misses"][0]
    # An abstention is a third reading: named nothing, and it must not read as off-catalogue.
    nothing = run.score_levels(
        conf, {i: {"tool": None} for i in range(1, len(conf) + 1)}, "clusters",
        with_distractors=False)
    assert (nothing["off_catalogue"], nothing["foreign"]) == (0, 0), nothing
    assert "nothing" in nothing["misses"][0]["got"], nothing["misses"][0]


def test_the_merge_levels_are_scored_on_what_the_surface_offers(monkeypatch, tmp_path):
    """The fairness rule, and the levels' ability to report their own misses.

    ⛔ Choosing the cluster must not score a miss on the merged surface, and a name that surface
    does not offer must not be credited — in BOTH directions, or the merge looks free (or
    ruinous) for a reason that is not the merge.
    """
    run = _module()
    cases = _cases()
    conf = run.trials(cases.CONFUSABLE)

    def door_with(opfn):
        return {i: {"tool": cases.CLUSTER_DOORS[cases.OPS[c["tool"]][0]],
                    "args": {"op": opfn(cases.OPS[c["tool"]][1])}}
                for i, (c, _) in enumerate(conf, 1)}

    perfect = run.score_levels(conf, door_with(lambda op: op), "clusters", with_distractors=False)
    assert perfect["cluster"]["hits"] == perfect["cluster"]["n"] == len(conf), perfect
    assert perfect["op"]["hits"] == perfect["op"]["n"] == len(conf), perfect
    # The SAME answers on the shipped surface name doors it was never offered: no credit.
    assert run.score_levels(conf, door_with(lambda op: op), "shipped",
                            with_distractors=False)["cluster"]["hits"] == 0

    wrong_op = run.score_levels(conf, door_with(lambda op: "not_" + op), "clusters",
                                with_distractors=False)
    assert wrong_op["cluster"]["hits"] == len(conf), "the right cluster was not credited"
    assert wrong_op["op"]["hits"] == 0, f"the wrong op was credited: {wrong_op['op']}"
    # ⛔ `score()` applies the SAME rule for the band columns (`easy`/`confusable`/per-cluster),
    # which report the merged conditions in the table — so a merged-surface hit must require the
    # op there too, not only the cluster.
    assert run.score(conf, door_with(lambda op: "not_" + op), "clusters")["hits"] == 0
    assert run.score(conf, door_with(lambda op: op), "clusters")["hits"] == len(conf)
    # ⛔ And the `exact` level — the 9 doors the merge never touches, i.e. the control column —
    # must require the EXACT name. Crediting any answer there would make "18/18 in all eighteen
    # cells" unfalsifiable, and only its DENOMINATOR was pinned before.
    exact = [(c, q) for c, q in run.trials(cases.EASY) if cases.OPS.get(c["tool"]) is None]
    assert exact, "the easy band carries no unclustered case, so the control column is untested"
    exact_ok = run.score_levels(
        exact, {i: {"tool": c["tool"]} for i, (c, _) in enumerate(exact, 1)}, "clusters",
        with_distractors=False)
    assert exact_ok["exact"]["hits"] == exact_ok["exact"]["n"] == len(exact), exact_ok
    exact_bad = run.score_levels(
        exact, {i: {"tool": "tortoise_a_name_nobody_offers"} for i in range(1, len(exact) + 1)},
        "clusters", with_distractors=False)
    assert exact_bad["exact"]["hits"] == 0, exact_bad

    # A name NEITHER surface offers is off-catalogue, not an abstention: an abstention reaches
    # nothing (a null door, scored a miss), while a hallucinated door is the event the
    # `off_catalogue` counter exists to report and the miss list must not call it "named nothing".
    invented = {"tool": "tortoise_approve_merge_candidate_but_invented"}
    assert run.reached(invented, "clusters") == ("off-catalogue", None)
    assert run.reached(invented, "shipped") == ("off-catalogue", None)
    assert run.reached({"tool": None}, "clusters") == (None, None)
    assert run.reached({"tool": "  "}, "shipped") == (None, None)

    # ⛔ A PADDED NAME IS THE SAME ANSWER. `reached()` strips, so a raw comparison elsewhere made
    # the identical reply a hit at the cluster level and a miss in the shipped/exact columns —
    # an asymmetry that penalised the SHIPPED arm only, for whitespace.
    padded = {i: {"tool": f"  {a['tool']}  ", "args": a.get("args")}
              for i, a in door_with(lambda op: op).items()}
    assert run.score(conf, padded, "clusters")["hits"] == len(conf)
    one = conf[:1]
    member_padded = {1: {"tool": f"  {one[0][0]['tool']}  "}}
    assert run.score(one, member_padded)["hits"] == 1
    assert run.score_levels(one, member_padded, "shipped", with_distractors=False)["cluster"]["hits"] == 1
    unclustered = [(c, q) for c, q in run.trials(cases.EASY) if cases.OPS.get(c["tool"]) is None][:1]
    exact_padded = {1: {"tool": f" {unclustered[0][0]['tool']} "}}
    assert run.score_levels(unclustered, exact_padded, "clusters",
                            with_distractors=False)["exact"]["hits"] == 1

    # ⛔ THE HINT'S DELIVERY, not just its text. Pinning the constant left the call site free to
    # drop `merged=surface == "clusters"`, which silently restored the prompt omission the hint
    # exists to prevent (16 passed with it deleted). Here a fake transport CAPTURES the prompt.
    seen_prompts = tmp_path / "prompts"
    seen_prompts.mkdir()
    cap = tmp_path / "capture" / "pi"
    cap.parent.mkdir()
    (cap.parent / "out").mkdir()
    cap.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, re, sys\n"
        "d = pathlib.Path(__file__).parent / 'out'\n"
        "n = len(list(d.glob('*.txt')))\n"
        "(d / f'{n:03d}.txt').write_text(sys.argv[-1])\n"
        "q = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        "print(json.dumps({'answers': [{'i': i, 'tool': 'tortoise_choices', 'args': {}}"
        " for i in range(1, q + 1)]}))\n"
    )
    cap.chmod(0o755)
    proc = _run("--variants", "clusters", "--json", "--transport", "pi",
                path_prefix=cap.parent)
    assert proc.returncode == 0, proc.stderr
    prompts = sorted((cap.parent / "out").glob("*.txt"))
    assert len(prompts) == 18, f"expected 3 calls x 6 conditions, saw {len(prompts)}"
    merged_doors = [f"{n} ::" for n in cases.CLUSTER_DOORS.values()]
    for f in prompts:
        text_ = f.read_text()
        if any(d in text_ for d in merged_doors):
            assert "WHEN A TOOL TAKES" in text_, f"{f.name} lost the op hint"
        else:
            assert "WHEN A TOOL TAKES" not in text_, f"{f.name} got an op hint it cannot use"

    # The op level reads `args["op"]` and nothing else, so the prompt must SAY where `op` goes —
    # otherwise a placement convention is scored as merge cost, which is the prompt omission the
    # hint exists to prevent. ⛔ The PLACEMENT CLAUSE, not the bare token: `'"args"' in hint` is
    # satisfied by a hint that says to keep `op` OUT of `args`, i.e. by the exact defect this pins.
    assert "in `args`" in run._OP_HINT, run._OP_HINT

    # The projection must resolve every clustered case, and the checks must SAY SO — deleting
    # the tiling arm must redden this, not leave it green.
    monkeypatch.setattr(run.C, "OPS", {})
    bad = run.check()
    assert any("not in the projection" in b for b in bad), bad
    monkeypatch.undo()
    monkeypatch.setitem(run.C.CLUSTER_DESC["authored"], "find",
                        "read things; op selects nothing in particular")
    bad_desc = run.check()
    assert any("does not name op(s)" in b for b in bad_desc), bad_desc


@pytest.mark.parametrize("door", ["None", "''", "'   '"])
def test_an_abstention_is_scored_as_a_miss_not_as_a_gap(tmp_path, door):
    """A present-but-doorless `tool` is an ANSWER — the model named no door.

    ⛔ Measured defect this pins: abstentions were counted `malformed`, so they left the
    denominator and every merged run came back `60/62` INCOMPLETE — the model's refusal to
    choose (both `manage_sources` wordings) vanished from the result instead of being charged
    to the surface. The distinction that must survive: `tool` present-and-null is an
    abstention (answered, miss); `tool` ABSENT is schema drift (no answer) — the drift fake in
    `test_a_dead_or_misaligned_transport_is_not_reported_as_a_score` covers the second.

    ⛔ The blank shapes are the third case and are pinned here rather than in a test of their
    own: they name no door either, so they must stay IN the denominator. Routing them to
    `malformed` would re-create the exact `60/62` trap above for a garbled reply.

    ⛔ BUT A RUN THAT ABSTAINS ON EVERYTHING IS NOT A MEASUREMENT (#15631 P1). The two halves
    are asserted together because they are one rule, and the second half is the one the review
    measured: with the abstention bucket kept, a transport replying doorless to every item
    exited 0 and printed an all-zero table. Half the batch abstains below (a real reading);
    all of it abstains in the last block (refused).
    """
    fake = tmp_path / "pi"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        "n = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        f"print(json.dumps({{'answers': [{{'i': i, 'tool': {door} if i % 2 else"
        f" 'tortoise_search_knowledge', 'args': {{}}}} for i in range(1, n + 1)]}}))\n"
    )
    fake.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=tmp_path)
    assert proc.returncode == 0, (
        f"abstentions were treated as a transport gap, not answers:\n{proc.stderr}")
    assert "abstentions" in proc.stdout, proc.stdout
    # Abstentions scored misses, the answered half scored hits, and the run is still complete —
    # that is the whole point. ⛔ Structural, not a literal denominator: `_has_condition_row` is
    # the same primitive the other tests use, because `"/24" in stdout` is vacuous the moment
    # the easy band grows — a regressed `long 0/25` row would keep it green.
    assert _has_condition_row(proc.stdout), proc.stdout

    every = tmp_path / "every" / "pi"
    every.parent.mkdir()
    every.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        "n = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        f"print(json.dumps({{'answers': [{{'i': i, 'tool': {door}, 'args': {{}}}}"
        " for i in range(1, n + 1)]}))\n"
    )
    every.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=every.parent)
    assert proc.returncode != 0, (
        f"a run whose every trial abstained was reported as a measurement:\n{proc.stdout}")
    assert "INCOMPLETE" in proc.stderr, proc.stderr
    assert "every trial abstained" in proc.stderr + proc.stdout, proc.stderr
    assert not _has_condition_row(proc.stdout), (
        f"an all-abstention run printed a scored table:\n{proc.stdout}")
    js = _run("--transport", "pi", "--json", path_prefix=every.parent)
    assert json.loads(js.stdout)["complete"] is False, (
        "an all-abstention run claimed completeness in --json")

    # ⛔ `abstained` IS A TRIAL COUNT, NOT AN ENTRY COUNT. A reply that names the same index twice
    # overwrites the earlier entry, so a per-entry counter could reach `expected` with every trial
    # answered (refusing a complete run as "every trial abstained"), or print a number larger than
    # the denominator. Neither shape may refuse, and neither may report an abstention at all when
    # the surviving answer names a door.
    dup = tmp_path / "dup" / "pi"
    dup.parent.mkdir()
    dup.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        "n = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        "out = []\n"
        "for i in range(1, n + 1):\n"
        "    for _ in range(20):\n"
        f"        out.append({{'i': i, 'tool': {door}, 'args': {{}}}})\n"
        "    out.append({'i': i, 'tool': 'tortoise_search_knowledge', 'args': {}})\n"
        "print(json.dumps({'answers': out}))\n"
    )
    dup.chmod(0o755)
    proc = _run("--transport", "pi", "--json", path_prefix=dup.parent)
    assert proc.returncode == 0, f"a duplicate-entry reply refused a complete run:\n{proc.stderr}"
    rep = json.loads(proc.stdout)
    for k, b in rep["conditions"].items():
        assert b["abstained"] == 0, (k, b["abstained"], "a trial answered with a door was counted")
        assert b["answered"] == b["expected"], (k, b["answered"], b["expected"])


def test_the_distractor_split_is_delivered_by_the_run_not_just_by_the_function(tmp_path):
    """`foreign` vs `off-catalogue` is decided by the CONDITION, end to end through the CLI.

    ⛔ THE FUNCTION HONOURING ITS PARAMETER IS NOT THE FIX. `score_levels(…, with_distractors=)`
    was pinned while the only production call site could drop the argument and leave this file
    green — the same shape `--batch` was pinned for. So this drives the real `run()` with a
    transport that answers an advertised distractor name every time, and reads the COUNTERS the
    report actually carries: `+distractors` rows must book it `foreign`, their paired rows (whose
    catalogue never contained that name) must book it `off_catalogue`.
    """
    cases = _cases()
    distractor = cases.DISTRACTORS[0][0]
    fake = tmp_path / "pi"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        f"n = len(re.findall(r'^\\d+\\. ', sys.argv[-1], re.M))\n"
        f"print(json.dumps({{'answers': [{{'i': i, 'tool': {distractor!r}, 'args': {{}}}}"
        " for i in range(1, n + 1)]}))\n"
    )
    fake.chmod(0o755)
    proc = _run("--variants", "clusters", "--json", "--transport", "pi", path_prefix=tmp_path)
    assert proc.returncode == 0, proc.stderr
    cond = json.loads(proc.stdout)["conditions"]
    for surface in ("shipped", "clusters", "clusters-authored"):
        assert cond[surface + "+distractors"]["levels"]["foreign"] > 0, (surface, cond[surface])
        assert cond[surface + "+distractors"]["levels"]["off_catalogue"] == 0, (surface, cond[surface])
        assert cond[surface]["levels"]["off_catalogue"] > 0, (surface, cond[surface])
        assert cond[surface]["levels"]["foreign"] == 0, (surface, cond[surface])
