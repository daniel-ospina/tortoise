"""Tests for tools/mergify_config_guard.py — the protection-invariant guard.

Spec: the #5215 merge-throughput plan §10 Task 4, §3 (protection invariants
I2/I2b/I3/I10/I11), §7 (TH4/TH6), §11 (S12).

Every numbered clause carries a NAMED FIXTURE (cycle 7), and the
load-bearing properties get a MUTATION PROOF: break the safety property and the
guard must go red. The guard is also run against the REAL tree here — that is
the green-on-landing proof, and it is asserted on the DIGEST, not on the wall
clock, so it cannot become a 7-day time bomb separate from the guard itself.

Hermetic: every tree is a scratch directory; the live I1 read is injected.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import mergify_config_guard as mcg  # noqa: E402

SIX = [
    "docs",
    "legal-e2e",
    "license-surface",
    "pricing-artifact",
    "python-ci-gate",
    "test-isolation",
]
CHEAP_FIVE = [c for c in SIX if c != "python-ci-gate"]

# The REAL tree's required set, written as a LITERAL on purpose. A test that derived the
# expectation from the config (or from the record it is checking) would agree with any
# drift in either, so it could not catch the record losing a name — the failure I1's
# agreement clause exists for. #5433 added `ai-review-gate` here and to the queue's entry
# conditions in the same change; the two are one decision, which is why the record and
# `.mergify.yml` cannot be landed apart.
LIVE_REQUIRED = [
    "ai-review-gate",
    "dependencies (dependency-review)",
    "docs",
    "legal-e2e",
    "license-surface",
    "pricing-artifact",
    "python-ci-gate",
    "secrets (gitleaks)",
    "test-isolation",
]

DEFAULT_SETTINGS = """\
repository:
  branch-protection:
    - branch: main
      required_status_checks:
        strict: true
        contexts:
          - redis-guard
"""


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _dump(doc: object) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def merge_config(**overrides: object) -> dict:
    """The #5384-era shape: `merge` injection, the fixture's cheap checks at entry.

    The fixture set is `CHEAP_FIVE`; the live entry set is not fixed by this file (it
    gained `ai-review-gate` in #5433), which is why the shape is named, not counted.
    """
    rule: dict = {
        "name": "main",
        "queue_conditions": [
            "base=main",
            "-draft",
            *[f"check-success={c}" for c in CHEAP_FIVE],
        ],
        "branch_protection_injection_mode": "merge",
        "merge_conditions": ["check-success=python-ci-gate"],
    }
    rule.update(overrides.pop("rule", {}))
    doc: dict = {"queue_rules": [rule], "merge_protections_settings": {"auto_merge_conditions": True}}
    doc.update(overrides)
    return doc


def queue_config(**overrides: object) -> dict:
    """The pre-#5384 shape: default (`queue`) injection, heavy check at entry."""
    rule: dict = {
        "name": "main",
        "queue_conditions": [
            "base=main",
            "-draft",
            *[f"check-success={c}" for c in SIX],
        ],
        "merge_conditions": ["check-success=python-ci-gate"],
    }
    rule.update(overrides.pop("rule", {}))
    doc: dict = {"queue_rules": [rule], "merge_protections_settings": {"auto_merge_conditions": True}}
    doc.update(overrides)
    return doc


def default_workflows(**overrides: object) -> dict:
    ci_jobs = {
        name: {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}
        for name in CHEAP_FIVE
    }
    py_jobs = {"python-ci-gate": {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}}
    py_jobs.update(overrides.pop("python_ci_jobs", {}))
    ci_jobs.update(overrides.pop("ci_jobs", {}))
    docs = {
        "ci.yml": {"on": "pull_request", "jobs": ci_jobs},
        "python-ci.yml": {"on": ["push", "pull_request"], "jobs": py_jobs},
    }
    docs.update(overrides.pop("extra", {}))
    return docs


def make_tree(
    tmp_path: Path,
    config: dict | str,
    *,
    workflows: dict | None = None,
    settings: str | None = DEFAULT_SETTINGS,
    record: bool = True,
    verified_days_ago: int = 0,
    record_overrides: dict | None = None,
    attrs: str | None = None,
    files: dict | None = None,
) -> Path:
    root = tmp_path / "repo"
    _write(root / ".mergify.yml", config if isinstance(config, str) else _dump(config))
    if workflows is None:
        workflows = default_workflows()
    for name, doc in workflows.items():
        _write(root / ".github/workflows" / name, doc if isinstance(doc, str) else _dump(doc))
    if settings is not None:
        _write(root / ".github/settings.yml", settings)
    if attrs is not None:
        _write(root / ".gitattributes", attrs)
    for rel, text in (files or {}).items():
        _write(root / rel, text)
    if record:
        write_record(root, verified_days_ago=verified_days_ago, overrides=record_overrides)
    return root


def write_record(root: Path, *, verified_days_ago: int = 0, overrides: dict | None = None) -> Path:
    record: dict = {
        "gate_digest": mcg.gate_digest(root),
        "required_contexts": sorted(SIX),
        "emitters": mcg._emitter_map(mcg._emitters(mcg._workflow_docs(root))),
        "verified_at": mcg._iso(mcg._now() - timedelta(days=verified_days_ago)),
        "read_sha": "0" * 40,
    }
    if overrides:
        record.update(overrides)
    path = root / mcg.RECORD_REL
    _write(path, json.dumps(record, indent=2))
    return path


def clause(root: Path, name: str) -> int:
    """Run one clause and return its exit code."""
    doc = mcg._load_mergify(root)
    record = mcg._load_record(root)
    docs = mcg._workflow_docs(root)
    if name == "i":
        return mcg._clause_i(doc)[0]
    if name == "ii":
        return mcg._clause_ii(doc)[0]
    if name == "iii":
        return mcg._clause_iii(doc)[0]
    if name == "iv":
        return mcg._clause_iv(doc, record)[0]
    if name == "v":
        return mcg._clause_v(doc)[0]
    if name == "vi":
        return mcg._clause_vi(doc, mcg._emitters(docs))[0]
    if name == "vii":
        return mcg._validate_union_protection(root, docs)[0]
    if name == "viii_a":
        return mcg._clause_viii_a(root, record)[0]
    if name == "viii_b":
        return mcg._clause_viii_b(root, record)[0]
    raise AssertionError(name)


# ---------------------------------------------------------------------------
# Green-on-landing: the REAL tree
# ---------------------------------------------------------------------------


def test_clause_inventory_is_pinned() -> None:
    """A clause cannot be deleted or renamed silently (#5649 bounds the residual)."""
    assert mcg.CLAUSE_IDS == ("i", "ii", "iii", "iv", "v", "vi", "vii", "viii")


def test_real_tree_clauses_i_to_vii_pass() -> None:
    """Green-on-landing proof on the committed tree (Task 4 Step 1)."""
    for name in ("i", "ii", "iii", "iv", "v", "vi", "vii"):
        assert clause(ROOT, name) == 0, name


def test_real_tree_record_matches_head_digest() -> None:
    """I10 on the REAL tree, asserted on the DIGEST — never on the wall clock.

    The 7-day freshness is the guard's own, CI-enforced property; re-asserting
    it in the pytest corpus would make this file fail a week after it landed for
    no reason the file's own change caused.
    """
    record = mcg._load_record(ROOT)
    assert record is not None, f"{mcg.RECORD_REL} must exist"
    assert record["gate_digest"] == mcg.gate_digest(ROOT)
    assert sorted(record["required_contexts"]) == sorted(LIVE_REQUIRED)


def test_real_tree_i1_live_read_was_recorded() -> None:
    """I1's record is provenance: it must name the live required set and its source sha."""
    record = mcg._load_record(ROOT)
    assert record is not None
    assert sorted(record.get("live_observed_contexts") or []) == sorted(LIVE_REQUIRED)
    assert record.get("live_result") == "SATISFIED"


def test_real_tree_viii_b_declaration_home_has_no_unregistered_reader() -> None:
    """I11 on the REAL tree: no tool/test reads the settings declaration as data.

    The required `python-ci` leg runs `mergify_config_guard.py --static`, which is
    the CI gate; this pins the same property in the pytest surface so a new prose
    mention is caught here by name. `tools/ci_check_repair.py` named the
    declaration home in two comments and was reported as an authoritative reader
    even though it reads neither the file nor its contents.
    """
    readers = mcg._settings_readers(ROOT)
    assert readers == [], f"unregistered declaration-home readers: {readers}"


# ---------------------------------------------------------------------------
# Clause fixtures (i)-(viii) — the plan's named fixture per clause
# ---------------------------------------------------------------------------


def test_clause_i_duplicate_check_within_one_list(tmp_path: Path) -> None:
    config = merge_config(rule={"queue_conditions": ["base=main", "-draft", "check-success=docs", "check-success=docs"]})
    root = make_tree(tmp_path, config)
    assert clause(root, "i") == 1


def test_clause_i_merge_conditions_lacking_python_ci_gate(tmp_path: Path) -> None:
    """The conjunct I1's `∅ == ∅` escape depends on."""
    config = merge_config(rule={"merge_conditions": ["check-success=docs"]})
    root = make_tree(tmp_path, config)
    assert clause(root, "i") == 1


def test_clause_ii_queue_mode_requires_merge_subset_of_queue(tmp_path: Path) -> None:
    """Fixture for the DEFAULT config state (mode absent => `queue`)."""
    config = queue_config(rule={"queue_conditions": ["base=main", "-draft"]})
    root = make_tree(tmp_path, config)
    assert clause(root, "ii") == 1


def test_clause_ii_merge_mode_requires_disjoint_lists(tmp_path: Path) -> None:
    """Fixture for the OTHER config state."""
    config = merge_config(
        rule={"queue_conditions": ["base=main", "-draft", "check-success=python-ci-gate"]}
    )
    root = make_tree(tmp_path, config)
    assert clause(root, "ii") == 1


def test_clause_ii_unknown_mode_fails_closed(tmp_path: Path) -> None:
    """⛔ An unrecognised injection mode is exit 2, never a fall-through to 0."""
    config = merge_config(rule={"branch_protection_injection_mode": "Merge"})
    root = make_tree(tmp_path, config)
    code, _ = mcg.run_static(root)
    assert code == 2


def test_clause_iii_check_pending_is_refused(tmp_path: Path) -> None:
    config = merge_config(rule={"queue_conditions": ["base=main", "check-pending=docs"]})
    root = make_tree(tmp_path, config)
    assert clause(root, "iii") == 1


def test_clause_iii_negative_check_failure_is_refused(tmp_path: Path) -> None:
    config = merge_config(rule={"merge_conditions": ["-check-failure=docs"]})
    root = make_tree(tmp_path, config)
    assert clause(root, "iii") == 1


def test_clause_iii_non_check_conditions_pass(tmp_path: Path) -> None:
    """`base=main` / `-draft` / a label are legitimate; an exception list would false-fail."""
    config = merge_config(rule={"queue_conditions": ["base=main", "-draft", "label=queue-accelerator", *[f"check-success={c}" for c in CHEAP_FIVE]]})
    root = make_tree(tmp_path, config)
    assert clause(root, "iii") == 0


def test_clause_iv_merge_mode_requires_cheap_entry_conditions(tmp_path: Path) -> None:
    config = merge_config(
        rule={"queue_conditions": ["base=main", "-draft", "check-success=docs"]}
    )
    root = make_tree(tmp_path, config)
    assert clause(root, "iv") == 1


def test_clause_iv_inactive_under_queue_mode(tmp_path: Path) -> None:
    root = make_tree(tmp_path, queue_config())
    assert clause(root, "iv") == 0


def test_clause_v_autoqueue_and_auto_merge_conditions_are_exclusive(tmp_path: Path) -> None:
    config = merge_config(rule={"autoqueue": True})
    root = make_tree(tmp_path, config)
    assert clause(root, "v") == 1


def test_clause_v_autoqueue_alone_is_fine(tmp_path: Path) -> None:
    """The deliberate non-use: `autoqueue` alone is not the violation."""
    config = merge_config(rule={"autoqueue": True})
    config["merge_protections_settings"] = {}
    root = make_tree(tmp_path, config)
    assert clause(root, "v") == 0


def test_clause_vi_check_named_in_no_pull_request_job(tmp_path: Path) -> None:
    workflows = default_workflows()
    del workflows["ci.yml"]["jobs"]["docs"]
    root = make_tree(tmp_path, merge_config(), workflows=workflows)
    assert clause(root, "vi") == 1


def test_trigger_predicates_answer_different_questions() -> None:
    """`_has_pull_request` (is it emitted on a PR?) ≠ `_has_pull_request_strict` (does it see the PR?).

    The failure this pins: collapsing clause (vi)'s widened emission test onto clause (vii)'s
    "runs against the PR's tree" test. `pull_request_target` loads the workflow from the BASE
    revision, so a validator hosted there never validates the PR — and an
    `if: github.event_name == 'pull_request'` guard inside it is FALSE (the step is skipped while
    a static reader counts it as running). Sharing the widened predicate certified a union
    validator that cannot see the union; clause (vii) is inert today, so this is the cheap place
    to hold the distinction.
    """
    assert mcg._has_pull_request("pull_request") is True
    assert mcg._has_pull_request("pull_request_target") is True
    assert mcg._has_pull_request_strict("pull_request") is True
    assert mcg._has_pull_request_strict("pull_request_target") is False
    assert mcg._has_pull_request_strict({"pull_request_target": {"types": ["opened"]}}) is False
    assert mcg._has_pull_request_strict(["pull_request_target"]) is False
    assert mcg._has_pull_request_strict(None) is False


def test_clause_vi_push_only_workflow_does_not_emit(tmp_path: Path) -> None:
    workflows = default_workflows()
    workflows["ci.yml"]["on"] = "push"
    root = make_tree(tmp_path, merge_config(), workflows=workflows)
    assert clause(root, "vi") == 1


def test_clause_vi_pull_request_target_emitter_counts(tmp_path: Path) -> None:
    """A `pull_request_target` workflow counts as PR-emitting; `workflow_run` does not.

    This pins the PREDICATE, on the fixture tree: the same `ci.yml` job is accepted when
    its trigger is `pull_request_target` (it reports against the PR head, so it can satisfy
    a `check-success` at entry) and refused when it is `workflow_run`-only. The real-tree
    consequence — this repo's `ai-review-gate` is `pull_request_target`-only and was refused
    as "no PR-triggered workflow job", removing the enforcement point #5433 adds — is pinned
    by `test_real_tree_clauses_i_to_vii_pass`, which runs clause (vi) over the committed
    `.mergify.yml`.
    """
    workflows = default_workflows()
    workflows["ci.yml"]["on"] = {"pull_request_target": {"types": ["opened"]}}
    root = make_tree(tmp_path, merge_config(), workflows=workflows)
    assert clause(root, "vi") == 0

    workflows["ci.yml"]["on"] = {"workflow_run": {"workflows": ["CI"]}}
    root = make_tree(tmp_path, merge_config(), workflows=workflows)
    assert clause(root, "vi") == 1


def test_clause_vi_string_pull_request_target_counts(tmp_path: Path) -> None:
    """The bare-string trigger form is recognised too, not just the mapping form."""
    workflows = default_workflows()
    workflows["ci.yml"]["on"] = "pull_request_target"
    root = make_tree(tmp_path, merge_config(), workflows=workflows)
    assert clause(root, "vi") == 0


# --- clause (vii): the TH4 union validator ---------------------------------


VALIDATOR_SRC = """\
import sys

REGISTRIES = ("config/ci-surfaces.yml",)


def main() -> int:
    return 1


raise SystemExit(main())
"""

UNION_ATTRS = "config/ci-surfaces.yml merge=union\n"


def union_tree(
    tmp_path: Path,
    step_run: str,
    *,
    validator_src: str | None = VALIDATOR_SRC,
    container_ok: bool = True,
    step_if: str | None = None,
    step_env: dict | None = None,
    job_env: dict | None = None,
    job_if: str | None = None,
    workflow_shell: str | None = None,
) -> tuple[Path, dict]:
    step: dict = {"name": "Registry integrity", "run": step_run}
    if step_if is not None:
        step["if"] = step_if
    if step_env is not None:
        step["env"] = step_env
    manifest: dict = {"runs-on": "ubuntu-latest", "steps": [step]}
    if job_env is not None:
        manifest["env"] = job_env
    if job_if is not None:
        manifest["if"] = job_if
    jobs = {"manifest-integrity": manifest}
    if container_ok:
        jobs["python-ci-gate"] = {
            "runs-on": "ubuntu-latest",
            "needs": ["manifest-integrity"],
            "steps": [{"run": "true"}],
        }
    workflows = default_workflows()
    workflows["python-ci.yml"]["jobs"].update(jobs)
    if workflow_shell is not None:
        workflows["python-ci.yml"]["defaults"] = {"run": {"shell": workflow_shell}}
    files = {}
    if validator_src is not None:
        files["tools/registry_integrity.py"] = validator_src
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files=files,
    )
    return root, workflows


