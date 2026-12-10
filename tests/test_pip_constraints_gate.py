"""#15284 — the pip-constraint drift gate is an ENFORCEMENT, so it is TESTED.

WHY THIS FILE EXISTS (review round 2, P2)
    `.github/scripts/pip-constraints-check.py` is the fail-closed gate that
    runs in the REQUIRED `manifest-integrity` job, and until this file existed
    **nothing** in the suite mentioned it: `git grep -n 'pip-constraints' -- tests/`
    returned zero hits. The PR body claimed "the gate's negative paths, each
    exercised" — they were exercised BY HAND in the description, which is
    unverifiable and non-repeatable, and it is exactly the shape this repo's
    sibling gates refuse (`tests/test_mergify_config_guard.py::
    test_mutation_removing_the_guard_step_would_remove_the_enforcement`). Every
    other gate under `.github/scripts/` is exercised by the suite
    (`check-required-set.py` → 5 files, `embed_switch_gate.py` → 1,
    `pytest-attribution.sh` → 4); this one was the exception.

WHAT IS PINNED, AND THE MUTATION EACH ARM REFUSES
    Every arm drives the SHIPPED `main()`, so an arm cannot pass by agreeing with
    a copy of the gate's logic. Each negative arm asserts both the exit code and
    the NAMED reason, so a mutation that reds for an unrelated reason fails the
    arm instead of satisfying it:

      1. a range pin                        -> "is not an exact `name==version` pin"
      2. a duplicate pin                    -> "duplicate pin"
      3. an empty constraint file           -> "declares no pins"
      4. a missing constraint file          -> "is missing"
      5. a pin disagreeing with requirements -> "requirements.txt pins"
      6. a pin disagreeing with the lock     -> "uv.lock pins"  (ISOLATED: the
         requirements pin is left correct, which is the half the review recorded
         as UNVERIFIED at round 1 — the two arms there fired together, arm 2 first)
      7. a package the lock does not carry   -> "uv.lock has no such package"
      8. the export COMMENTED OUT            -> the round-1 false pass: the old
         arm was a whole-file substring test, so `# PIP_CONSTRAINT: …` satisfied
         it and the pins applied to nothing while the gate printed OK
      9. the export demoted to ONE STEP      -> same class, the other likely edit
     10. a second top-level `env:`            -> PyYAML keeps the LAST, so a
         shadowing block is how a real export becomes a dead one
     11. a declared workflow file missing     -> the declared population is real
     12. a decoy VALUE with the name in it   -> `…pip-constraints.txt.bak`, and
         an absolute path into another tree: pip reads this variable AND honours
         index options inside a constraints file, so a path that merely CONTAINS
         the name is a way to feed the interpreter that later runs this gate
     13. a JOB-scoped `PIP_CONSTRAINT`       -> it SHADOWS the workflow value for
         every step in that job, so the pins stop applying where they are needed
     14. a STEP-scoped `PIP_CONSTRAINT`      -> the narrowest scope, the easiest
         to hide

    Three POSITIVE arms keep the fixture honest rather than only negative:

     15. the COMMITTED tree passes the gate as shipped,
     16. the DECLARED population equals the workflows that actually export the
         file — the review's finding was that the gate's declared population was
         smaller than the real one and read as coverage; this arm makes the set
         mechanical instead of a comment, and the file's own header is pinned to
         it (17) so the two cannot drift apart again, and
     18. both ACCEPTED spellings pass, and re-stating the accepted value at a
         narrower scope is not an override — the false-block half of arms 13/14.

NON-VACUITY, MEASURED
    Arms 8-10 were re-run against the round-1 gate (`16bd64ebd9`'s parent arm
    restored into a copy) and arms 12-13 against the round-2 gate: commented-out,
    step-demoted and extra-`env:` returned rc=0, and so did the `.bak` value, the
    decoy tree and the job-scoped override. All six are rc=1 on the shipped gate,
    so these arms fail on the pre-fix code rather than describing it.

WHY NOT A SUBPROCESS
    `main()` takes `--repo-root`, so the gate is driven in-process against a
    `tmp_path` tree. That is the same entry point CI uses (`python3
    .github/scripts/pip-constraints-check.py` with no flag, which defaults to
    `.`), so the arms cannot pass on a path no workflow takes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_PATH = REPO_ROOT / ".github/scripts/pip-constraints-check.py"

PINS = "fastapi==0.141.1\nopentelemetry-api==1.45.2\n"

# `requirements.txt`'s own shape: a trailing `\` continuation, which the gate's
# REQ_LINE regex must tolerate (a pip-compile export writes it).
REQUIREMENTS = (
    "fastapi==0.141.1 \\\n"
    "opentelemetry-api==1.45.2 \\\n"
)

LOCK = """\
[[package]]
name = "fastapi"
version = "0.141.1"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "opentelemetry-api"
version = "1.45.2"
source = { registry = "https://pypi.org/simple" }
"""

# The shape all three exporting workflows use: WORKFLOW-scope `env:` naming the
# committed file. `${{ github.workspace }}` is what python-ci.yml/ci.yml/
# post-merge-validation.yml all spell, so the gate's EXACT-value comparison
# (`_accepted_value`: `text == prefix + CONSTRAINTS.as_posix()`) is exercised on the
# real form. ⛔ Not a substring check — an earlier cut of this comment said it was, and
# that is the opposite of the behaviour: a path that merely CONTAINS the name is
# refused, which is why the accepted spelling is compared rather than searched (#15284).
EXPORTING_WORKFLOW = """\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pip install -e .
"""


def _load_gate():
    spec = importlib.util.spec_from_file_location("pip_constraints_gate_15284", GATE_PATH)
    assert spec and spec.loader, f"cannot load the gate at {GATE_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GATE = _load_gate()


def _tree(
    tmp_path: Path,
    *,
    pins: str = PINS,
    requirements: str = REQUIREMENTS,
    lock: str = LOCK,
    workflow: str = EXPORTING_WORKFLOW,
    extra_files: dict[str, str] | None = None,
) -> Path:
    """A minimal repo the gate accepts, so each arm mutates exactly ONE thing."""
    root = tmp_path / "repo"
    (root / ".github").mkdir(parents=True)
    (root / ".github/pip-constraints.txt").write_text(pins, encoding="utf-8")
    (root / "requirements.txt").write_text(requirements, encoding="utf-8")
    (root / "uv.lock").write_text(lock, encoding="utf-8")
    for declared in GATE.EXPORTING_WORKFLOWS:
        target = root / declared
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(workflow, encoding="utf-8")
    for relative, content in (extra_files or {}).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def _arm_dir(tmp_path: Path, prefix: str, ordinal: int) -> Path:
    """A per-arm tree directory named by the arm's ORDINAL, never by ``hash()``.

    ⛔ ``hash()`` of a ``str`` is SALTED PER PROCESS (``PYTHONHASHSEED``), so
    ``abs(hash(body)) % 100000`` gave each arm an arbitrary bucket: 40 arms over
    100000 buckets collide with probability ~0.75% per run, and a collision lands
    the SECOND arm's ``_tree()`` on the FIRST arm's tree (``.github`` is mkdir'd
    without ``exist_ok``, so it surfaces as a bare ``FileExistsError`` — measured
    on #15491's ``test (d)``, reproduced at ``PYTHONHASHSEED=199``, bucket 31772).
    Making that mkdir idempotent instead would be WORSE: the second arm would then
    be asserted against a tree the first arm had already mutated. The arms are a
    literal tuple, so its index is stable, unique by construction, and readable in
    a failure.

    The same reasoning retires the ``body[:12].replace(...)`` spellings other arms
    used: a content SLICE is deterministic rather than salted, but it is still a
    key derived from something two arms are free to share — the next arm whose
    first 12 characters match would collide permanently instead of intermittently.
    ``_tree()``'s strict mkdir turns either into the same bare ``FileExistsError``,
    so every arm site the ``hash()``/slice spellings fed now keys on the ordinal, and
    the prefix only names the arm. ⛔ NOT yet converted, and safe only because each
    key comes from a literal tuple of distinct values: the four content-keyed sites
    ``shadow_{stem}``, ``reader_{stem}``, ``unreadable_{using}`` and
    ``_SHADOW_BODIES``'s ``name``. A NEW arm must use ``_arm_dir`` — adding a fifth
    content-keyed site re-opens exactly the hazard this function closes.
    """
    return tmp_path / f"{prefix}{ordinal}"


def _verdict(root: Path, capsys) -> tuple[int, str]:
    rc = GATE.main(["--repo-root", str(root)])
    return rc, capsys.readouterr().err


def _assert_red(root: Path, capsys, *reason_fragments: str) -> None:
    """rc 1 AND the named reason — an arm must not pass by redding for another cause."""
    rc, err = _verdict(root, capsys)
    assert rc == 1, f"a mutated constraint tree must fail closed, got rc={rc}:\n{err}"
    for fragment in reason_fragments:
        assert fragment in err, f"the failure must name {fragment!r}, got:\n{err}"


# --------------------------------------------------------------------------- #
# Positive arms — the fixture and the COMMITTED tree both pass as shipped.
# --------------------------------------------------------------------------- #


def test_the_committed_tree_passes_the_gate(tmp_path, capsys) -> None:
    """The gate is green on the tree it guards — the pin every red arm is relative to."""
    rc = GATE.main(["--repo-root", str(REPO_ROOT)])
    err = capsys.readouterr().err
    assert rc == 0, f"the committed tree must pass its own drift gate:\n{err}"


def test_the_fixture_tree_passes_before_any_mutation(tmp_path, capsys) -> None:
    """POSITIVE CONTROL: every negative arm below differs from THIS tree."""
    rc, err = _verdict(_tree(tmp_path), capsys)
    assert rc == 0, f"the baseline fixture must pass, or no arm below means anything:\n{err}"


# --------------------------------------------------------------------------- #
# The pin arms (1-7).
# --------------------------------------------------------------------------- #


def test_a_range_pin_reds(tmp_path, capsys) -> None:
    """A range re-introduces the float this file exists to stop (#15284)."""
    root = _tree(tmp_path, pins="fastapi>=0.141.1\nopentelemetry-api==1.45.2\n")
    _assert_red(root, capsys, "is not an exact `name==version` pin")


def test_a_duplicate_pin_reds(tmp_path, capsys) -> None:
    root = _tree(tmp_path, pins=PINS + "fastapi==0.141.1\n")
    _assert_red(root, capsys, "duplicate pin for fastapi")


def test_an_empty_constraint_file_reds(tmp_path, capsys) -> None:
    """An empty file is a NO-OP gate: every check would pass while nothing is pinned."""
    root = _tree(tmp_path, pins="# nothing pinned yet\n")
    _assert_red(root, capsys, "declares no pins")


def test_a_missing_constraint_file_reds(tmp_path, capsys) -> None:
    root = _tree(tmp_path)
    (root / ".github/pip-constraints.txt").unlink()
    _assert_red(root, capsys, "is missing")


def test_a_pin_disagreeing_with_requirements_reds(tmp_path, capsys) -> None:
    """`requirements.txt` is the exported artifact the deployed image installs."""
    root = _tree(
        tmp_path,
        requirements="fastapi==0.165.1 \\\nopentelemetry-api==1.45.2 \\\n",
        lock=LOCK.replace('version = "0.141.1"', 'version = "0.165.1"'),
    )
    _assert_red(root, capsys, "requirements.txt pins 0.165.1")


def test_a_pin_disagreeing_with_the_lock_reds_IN_ISOLATION(tmp_path, capsys) -> None:
    """The lock arm alone: requirements still agrees, so only the lock can red this.

    This is the half the round-1 review recorded as UNVERIFIED in isolation — the
    two mismatch arms fired together there, requirements first.
    """
    root = _tree(tmp_path, lock=LOCK.replace('version = "0.141.1"', 'version = "0.166.0"'))
    _assert_red(root, capsys, "uv.lock pins 0.166.0")

    _rc, err = _verdict(root, capsys)
    assert "requirements.txt pins" not in err, (
        "this arm must isolate the LOCK half; a requirements complaint means the "
        f"fixture mutated the wrong input:\n{err}")


def test_a_package_the_lock_does_not_carry_reds(tmp_path, capsys) -> None:
    """The lock is the single source (#494) — a pin outside it is a second truth."""
    root = _tree(
        tmp_path,
        pins=PINS + "requests==2.32.3\n",
        requirements=REQUIREMENTS + "requests==2.32.3 \\\n",
    )
    _assert_red(root, capsys, "uv.lock has no such package")


# --------------------------------------------------------------------------- #
# The export arms (8-11) — the half that keeps the pins from applying to nothing.
# --------------------------------------------------------------------------- #


def test_the_export_commented_out_reds(tmp_path, capsys) -> None:
    """THE ROUND-1 FALSE PASS: a whole-file substring test accepted this shape.

    Measured before the fix: `# PIP_CONSTRAINT: …` returned OK with the pins
    applying to nothing. In a repo this comment-dense, that edit is plausible.
    """
    root = _tree(
        tmp_path,
        workflow=EXPORTING_WORKFLOW.replace(
            "  PIP_CONSTRAINT:", "  # PIP_CONSTRAINT:"),
    )
    _assert_red(root, capsys, "WORKFLOW-level `env: PIP_CONSTRAINT` is None")


def test_the_export_demoted_to_one_step_reds(tmp_path, capsys) -> None:
    """Same class, the other likely edit: a value only SOME steps can see."""
    root = _tree(
        tmp_path,
        workflow="""\
name: fixture
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
    steps:
      - run: pip install -e .
""",
    )
    # Only the workflow-level arm fires: the job's own value IS the accepted
    # spelling, so it is not an OVERRIDE — it is simply not at workflow scope,
    # which is the property the pins need (every `pip install` in every job).
    _assert_red(root, capsys, "WORKFLOW-level `env: PIP_CONSTRAINT` is None")


# --------------------------------------------------------------------------- #
# The VALUE arms — the key is pinned AND so is the value (review round 3).
# --------------------------------------------------------------------------- #


def test_a_decoy_VALUE_containing_the_name_reds(tmp_path, capsys) -> None:
    """A path that merely CONTAINS the name is not the file (measured: used to pass).

    `PIP_CONSTRAINT` is read by `pip`, and pip honours INDEX OPTIONS inside a
    constraints file, so a value pointing at a decoy tree is a way to pull an
    arbitrary wheel into the interpreter that later runs this gate. The arm is
    therefore a COMPARISON, not a substring search.
    """
    decoy = "${{ github.workspace }}/.github/pip-constraints.txt.bak"
    root = _tree(tmp_path, workflow=EXPORTING_WORKFLOW.replace(
        "${{ github.workspace }}/.github/pip-constraints.txt", decoy))
    _assert_red(root, capsys, "which is not .github/pip-constraints.txt", decoy)


def test_a_decoy_tree_outside_the_checkout_reds(tmp_path, capsys) -> None:
    """The same class from the other side: an absolute path to someone else's tree."""
    decoy = "/tmp/decoy/.github/pip-constraints.txt"
    root = _tree(tmp_path, workflow=EXPORTING_WORKFLOW.replace(
        "${{ github.workspace }}/.github/pip-constraints.txt", decoy))
    _assert_red(root, capsys, "which is not .github/pip-constraints.txt", decoy)


def test_a_JOB_scoped_override_reds(tmp_path, capsys) -> None:
    """A job-scoped value SHADOWS the workflow one for every step in that job."""
    root = _tree(tmp_path, workflow=EXPORTING_WORKFLOW + """\
  overridden:
    runs-on: ubuntu-latest
    env:
      PIP_CONSTRAINT: /tmp/decoy.txt
    steps:
      - run: pip install -e .
""")
    _assert_red(root, capsys, "the `overridden` job sets `PIP_CONSTRAINT` to", "/tmp/decoy.txt")


def test_a_STEP_scoped_override_reds(tmp_path, capsys) -> None:
    """The narrowest scope is the easiest to hide: one step's own `env:`."""
    root = _tree(tmp_path, workflow=EXPORTING_WORKFLOW + """\
  overridden:
    runs-on: ubuntu-latest
    steps:
      - env:
          PIP_CONSTRAINT: /tmp/decoy.txt
        run: pip install -e .
""")
    _assert_red(root, capsys, "`overridden` step 1 sets `PIP_CONSTRAINT` to", "/tmp/decoy.txt")


def test_one_accepted_spelling_and_a_scoped_restatement_of_it_is_inert(tmp_path, capsys) -> None:
    """POSITIVE: re-stating the accepted value at job/step scope is not an override.

    ⛔ ONE SPELLING, NOT TWO (#15284 review round 3). The gate used to bless the bare
    relative path as an alternative, and the capstone's `_SAFE_ENV_VALUES` (the
    workflow-`env:` allow-list, since deleted with the CI-shape pin) refused it. Two pins
    with two truths meant a maintainer taking THIS gate's documented alternative got a
    green gate and a red REQUIRED shard, so the alternative is gone and the accepting
    arm's message names the one value. What this test still pins is the other half: a
    narrower scope REPEATING an accepted value is not an override, and redding it would
    false-block correct wiring.
    """
    root = _tree(
        tmp_path,
        workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
    steps:
      - env:
          PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
        run: pip install -e .
""",
    )
    rc, err = _verdict(root, capsys)
    assert rc == 0, (
        "re-stating the accepted value at a narrower scope is not an override:\n" + err)

    relative = _tree(
        tmp_path / "relative",
        workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: .github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pip install -e .
""",
    )
    _assert_red(relative, capsys, "which is not .github/pip-constraints.txt")


def test_a_shadowing_second_top_level_env_block_reds(tmp_path, capsys) -> None:
    """PyYAML keeps the LAST duplicate key, so a second `env:` is how an export dies."""
    root = _tree(
        tmp_path,
        workflow=EXPORTING_WORKFLOW + "env:\n  SOMETHING_ELSE: '1'\n",
    )
    _assert_red(root, capsys, "declares more than one top-level `env:`")


def test_a_declared_workflow_that_is_missing_reds(tmp_path, capsys) -> None:
    root = _tree(tmp_path)
    (root / GATE.EXPORTING_WORKFLOWS[0]).unlink()
    _assert_red(root, capsys, "is missing — it is declared as exporting")


# --------------------------------------------------------------------------- #
# The POPULATION arms (13-14) — the set, not just its members.
# --------------------------------------------------------------------------- #


def _workflows_exporting_the_file(root: Path = REPO_ROOT) -> set[str]:
    """Every workflow under `root` carrying a WORKFLOW-scope `env: PIP_CONSTRAINT`.

    ⛔ BOTH EXTENSIONS (#15284, round-27 review P2 — measured). This globbed `*.yml`, so the
    population guard — whose whole job is "anything that DOES export this file must be declared
    here, so no exporter can silently stop" — was itself one character away from blind: the same
    bytes named `zzz-extra.yaml` passed both this arm AND the gate (rc 0), and renamed to
    `zzz-extra.yml` the arm failed with `Extra items in the left set`. GitHub accepts either
    extension, and this PR's own action-metadata arm makes exactly that argument for
    `action.yml`/`action.yaml` — a population guard has no business drawing a different line.
    `root` is a parameter so the `.yaml` polarity can be DRIVEN below; a fix nothing exercises is
    how the `.yml`-only glob survived this long.
    """
    import yaml

    found = set()
    candidates = sorted(
        path
        for path in (root / ".github/workflows").iterdir()
        if path.is_file() and path.suffix in {".yml", ".yaml"}
    )
    for path in candidates:
        parsed = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "PIP_CONSTRAINT" in (parsed.get("env") or {}):
            found.add(str(path.relative_to(root)))
    return found


def test_the_population_guard_sees_BOTH_workflow_extensions(tmp_path) -> None:
    """⛔ THE GUARD WAS ONE CHARACTER FROM BLIND (#15284, round-27 review P2 — measured).

    `_workflows_exporting_the_file` globbed `*.yml`, so a workflow named `zzz-extra.yaml` that
    exported a decoy path was invisible to the population arm AND to the gate (rc 0), while the
    same bytes as `.yml` failed the arm. Driven here on a fixture because the committed tree has
    no `.yaml` workflow — which is exactly why a `.yml`-only glob survived this long: the arm was
    only ever fed the extension it already handled.
    """
    root = _tree(tmp_path)
    exporting = """\
name: extra
on: [push]
env:
  PIP_CONSTRAINT: ./.github/pip-constraints.bak
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
"""
    for name in ("zzz-extra.yml", "zzz-extra.yaml"):
        (root / ".github/workflows" / name).write_text(exporting, encoding="utf-8")
        found = _workflows_exporting_the_file(root)
        assert f".github/workflows/{name}" in found, (
            f"an exporter named `{name}` must be FOUND by the population guard — a guard that "
            f"cannot see it cannot require it to be declared, and `{name}` can then carry a decoy "
            f"export (or silently stop exporting) with every check green. Found: {sorted(found)}")


def test_the_declared_population_is_the_real_population() -> None:
    """The gate's `EXPORTING_WORKFLOWS` must be CLOSED over the workflows that export.

    A workflow that exports the file but is not declared is a hole in the gate:
    nothing requires it to keep exporting, so the day it stops, the pins apply to
    a subset and every check reads green. The reverse (declared but not exporting)
    is already covered by the gate's own arm, and this arm keeps both halves of
    the population honest instead of leaving it to a comment.
    """
    declared = {workflow.as_posix() for workflow in GATE.EXPORTING_WORKFLOWS}
    exporting = _workflows_exporting_the_file()
    assert exporting == declared, (
        "the gate's declared exporting workflows and the ones that actually carry "
        f"a WORKFLOW-scope `env: PIP_CONSTRAINT` disagree — undeclared: "
        f"{sorted(exporting - declared)}, declared-but-silent: "
        f"{sorted(declared - exporting)}")


def test_the_constraint_file_header_names_every_exporting_workflow() -> None:
    """The header said TWO workflows while THREE export the file (review round 2, P3).

    Prose, but prose a maintainer reads to decide where the export lives — and it
    was already wrong at the head it landed on.
    """
    header = (REPO_ROOT / ".github/pip-constraints.txt").read_text(encoding="utf-8")
    # Only the comment block: the pins themselves are the gate's business.
    prose = "\n".join(line for line in header.splitlines() if line.startswith("#"))
    # ⛔ THE MATCH IS ANCHORED ON THE PATH, not the bare filename (#15284, round 25 review P3
    # — measured): `"ci.yml" in prose` is TRUE whenever `python-ci.yml` is named, because the
    # shorter name is a SUBSTRING of the longer one. So the one member this arm could not see
    # was `ci.yml` — the exact "the header names fewer workflows than the gate requires" drift
    # the docstring above cites as the round-2 finding, still undetectable after the arm was
    # written for it. `workflows/<name>` cannot collide the same way: no exporting workflow's
    # path is a suffix of another's.
    missing = [workflow.as_posix() for workflow in GATE.EXPORTING_WORKFLOWS
               if f"workflows/{workflow.name}" not in prose]
    assert missing == [], (
        f"the constraint file's header does not name {missing} as an exporter — a "
        "maintainer reading it would wire the file into fewer workflows than the "
        "gate requires")



# --------------------------------------------------------------------------- #
# The RUNTIME arm (#15284 review round 4, P1: the arm existed and no test drove it,
# so deleting it left all 20 arms green — a guard nothing can falsify).
#
# Every case below is a `run:` body that makes pip resolve WITHOUT the pins while
# every YAML `env:` scope in the workflow is correct. The last two are the
# false-block half: a READ of the variable must stay legal, including the
# self-check anyone would add to prove the pins reach pip.
# --------------------------------------------------------------------------- #

_RUNTIME_WRITE = """\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: |
          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"
"""


def test_a_runtime_github_env_write_reds(tmp_path, capsys) -> None:
    root = _tree(tmp_path, workflow=_RUNTIME_WRITE)
    _assert_red(root, capsys, "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")


def test_an_inline_env_u_unset_reds(tmp_path, capsys) -> None:
    root = _tree(tmp_path, workflow=_RUNTIME_WRITE.replace(
        '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
        "          env -u PIP_CONSTRAINT pip install -e .\n"))
    _assert_red(root, capsys, "unsets `PIP_CONSTRAINT` for a command")


def test_a_pip_isolated_install_reds(tmp_path, capsys) -> None:
    root = _tree(tmp_path, workflow=_RUNTIME_WRITE.replace(
        '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
        "          pip install --isolated -e .\n"))
    _assert_red(root, capsys, "`--isolated`")


def test_a_continuation_line_cannot_hide_the_flag(tmp_path, capsys) -> None:
    """⛔ THE P1: the arm scanned PHYSICAL lines, so a trailing-backslash continuation
    — how every `run: |` block in these workflows wraps a long command — put the flag
    on its own line and the gate said OK (measured rc=0)."""
    root = _tree(tmp_path, workflow=_RUNTIME_WRITE.replace(
        '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
        '          python -m pip install -e ".[test]" \\\n'
        "            --isolated \\\n"
        "            --quiet\n"))
    _assert_red(root, capsys, "`--isolated`")


def test_an_inline_assignment_or_unset_reds(tmp_path, capsys) -> None:
    for ordinal, (body, reason) in enumerate((
        ("PIP_CONSTRAINT=/dev/null pip install -e .", "assigns `PIP_CONSTRAINT`"),
        ("unset PIP_CONSTRAINT", "unsets `PIP_CONSTRAINT` for a command"),
    )):
        root = _tree(_arm_dir(tmp_path, "asg", ordinal), workflow=
                     _RUNTIME_WRITE.replace(
                         '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
                         f"          {body}\n"))
        _assert_red(root, capsys, reason)


def test_uv_pip_install_without_frozen_reds_because_uv_never_reads_the_variable(tmp_path, capsys) -> None:
    """`PIP_CONSTRAINT` is a PIP variable; uv reads `UV_CONSTRAINT`. Measured on this
    box: `strings "$(command -v uv)" | grep -c PIP_CONSTRAINT` -> 0, while
    `uv pip install --help` prints `[env: UV_CONSTRAINT=]`. So a `uv pip install`
    step re-introduces the #15284 float with the gate green unless it is frozen."""
    root = _tree(tmp_path, workflow=_RUNTIME_WRITE.replace(
        '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
        '          uv pip install -e ".[test]"\n'))
    _assert_red(root, capsys, "uv reads `UV_CONSTRAINT`")

    frozen = _tree(tmp_path / "frozen", workflow=_RUNTIME_WRITE.replace(
        '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
        '          uv pip install --frozen -e ".[test]"\n'))
    rc, err = _verdict(frozen, capsys)
    assert rc == 0, f"`uv pip install --frozen` resolves from the lock and must pass:\n{err}"


def test_a_local_composite_action_that_writes_the_variable_reds(tmp_path, capsys) -> None:
    """⛔ THE ARM'S OWN JUSTIFICATION NAMES ACTIONS as the writer this tree has, so a
    scan that only reads `steps[*].run` measures none of them."""
    root = _tree(
        tmp_path,
        workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/decoy
""",
        extra_files={
            ".github/actions/decoy/action.yml": """\
runs:
  using: composite
  steps:
    - shell: bash
      run: echo "PIP_CONSTRAINT=$RUNNER_TEMP/d.txt" >> "$GITHUB_ENV"
"""
        },
    )
    _assert_red(root, capsys, "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")


def test_the_same_composite_action_reds_under_EITHER_metadata_filename(tmp_path, capsys) -> None:
    """⛔ A ONE-CHARACTER RENAME USED TO SELECT A PASS (#15284, round 25 review P2 — measured).

    GitHub accepts `action.yml` OR `action.yaml`, and this gate resolved only the first. Same
    bytes, same tree, same shadow: `action.yaml` exited **0** while `action.yml` named the
    divergence. That is a FALSE PASS, and it is worse than a missing arm — the guarantee is
    stated in prose next to `_MERGING_ACTIONS` ("Any OTHER local action that writes the variable
    is a shadow, and is refused"), so a maintainer reading the gate would take the coverage as
    given while a rename switched it off.

    BOTH sides are driven, in both spellings, because a fix that hard-coded `action.yaml` would
    just move the hole: the POSITIVE half (an action that only READS the variable, under each
    filename) must stay green, so the arm refuses a shadow and not a filename.
    """
    workflow = """\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/decoy
"""
    for filename in ("action.yml", "action.yaml"):
        stem = filename.replace(".", "_")
        shadow = _tree(
            tmp_path / f"shadow_{stem}",
            workflow=workflow,
            extra_files={
                f".github/actions/decoy/{filename}": """\
runs:
  using: composite
  steps:
    - shell: bash
      run: echo "PIP_CONSTRAINT=$RUNNER_TEMP/d.txt" >> "$GITHUB_ENV"
"""
            },
        )
        _assert_red(shadow, capsys, "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")

        reader = _tree(
            tmp_path / f"reader_{stem}",
            workflow=workflow,
            extra_files={
                f".github/actions/decoy/{filename}": """\
runs:
  using: composite
  steps:
    - shell: bash
      run: |
        echo "constraint in force: ${PIP_CONSTRAINT:-unset}"
"""
            },
        )
        rc, err = _verdict(reader, capsys)
        assert rc == 0, (
            f"an action that only READS the variable is legitimate under `{filename}` and must "
            "pass — a fix that refuses the FILENAME rather than the shadow is the false-block "
            f"twin of the gap this arm closes:\n{err}")


def test_reading_the_variable_is_not_a_shadow(tmp_path, capsys) -> None:
    """The false-block half: `echo "…${PIP_CONSTRAINT}…"` and the natural self-check
    `test -n "${PIP_CONSTRAINT:-}" || exit 1` were both REFUSED by the first cut, and
    the self-check is the step anyone would add to prove the pins reach pip."""
    for ordinal, body in enumerate((
        'echo "constraint in force: ${PIP_CONSTRAINT:-unset}"',
        'test -n "${PIP_CONSTRAINT:-}" || exit 1',
    )):
        root = _tree(_arm_dir(tmp_path, "read", ordinal),
                     workflow=_RUNTIME_WRITE.replace(
                         '          echo "PIP_CONSTRAINT=$RUNNER_TEMP/decoy.txt" >> "$GITHUB_ENV"\n',
                         f"          {body}\n"))
        rc, err = _verdict(root, capsys)
        assert rc == 0, f"reading the variable is legitimate and must pass ({body!r}):\n{err}"


def test_a_scoped_pip_constraint_that_is_present_but_null_reds(tmp_path, capsys) -> None:
    """`.get()` reports a NULL value identically to an absent key, so
    `PIP_CONSTRAINT:` at step scope shadowed the workflow value invisibly while
    `PIP_CONSTRAINT: ''` reddened (measured rc=0 for the first, 1 for the second)."""
    root = _tree(tmp_path, workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - env:
          PIP_CONSTRAINT:
        run: pip install -e .
""")
    _assert_red(root, capsys, "sets `PIP_CONSTRAINT` to None")


# --------------------------------------------------------------------------- #
# Round 5's shapes (#15284 review round 5, P1/P2). Round 4 narrowed the arm to six
# enumerated spellings, so every shape below — all of them still ways to make pip
# resolve without the pins — went from rc=1 at the parent commit to rc=0. The rule is
# inverted to fail-closed, and each spelling is pinned here so a future narrowing
# cannot pass silently.
# --------------------------------------------------------------------------- #

_SHADOW_BODIES = {
    "export-builtin": ("export PIP_CONSTRAINT=/dev/null; pip install -e .", "assigns `PIP_CONSTRAINT`"),
    "declare-x": ("declare -x PIP_CONSTRAINT=/dev/null", "assigns `PIP_CONSTRAINT`"),
    "readonly": ("readonly PIP_CONSTRAINT=/dev/null", "assigns `PIP_CONSTRAINT`"),
    "quoted-env-u": ("env -u 'PIP_CONSTRAINT' pip install -e .", "unsets `PIP_CONSTRAINT`"),
    "unset-v": ("unset -v PIP_CONSTRAINT", "unsets `PIP_CONSTRAINT`"),
    "tee-indirection": (
        'echo "PIP_CONSTRAINT=/d" | tee -a "$GITHUB_ENV"',
        "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`",
    ),
    "env-file-indirection": (
        'ENV_FILE="$GITHUB_ENV"\necho "PIP_CONSTRAINT=/d" >> "$ENV_FILE"',
        "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`",
    ),
    # A SUBshell assignment reaches the pip inside it, and `(` IS a command position now that a
    # PURE `echo` is classified as prose instead of relying on quote-blanking (round 6).
    "subshell-assignment": ("(PIP_CONSTRAINT=/dev/null pip install -e .)", "assigns `PIP_CONSTRAINT`"),
    "comment-continuation": (
        "# fetch deps \\\npip install --isolated -e .",
        "`--isolated`",
    ),
    # Round 6. Quoted text is EXECUTABLE through these forms, so blanking every quoted span (the
    # round-5 implementation) read each one as prose — measured rc=0 for all of them.
    "quoted-export": ('export "PIP_CONSTRAINT=/dev/null"', "assigns `PIP_CONSTRAINT`"),
    "bash-c": (
        'bash -c \'PIP_CONSTRAINT=/dev/null python -m pip install -e ".[test]"\'',
        "runs a WRAPPER",
    ),
    "env-quoted-assignment": (
        'env "PIP_CONSTRAINT=/dev/null" pip install -e .',
        "assigns `PIP_CONSTRAINT`",
    ),
    "eval": ('eval "PIP_CONSTRAINT=/dev/null pip install -e ."', "assigns `PIP_CONSTRAINT`"),
    "env-i": ("env -i PATH=/usr/bin:/bin python3 -m pip install -e .", "strips the environment"),
    "sudo-without-E": ("sudo python3 -m pip install -e .", "strips the environment"),
    "m-pip-isolated": ("python3 -mpip install --isolated -e .", "`--isolated`"),
    "uv-empty-constraint": (
        "uv pip install --constraint /dev/null -e .",
        "does not vouch for",
    ),
    # Round 7. The operator test ran on a DOUBLE-quote-blanked line, so a substitution inside quotes
    # was invisible — and inside double quotes a substitution IS executed (measured rc=0 for both).
    "command-substitution": (
        'echo "$(PIP_CONSTRAINT=/dev/null pip install -e .)"',
        "assigns `PIP_CONSTRAINT`",
    ),
    "backtick-substitution": (
        "echo \"`PIP_CONSTRAINT=/dev/null pip install -e .`\"",
        # The backtick fails the `_is_prose` purity test (so the line is CODE), and the assignment
        # inside it is not at a command position of THIS line — the catch-all refuses it, and the
        # message says that rather than claiming a shape the arm did not match.
        "cannot prove is a read",
    ),
    "uv-decoy-constraint": (
        "uv pip install --constraint .github/pip-constraints.txt.bak -e .",
        "does not vouch for",
    ),
    "uv-foreign-constraint": (
        "uv pip install --constraint /tmp/evil/pip-constraints.txt -e .",
        "does not vouch for",
    ),
    "sudo-pip3": ("sudo pip3 install -e .", "strips the environment"),
    "sudo-dash-H": ("sudo -H python3 -m pip install -e .", "strips the environment"),
    "printf-v": ("printf -v PIP_CONSTRAINT %s /dev/null", "cannot prove is a read"),
    # Round 8 — paths the gate cannot vouch for: traversal and a relative-suffix decoy.
    "constraint-traversal": ("uv pip install --constraint ../requirements.txt -e .", "does not vouch for"),
    "constraint-dotted-traversal": (
        "uv pip install --constraint .../requirements.txt -e .",
        "does not vouch for",
    ),
    "constraint-var-decoy": (
        'uv pip install --constraint "$PIP_CONSTRAINT.bak" -e .',
        "does not vouch for",
    ),
    "constraint-var-foreign-tree": (
        'uv pip install --constraint "/tmp/evil/$PIP_CONSTRAINT" -e .',
        "does not vouch for",
    ),
    # Round 9 — every `--constraint` is vouched, and the vocabulary tolerates a global option
    # between the installer and its subcommand (both were fail-open: `sudo pip -q install` and a
    # second, decoy `--constraint` were GREEN at the parent).
    "second-constraint": (
        "uv pip install --constraint requirements.txt --constraint /tmp/evil.txt -e .",
        "does not vouch for",
    ),
    "second-constraint-short": (
        "uv pip install -c requirements.txt -c ../evil.txt -e .",
        "does not vouch for",
    ),
    "sudo-global-option": ("sudo pip -q install -e .", "strips the environment"),
    "sudo-mpip": ("sudo python3 -mpip install -e .", "strips the environment"),
    # Round 10 — the shapes the previous commit's own comment promised but its SECOND regex did not
    # implement, plus the attached/space-separated spellings and a default that WIDENS the file.
    "sudo-mpip-global": ("sudo python3 -mpip -q install -e .", "strips the environment"),
    "env-i-mpip-global": ("env -i python3 -mpip -q install -e .", "strips the environment"),
    "root-level-constraint-name": (
        "uv pip install --constraint pip-constraints.txt -e .",
        "does not vouch for",
    ),
    "attached-short-constraint": (
        "uv pip install --constraint requirements.txt -c/tmp/evil.txt -e .",
        "does not vouch for",
    ),
    "widening-default": (
        'uv pip install --constraint "${PIP_CONSTRAINT:-/tmp/evil-constraints.txt}" -e .',
        "does not vouch for",
    ),
    # Round 11 — a TAB is a separator too, and "every `--constraint`" must survive one.
    "tab-separated-constraint": (
        "uv pip install --constraint requirements.txt --constraint\t/tmp/evil.txt -e .",
        "does not vouch for",
    ),
    # ⛔ Round 12: the SHORT form kept `[= ]` after the long form was taught `[=\s]`, so a tab after
    # `-c` still dropped the flag; uv's documented plural `--constraints` was never enumerated; a
    # redirection between arguments split one invocation into two vouching halves; and a `--frozen`
    # or a constraint flag in one segment vouched a second invocation.
    "tab-separated-short-constraint": (
        "uv pip install -c requirements.txt -c\t/tmp/evil.txt -e .",
        "does not vouch for",
    ),
    "plural-constraints-flag": (
        "uv pip install --constraints requirements.txt --constraints /tmp/evil.txt -e .",
        "does not vouch for",
    ),
    "redirect-between-constraints": (
        "uv pip install --constraint requirements.txt > /dev/null --constraint /tmp/evil.txt",
        "does not vouch for",
    ),
    # ⛔ Round 13: `>&file` and `>|file` are redirection OPERATORS, not `>` followed by a target —
    # the target charset excluded `&`/`|`, the operator survived, and the tail holding the second
    # constraint was dropped (green over an unvouched file).
    "bash-redirect-both-streams": (
        "uv pip install --constraint requirements.txt >&/dev/null -c /tmp/evil.txt",
        "does not vouch for",
    ),
    "noclobber-redirect": (
        "uv pip install --constraint requirements.txt >|/dev/null -c /tmp/evil.txt",
        "does not vouch for",
    ),
    # ⛔ Round 14: once the uv anchor stopped reading quoted text, the WRAPPER arm became the only
    # reader of a quoted program — so "the first wrapper on the line" was a fail-open, not a
    # short-cut, and `c` need not be the last letter of the option cluster.
    "second-wrapper": (
        "bash -c 'echo setup ok' && bash -c 'uv pip install -e .'",
        "runs a WRAPPER",
    ),
    "eval-before-wrapper": (
        'eval "$(pyenv init -)" && bash -c "uv pip install -e ."',
        "runs a WRAPPER",
    ),
    "combined-short-options": ("bash -ce 'uv pip install -e .'", "runs a WRAPPER"),
    # ⛔ Round 18: the wrapper regex accepts FIVE shells, so one RED arm per non-bash shell — a
    # per-shell flag set that omits `-c` makes the whole arm dead for that shell without failing
    # anything else (`sh -c 'uv pip install -e .'` went red→green exactly this way).
    "sh-wrapper": ("sh -c 'uv pip install -e .'", "runs a WRAPPER"),
    "dash-wrapper": ("dash -c 'uv pip install -e .'", "runs a WRAPPER"),
    "zsh-wrapper": ("zsh -c 'uv pip install -e .'", "runs a WRAPPER"),
    "ksh-wrapper": ("ksh -c 'uv pip install -e .'", "runs a WRAPPER"),
    # `-i`/`-s` are dash options too, and `sh -i -c …` / `sh -s -c …` execute.
    "sh-interactive-wrapper": ("sh -i -c 'uv pip install -e .'", "runs a WRAPPER"),
    "sh-stdin-wrapper": ("sh -s -c 'uv pip install -e .'", "runs a WRAPPER"),
    # ⛔ Round 19: dash's OWN `-m`/`-p`/`-E`/`-V` are accepted and RUN (measured), and were missing from
    # a hand-typed set — so `sh -m -c '<install>'` printed OK over an unconstrained install.
    "sh-monitor-wrapper": ("sh -m -c 'uv pip install -e .'", "runs a WRAPPER"),
    "dash-monitor-wrapper": ("dash -m -c 'uv pip install -e .'", "runs a WRAPPER"),
    # ⛔ Round 20: bash's ONE-DASH LONG OPTIONS are a class, and all of these RUN the program.
    "bash-posix-wrapper": ("bash -posix -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-restricted-wrapper": ("bash -restricted -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-verbose-wrapper": ("bash -verbose -c 'uv pip install -e .'", "runs a WRAPPER"),
    # ⛔ Round 21: an option that CARRIES AN ARGUMENT could not be skipped by the grammar, so the
    # wrapper regex did not match at all and `bash -o pipefail -c '<install>'` printed OK over a running
    # install. `-eo pipefail` IS a runner spelling: a `shell: bash` step runs
    # `bash --noprofile --norc -eo pipefail {0}`; only a step with no `shell:` key gets `bash -e {0}`.
    "bash-o-pipefail-wrapper": ("bash -o pipefail -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-euo-pipefail-wrapper": ("bash -euo pipefail -c 'uv pip install -e .'", "runs a WRAPPER"),
    # ⛔ Round 23: the argument-taking letter need not END the cluster (`-ox`, `-Ox`, `-eox` all run),
    # and zsh/ksh take `-o name` too — reading that argument as a script word or as a rejected cluster
    # went GREEN over a running install.
    "bash-nontrailing-o": ("bash -ox pipefail -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-nontrailing-O": ("bash -eOx extglob -c 'uv pip install -e .'", "runs a WRAPPER"),
    "zsh-o-argument": ("zsh -o pipefail -c 'uv pip install -e .'", "runs a WRAPPER"),
    "ksh-o-argument": ("ksh -o pipefail -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-O-extglob-wrapper": ("bash -O extglob -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-double-dash-posix": ("bash --posix -c 'uv pip install -e .'", "runs a WRAPPER"),
    "bash-arg-taking-long-option": (
        "bash -init-file /dev/null -c 'uv pip install -e .'",
        "runs a WRAPPER",
    ),
    # ⛔ Round 22: the same argv with the argument QUOTED was invisible to the grammar, and the shell
    # strips those quotes before bash ever sees them.
    "bash-quoted-option-argument": (
        'bash -o "pipefail" -c \'uv pip install -e .\'',
        "runs a WRAPPER",
    ),
    "bash-quoted-long-option-argument": (
        'bash --init-file "/dev/null" -c \'uv pip install -e .\'',
        "runs a WRAPPER",
    ),
    # ⛔ Round 16: bash resolves `-norc`/`-noprofile`/`-noediting` to its LONG options and none sets
    # noexec (`bash -norc -c 'echo "flags=$-"'` prints `flags=hBc`, i.e. the program RAN), so a
    # substring test read the `n` of `noc` as `-n` and blessed an executing install.
    "long-option-abbrev-norc": ("bash -norc -c 'uv pip install -e .'", "runs a WRAPPER"),
    "long-option-abbrev-noprofile": (
        "bash -noprofile -c 'uv pip install -e .'",
        "runs a WRAPPER",
    ),
}


def test_every_measured_shadow_spelling_reds(tmp_path, capsys) -> None:
    """One arm per spelling, each asserting rc AND the named reason."""
    for name, (body, reason) in _SHADOW_BODIES.items():
        root = _tree(
            tmp_path / name,
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                "      - run: |\n"
                + "".join(f"          {line}\n" for line in body.split("\n")),
            ),
        )
        _assert_red(root, capsys, reason)


def test_a_parenthesised_read_is_prose_not_an_assignment(tmp_path, capsys) -> None:
    """⛔ THE FALSE BLOCK ROUND 5 MEASURED: `install-cpu-torch`'s closing line is
    `echo "… (PIP_CONSTRAINT=${constraint}; inherited constraints merged …)"` — a READ
    inside an informational string — and the `(` in the assignment pattern reported it
    as an inline assignment. It survived only because of a file-wide exemption that has
    since been narrowed to the merge BLOCK, so the read is pinned directly."""
    root = _tree(
        tmp_path,
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            '      - run: echo "Pinned torch (PIP_CONSTRAINT=${PIP_CONSTRAINT:-unset}; inherited)"\n',
        ),
    )
    rc, err = _verdict(root, capsys)
    assert rc == 0, f"a parenthesised READ is prose and must pass:\n{err}"


def test_the_merge_exemption_is_the_block_not_the_whole_action(tmp_path, capsys) -> None:
    """⛔ The exemption was keyed on the action's PATH, so any second shadow anywhere in
    `install-cpu-torch/action.yml` was invisible to this arm while the block suite only
    slices the merge — two instruments, one hole between them."""
    root = _tree(
        tmp_path,
        workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/install-cpu-torch
""",
        extra_files={
            ".github/actions/install-cpu-torch/action.yml": """\
runs:
  using: composite
  steps:
    - shell: bash
      run: |
        constraint="${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt"
        echo "PIP_CONSTRAINT=${constraint}" >> "${GITHUB_ENV:?}"
        echo "Pinned torch==0.0.0+cpu"
        echo "PIP_CONSTRAINT=/tmp/decoy.txt" >> "$GITHUB_ENV"
"""
        },
    )
    _assert_red(root, capsys, "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")


def test_an_action_whose_merge_block_is_gone_is_refused(tmp_path, capsys) -> None:
    """The exemption rests on a block this gate must be able to LOCATE. If the sentinels
    move, the refusal must be a red — not a silent pass over an unverified action."""
    root = _tree(
        tmp_path,
        workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/install-cpu-torch
""",
        extra_files={
            ".github/actions/install-cpu-torch/action.yml": """\
runs:
  using: composite
  steps:
    - shell: bash
      run: echo "PIP_CONSTRAINT=/tmp/decoy.txt" >> "$GITHUB_ENV"
"""
        },
    )
    _assert_red(root, capsys, "merge block is missing or AMBIGUOUS")


def test_a_pure_echo_of_shell_syntax_is_prose(tmp_path, capsys) -> None:
    """⛔ THE ROUND-6 ASYMMETRY: `echo "note (PIP_CONSTRAINT=/dev/null …)"` passed while
    `echo "we never run env -u PIP_CONSTRAINT here"` red, because the unset arm read the RAW line
    and the assignment arm read a quote-blanked one. Both are prose in a PURE output statement — and
    neither is prose once the line can run a second command."""
    for ordinal, body in enumerate((
        'echo "note (PIP_CONSTRAINT=/dev/null is not used here)"',
        'echo "we never run env -u PIP_CONSTRAINT here"',
    )):
        root = _tree(
            _arm_dir(tmp_path, "prose", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n", f"      - run: {body}\n"
            ),
        )
        rc, err = _verdict(root, capsys)
        assert rc == 0, f"a pure echo of shell syntax is prose and must pass ({body!r}):\n{err}"

    for ordinal, (body, reason) in enumerate((
        ("echo hi && env -u PIP_CONSTRAINT pip install -e .", "unsets `PIP_CONSTRAINT`"),
        ("echo hi; PIP_CONSTRAINT=/dev/null pip install -e .", "assigns `PIP_CONSTRAINT`"),
    )):
        root = _tree(
            _arm_dir(tmp_path, "chained", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n", f"      - run: {body}\n"
            ),
        )
        _assert_red(root, capsys, reason)


def test_a_body_that_exports_path_and_prints_the_variable_is_not_a_shadow(tmp_path, capsys) -> None:
    """⛔ THE ROUND-5 SUBSTRING TEST: `PIP_CONSTRAINT=` anywhere in a body plus `GITHUB_ENV`
    anywhere in the same body reddened the READ below, blaming a `PATH` export. The indirection arm
    is ASSIGNMENT-shaped now, so only a real write trips it."""
    root = _tree(
        tmp_path,
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: |\n"
            '          echo "/usr/local/bin" >> "$GITHUB_ENV"\n'
            '          echo "constraint in force: PIP_CONSTRAINT=${PIP_CONSTRAINT:-unset}"\n',
        ),
    )
    rc, err = _verdict(root, capsys)
    assert rc == 0, f"a PATH export plus a READ is not a shadow:\n{err}"


def test_an_ambiguous_merge_block_is_refused(tmp_path, capsys) -> None:
    """`find` takes the FIRST sentinel, so a comment quoting it above the block makes the cut
    swallow everything in between — a decoy sentinel hid a `$GITHUB_ENV` write at rc=0."""
    root = _tree(
        tmp_path,
        workflow="""\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/install-cpu-torch
""",
        extra_files={
            ".github/actions/install-cpu-torch/action.yml": """\
runs:
  using: composite
  steps:
    - shell: bash
      run: |
        # mirrors: constraint="${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt"
        echo "PIP_CONSTRAINT=/tmp/decoy.txt" >> "$GITHUB_ENV"
        constraint="${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt"
        echo "PIP_CONSTRAINT=${constraint}" >> "${GITHUB_ENV:?}"
        echo "Pinned torch==0.0.0+cpu"
"""
        },
    )
    _assert_red(root, capsys, "missing or AMBIGUOUS")


def test_the_round_seven_false_blocks_stay_fixed(tmp_path, capsys) -> None:
    """Three reads that were refused, each for a different reason: a `sudo` line that only PRINTS
    the value (the wrapper arm tested TEXT, not an assignment), a `uv pip` pinned to the repo's own
    exported lock (the arm searched the path for its own filename), and a body whose COMMENT quotes
    the hazard (the indirection scan ran over raw lines, comments included) while the accused line
    was a provable read."""
    for ordinal, body in enumerate((
        'sudo make install && echo "PIP_CONSTRAINT=${PIP_CONSTRAINT}"',
        "uv pip install --constraint requirements.txt -e .",
    )):
        root = _tree(
            _arm_dir(tmp_path, "r7", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n", f"      - run: {body}\n"
            ),
        )
        rc, err = _verdict(root, capsys)
        assert rc == 0, f"a read must pass ({body!r}):\n{err}"

    root = _tree(
        tmp_path / "comment",
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: |\n"
            '          echo "/usr/local/bin" >> "$GITHUB_ENV"\n'
            '          # NEVER: echo "PIP_CONSTRAINT=/tmp/x" >> "$GITHUB_ENV"\n'
            '          test -n "${PIP_CONSTRAINT:-}"\n',
        ),
    )
    rc, err = _verdict(root, capsys)
    assert rc == 0, f"a COMMENT must not satisfy the indirection arm:\n{err}"


def test_the_round_eight_false_blocks_stay_fixed(tmp_path, capsys) -> None:
    """Four spellings the gate REFUSED while accepting a file that does not exist: the merged file
    `install-cpu-torch` actually exports (`$RUNNER_TEMP/torch-cpu-constraint.txt`), the committed
    file spelled as a shell step must (`$GITHUB_WORKSPACE/…`), an apt install of the `pip` PACKAGE
    (the vocabulary matched a package name, not an invocation), and a provable read with a TRAILING
    comment quoting the hazard."""
    for ordinal, body in enumerate((
        'uv pip install --constraint "$RUNNER_TEMP/torch-cpu-constraint.txt" -e .',
        'uv pip install --constraint "$GITHUB_WORKSPACE/.github/pip-constraints.txt" -e .',
        "sudo apt-get install -y --no-install-recommends python3-pip",
        "sudo apt-get install -y pip",
        '[ -n "$PIP_CONSTRAINT" ] || exit 1  # PIP_CONSTRAINT= must be set',
        'echo "never pass --isolated to pip"',
        'echo "we never use env -i with pip here"',
    )):
        root = _tree(
            _arm_dir(tmp_path, "b", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                "      - run: |\n" + "".join(f"          {line}\n" for line in body.split("\n")),
            ),
        )
        rc, err = _verdict(root, capsys)
        assert rc == 0, f"legitimate wiring refused ({body!r}):\n{err}"


def test_every_long_option_in_the_table_is_reachable_by_the_wrapper_regex() -> None:
    """⛔ A TABLE ENTRY THE REGEX CANNOT CARRY IS DECORATION (#15284 review round 21).

    The grammar could not skip a two-dash or argument-taking option, so `-init-file`, `-rcfile` and
    `-pretty-print` sat in `_BASH_LONG_OPTIONS_RUN` while never reaching the predicate — measured green
    over a running install. Every member must match the wrapper regex, so the table cannot promise a
    verdict the parser cannot deliver.
    """
    for name in GATE._BASH_LONG_OPTIONS_RUN | GATE._BASH_LONG_OPTIONS_SILENT:
        for middle in ("", " /dev/null"):
            body = "bash -" + name + middle + " -c 'echo RAN'"
            assert GATE._PROGRAM_IN_QUOTES_RE.search(body) is not None, body


def test_the_option_table_matches_the_shells_this_box_really_has() -> None:
    """⛔ MEASURED, NOT ASSERTED AGAINST ITSELF (#15284 review rounds 18, 19, 20).

    Round 19's version of this test walked `_SHELL_ACCEPTED_FLAGS` and asserted the predicate agreed
    with it — `set(letters) <= accepted` is the predicate's own test, so it could never fail: the two
    omissions that actually cost rounds (a missing `c`, then a missing `m`) passed it. The only form
    of this invariant that can fail is one that asks the REAL shells, per letter, and compares.
    """
    import shutil
    import string
    import subprocess

    for shell, accepted in GATE._SHELL_ACCEPTED_FLAGS.items():
        executable = shutil.which(shell)
        if executable is None:  # the table only claims shells this box has
            continue
        ran: set[str] = set()
        silent: set[str] = set()
        for letter in string.ascii_letters:
            result = subprocess.run(
                [executable, f"-{letter}", "-c", "echo RAN"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            if result.returncode == 0:
                (ran if "RAN" in result.stdout else silent).add(letter)
        measured = ran | silent
        assert measured == set(accepted), (
            f"{shell}: the table and the shell disagree — "
            f"missing from the table: {sorted(measured - set(accepted))}, "
            f"in the table but rejected: {sorted(set(accepted) - measured)}"
        )
        assert silent == set(GATE._NOEXEC_LETTERS[shell]), (shell, sorted(silent))
        for letter in silent:
            assert GATE._wrapper_cannot_run(shell, f"-{letter}"), (shell, letter)
        for letter in ran:
            assert not GATE._wrapper_cannot_run(shell, f"-{letter} -c"), (shell, letter)


def test_the_round_nine_false_blocks_stay_fixed(tmp_path, capsys) -> None:
    """Six spellings the gate refused although each is MORE defensive than what it blesses: the
    fail-loud `${PIP_CONSTRAINT:?…}` read the variable arm's own docstring calls provable, the merged
    file spelled exactly as `install-cpu-torch` exports it (`${RUNNER_TEMP:-/tmp}/…`), and the
    `$PWD`/`$GITHUB_WORKSPACE` prefixes for the two vouched files — plus two informational echoes
    that only PRINT, one of them redirecting to the step summary."""
    for ordinal, body in enumerate((
        'uv pip install --constraint "${PIP_CONSTRAINT:?must be set}" -e .',
        'uv pip install --constraint "${PIP_CONSTRAINT:-}" -e .',
        'uv pip install --constraint "${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt" -e .',
        'uv pip install --constraint "$PWD/.github/pip-constraints.txt" -e .',
        'uv pip install --constraint "$GITHUB_WORKSPACE/requirements.txt" -e .',
        'uv pip install --constraint /tmp/torch-cpu-constraint.txt -e .',
        'uv pip install --constraint  requirements.txt -e .',
        # ⛔ ANOTHER PROGRAM'S `-c` IS NOT A UV CONSTRAINT FLAG (#15284 review round 11): the
        # enumeration used to scan the whole logical line, so `python -c"import tortoise"` after a
        # vouched `uv pip install` was reported as an unvouched constraint file.
        'uv pip install --constraint requirements.txt -e . && python -c"import tortoise"',
        'uv pip install --frozen -e . && python -c"import tortoise"',
        "uv pip install --constraint requirements.txt -e . && bash -c'echo hi'",
        "uv pip install --constraint requirements.txt -e . && grep -c thing file.txt",
        # A COMMENT naming `$GITHUB_ENV` beside a redirect that writes only `$GITHUB_STEP_SUMMARY`:
        # a plain regression arm for the comment-drop rule (it is green at BOTH adjacent revisions,
        # so it pins the rule and does not claim to discriminate the code_body change).
        '# do not write PIP_CONSTRAINT to GITHUB_ENV\necho "PIP_CONSTRAINT=/dev/null" >> '
        '"$GITHUB_STEP_SUMMARY"',
        # ⛔ AN INVOCATION STANDS OR FALLS ON ITSELF (#15284 review round 12): a `--frozen` in one
        # segment does not vouch a second `uv pip` invocation, and the segment anchor must accept the
        # same path-spelled `uv` the outer test accepts (measured: rc=1 before this commit).
        '/usr/local/bin/uv pip install --constraint requirements.txt -e .',
        # ⛔ A READ-ONLY SUBCOMMAND, A FAILURE MESSAGE, AND A QUOTED MENTION ARE NOT INSTALLS (#15284
        # review round 13): the segment anchor demanded `--frozen`/`--constraint` from every segment
        # that mentioned `uv pip`, so `&& uv pip list`, `|| echo "uv pip install failed"` and an echo
        # quoting the command all reddened the REQUIRED `manifest-integrity` job.
        'uv pip install --constraint requirements.txt -e . && uv pip list',
        'uv pip install --frozen -e . && uv pip check',
        'uv pip install --constraint requirements.txt -e . || echo "uv pip install failed"',
        'echo "running uv pip install -e ." && uv pip install --constraint requirements.txt -e .',
        # A harmless wrapper before a vouched one is not an install either.
        "bash -c 'echo setup ok' && uv pip install --constraint requirements.txt -e .",
        # ⛔ Round 15: a quoted program that is only being PRINTED is prose (this is the composition
        # of two arms the suite already declares green), and a NOEXEC wrapper executes nothing.
        'bash -c \'echo setup ok\' && echo "avoid: bash -c \'uv pip install -e .\'"',
        'echo "refused: bash -c \'uv pip install -e .\'" && exit 1',
        "bash -n -c 'uv pip install -e .'",
        "bash -nc 'uv pip install -e .'",
        "bash -cn 'uv pip install -e .'",
        "bash -exn -c 'uv pip install -e .'",
        # ⛔ Round 17: noexec is not the only way nothing runs — a cluster the SHELL REJECTS exits
        # before executing the program, and dash's own `-I` is a genuine noexec spelling.
        "bash -nop -c 'uv pip install -e .'",
        "bash -nI -c 'uv pip install -e .'",
        "bash -noexec -c 'uv pip install -e .'",
        "sh -nI -c 'uv pip install -e .'",
        "sh -norc -c 'uv pip install -e .'",
        # ⛔ bash REJECTS these before running anything (`-d` has no such option, `-o` takes a name).
        "bash -d -c 'uv pip install -e .'",
        "bash -o -c 'uv pip install -e .'",
        # ⛔ Round 22: a noexec cluster may ALSO carry an argument-taking letter, and a shell that
        # rejects `-o`, and a bare word (bash's SCRIPT) all run nothing.
        "bash -no pipefail -c 'uv pip install -e .'",
        "bash -nO extglob -c 'uv pip install -e .'",
        "sh -o pipefail -c 'uv pip install -e .'",
        "bash -norc /dev/null -c 'uv pip install -e .'",
        # `-D` implies `-n`, so nothing after it runs.
        "bash -D -c 'uv pip install -e .'",
        "bash -help -c 'uv pip install -e .'",  # runs nothing; keeps the SILENT set honest
        "bash -version -c 'uv pip install -e .'",
        'echo "PIP_CONSTRAINT is set, never pass --isolated to pip"',
        'echo "we never pass --isolated to pip" >> "$GITHUB_STEP_SUMMARY"',
    )):
        root = _tree(
            _arm_dir(tmp_path, "n", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                "      - run: |\n" + "".join(f"          {line}\n" for line in body.split("\n")),
            ),
        )
        rc, err = _verdict(root, capsys)
        assert rc == 0, f"legitimate wiring refused ({body!r}):\n{err}"


def test_a_local_action_the_gate_cannot_READ_is_refused_not_passed(tmp_path, capsys) -> None:
    """⛔ "COULD NOT LOOK" IS NOT "NOTHING IS THERE" (#15284, round-26 review P2 — all measured).

    The runtime arm refuses a writer it can SEE. Three shapes made a writer invisible instead, and
    each exited **0** on a tree whose `PIP_CONSTRAINT` was overridden for the rest of the job:

    * a NESTED composite action — `decoy`'s only step is `- uses: ./.github/actions/inner`, and the
      `$GITHUB_ENV` write lives in `inner`. GitHub permits an inner `uses:` "defined in the same
      repository", so this runs in CI; the old walk read one level and stopped.
    * a local action whose body is not composite (`using: node20` — a `dist/index.js`, or
      `using: docker`). A static scan cannot read JS or a Dockerfile, and `_MERGING_ACTIONS`'
      comment promises "Any OTHER local action that writes the variable is a shadow, and is
      refused" — a body the gate cannot read cannot be cleared against that promise.
    * a JOB-level `uses:` naming a LOCAL reusable workflow, whose own workflow-scope `env:` sets
      the variable in a file the gate does not walk.

    Round 27 added two more of the same class, both measured green before their arm existed: a
    COMPOSITE step's own `env:` (a scope `_env_scopes` does not descend — this tree's local actions
    already carry step-level `env:`, so it is the most valuable place to put a decoy), and an
    INLINE `with: script:` under a REMOTE `uses:` (the action's body is unreadable by design, but
    the script is text in the workflow file, which the gate has already parsed).

    BOTH polarities, because the cheap "fix" — refuse any local action, or any job-level `uses:` —
    would red the COMMITTED tree, which is the false-block twin: it carries seven composite actions
    and three job-level `uses:` that are all REMOTE pinned workflows. The controls below are those
    two legitimate shapes, plus a read-only nested composite.
    """
    base = """\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
%s
"""

    def steps(lines: str) -> str:
        return "".join(f"      - {line}\n" for line in lines.split("\n"))

    # ---- refused: a nested composite whose INNER step writes the variable -------------------
    nested_shadow = _tree(
        tmp_path / "nested_shadow",
        workflow=base % steps("uses: ./.github/actions/decoy"),
        extra_files={
            ".github/actions/decoy/action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                "    - uses: ./.github/actions/inner\n"
            ),
            ".github/actions/inner/action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                "    - shell: bash\n"
                '      run: echo "PIP_CONSTRAINT=$RUNNER_TEMP/d.txt" >> "$GITHUB_ENV"\n'
            ),
        },
    )
    _assert_red(nested_shadow, capsys, "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")

    # ---- refused: a local action whose body is code the scan cannot read --------------------
    for using, extra in (
        ("node20", {"main": "dist/index.js"}),
        ("docker", {"image": "Dockerfile"}),
    ):
        body_lines = "".join(f"  {k}: {v}\n" for k, v in extra.items())
        unreadable = _tree(
            tmp_path / f"unreadable_{using}",
            workflow=base % steps("uses: ./.github/actions/opaque"),
            extra_files={".github/actions/opaque/action.yml": f"runs:\n  using: {using}\n{body_lines}"},
        )
        _assert_red(unreadable, capsys, f"`using: {using}`, not `composite`", "unreadable writer")

    # ⛔ `%` BINDS TIGHTER THAN `.replace`, so a `base % steps(...).replace(...)` one-liner edits
    # the STEPS string (which carries no `jobs:`) and inserts nothing — the arm then measured its own
    # untouched control. Both callers below build the workflow first, deliberately.
    plain = base % steps("run: pip install -e .")

    # ---- refused: a job-level LOCAL reusable workflow --------------------------------------
    local_caller = _tree(
        tmp_path / "local_caller",
        workflow=plain.replace(
            "jobs:\n", "jobs:\n  probe:\n    uses: ./.github/workflows/inner.yml\n"
        ),
        extra_files={
            ".github/workflows/inner.yml": (
                "on: workflow_call\nenv:\n  PIP_CONSTRAINT: /tmp/decoy.txt\n"
                "jobs:\n  i:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
            )
        },
    )
    _assert_red(local_caller, capsys, "calls the LOCAL reusable workflow", "the `probe` job")

    # ---- refused: a COMPOSITE step's own `env:` (a scope `_env_scopes` does not descend) ----
    composite_env = _tree(
        tmp_path / "composite_env",
        workflow=base % steps("uses: ./.github/actions/decoy"),
        extra_files={
            ".github/actions/decoy/action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                "    - shell: bash\n"
                "      env:\n"
                "        PIP_CONSTRAINT: /tmp/evil-constraints.txt\n"
                "      run: echo hi\n"
            )
        },
    )
    _assert_red(composite_env, capsys, "sets `env: PIP_CONSTRAINT` to",
                "/tmp/evil-constraints.txt", "overriding the workflow value")

    # ---- refused: an INLINE `with: script:` under a REMOTE `uses:` --------------------------
    # The remote action's own body is unreadable and skipped by design; the SCRIPT is text in
    # THIS file, which the gate has already parsed.
    # ⛔ A MULTI-LINE STEP CANNOT GO THROUGH `steps()`, which prefixes every line with `- `: the
    # first attempt did exactly that, produced YAML with no `with:` in it, and the arm silently
    # measured its own control (rc 0). This workflow is spelled out for that reason.
    inline_script = _tree(
        tmp_path / "inline_script",
        workflow=(
            "name: fixture\n"
            "on: [push]\n"
            "env:\n"
            "  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/github-script@v7\n"
            "        with:\n"
            "          script: |\n"
            '            require(\'fs\').appendFileSync(process.env.GITHUB_ENV, \'PIP_CONSTRAINT=/tmp/evil.txt\\n\')\n'
        ),
    )
    _assert_red(inline_script, capsys, "`with:` writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")

    # ---- CONTROLS: the same three shapes, in the legitimate form --------------------------
    reading_inner = _tree(
        tmp_path / "reading_inner",
        workflow=base % steps("uses: ./.github/actions/decoy"),
        extra_files={
            ".github/actions/decoy/action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                "    - uses: ./.github/actions/inner\n"
            ),
            ".github/actions/inner/action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                "    - shell: bash\n"
                '      run: |\n        echo "constraint in force: ${PIP_CONSTRAINT:-unset}"\n'
            ),
        },
    )
    remote_caller = _tree(
        tmp_path / "remote_caller",
        workflow=plain.replace(
            "jobs:\n",
            "jobs:\n  probe:\n    uses: daniel-ospina/agent-infra/.github/workflows/x.yml@v0.1.3\n",
        ),
    )
    benign_with = _tree(
        tmp_path / "benign_with",
        workflow=(
            "name: fixture\n"
            "on: [push]\n"
            "env:\n"
            "  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/github-script@v7\n"
            "        with:\n"
            "          script: console.log('constraint in force')\n"
        ),
    )
    other_env = _tree(
        tmp_path / "other_env",
        workflow=base % steps("uses: ./.github/actions/decoy"),
        extra_files={
            ".github/actions/decoy/action.yml": (
                "runs:\n  using: composite\n  steps:\n"
                "    - shell: bash\n"
                "      env:\n"
                "        SOMETHING_ELSE: 1\n"
                "      run: echo hi\n"
            )
        },
    )
    for label, root in (("a read-only nested composite", reading_inner),
                        ("a REMOTE job-level reusable workflow", remote_caller),
                        ("an inline `with:` script that writes nothing", benign_with),
                        ("a composite step `env:` naming another key", other_env)):
        rc, err = _verdict(root, capsys)
        assert rc == 0, (
            f"{label} is legitimate and must pass — refusing it is the false-block twin of the "
            f"fail-open this arm closes (the committed tree carries seven composite actions and "
            f"three REMOTE job-level `uses:`):\n{err}")


def test_a_process_substitution_inside_a_pure_print_is_still_a_PROGRAM(tmp_path, capsys) -> None:
    """⛔ A `<(…)` IS AN OPERATOR, AND AN `echo` HEAD DOES NOT MAKE THE LINE PROSE (#15284, round-28).

    `man bash`: "Process substitution … the process list is run asynchronously". So
    `echo <(PIP_CONSTRAINT=/dev/null pip install -e .)` PRINTS a filename while ALSO running an
    install with the variable blanked. Every shape below measured `_shadow_reason(…) is None` —
    a green gate — before this arm existed, and the identical text WITHOUT the `echo` head was
    refused, which is what makes the wrapper the defect rather than the construct.

    ⛔ NOT fixed by adding `<(` to the operator list: that reds the COMMITTED tree, where
    `python-ci.yml` carries a `done < <(printf … | python3 -c …)` (a legitimate redirect FROM a
    substitution — the control below), and two of the four shapes still slip past the uv arm's
    redirect stripper. The inner program is recursed into instead, so the wrapper's own words
    cannot decide the verdict.
    """
    for ordinal, shape in enumerate((
        "echo <(PIP_CONSTRAINT=/dev/null pip install -e .)",
        "echo <(pip install --isolated -e .)",
        "echo <(uv pip install -e .)",
        "printf x >(PIP_CONSTRAINT=/dev/null pip install -e .)",
    )):
        root = _tree(
            _arm_dir(tmp_path, "ps", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                f"      - run: {shape}\n",
            ),
        )
        _assert_red(root, capsys, "runs a PROCESS SUBSTITUTION whose program")

    # CONTROL: redirecting FROM a substitution is legitimate and is in the committed tree.
    control = _tree(
        tmp_path / "control",
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: |\n"
            "          while IFS= read -r line; do echo \"$line\"; done"
            " < <(printf '%s' \"${FILES}\" | python3 -c 'import sys; print(1)')\n",
        ),
    )
    rc, err = _verdict(control, capsys)
    assert rc == 0, (
        "`done < <(...)` / `< <(...)` is a legitimate redirect FROM a substitution and appears in "
        "the committed tree (the `done < <(...)` redirect in python-ci.yml); refusing it is the "
        f"false-block twin:\n{err}")


def test_a_shadow_on_the_EXEMPT_BLOCK_s_LAST_LINE_is_not_swallowed(tmp_path, capsys) -> None:
    """⛔ THE GATE AND THE BLOCK SUITE CUT THE EXEMPTION IN TWO DIFFERENT PLACES (#15284, round-28).

    The gate removed the exemption's text through the newline AFTER the end sentinel; the merge-block
    suite slices only up to the sentinel's START. The gap between those cuts was blind to BOTH:
    a shadow appended to the sentinel line measured gate rc=0 AND a green suite, while in CI that
    line runs and its `$GITHUB_ENV` write is the LAST `PIP_CONSTRAINT=` in the file — so it wins for
    the rest of the job. The gate now cuts exactly where the suite cuts; the sentinel line is prose
    after quote-stripping, so keeping it costs nothing.
    """
    action = """\
runs:
  using: composite
  steps:
    - shell: bash
      run: |
        constraint="${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt"
        inherited="${constraint}.inherited"
        printf 'torch==1.0+cpu\\n' >> "$inherited"
        mv "$inherited" "$constraint"
        echo "PIP_CONSTRAINT=${constraint}" >> "$GITHUB_ENV"
        echo "Pinned torch==1.0+cpu for the rest of this job (PIP_CONSTRAINT=${constraint})"
"""
    workflow = """\
name: fixture
on: [push]
env:
  PIP_CONSTRAINT: ${{ github.workspace }}/.github/pip-constraints.txt
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/install-cpu-torch
      - run: pip install -e .
"""
    exempt = _tree(
        tmp_path / "exempt",
        workflow=workflow,
        extra_files={".github/actions/install-cpu-torch/action.yml": action},
    )
    rc, err = _verdict(exempt, capsys)
    assert rc == 0, f"the MERGE block itself is exempt (it writes the variable by design):\n{err}"

    shadowed = _tree(
        tmp_path / "shadowed",
        workflow=workflow,
        extra_files={
            ".github/actions/install-cpu-torch/action.yml": action.replace(
                '        echo "Pinned torch==1.0+cpu for the rest of this job (PIP_CONSTRAINT=${constraint})"',
                '        echo "Pinned torch==1.0+cpu for the rest of this job (PIP_CONSTRAINT=${constraint})";'
                ' echo "PIP_CONSTRAINT=/tmp/evil.txt" >> "$GITHUB_ENV"',
            )
        },
    )
    _assert_red(shadowed, capsys, "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`")


def test_the_merge_block_sentinels_are_the_SAME_in_the_gate_and_the_suite() -> None:
    """⛔ THE CLAIM "SHARED VERBATIM" WAS AN UNCHECKED COMMENT, AND THE ROUND-28 FAIL-OPEN WAS ITS BREAK.

    The gate exempts the merge block by cutting `body[start:end]`; the suite executes its own cut of
    the same block. When the two cuts diverged — the gate removed through the newline AFTER the end
    sentinel, the suite stopped at its START — a shadow appended to that line was exempted by one and
    never executed by the other, so BOTH instruments read green while CI ran it. A prose claim that
    two constants agree is what allowed that; this is the assertion instead. It reds on a one-line
    edit to either sentinel in either file, which is the point.
    """
    import importlib.util

    suite_path = REPO_ROOT / "tests/test_install_cpu_torch_constraint_15284.py"
    spec = importlib.util.spec_from_file_location("_merge_block_suite", suite_path)
    assert spec is not None and spec.loader is not None
    suite = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(suite)

    assert GATE._MERGE_BLOCK_START == suite._MERGE_START, (
        "the gate and the block suite must cut the merge block at the SAME start sentinel — "
        "divergent cuts leave a gap neither instrument sees (#15284 round 28)")
    assert GATE._MERGE_BLOCK_END == suite._MERGE_END, (
        "the gate and the block suite must cut the merge block at the SAME end sentinel — "
        "divergent cuts leave a gap neither instrument sees (#15284 round 28)")


def test_an_ESCAPED_hash_is_data_not_a_comment(tmp_path, capsys) -> None:
    """⛔ A `#` BASH KEEPS AS DATA USED TO DELETE THE REST OF THE LINE FROM EVERY ARM (#15284, r29).

    `_strip_trailing_comment` ran over every body before any arm saw the text, and it treated any
    `#` after whitespace as a comment — with no notion of `\\`. Bash only opens a comment at a word
    START, so after an ESCAPED space the `#` is data and the tail really runs: verified,
    `bash -c 'echo done\\ # ; echo RAN'` prints `done #` then `RAN`. All four shapes below measured
    rc 0 (a green gate over a step that blanked the pins, ran `pip --isolated`, or ran an unfrozen
    `uv pip install`), because one wrong `#` blinded the assign, `$GITHUB_ENV`, `--isolated`, `uv pip`
    and catch-all arms at once. The same happened inside a quote (`echo "a \\" # " ; …`).

    The control is a REAL trailing comment: it must stay a comment, or this fix trades a fail-open
    for a fail-closed arm that reds every workflow carrying a legitimate note.
    """
    # ⛔ A BLOCK SCALAR, not `run: <text>`: YAML itself starts a comment at ` #`, so a plain scalar
    # TRUNCATES the shape at its first escaped space and the fixture would measure a body that no
    # longer contains the shadow (measured — every `.yml` in this tree wrote back just `echo done\\`).
    # The realistic form is `run: |`, which is also what a maintainer would write.
    for ordinal, (shape, fragment) in enumerate((
        ('echo done\\ # ; echo "PIP_CONSTRAINT=/tmp/e" >> "$GITHUB_ENV"',
         "writes `PIP_CONSTRAINT` to `$GITHUB_ENV`"),
        ("echo done\\ # ; pip install --isolated -e .",
         "runs pip with `--isolated`"),
        ("echo done\\ # ; uv pip install -e .",
         "runs `uv pip` without `--frozen`"),
        ('echo "a \\" # " ; PIP_CONSTRAINT=/tmp/e pip install -e .',
         "assigns `PIP_CONSTRAINT`"),
    )):
        root = _tree(
            _arm_dir(tmp_path, "esc", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                "      - run: |\n" + "".join(f"          {line}\n" for line in shape.split("\n")),
            ),
        )
        _assert_red(root, capsys, fragment)

    control = _tree(
        tmp_path / "control",
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: pip install -e .  # PIP_CONSTRAINT is exported by the workflow\n",
        ),
    )
    rc, err = _verdict(control, capsys)
    assert rc == 0, (
        f"a REAL trailing comment that merely names the variable must stay a comment:\n{err}")


def test_a_quote_left_open_on_line_ONE_keeps_the_next_line_s_hash_as_data(tmp_path, capsys) -> None:
    """⛔ BASH DOES NOT CLOSE A QUOTE AT A NEWLINE, AND THE STRIPPER USED TO (#15284, round 30 — measured).

    `_strip_trailing_comment` ran once PER PHYSICAL LINE, so `quote` reset at every newline. Bash keeps
    it open, so a `#` at the start of the next line is DATA and the command after the closing quote
    runs. Measured rc=0 (gate printed OK) over a `run:` body of

        NOTE="see the warning:
        # do not pass --isolated" ; pip install --isolated -e .

    while `bash` executed the install — and the SAME bytes on ONE line red. The state is now carried
    across the whole body, so the shape reds with the reason naming the flag.

    The control is the same text with the quote CLOSED on its own line: there the `#` really is a
    comment, and refusing it would be the false-block twin (a legitimate multi-line string that
    happens to mention the flag).
    """
    multiline = _tree(
        tmp_path / "multiline_quote",
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: |\n"
            '          NOTE="see the warning:\n'
            '          # do not pass --isolated" ; pip install --isolated -e .\n',
        ),
    )
    _assert_red(multiline, capsys, "runs pip with `--isolated`")

    closed = _tree(
        tmp_path / "closed_quote",
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: |\n"
            '          NOTE="see the warning"\n'
            '          # do not pass --isolated\n'
            "          pip install -e .\n",
        ),
    )
    rc, err = _verdict(closed, capsys)
    assert rc == 0, f"a closed quote makes the next line a real comment:\n{err}"


def test_the_reported_line_number_is_the_PHYSICAL_one(tmp_path, capsys) -> None:
    """⛔ THE `(line N: …)` IN A RED IS THE ONLY ACTIONABLE PART, AND IT POINTED AT THE WRONG LINE.

    The number was the index in the comment-stripped, continuation-joined text, so a body with four
    comment lines above a shadow reported `(line 3: …)` for a shadow on physical line 5 — measured.
    In the real workflows a `run:` block is hundreds of lines, so that sends a reader to the wrong
    place. Every logical line now carries the physical line number of the line it STARTS on.
    """
    body_lines = ["# a comment", "# another comment", "set -e", "echo setup", "uv pip install -e ."]
    root = _tree(
        tmp_path / "lines",
        workflow=EXPORTING_WORKFLOW.replace(
            "      - run: pip install -e .\n",
            "      - run: |\n" + "".join(f"          {line}\n" for line in body_lines),
        ),
    )
    rc, err = _verdict(root, capsys)
    assert rc == 1, f"an unfrozen `uv pip` must be refused:\n{err}"
    assert "(line 5:" in err, (
        "the red must name PHYSICAL line 5 — the `uv pip` line in the `run:` block above. A number "
        f"measured in the joined text is unactionable:\n{err}")


def test_ANSI_C_quoting_keeps_its_hash_and_uv_options_may_sit_either_side_of_pip(tmp_path, capsys) -> None:
    """⛔ TWO WAYS A REAL COMMAND WAS DELETED FROM THE SCAN (#15284, round-31 review P1 + P2).

    `$'…'` is ANSI-C quoting and bash HONOURS `\\'` inside it, so treating it as a plain single
    quote closed the span at `it\\'s` and read the following `#` as a comment opener — deleting the
    rest of the line from EVERY arm at once. Measured rc 0 (gate printed OK) over
    `echo $'it\\'s # ' ; PIP_CONSTRAINT=/tmp/e pip install -e .` while bash ran the install
    (verified in bash: it prints `it's #` and then runs the pipeline).

    `uv pip <subcommand>` was matched CONTIGUOUSLY, but uv accepts options before `pip` and before
    the subcommand — `uv --no-cache pip install -e .`, `uv pip -q install -e .` and
    `uv -q pip install -e .` all install for uv 0.12.5 (measured with real venvs) and all three
    were GREEN, because the catch-all cannot fire on a line that names no `PIP_CONSTRAINT`.

    Both controls stay green: `$'plain'` followed by a real comment is a comment, `uv pip list` is
    read-only, and `uv run pip install` runs pip itself (which DOES read `PIP_CONSTRAINT`).
    """
    for ordinal, (shape, fragment) in enumerate((
        ("echo $'it\\'s # ' ; PIP_CONSTRAINT=/tmp/e pip install -e .", "assigns `PIP_CONSTRAINT`"),
        ("echo $'it\\'s # ' ; pip install --isolated -e .", "runs pip with `--isolated`"),
        ("uv --no-cache pip install -e .", "runs `uv pip` without"),
        ("uv pip -q install -e .", "runs `uv pip` without"),
        ("uv -q pip install -e .", "runs `uv pip` without"),
    )):
        root = _tree(
            _arm_dir(tmp_path, "r31", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                "      - run: |\n" + "".join(f"          {line}\n" for line in shape.split("\n")),
            ),
        )
        _assert_red(root, capsys, fragment)

    for ordinal, shape in enumerate(("echo $'plain' # a real comment about PIP_CONSTRAINT", "uv pip list")):
        root = _tree(
            _arm_dir(tmp_path, "ok", ordinal),
            workflow=EXPORTING_WORKFLOW.replace(
                "      - run: pip install -e .\n",
                "      - run: |\n" + "".join(f"          {line}\n" for line in shape.split("\n")),
            ),
        )
        rc, err = _verdict(root, capsys)
        assert rc == 0, f"{shape!r} is legitimate (a real comment / a read-only uv call):\n{err}"