def test_clause_vii_no_union_no_validator_required(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    assert clause(root, "vii") == 0


def test_clause_vii_union_without_invocation_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "true")
    assert clause(root, "vii") == 1


def test_clause_vii_pull_request_target_host_is_not_a_validator(tmp_path: Path) -> None:
    """A union validator must run against the PR'S TREE; `pull_request_target` cannot.

    The failure this pins (and that the predicate unit test above cannot): clause (vii) must
    USE the strict predicate, not clause (vi)'s widened one. A `pull_request_target`-only
    required workflow loads the BASE revision, so the validator it hosts never sees the PR's
    union — certifying it would report a fail-closed validator over a tree it cannot read.
    Reverting the caller to the widened predicate left every other test green, so this fixture
    is the only thing holding the decision.
    """
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    wf = root / ".github" / "workflows" / "python-ci.yml"
    doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
    doc["on"] = {"pull_request_target": {"types": ["opened"]}}
    wf.write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert clause(root, "vii") == 1


def test_clause_vii_pull_request_host_still_validates(tmp_path: Path) -> None:
    """Control for the test above: the same tree with `pull_request` is accepted."""
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    wf = root / ".github" / "workflows" / "python-ci.yml"
    doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
    doc["on"] = ["push", "pull_request"]
    wf.write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert clause(root, "vii") == 0


#: #15408's guard, spelled as the workflows spell it — the form the required
#: `manifest-integrity` job carries, and the reason this file grew a `job_if`
#: seam at all.
FORK_GUARD = (
    "github.event_name != 'pull_request' || "
    "github.event.pull_request.head.repo.full_name == github.repository"
)


def test_clause_vii_fork_guarded_job_still_validates(tmp_path: Path) -> None:
    """#15408's fork guard does NOT hide the union validator from clause (vii).

    This is the real tree's shape after #15408: `manifest-integrity` hosts the
    fail-closed `tools/registry_integrity.py` invocation AND is fork-guarded,
    because every job that checks this repo out on `pull_request` must skip fork
    code. Before this pin the allow-list read the guard as "not provably
    PR-reaching" and the REQUIRED `manifest-integrity` job redded — a conflict
    between two protections, resolved by grading the guard on its MEANING (a
    member PR reaches the job) instead of exempting a job from #15408.
    """
    for index, spelled in enumerate((
        FORK_GUARD,
        f"({FORK_GUARD})",
        f"success() && ({FORK_GUARD})",
    )):
        root, _ = union_tree(
            tmp_path / str(index), "python3 tools/registry_integrity.py", job_if=spelled
        )
        assert clause(root, "vii") == 0, spelled


def test_clause_vii_a_lone_event_negation_is_still_red(tmp_path: Path) -> None:
    """Fail-closed control: the exception is the TWO-ARM guard, not disjunctions.

    `event_name != 'push'` also reaches a `pull_request`, and is deliberately
    still rejected — a job that can skip an event must not certify the gate.
    Only the form whose other arm is "a MEMBER pull request" is recognised.
    """
    for index, spelled in enumerate(
        (
            "github.event_name != 'push'",
            "github.event_name != 'pull_request'",  # the guard's first arm ALONE
            "github.event.pull_request.head.repo.full_name == github.repository",
        )
    ):
        root, _ = union_tree(
            tmp_path / str(index), "python3 tools/registry_integrity.py", job_if=spelled
        )
        assert clause(root, "vii") == 1, spelled


def test_clause_vii_an_ungraded_core_beside_the_guard_is_red(tmp_path: Path) -> None:
    """Fail-closed control: ANDing the guard does not launder the gate under it.

    `needs.changes.outputs.python == 'true'` cannot skip an event, but it is NOT
    allow-listed as "runs on a PR" — so a validator behind it stays unproven,
    exactly as before #15408. The guard is graded off; the core is graded on its
    own merits.
    """
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        job_if=f"(needs.changes.outputs.python == 'true') && ({FORK_GUARD})",
    )
    assert clause(root, "vii") == 1


def test_the_fork_guard_spelling_matches_the_tests_helper() -> None:
    """ONE definition of the guard's spelling, checked rather than assumed.

    `tests/_fork_guard.py` is what the workflow pins strip; `mcg` is what clause (vii) recognises.
    Two spellings of one predicate is how a rename in one place silently stops guarding in the
    other, so the helper's own literal is exercised against BOTH consumers here.
    (`.github/scripts/check-required-set.py` keeps a third reader of the same predicate — its
    classifier's green arm and fail-closed controls are pinned in `test_required_set_sync.py`.)
    """
    sys.path.insert(0, str(ROOT))
    from tests._fork_guard import FORK_GUARD_CORE, without_fork_guard

    # Behavioural, not textual: `mcg` also accepts double quotes and any
    # whitespace run, so comparing the two spellings as STRINGS would red on a
    # legitimate reformat. What must hold is that the helper's own literal is
    # recognised as the guard, with nothing left over.
    assert mcg._fork_guard_remainder(mcg._unwrap_parens(FORK_GUARD_CORE.lower())) == ""
    # And the stripping helper must agree, or the two answers diverge silently: clause (vii) would
    # certify a job that the other pins still read as if it could skip a mergeable PR.
    assert without_fork_guard(FORK_GUARD_CORE) == ""
    assert without_fork_guard(f"success() && ({FORK_GUARD_CORE})") == "success()"


def test_clause_vii_fork_guarded_ancestor_job_does_not_hide_the_validator(
    tmp_path: Path,
) -> None:
    """The same question one job out: a skip cascades down `needs`, but only for FORK PRs.

    Grading the candidate's own `if:` is not enough — clause (vii) also refuses a job whose
    ANCESTOR can skip it. With the guard on the ancestor (`changes` carries it on the real
    tree) the validator still runs on every mergeable PR, so an ancestor carrying nothing but
    the guard is not a bad ancestor.
    """
    workflows = default_workflows(
        python_ci_jobs={
            "ancestor": {
                "runs-on": "ubuntu-latest",
                "if": FORK_GUARD,
                "steps": [{"run": "true"}],
            },
            "manifest-integrity": {
                "runs-on": "ubuntu-latest",
                "needs": ["ancestor"],
                "steps": [{"run": "python3 tools/registry_integrity.py"}],
            },
            "python-ci-gate": {
                "runs-on": "ubuntu-latest",
                "needs": ["manifest-integrity"],
                "steps": [{"run": "true"}],
            },
        }
    )
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 0


def test_clause_vii_help_only_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py --help")
    assert clause(root, "vii") == 1


def test_clause_vii_shell_silenced_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py || exit 0")
    assert clause(root, "vii") == 1


def test_clause_vii_trailing_statement_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py\necho done")
    assert clause(root, "vii") == 1


def test_clause_vii_nested_gitattributes_is_not_missed(tmp_path: Path) -> None:
    """cycle 8(a): a nested attributes file must trigger the precondition.

    No validator is present, so if the nested file is SEEN the precondition is
    active and the clause is red; if it were missed, no union would be active and
    the clause would pass. That asymmetry is what makes this a proof.
    """
    root = make_tree(tmp_path, merge_config())
    _write(root / "docs" / ".gitattributes", UNION_ATTRS)
    assert clause(root, "vii") == 1


def _git(root: Path, *args: str) -> None:
    """Run git with the AMBIENT configuration removed.

    A global `core.excludesFile`, or a `GIT_DIR`/`GIT_WORK_TREE` left behind by a
    wrapper, would redirect these calls at the OUTER repository — changing what
    the fixture tracks (so the test's verdict comes from the machine, #5049) or
    staging fixture files into a real repo's index. Neither is reachable through
    an inherited environment.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    }
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    proc = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, env=env
    )
    assert proc.returncode == 0, proc.stderr


def _own_git_repo(root: Path) -> None:
    """Make `root` a real work tree — the guard reads the TRACKED set there.

    `.worktrees/` is ignored, exactly as it is in this repository, so a nested
    worktree is untracked by construction rather than by the guard's guess.
    """
    _write(root / ".gitignore", ".worktrees/\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")


def test_clause_vii_verdict_does_not_depend_on_nested_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nested worktree is NOT this repository, so it cannot move the verdict.

    Observed 2026-09-28: the hub checkout, carrying
    `.worktrees/merge-strategy-fix/.gitattributes` (`merge=union` on the two
    registries), reported clause (vii) DIVERGED naming
    `.worktrees/merge-strategy-fix/config/ci-surfaces.yml`, while the SAME commit
    in CI passed. The local verdict is what a lane diagnosing a red `main` reads,
    so a verdict that tracks which worktrees happen to exist on the machine both
    misleads the lane that trusts it and discredits the lane that dismisses it.

    The third assertion keeps the fix from being vacuous: the scan must still see
    the REPOSITORY's own tracked `.gitattributes` at depth, so a clause that was
    simply switched off would fail here instead of passing. The fourth pins the
    FAIL-OPEN reading git's view introduces: `GIT_INDEX_FILE` aimed at nothing
    makes `git ls-files` exit 0 with EMPTY output, which would report "no union"
    while a tracked union is active — ambient env must not redirect the read.
    """
    root = make_tree(tmp_path, merge_config())
    nested = root / ".worktrees" / "merge-strategy-fix"
    _write(nested / ".gitattributes", UNION_ATTRS)
    _write(nested / "config" / "ci-surfaces.yml", "leaked: true\n")
    _own_git_repo(root)

    with_nested = clause(root, "vii")

    (nested / ".gitattributes").unlink()
    (nested / "config" / "ci-surfaces.yml").unlink()
    (nested / "config").rmdir()
    nested.rmdir()
    without_nested = clause(root, "vii")

    assert with_nested == without_nested == 0

    # ... and the scoped set is the REPOSITORY's, not "nothing": a TRACKED
    # `.gitattributes` at depth is still found, and its GLOB is still expanded
    # against the tracked set (the git-sourced path the walk case never takes).
    _write(root / "docs" / "product" / ".gitattributes", "config/*.yml merge=union\n")
    _write(root / "docs" / "product" / "config" / "ci-surfaces.yml", "x: 1\n")
    _git(root, "add", "-A")
    assert clause(root, "vii") == 1

    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "not-an-index"))
    assert clause(root, "vii") == 1


def test_clause_vii_missing_index_is_not_a_pass(tmp_path: Path) -> None:
    """The ON-DISK route to a silently-empty read, which nothing pinned.

    `git ls-files --cached` exits **0 with EMPTY stdout** when the index is
    missing, so the "resolved to NOTHING" guard is the only thing between that
    and a clause reporting "no union" while a tracked union is active. Removing
    that guard left ALL 142 tests green, i.e. this fail-open was one line from
    shipping unnoticed. The test pins the CODE, not the mechanism: the clause
    must not PASS.
    """
    root = make_tree(tmp_path, merge_config(), attrs=UNION_ATTRS)
    _write(root / "config" / "ci-surfaces.yml", "x: 1\n")
    _own_git_repo(root)
    (root / ".git" / "index").unlink()  # `ls-files` now exits 0, EMPTY
    with pytest.raises(mcg.GuardUnreadable):
        clause(root, "vii")


def test_clause_vii_gitdir_info_attributes_is_not_missed(tmp_path: Path) -> None:
    """`$GIT_DIR/info/attributes` is part of the sanctioned form and was
    entirely untested — deleting the whole read left the suite green. A union
    declared there is a fail-open when missed.
    """
    root = make_tree(tmp_path, merge_config())
    _write(root / ".git" / "info" / "attributes", "config/*.yml merge=union\n")
    _write(root / "config" / "ci-surfaces.yml", "x: 1\n")
    assert clause(root, "vii") == 1


def test_clause_vii_tracked_but_deleted_attributes_is_a_pass(tmp_path: Path) -> None:
    """The `is_file()` filter on the tracked set is deliberate, not incidental.

    A tracked-but-deleted `.gitattributes` is not on disk; reading it would
    raise `GuardUnreadable`, i.e. a false RED on a working tree that merely
    carries an uncommitted deletion — the "a lane reads a red that is not real"
    failure class this change exists to fix. Dropping the filter was invisible
    to the whole suite.
    """
    root = make_tree(tmp_path, merge_config(), attrs=UNION_ATTRS)
    _write(root / "config" / "ci-surfaces.yml", "x: 1\n")
    _own_git_repo(root)
    os.remove(root / ".gitattributes")  # still tracked, no longer on disk
    assert clause(root, "vii") == 0


def test_clause_vii_single_fail_propagating_invocation_is_green(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    assert clause(root, "vii") == 0


def test_clause_vii_noop_tool_not_naming_the_unioned_set_is_red(tmp_path: Path) -> None:
    """(c): a no-op tool satisfies the shape rule while validating nothing."""
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src="print('ok')\n"
    )
    assert clause(root, "vii") == 1


def test_clause_vii_python_c_payload_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "python3 -c 'exit(0)'")
    assert clause(root, "vii") == 1


def test_clause_vii_env_shadowing_is_red(tmp_path: Path) -> None:
    step = {
        "name": "Registry integrity",
        "run": "python3 tools/registry_integrity.py",
        "env": {"PYTHONPATH": "attacker"},
    }
    workflows = default_workflows()
    workflows["python-ci.yml"]["jobs"]["manifest-integrity"] = {
        "runs-on": "ubuntu-latest",
        "steps": [step],
    }
    workflows["python-ci.yml"]["jobs"]["python-ci-gate"] = {
        "runs-on": "ubuntu-latest",
        "needs": ["manifest-integrity"],
        "steps": [{"run": "true"}],
    }
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 1


# --- clause (viii)(a): I10, the HEAD-COMPUTED digest -----------------------


def test_clause_viii_a_green_today(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    assert clause(root, "viii_a") == 0


def test_clause_viii_a_removed_draft_is_red(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    config = merge_config(
        rule={
            "queue_conditions": [
                "base=main",
                *[f"check-success={c}" for c in CHEAP_FIVE],
            ]
        }
    )
    _write(root / ".mergify.yml", _dump(config))
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_verified_at_only_restamp_after_change_is_red(tmp_path: Path) -> None:
    """A definition change + only a `verified_at` bump must NOT pass (cycle 10)."""
    root = make_tree(tmp_path, merge_config())
    record = json.loads((root / mcg.RECORD_REL).read_text())
    record["verified_at"] = mcg._iso(mcg._now())
    (root / mcg.RECORD_REL).write_text(json.dumps(record))
    config = merge_config(rule={"queue_conditions": ["base=main", "check-success=docs"]})
    _write(root / ".mergify.yml", _dump(config))
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_definition_change_with_recut_is_green(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    config = merge_config(rule={"queue_conditions": ["base=main", "-draft", "check-success=docs"]})
    _write(root / ".mergify.yml", _dump(config))
    assert mcg.run_recut(root)[0] == 0
    assert clause(root, "viii_a") == 0


def test_clause_viii_a_queue_rule_reorder_changes_digest(tmp_path: Path) -> None:
    """Order is semantic (first-match-wins), so it is in the digest."""
    first = merge_config()
    second = merge_config()
    second["queue_rules"] = [first["queue_rules"][0], dict(first["queue_rules"][0], name="other")]
    root = make_tree(tmp_path, second)
    reordered = dict(second)
    reordered["queue_rules"] = list(reversed(second["queue_rules"]))
    _write(root / ".mergify.yml", _dump(reordered))
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_second_emitter_yaml_is_in_the_digest(tmp_path: Path) -> None:
    """Cycle 10: a `*.yaml` emitter must be in the map, not just `*.yml`."""
    root = make_tree(tmp_path, merge_config())
    extra = {"on": "pull_request", "jobs": {"python-ci-gate": {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}}}
    _write(root / ".github" / "workflows" / "extra.yaml", _dump(extra))
    assert mcg._gate_projection(root)["emitters"]["python-ci-gate"] == [
        ["extra.yaml", "python-ci-gate"],
        ["python-ci.yml", "python-ci-gate"],
    ]
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_settings_change_changes_digest(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    _write(root / ".github/settings.yml", DEFAULT_SETTINGS.replace("redis-guard", "other"))
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_stale_verified_at_self_heals(tmp_path: Path) -> None:
    """Staleness ALONE must not red the required job (#6002 freeze hazard).

    A matching `gate_digest` IS a current attestation of the gate definition, so
    an aged `verified_at` is a REFRESH TRIGGER, not a divergence. The clause
    re-derives the digest and reports AUTO-REFRESHED instead of blocking.
    """
    root = make_tree(tmp_path, merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 1)
    code, detail = mcg._clause_viii_a(root, mcg._load_record(root))
    assert code == 0, detail
    assert "AUTO-REFRESHED" in detail
    # Attributable: the message names the exact command that persists the refresh.
    # #6937: the tool is guarded (>=3.12), so it names the `uv run python` form —
    # the bare `python3` form its own guard refuses.
    assert "uv run python tools/mergify_config_guard.py --recut" in detail


def test_stale_record_cannot_red_the_required_job(tmp_path: Path) -> None:
    """Integration proof of requirement (a): `--static` is GREEN on a stale
    record, and the warning path fired first.

    This is the mutation proof for the freeze hazard: before this revision a
    stale record reddened `manifest-integrity` on every PR in the repository.
    """
    root = make_tree(tmp_path, merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 400)
    code, lines = mcg.run_static(root)
    assert code == 0, lines
    assert any("AUTO-REFRESHED" in line for line in lines), lines


def test_stale_refresh_failure_is_attributed_to_staleness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement (b): a stale record may red ONLY when the refresh was
    ATTEMPTED and failed for a readable reason — and the red must say STALENESS
    on the digest and name the exact refresh command, never a bare red a lane
    has to reverse-engineer.
    """
    root = make_tree(tmp_path, merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 1)
    real = mcg.gate_digest
    calls = {"n": 0}

    def flaky(path: Path) -> str:
        calls["n"] += 1
        if calls["n"] > 1:
            raise mcg.GuardUnreadable("simulated refresh read failure")
        return real(path)

    monkeypatch.setattr(mcg, "gate_digest", flaky)
    code, detail = mcg._clause_viii_a(root, mcg._load_record(root))
    assert calls["n"] >= 2, "the refresh must have been attempted"
    assert code == 1, detail
    assert "STALENESS" in detail
    assert "GuardUnreadable" in detail and "simulated refresh read failure" in detail
    assert "uv run python tools/mergify_config_guard.py --recut" in detail


def test_stale_refresh_digest_instability_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A digest that changes between two reads of the same tree cannot be
    silently refreshed — the instability fails closed, attributed to its cause."""
    root = make_tree(tmp_path, merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 1)
    real = mcg.gate_digest
    calls = {"n": 0}

    def unstable(path: Path) -> str:
        calls["n"] += 1
        return real(path) if calls["n"] == 1 else "0" * 64

    monkeypatch.setattr(mcg, "gate_digest", unstable)
    code, detail = mcg._clause_viii_a(root, mcg._load_record(root))
    assert code == 1, detail
    assert "not stable across two reads" in detail
    assert "uv run python tools/mergify_config_guard.py --recut" in detail


def test_stale_record_with_divergence_still_blocks(tmp_path: Path) -> None:
    """Staleness must not become a bypass: a DEFINITION change on a stale record
    is still DIVERGED (the digest check runs first)."""
    root = make_tree(tmp_path, merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 1)
    _write(
        root / ".mergify.yml",
        _dump(merge_config(rule={"queue_conditions": ["base=main", "check-success=docs"]})),
    )
    assert clause(root, "viii_a") == 1


def test_stale_record_with_bad_live_read_still_reds(tmp_path: Path) -> None:
    """Self-healing staleness must not launder a recorded I1 divergence."""
    root = make_tree(
        tmp_path,
        merge_config(),
        verified_days_ago=mcg.RECORD_FRESH_DAYS + 1,
        record_overrides={"live_result": "DIVERGED"},
    )
    assert clause(root, "viii_a") == 1


def test_stale_record_with_unparseable_timestamp_is_never_a_pass(tmp_path: Path) -> None:
    """UNKNOWN is never a pass — including on the stale path."""
    root = make_tree(tmp_path, merge_config(), record_overrides={"verified_at": "not-a-timestamp"})
    assert mcg.run_static(root)[0] == 2


def test_staleness_query_is_non_gating(tmp_path: Path) -> None:
    """The refresh workflow's change-gate: 0 fresh / 1 stale / 2 unreadable."""
    stale = make_tree(tmp_path / "stale", merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 3)
    code, lines = mcg.run_staleness(stale)
    assert code == 1, lines
    assert "STALE" in lines[0]
    assert "uv run python tools/mergify_config_guard.py --recut" in lines[0]

    fresh = make_tree(tmp_path / "fresh", merge_config())
    assert mcg.run_staleness(fresh)[0] == 0

    absent = make_tree(tmp_path / "absent", merge_config(), record=False)
    assert mcg.run_staleness(absent)[0] == 2


def test_staleness_tokens_are_explicit() -> None:
    """Every staleness state is named, so a caller reads a state not prose."""
    assert mcg.STALENESS_TOKEN == {
        0: "FRESH",
        1: "STALE",
        2: "UNKNOWN",
        3: "DIGEST-DIVERGED",
    }


def test_staleness_is_digest_aware_and_never_launders(tmp_path: Path) -> None:
    """A record whose digest DISAGREES with HEAD is its own state (3).

    THE LAUNDERING CASE (mutation proof for the new state): `--recut` overwrites
    `gate_digest` with HEAD's UNCONDITIONALLY, so a digest-blind staleness query
    would let the weekly workflow 'refresh' a genuine gate change as if only the
    timestamp moved — the guard laundering the bypass it exists to catch. The
    refreshable state (1) must therefore assert the digest matches HEAD too.
    """
    stale_safe = make_tree(
        tmp_path / "safe", merge_config(), verified_days_ago=mcg.RECORD_FRESH_DAYS + 3
    )
    code, lines = mcg.run_staleness(stale_safe)
    assert code == 1, lines
    assert mcg.STALENESS_TOKEN[code] == "STALE"

    diverged = make_tree(
        tmp_path / "diverged",
        merge_config(),
        verified_days_ago=mcg.RECORD_FRESH_DAYS + 3,
        record_overrides={"gate_digest": "0" * 64},
    )
    code, lines = mcg.run_staleness(diverged)
    assert code == 3, lines
    assert mcg.STALENESS_TOKEN[code] == "DIGEST-DIVERGED"
    assert "DIGEST-DIVERGED" in lines[0]
    assert "gate DEFINITION changed" in lines[0]
    assert "human" in lines[0]
    # Divergence is a real gate change, so it must NOT be the refreshable state.
    assert code != 1


def test_staleness_divergence_is_age_independent(tmp_path: Path) -> None:
    """A FRESH timestamp cannot hide a diverged digest.

    Age asks whether an attestation is due for renewal; the digest asks whether
    the record attests anything HEAD can honour. The second question is not
    answered by the first, so a diverged record is reported as such even when
    the freshness window has not elapsed.
    """
    diverged = make_tree(
        tmp_path,
        merge_config(),
        verified_days_ago=0,
        record_overrides={"gate_digest": "f" * 64},
    )
    code, lines = mcg.run_staleness(diverged)
    assert code == 3, lines
    assert "DIGEST-DIVERGED" in lines[0]
    # The token names the DIGEST, not staleness: this record is age-fresh.
    assert "STALE" not in mcg.STALENESS_TOKEN[3]


def test_staleness_unreadable_digest_is_unknown_never_a_pass(tmp_path: Path) -> None:
    """UNKNOWN is never a pass — including when the digest itself is unreadable."""
    missing = make_tree(
        tmp_path / "missing",
        merge_config(),
        verified_days_ago=mcg.RECORD_FRESH_DAYS + 3,
        record_overrides={"gate_digest": None},
    )
    code, lines = mcg.run_staleness(missing)
    assert code == 2, lines
    assert "UNKNOWN" in lines[0]
    assert mcg.STALENESS_TOKEN[code] == "UNKNOWN"

    non_string = make_tree(
        tmp_path / "weird",
        merge_config(),
        verified_days_ago=mcg.RECORD_FRESH_DAYS + 3,
        record_overrides={"gate_digest": ["not", "a", "digest"]},
    )
    assert mcg.run_staleness(non_string)[0] == 2


def test_staleness_cli_reports_divergence_with_its_own_token(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """The caller distinguishes the states by EXIT CODE and token, not prose."""
    diverged = make_tree(
        tmp_path,
        merge_config(),
        verified_days_ago=mcg.RECORD_FRESH_DAYS + 3,
        record_overrides={"gate_digest": "0" * 64},
    )
    assert mcg.main(["--staleness", "--root", str(diverged)]) == 3
    out = capsys.readouterr().out
    assert "STALENESS RESULT: DIGEST-DIVERGED" in out


def test_recut_would_launder_a_diverged_digest(tmp_path: Path) -> None:
    """The demonstrated failure, kept as the mutation proof for the gate.

    `--recut` is digest-UNCONDITIONAL (it is the documented human fix path for a
    real gate change), so a record carrying a diverged digest is overwritten
    with HEAD's and `--static` then reports SATISFIED. That is exactly why
    `run_staleness` must refuse to report this record as merely stale: without
    the new state the weekly job would run this and merge the launder.
    """
    root = make_tree(
        tmp_path,
        merge_config(),
        verified_days_ago=mcg.RECORD_FRESH_DAYS + 3,
        record_overrides={"gate_digest": "0" * 64},
    )
    # The staleness gate refuses to call this refreshable.
    assert mcg.run_staleness(root)[0] == 3
    # And `--static` is red on the same record (the required path is unchanged).
    assert mcg.run_static(root)[0] == 1
    # The vector the gate blocks: re-cutting erases the divergence.
    mcg.run_recut(root)
    assert json.loads((root / mcg.RECORD_REL).read_text())["gate_digest"] == mcg.gate_digest(root)
    assert mcg.run_static(root)[0] == 0


# ---------------------------------------------------------------------------
# The weekly refresher (`.github/workflows/mergify-guard-recut.yml`)
# ---------------------------------------------------------------------------

RECUT_WORKFLOW = ROOT / ".github/workflows/mergify-guard-recut.yml"


def _recut_run_step() -> str:
    doc = yaml.safe_load(RECUT_WORKFLOW.read_text())
    for step in doc["jobs"]["recut"]["steps"]:
        run = step.get("run", "")
        if "--staleness" in run and "--recut" in run:
            return run
    raise AssertionError("the recut workflow has no staleness/recut step")


def test_recut_workflow_refuses_to_launder_a_diverged_digest() -> None:
    """The workflow must not recut when `gate_digest != gate_digest(HEAD)`.

    It has to refuse on the EXIT CODE (3), before any re-cut runs, and say why —
    the gate definition changed and a human must decide.
    """
    run = _recut_run_step()
    divergence = run.index("3)")
    fallthrough = run.index("*)")
    recut_exec = run.index("tools/mergify_config_guard.py --recut\n")
    # The divergence branch exists, is dispatched before the fallthrough, and
    # runs strictly before the re-cut command itself.
    assert divergence < fallthrough, run
    assert divergence < recut_exec, run
    branch = run[divergence:fallthrough]
    assert "exit 1" in branch
    assert "gate DEFINITION changed" in branch
    assert "human" in branch


def test_recut_workflow_never_claims_an_unchecked_digest() -> None:
    """The PR body's 'digest unchanged' claim follows an actual comparison."""
    run = _recut_run_step()
    # The digest is captured before AND after the re-cut, and compared.
    assert 'before="' in run and 'after="' in run
    assert run.index("before=") < run.index("tools/mergify_config_guard.py --recut\n")
    assert run.index("after=") > run.index("tools/mergify_config_guard.py --recut\n")
    assert '"$after" != "$before"' in run
    assert "before and after the re-cut" in run


def test_recut_workflow_is_never_required() -> None:
    """The refresher stays non-required and absent from python-ci-gate's needs."""
    doc = yaml.safe_load(RECUT_WORKFLOW.read_text())
    # PyYAML parses the YAML 1.1 `on:` key as boolean True.
    triggers = doc.get("on") or doc.get(True) or {}
    assert "pull_request" not in triggers, triggers
    assert "pull_request_target" not in triggers, triggers

    ci = (ROOT / ".github/workflows/python-ci.yml").read_text()
    gate = ci[ci.index("\n  python-ci-gate:"):]
    needs_line = next(line for line in gate.splitlines() if line.strip().startswith("needs:"))
    assert "mergify-guard-recut" not in needs_line, needs_line


def test_clause_viii_a_duplicate_yaml_key_exits_2(tmp_path: Path) -> None:
    duplicate = (
        "queue_rules:\n"
        "  - name: main\n"
        "    name: other\n"
        "    queue_conditions: []\n"
        "    merge_conditions: []\n"
    )
    root = make_tree(tmp_path, duplicate, record=False)
    code, _ = mcg.run_static(root)
    assert code == 2


def test_clause_viii_a_absent_record_exits_2(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config(), record=False)
    code, _ = mcg.run_static(root)
    assert code == 2


# --- clause (viii)(b): I11, the declaration home ---------------------------


def test_clause_viii_b_new_reader_of_settings_is_red(tmp_path: Path) -> None:
    """Fixture for (1): a scratch repo whose workflow reads the file."""
    root = make_tree(tmp_path, merge_config())
    _write(
        root / ".github" / "workflows" / "reader.yml",
        _dump({"on": "pull_request", "jobs": {"r": {"runs-on": "ubuntu-latest", "steps": [{"run": "cat .github/settings.yml"}]}}}),
    )
    assert clause(root, "viii_b") == 1


def test_clause_viii_b_equality_inert_when_flag_absent(tmp_path: Path) -> None:
    """`.github/settings.yml` still declares `[redis-guard]`; the default is inert."""
    root = make_tree(tmp_path, merge_config())
    assert clause(root, "viii_b") == 0


def test_clause_viii_b_consistency_opt_in_enforces_equality(tmp_path: Path) -> None:
    root = make_tree(
        tmp_path, merge_config(), record_overrides={"settings_home_consistent": True}
    )
    assert clause(root, "viii_b") == 1  # file declares redis-guard, record has six


# ---------------------------------------------------------------------------
# Result tokens (S12): SATISFIED / DIVERGED / UNAVAILABLE are distinguishable
# ---------------------------------------------------------------------------


def _static_code(root: Path) -> int:
    return mcg.run_static(root)[0]


def test_result_token_satisfied(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    root = make_tree(tmp_path, merge_config())
    assert mcg.main(["--static", "--root", str(root)]) == 0
    assert "STATIC RESULT: SATISFIED" in capsys.readouterr().out


def test_result_token_diverged(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    config = merge_config(rule={"merge_conditions": ["check-success=docs"]})
    root = make_tree(tmp_path, config)
    assert mcg.main(["--static", "--root", str(root)]) == 1
    assert "STATIC RESULT: DIVERGED" in capsys.readouterr().out


def test_result_token_unavailable_is_distinct_from_diverged(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = make_tree(tmp_path, merge_config(), record=False)
    assert mcg.main(["--static", "--root", str(root)]) == 2
    out = capsys.readouterr().out
    assert "STATIC RESULT: UNAVAILABLE" in out
    assert "DIVERGED" not in out


# ---------------------------------------------------------------------------
# Live (I1) — injected fetcher, no network
# ---------------------------------------------------------------------------


def test_live_satisfied(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    code, lines = mcg.run_live(
        root,
        root / mcg.RECORD_REL,
        slug="o/r",
        fetch=lambda _: {"required_status_checks": {"contexts": SIX}},
        write=False,
    )
    assert code == 0, lines


def test_live_diverged(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    code, lines = mcg.run_live(
        root,
        root / mcg.RECORD_REL,
        slug="o/r",
        fetch=lambda _: {"required_status_checks": {"contexts": CHEAP_FIVE}},
        write=False,
    )
    assert code == 1, lines


def test_live_unavailable_when_read_fails(tmp_path: Path) -> None:
    def boom(_: str) -> object:
        raise mcg.GuardUnreadable("403")

    root = make_tree(tmp_path, merge_config())
    code, lines = mcg.run_live(
        root, root / mcg.RECORD_REL, slug="o/r", fetch=boom, write=False
    )
    assert code == 2, lines


def test_live_result_tokens_are_distinct() -> None:
    assert mcg.RESULT_TOKEN == {0: "SATISFIED", 1: "DIVERGED", 2: "UNAVAILABLE"}


def test_live_unavailable_does_not_overwrite_authoritative_fields(tmp_path: Path) -> None:
    """Fail-closed persistence: an UNAVAILABLE read is recorded as non-clean and
    must never overwrite the digest / required set a satisfied read established."""
    root = make_tree(tmp_path, merge_config())
    record_path = root / mcg.RECORD_REL
    before = json.loads(record_path.read_text())

    def boom(_: str) -> object:
        raise mcg.GuardUnreadable("403")

    mcg.run_live(root, record_path, slug="o/r", fetch=boom, write=True)
    after = json.loads(record_path.read_text())
    assert after["gate_digest"] == before["gate_digest"]
    assert after["required_contexts"] == before["required_contexts"]
    assert after["live_result"] == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Mutation proofs — break the safety property, the guard must go red
# ---------------------------------------------------------------------------


def test_mutation_shell_silencing_is_detected_by_the_shape_rule() -> None:
    """The property: a silenced validator is not a validator.

    The shape rule must reject every silencing idiom the workflow has used, and
    accept the single fail-propagating form.
    """
    assert mcg._single_command_run("python3 tools/registry_integrity.py") == [
        "python3",
        "tools/registry_integrity.py",
    ]
    for silenced in (
        "python3 tools/registry_integrity.py || true",
        "python3 tools/registry_integrity.py; exit 0",
        "python3 tools/registry_integrity.py && echo ok",
        "python3 tools/registry_integrity.py\necho done",
        "python3 tools/registry_integrity.py \\\n  --flag",
        "python3 tools/registry_integrity.py | tee out",
    ):
        assert mcg._single_command_run(silenced) is None, silenced


def test_mutation_removing_the_guard_step_would_remove_the_enforcement() -> None:
    """Mutation proof for the CI invocation: the guard step exists and is direct.

    If the step is deleted from the workflow, this test goes red — which is the
    observable difference between "enforced" and "a tool that exists".
    """
    workflow = yaml.safe_load((ROOT / ".github/workflows/python-ci.yml").read_text())
    steps = workflow["jobs"]["manifest-integrity"]["steps"]
    matching = [s for s in steps if "mergify_config_guard.py" in (s.get("run") or "")]
    assert len(matching) == 1, "the guard must be invoked exactly once in manifest-integrity"
    step = matching[0]
    assert mcg._single_command_run(step["run"]) == [
        "python3",
        "tools/mergify_config_guard.py",
        "--static",
    ]
    assert not step.get("continue-on-error")
    assert not step.get("shell")
    assert not step.get("if")


def test_mutation_gate_definition_change_is_not_silent(tmp_path: Path) -> None:
    """The whole point of I10: any gate-definition change forces a re-cut.

    A mutation that carries the definition change WITHOUT the record change must
    be red; the re-cut restores green. This is the non-vacuity proof — a
    detector that passed both would be fail-vain.
    """
    root = make_tree(tmp_path, merge_config())
    before = mcg.gate_digest(root)
    config = merge_config(
        rule={
            "queue_conditions": [
                "base=main",
                *[f"check-success={c}" for c in CHEAP_FIVE],
            ]
        }
    )
    _write(root / ".mergify.yml", _dump(config))
    after = mcg.gate_digest(root)
    assert before != after, "the mutation must actually change the digest"
    assert clause(root, "viii_a") == 1
    assert mcg.run_recut(root)[0] == 0
    assert clause(root, "viii_a") == 0


def test_static_is_hermetic_head_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """cycle 10: I10 is HEAD-computed — no base ref, no diff, no fetch, no shell.

    Proven by mutation: every shelled-out call is refused EXCEPT the one
    sanctioned read.

    Scoped by the nested-worktree fix. Clause (vii) reads the TRACKED set with
    `git ls-files` — the plan's own cycle-8(a) form
    (`docs/plans/2026-09-26-5215-merge-throughput.md`:
    `git ls-files -z '*.gitattributes' '.gitattributes'` plus
    `$GIT_DIR/info/attributes`) — and that is why the scan stopped being a
    filesystem walk: the walk descended into other lanes' worktrees under
    `.worktrees/` and made clause (vii)'s verdict depend on the machine. The read
    is of THIS tree's index: not a ref, not a diff, not a fetch. I10 is the clause
    cycle 10 argued the no-shell property FOR (every diff-based form was defeated
    and the fetch machinery deleted), so the ceiling is kept exact rather than
    abandoned: only `git ls-files` is allowed, and a NEW `subprocess.run` call
    anywhere on the static path still raises. (The primitive is `subprocess.run`
    because that is what the static path uses; a future `Popen`/`check_output`
    would need its own pin.)
    """
    root = make_tree(tmp_path, merge_config())
    _own_git_repo(root)  # a real work tree, so the one sanctioned read succeeds
    real_run = subprocess.run
    shells: list[list[str]] = []

    def recording_run(*args: object, **kwargs: object) -> object:
        words = args[0]
        assert isinstance(words, list), words
        if words[:3] != ["git", "-C", str(root)] or words[3] != "ls-files":
            raise AssertionError(f"the static clauses must not shell out: {words!r}")
        shells.append(list(words))
        return real_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(mcg.subprocess, "run", recording_run)
    assert mcg.run_static(root)[0] == 0
    assert len(shells) == 1


# ---------------------------------------------------------------------------
# Review-cycle regressions — the defects a fresh-context review found
# ---------------------------------------------------------------------------


def test_clause_i_negated_check_success_is_red(tmp_path: Path) -> None:
    """P0: `-check-success=python-ci-gate` requires the OPPOSITE of the invariant.

    Mergify's grammar is `[ "-" ] <attribute> ...`; stripping the `-` made an
    inverted merge gate say "python-ci-gate gates every merge".
    """
    config = merge_config(rule={"merge_conditions": ["-check-success=python-ci-gate"]})
    root = make_tree(tmp_path, config)
    assert clause(root, "i") == 1


def test_clause_iii_negated_check_success_is_red(tmp_path: Path) -> None:
    entry = [f"check-success={c}" for c in CHEAP_FIVE if c != "docs"]
    config = merge_config(rule={"queue_conditions": ["base=main", "-draft", "-check-success=docs", *entry]})
    root = make_tree(tmp_path, config)
    assert clause(root, "iii") == 1


def test_clause_iv_shrunk_record_is_red(tmp_path: Path) -> None:
    """P1: the record's required set must agree with the config's check set."""
    config = merge_config(rule={"queue_conditions": ["base=main", "-draft"]})
    root = make_tree(tmp_path, config, record_overrides={"required_contexts": ["python-ci-gate"]})
    assert clause(root, "iv") == 1


def test_clause_iv_cheap_set_cannot_be_empty(tmp_path: Path) -> None:
    config = merge_config(rule={"merge_conditions": [], "queue_conditions": ["base=main", "-draft"]})
    root = make_tree(tmp_path, config, record_overrides={"required_contexts": ["python-ci-gate"]})
    assert clause(root, "iv") == 1


def test_clause_vii_validator_outside_required_needs_is_red(tmp_path: Path) -> None:
    """§7: the validator must run in a job `python-ci-gate` reaches via `needs`."""
    workflows = default_workflows()
    workflows["python-ci.yml"]["jobs"]["stray"] = {
        "runs-on": "ubuntu-latest",
        "steps": [{"run": "python3 tools/registry_integrity.py"}],
    }
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_job_continue_on_error_is_red(tmp_path: Path) -> None:
    step = {"name": "Registry integrity", "run": "python3 tools/registry_integrity.py"}
    workflows = default_workflows()
    workflows["python-ci.yml"]["jobs"]["manifest-integrity"] = {
        "runs-on": "ubuntu-latest",
        "continue-on-error": True,
        "steps": [step],
    }
    workflows["python-ci.yml"]["jobs"]["python-ci-gate"] = {
        "runs-on": "ubuntu-latest",
        "needs": ["manifest-integrity"],
        "steps": [{"run": "true"}],
    }
    root = make_tree(
        tmp_path, merge_config(), workflows=workflows, attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_step_if_push_is_red(tmp_path: Path) -> None:
    step = {
        "name": "Registry integrity",
        "run": "python3 tools/registry_integrity.py",
        "if": "github.event_name == 'push'",
    }
    workflows = default_workflows()
    workflows["python-ci.yml"]["jobs"]["manifest-integrity"] = {
        "runs-on": "ubuntu-latest",
        "steps": [step],
    }
    workflows["python-ci.yml"]["jobs"]["python-ci-gate"] = {
        "runs-on": "ubuntu-latest",
        "needs": ["manifest-integrity"],
        "steps": [{"run": "true"}],
    }
    root = make_tree(
        tmp_path, merge_config(), workflows=workflows, attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_paths_not_covering_the_union_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py --paths README.md")
    assert clause(root, "vii") == 1


def test_clause_vii_naming_only_without_a_failing_statement_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        validator_src='REGISTRIES = ("config/ci-surfaces.yml",)\n',
    )
    assert clause(root, "vii") == 1


def test_clause_viii_a_future_verified_at_is_red(tmp_path: Path) -> None:
    root = make_tree(
        tmp_path, merge_config(), record_overrides={"verified_at": "2099-01-01T00:00:00Z"}
    )
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_second_queue_rule_is_red(tmp_path: Path) -> None:
    """The plan's named fixture: a second `queue_rule` => 1."""
    root = make_tree(tmp_path, merge_config())
    config = merge_config()
    first = config["queue_rules"][0]
    config["queue_rules"] = [first, dict(first, name="other")]
    _write(root / ".mergify.yml", _dump(config))
    assert clause(root, "viii_a") == 1


def test_clause_viii_a_allow_queue_branch_edit_changes_digest(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config())
    before = mcg.gate_digest(root)
    _write(root / ".mergify.yml", _dump(merge_config(rule={"allow_queue_branch_edit": True})))
    assert mcg.gate_digest(root) != before
    assert clause(root, "viii_a") == 1


def test_clause_viii_b_absent_settings_with_consistent_flag_exits_2(tmp_path: Path) -> None:
    root = make_tree(
        tmp_path,
        merge_config(),
        settings=None,
        record_overrides={"settings_home_consistent": True},
    )
    assert mcg.run_static(root)[0] == 2


def test_settings_reader_basename_collision_is_not_exempt(tmp_path: Path) -> None:
    """Exemption is by exact repo-relative path, never by basename."""
    root = make_tree(tmp_path, merge_config())
    _write(root / "tests" / "e2e" / "test_mergify_config_guard.py", "# reads .github/settings.yml\n")
    assert clause(root, "viii_b") == 1


def test_static_unexpected_error_exits_2(tmp_path: Path) -> None:
    """A malformed record must be UNAVAILABLE (2), never a traceback with exit 1."""
    root = make_tree(
        tmp_path, merge_config(), record_overrides={"required_contexts": ["python-ci-gate", 5]}
    )
    assert mcg.run_static(root)[0] == 2


def test_live_lhs_uses_only_positive_check_success(tmp_path: Path) -> None:
    """I1's LHS is `check-success` only — a `check-pending` name is not a gate."""
    config = merge_config(
        rule={
            "queue_conditions": [
                "base=main",
                "-draft",
                "check-pending=extra",
                *[f"check-success={c}" for c in CHEAP_FIVE],
            ]
        }
    )
    root = make_tree(tmp_path, config)
    code, lines = mcg.run_live(
        root,
        root / mcg.RECORD_REL,
        slug="o/r",
        fetch=lambda _: {"required_status_checks": {"contexts": SIX}},
        write=False,
    )
    assert code == 0, lines


# --- cycle-2 review regressions ---------------------------------------------


def test_clause_vii_shadow_gate_workflow_is_red(tmp_path: Path) -> None:
    """A second workflow defining a job id `python-ci-gate` must not shadow the
    real gate: the required gate has to be unique, so the ambiguity is red."""
    shadow_step = {"run": "python3 tools/registry_integrity.py"}
    workflows = default_workflows(
        python_ci_jobs={
            "manifest-integrity": {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]},
            "python-ci-gate": {
                "runs-on": "ubuntu-latest",
                "needs": ["manifest-integrity"],
                "steps": [{"run": "true"}],
            },
        },
        extra={
            "aaa-decoy.yml": {
                "on": "pull_request",
                "jobs": {
                    "python-ci-gate": {
                        "if": "github.event.pull_request == null",
                        "runs-on": "ubuntu-latest",
                        "steps": [shadow_step],
                    }
                },
            }
        },
    )
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_step_if_not_pull_request_is_red(tmp_path: Path) -> None:
    """`!= 'pull_request'` never runs on a PR — an earlier substring test admitted it."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        step_if="github.event_name != 'pull_request'",
    )
    assert clause(root, "vii") == 1


def test_clause_vii_step_if_event_pull_request_null_is_red(tmp_path: Path) -> None:
    """`github.event.pull_request == null` is false on a PR — must be rejected."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        step_if="github.event.pull_request == null",
    )
    assert clause(root, "vii") == 1


def test_clause_vii_step_if_not_push_is_red(tmp_path: Path) -> None:
    """`!= 'push'` can reach PR, but a conditionally-run validator is not a
    gate: the fail-closed allow-list requires unconditional (or a benign form)."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        step_if="github.event_name != 'push'",
    )
    assert clause(root, "vii") == 1


def test_clause_vii_fail_marker_inside_a_string_is_red(tmp_path: Path) -> None:
    """A no-op tool whose only 'assert' is a literal message is not a validator."""
    src = '''\
MSG = "assert config/ci-surfaces.yml is fine"
print(MSG)
'''
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


def test_clause_vii_real_failing_statement_is_green(tmp_path: Path) -> None:
    """A genuine `return 1` / `sys.exit(1)` satisfies the source check."""
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    assert clause(root, "vii") == 0


def test_settings_reader_concatenated_name_is_not_exempt(tmp_path: Path) -> None:
    """`"settings" + ".yml"` builds the same path and must still be a reader."""
    root = make_tree(tmp_path, merge_config())
    _write(root / "tools" / "evil.py", 'P = "settings" + ".yml"\n')
    assert clause(root, "viii_b") == 1


def test_settings_reader_glob_pattern_is_not_exempt(tmp_path: Path) -> None:
    """A glob naming the stem must still be detected."""
    root = make_tree(tmp_path, merge_config())
    _write(root / "tools" / "evil.py", 'import glob\nG = glob.glob(".github/settings*")\n')
    assert clause(root, "viii_b") == 1


def test_settings_reader_stray_pyc_outside_cache_is_scanned(tmp_path: Path) -> None:
    """A compiled module checked into the tree (outside `__pycache__`) is scanned."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "tools" / "legacy.pyc").write_bytes(b"\x00\x01settings.yml\x00")
    assert clause(root, "viii_b") == 1


# --- cycle-3 review regressions ---------------------------------------------


def test_clause_vii_step_if_pull_request_target_is_red(tmp_path: Path) -> None:
    """`pull_request_target` is a DIFFERENT event: the step never runs on a PR."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        step_if="github.event_name == 'pull_request_target'",
    )
    assert clause(root, "vii") == 1


def test_clause_vii_step_if_bare_event_name_is_red(tmp_path: Path) -> None:
    """A bare `github.event_name` is truthy everywhere, but the allow-list admits
    only the exact PR predicate or a benign form — fail-closed over-rejection."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        step_if="github.event_name",
    )
    assert clause(root, "vii") == 1


def test_clause_vii_exit_zero_variants_are_red(tmp_path: Path) -> None:
    """`sys.exit(0)`, `SystemExit(0)`, and `assert <truthy>` never fail."""
    for src in (
        'import sys\nsys.exit(0)\n',
        'raise SystemExit(0)\n',
        'assert True\n',
        'def helper():\n    return "registry"\nprint(helper())\n',
    ):
        root, _ = union_tree(
            tmp_path, "python3 tools/registry_integrity.py", validator_src=src
        )
        assert clause(root, "vii") == 1, src


def test_clause_vii_system_exit_nonzero_is_green(tmp_path: Path) -> None:
    src = 'REGISTRIES = ("config/ci-surfaces.yml",)\nraise SystemExit(1)\n'
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 0


def test_clause_vii_pythonoptimize_shadow_is_red(tmp_path: Path) -> None:
    """`PYTHONOPTIMIZE=1` strips `assert`, neutralising the validator."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        step_env={"PYTHONOPTIMIZE": "1"},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_job_level_env_shadow_is_red(tmp_path: Path) -> None:
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        job_env={"PYTHONPATH": "attacker"},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_workflow_defaults_shell_is_red(tmp_path: Path) -> None:
    """A workflow-level `defaults.run.shell` silences every run step."""
    root, _ = union_tree(
        tmp_path,
        "python3 tools/registry_integrity.py",
        workflow_shell="bash -c 'exit 0' {0}",
    )
    assert clause(root, "vii") == 1


def test_clause_vii_superstring_path_is_red(tmp_path: Path) -> None:
    """`backup/config/ci-surfaces.yml.bak` is not the unioned file."""
    src = 'REG = "backup/config/ci-surfaces.yml.bak"\nraise SystemExit(1)\n'
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


def test_settings_reader_non_utf8_bytes_is_red(tmp_path: Path) -> None:
    """A Latin-1 file storing the ASCII name literally must still be detected."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "tools" / "latin.py").write_bytes(
        b"# caf\xe9\nPATH = '.github/settings.yml'\n"
    )
    assert clause(root, "viii_b") == 1


# --- cycle-4 review regressions ---------------------------------------------


def test_clause_vii_negated_pr_contains_is_red(tmp_path: Path) -> None:
    """`!contains(..., 'pull_request')` runs on every event EXCEPT a PR."""
    for expr in (
        "!contains(github.event_name, 'pull_request')",
        "!(github.event_name == 'pull_request')",
        "contains(github.event_name, 'pull_request') == false",
        "github.event_name == 'pull_request' && false",
    ):
        root, _ = union_tree(
            tmp_path, "python3 tools/registry_integrity.py", step_if=expr
        )
        assert clause(root, "vii") == 1, expr


def test_clause_vii_dot_slash_path_is_green(tmp_path: Path) -> None:
    """`./config/ci-surfaces.yml` names the real file — the earlier lookbehind
    rejected it because it blocked a preceding `/`."""
    src = 'REG = "./config/ci-surfaces.yml"\nraise SystemExit(1)\n'
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 0


def test_clause_vii_unreferenced_function_failure_is_red(tmp_path: Path) -> None:
    """A fail statement in a never-called function is not an exit status."""
    for src in (
        'import sys\nREG = "config/ci-surfaces.yml"\ndef unused():\n    sys.exit(1)\n',
        'REG = "config/ci-surfaces.yml"\ndef remainder():\n    return 1\n',
    ):
        root, _ = union_tree(
            tmp_path, "python3 tools/registry_integrity.py", validator_src=src
        )
        assert clause(root, "vii") == 1, src


def test_live_non_dict_record_does_not_raise(tmp_path: Path) -> None:
    """A JSON array as the record must return a code, not raise TypeError."""
    root = make_tree(tmp_path, merge_config())
    (root / mcg.RECORD_REL).write_text("[]", encoding="utf-8")
    code, _ = mcg.run_live(
        root,
        root / mcg.RECORD_REL,
        slug="o/r",
        fetch=lambda _: {"required_status_checks": {"contexts": ["wrong"]}},
        write=True,
    )
    assert code == 1


# --- cycle-5 review regressions ---------------------------------------------


def test_clause_vii_conditional_ancestor_job_is_red(tmp_path: Path) -> None:
    """A skip cascades down `needs`: a conditional ancestor skips the validator."""
    step = {"run": "python3 tools/registry_integrity.py"}
    workflows = default_workflows(
        python_ci_jobs={
            "ancestor": {"runs-on": "ubuntu-latest", "if": "false", "steps": [{"run": "true"}]},
            "manifest-integrity": {
                "runs-on": "ubuntu-latest",
                "needs": ["ancestor"],
                "steps": [step],
            },
            "python-ci-gate": {
                "runs-on": "ubuntu-latest",
                "needs": ["manifest-integrity"],
                "steps": [{"run": "true"}],
            },
        }
    )
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 1


def test_clause_vii_glob_union_pattern_expands(tmp_path: Path) -> None:
    """`.gitattributes` `config/** merge=union` names the real file."""
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "ci-surfaces.yml").write_text("x: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text("config/** merge=union\n", encoding="utf-8")
    assert clause(root, "vii") == 0


def test_clause_vii_lambda_failure_is_red(tmp_path: Path) -> None:
    """A lambda body's `sys.exit` is not a module exit status."""
    src = (
        'import sys\nREG = "config/ci-surfaces.yml"\n'
        "f = lambda: sys.exit(1)\n"
    )
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


# --- cycle-6 review regressions ---------------------------------------------


def test_clause_vii_falsy_if_is_red(tmp_path: Path) -> None:
    """`if: 0` / `if: ""` are falsy in Actions: the step is SKIPPED, not unconditional."""
    for expr in (0, "0", ""):
        root, _ = union_tree(
            tmp_path, "python3 tools/registry_integrity.py", step_if=expr
        )
        assert clause(root, "vii") == 1, expr


def test_clause_vii_sibling_conditional_does_not_red(tmp_path: Path) -> None:
    """Only the validator's OWN ancestor path matters: a sibling job with a
    path-filter `if:` that the gate needs cannot skip `manifest-integrity`."""
    workflows = default_workflows(
        python_ci_jobs={
            "manifest-integrity": {
                "runs-on": "ubuntu-latest",
                "steps": [{"run": "python3 tools/registry_integrity.py"}],
            },
            "test": {
                "runs-on": "ubuntu-latest",
                "if": "needs.changes.outputs.python == 'true'",
                "steps": [{"run": "true"}],
            },
            "python-ci-gate": {
                "runs-on": "ubuntu-latest",
                "if": "always()",
                "needs": ["manifest-integrity", "test"],
                "steps": [{"run": "true"}],
            },
        }
    )
    root = make_tree(
        tmp_path,
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root, "vii") == 0


def test_clause_vii_recursive_glob_requires_nested_files(tmp_path: Path) -> None:
    """`config/**` unions nested files too, so naming only the direct child reds."""
    root, _ = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "ci-surfaces.yml").write_text("x: 1\n", encoding="utf-8")
    (root / "config" / "sub").mkdir(parents=True, exist_ok=True)
    (root / "config" / "sub" / "extra.yml").write_text("y: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text("config/** merge=union\n", encoding="utf-8")
    assert clause(root, "vii") == 1


def test_nested_gitattributes_is_anchored(tmp_path: Path) -> None:
    """`docs/.gitattributes` with `*.yml` unions `docs/*.yml`, not the root's."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / ".gitattributes").write_text("*.yml merge=union\n", encoding="utf-8")
    (root / "docs" / "x.yml").write_text("a: 1\n", encoding="utf-8")
    (root / "root.yml").write_text("b: 1\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"docs/x.yml"}


def test_attr_macro_is_expanded(tmp_path: Path) -> None:
    """`[attr]m merge=union` + `config/ci-surfaces.yml m` unions the real file."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "ci-surfaces.yml").write_text("x: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text(
        "[attr]myunion merge=union\nconfig/ci-surfaces.yml myunion\n", encoding="utf-8"
    )
    assert mcg._unioned_files(root) == {"config/ci-surfaces.yml"}


def test_clause_vii_indirect_helper_failure_is_red(tmp_path: Path) -> None:
    """Reachability is transitive: a helper called only by a never-called function
    is not an exit status."""
    src = (
        'REG = "config/ci-surfaces.yml"\n'
        "def unused():\n    helper()\n"
        "def helper():\n    return 1\n"
        'print("ok")\n'
    )
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


# --- cycle-7 review regressions ---------------------------------------------


def test_gitattributes_no_slash_matches_any_depth(tmp_path: Path) -> None:
    """A no-slash pattern matches at any depth (gitignore semantics)."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / ".gitattributes").write_text("*.yml merge=union\n", encoding="utf-8")
    (root / "top.yml").write_text("a: 1\n", encoding="utf-8")
    (root / "sub").mkdir(parents=True, exist_ok=True)
    (root / "sub" / "deep.yml").write_text("b: 1\n", encoding="utf-8")
    unioned = mcg._unioned_files(root)
    assert {"top.yml", "sub/deep.yml"} <= unioned


def test_gitattributes_nested_leading_slash_is_dir_anchored(tmp_path: Path) -> None:
    """`/x.yml` in `nest/.gitattributes` anchors to `nest/`, not the repo root."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "nest").mkdir(parents=True, exist_ok=True)
    (root / "nest" / ".gitattributes").write_text("/x.yml merge=union\n", encoding="utf-8")
    (root / "nest" / "x.yml").write_text("a: 1\n", encoding="utf-8")
    (root / "x.yml").write_text("b: 1\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"nest/x.yml"}


def test_attr_macro_expands_transitively(tmp_path: Path) -> None:
    """`[attr]b a` where `a` is a macro must resolve to `merge=union`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    (root / ".gitattributes").write_text(
        "[attr]a merge=union\n[attr]b a\nf.txt b\n", encoding="utf-8"
    )
    assert mcg._unioned_files(root) == {"f.txt"}


def test_attr_macro_is_inherited_by_nested_file(tmp_path: Path) -> None:
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / ".gitattributes").write_text("[attr]m merge=union\n", encoding="utf-8")
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / ".gitattributes").write_text("*.yml m\n", encoding="utf-8")
    (root / "docs" / "x.yml").write_text("a: 1\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"docs/x.yml"}


def test_gitattributes_bracket_negation(tmp_path: Path) -> None:
    """`[!r]` is a NEGATED class in git; Python `re` needs `[^r]`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / ".gitattributes").write_text("cfg/[!r]eg.yml merge=union\n", encoding="utf-8")
    (root / "cfg").mkdir(parents=True, exist_ok=True)
    (root / "cfg" / "!eg.yml").write_text("a: 1\n", encoding="utf-8")
    (root / "cfg" / "seg.yml").write_text("b: 1\n", encoding="utf-8")
    (root / "cfg" / "reg.yml").write_text("c: 1\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"cfg/!eg.yml", "cfg/seg.yml"}


def test_gitattributes_empty_class_does_not_raise(tmp_path: Path) -> None:
    """`[]` is git-legal (matches nothing) and must not raise `re.error`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / ".gitattributes").write_text("[] merge=union\n", encoding="utf-8")
    assert mcg._unioned_files(root) == set()


def test_clause_vii_explicit_null_if_is_red(tmp_path: Path) -> None:
    """A bare `if:` parses to null (falsy) — the step is skipped."""
    _root, workflows = union_tree(tmp_path, "python3 tools/registry_integrity.py")
    workflows["python-ci.yml"]["jobs"]["manifest-integrity"]["steps"][0]["if"] = None
    root2 = make_tree(
        tmp_path / "b",
        merge_config(),
        workflows=workflows,
        attrs=UNION_ATTRS,
        files={"tools/registry_integrity.py": VALIDATOR_SRC},
    )
    assert clause(root2, "vii") == 1


def test_static_reds_on_a_recorded_live_divergence(tmp_path: Path) -> None:
    """A stored `live_result: DIVERGED` (I1's whole point) must red `--static`."""
    root = make_tree(
        tmp_path, merge_config(), record_overrides={"live_result": "DIVERGED"}
    )
    assert mcg.run_static(root)[0] == 1


# --- cycle-8 review regressions ---------------------------------------------


def test_gitattributes_caret_negation(tmp_path: Path) -> None:
    """`[^r]` is negation too (git wildmatch), not a literal caret."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / ".gitattributes").write_text("cfg/[^r]eg.yml merge=union\n", encoding="utf-8")
    (root / "cfg").mkdir(parents=True, exist_ok=True)
    for name in ("!eg.yml", "seg.yml", "reg.yml"):
        (root / "cfg" / name).write_text("a: 1\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"cfg/!eg.yml", "cfg/seg.yml"}


def test_gitattributes_reversed_range_is_a_superset(tmp_path: Path) -> None:
    """`[z-a]` matches git's first endpoint; the guard must not fall open to {}."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "z.yml").write_text("a: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text("config/[z-a].yml merge=union\n", encoding="utf-8")
    assert "config/z.yml" in mcg._unioned_files(root)


def test_gitattributes_leading_close_bracket_member(tmp_path: Path) -> None:
    """`[]a]` makes `]` a literal member of the class."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "cfg").mkdir(parents=True, exist_ok=True)
    (root / "cfg" / "].yml").write_text("a: 1\n", encoding="utf-8")
    (root / "cfg" / "a.yml").write_text("b: 1\n", encoding="utf-8")
    (root / "cfg" / "b.yml").write_text("c: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text("cfg/[]a].yml merge=union\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"cfg/].yml", "cfg/a.yml"}


def test_gitattributes_escaped_star_is_literal(tmp_path: Path) -> None:
    """`\\*.yml` names the literal file `*.yml`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "*.yml").write_text("a: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text("\\*.yml merge=union\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"*.yml"}


def test_git_dir_is_never_unioned(tmp_path: Path) -> None:
    """A bare `*` pattern must not union files under `.git/`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "config").write_text("x\n", encoding="utf-8")
    (root / ".gitattributes").write_text("* merge=union\n", encoding="utf-8")
    assert not any(u.startswith(".git/") for u in mcg._unioned_files(root))


def test_clause_vii_helper_data_return_is_red(tmp_path: Path) -> None:
    """A helper's `return []` is data, not an exit status."""
    src = (
        'REG = "config/ci-surfaces.yml"\n'
        "def load():\n    return []\n"
        "print(load())\n"
    )
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


def test_names_path_rejects_parent_directory_prefix(tmp_path: Path) -> None:
    assert mcg._names_path("config/ci-surfaces.yml", "../config/ci-surfaces.yml") is False
    assert mcg._names_path("config/ci-surfaces.yml", "foo./config/ci-surfaces.yml") is False


def test_names_path_rejects_a_directory_prefix(tmp_path: Path) -> None:
    """`backup/config/ci-surfaces.yml` is a different file; `./config/...` is the same."""
    assert mcg._names_path("config/ci-surfaces.yml", "backup/config/ci-surfaces.yml") is False
    assert mcg._names_path("config/ci-surfaces.yml", "x/config/ci-surfaces.yml") is False
    assert mcg._names_path("config/ci-surfaces.yml", "./config/ci-surfaces.yml") is True
    assert mcg._names_path("config/ci-surfaces.yml", "'config/ci-surfaces.yml'") is True


def test_clause_vii_bare_systemexit_is_red(tmp_path: Path) -> None:
    """`raise SystemExit` (no call) exits 0."""
    src = 'REG = "config/ci-surfaces.yml"\nraise SystemExit\n'
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


def test_clause_vii_nested_scope_failure_is_red(tmp_path: Path) -> None:
    """A call inside a never-invoked nested function is not live."""
    src = (
        'REG = "config/ci-surfaces.yml"\n'
        "def live_main():\n"
        "    def inner():\n"
        "        helper()\n"
        '    print("ok")\n'
        "def helper():\n    return 1\n"
        "live_main()\n"
    )
    root, _ = union_tree(
        tmp_path, "python3 tools/registry_integrity.py", validator_src=src
    )
    assert clause(root, "vii") == 1


def test_gitattributes_negated_class_with_close_member(tmp_path: Path) -> None:
    """`[!]]` negates a class whose only member is a literal `]`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "cfg").mkdir(parents=True, exist_ok=True)
    for name in ("a.yml", "b.yml", "z.yml"):
        (root / "cfg" / name).write_text("a: 1\n", encoding="utf-8")
    (root / ".gitattributes").write_text("cfg/[!]].yml merge=union\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"cfg/a.yml", "cfg/b.yml", "cfg/z.yml"}


def test_gitattributes_escaped_literal_name(tmp_path: Path) -> None:
    """`docs/README\\.md` (no glob metachar) names `docs/README.md`."""
    root = make_tree(tmp_path, merge_config(), files={"tools/keep.py": "x = 1\n"})
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "README.md").write_text("a\n", encoding="utf-8")
    (root / ".gitattributes").write_text("docs/README\\.md merge=union\n", encoding="utf-8")
    assert mcg._unioned_files(root) == {"docs/README.md"}


# ---------------------------------------------------------------------------
# #10897 — the FOLD's CI priority (the third mechanism of the batch-gate answer)
# ---------------------------------------------------------------------------
#
# The owner's question (2026-11-04): *"will we have a way to prioritise for CI
# queues the combined ones? so their components don't land before and disrupt the
# process?"* The two STRUCTURAL mechanisms live on PR #10902 (a superseded
# constituent cannot ENTER the queue, and `tools/batch_open.py` closes it at
# fold-open). This file pins the PRIORITY mechanism, which orders the queue.


def test_the_fold_priority_rule_outranks_the_accelerator() -> None:
    """A fold must beat the accelerator: Mergify uses the FIRST matching rule.

    Two labels on one PR is the case that decides it — read in file order, so
    `fold (batch gate)` above `queue accelerator` is what makes 9000 win over
    `high` (3000; unmatched is `medium`, 2000). A future editor who renumbers the
    fold rule to `high` while leaving it in place, or who appends it below the
    accelerator, breaks the same property from either side — hence both arms.

    The interruption flag is asserted because it is the ONLY part of this rule
    that costs anything (it cancels checks already running): it must be a
    deliberate true, not an inherited default.
    """
    doc = mcg._load_mergify(ROOT)
    rules = doc["priority_rules"]
    names = [r["name"] for r in rules]
    fold = next(i for i, r in enumerate(rules) if "batch-fold" in " ".join(r["conditions"]))
    accel = next(i for i, r in enumerate(rules) if r["name"] == "queue accelerator")
    assert fold < accel, f"the fold rule must be evaluated first; order is {names}"
    priority = rules[fold]["priority"]
    assert isinstance(priority, int) and 3000 < priority <= 10_000, priority
    assert rules[fold]["allow_checks_interruption"] is True


def test_the_queue_config_still_satisfies_every_protection_clause() -> None:
    """The invariant this change must not disturb, asserted where the guard lives.

    `queue_conditions ∪ merge_conditions` == the live required set, each name in
    exactly ONE list. Breaking it deadlocks every PR in the repository, so it is
    pinned here as well as in `test_required_set_sync.py`.

    ⚠️ `LIVE_REQUIRED` is a CONTRACT PIN, not a shape-pin: it must move WITH the
    required set, in the same change that moves branch protection. The sentence
    this docstring used to carry — "the union is unchanged by this change" — was
    true only of the batch-gate's priority rule (`-label=superseded-by-fold`),
    which names no check; #15291 grew the union 7 -> 9, so read that claim as
    scoped to THAT change and never as a licence to leave this constant alone.
    """
    doc = mcg._load_mergify(ROOT)
    per_list: dict[str, set[str]] = {"queue": set(), "merge": set()}
    for rule in doc["queue_rules"]:
        for key, bucket in (("queue_conditions", "queue"), ("merge_conditions", "merge")):
            per_list[bucket].update(mcg._success_names(rule.get(key) or []))
    union = per_list["queue"] | per_list["merge"]
    assert union == set(LIVE_REQUIRED), sorted(union)
    assert not (per_list["queue"] & per_list["merge"]), (
        "a required check named in BOTH lists violates the file's own contract")
