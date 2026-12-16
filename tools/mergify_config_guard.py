#!/usr/bin/env python3
"""Protection-invariant guard for the Mergify entry/merge gate (#5215, Task 4).

WHY THIS FILE EXISTS
--------------------
The #5215 merge-throughput plan's whole safety argument is that every lever must
answer *"what does this stop protecting, and why is that safe?"* (§2). §3 lists
the protection invariants; this tool makes them MECHANICAL, so the answer is
asserted on every event instead of trusted to a reviewer who remembers it.

#5384 and #5527 changed queue settings in production (`branch_protection_injection_mode`,
`max_parallel_checks`, `priority_rules`). The invariants those changes must not
violate now fail closed.

USAGE
-----
    uv run python tools/mergify_config_guard.py --static
        exit 0 = every static clause passes (SATISFIED)
        exit 1 = a clause is violated (DIVERGED)
        exit 2 = config absent/unreadable, a duplicate/merge YAML key, an
                 unrecognised injection mode, or absent gate record (UNAVAILABLE)

    uv run python tools/mergify_config_guard.py --live
        OPERATIONAL, needs an admin credential (`Administration: read`); it is
        NOT run by CI — a fail-closed admin read inside CI would deadlock every
        PR (`GITHUB_TOKEN` cannot hold `Administration: read`).
        exit 0 = I1 SATISFIED; 1 = DIVERGED; 2 = UNAVAILABLE (recorded non-clean)

    uv run python tools/mergify_config_guard.py --recut
        Recompute I10's `gate_digest` from HEAD and refresh `verified_at`.
        This is the documented, bypass-free fix path when I10 reds because the
        gate's definition changed (the digest is HEAD-computed, so the fix is a
        re-cut, never a `--admin` merge).

    uv run python tools/mergify_config_guard.py --staleness
        NON-GATING, DIGEST-AWARE freshness query. It distinguishes a stale
        record that still attests HEAD (safe: only the timestamp moves) from a
        record whose digest DISAGREES with HEAD (NOT safe: an automatic re-cut
        would launder a real gate-definition change).
        exit 0 = fresh; 1 = stale, digest matches HEAD; 2 = unreadable/absent
        (UNKNOWN, never a pass); 3 = gate_digest != gate_digest(HEAD),
        independent of age (a human must decide — the automatic re-cut is refused).
        The weekly `mergify-guard-recut` workflow uses it to decide whether a
        refresh is needed; it never gates a pull request.

    uv run python tools/mergify_config_guard.py --print-digest
        Print the head-computed `gate_digest` (used to author the record).

I10 FRESHNESS IS SELF-HEALING (never a timer that freezes the repo)
-------------------------------------------------------------------
I10 BLOCKS on exactly one condition: `record.gate_digest != gate_digest(HEAD)` —
the record no longer attests the gate definition. Staleness ALONE does not
block. `--staleness` consults that SAME comparison before it reports anything
refreshable: a stale record whose digest matches HEAD is a safe refresh (exit
1), while a record whose digest DISAGREES with HEAD — stale or not — is a real
gate change in progress and is reported as its own state (exit 3,
`DIGEST-DIVERGED`, age-independent) that
forbids the automatic re-cut — otherwise the weekly self-healer would overwrite
the divergent digest with HEAD's and launder the very bypass the guard exists
to catch. When the digest still matches HEAD but `verified_at` is older than
RECORD_FRESH_DAYS, `--static` re-derives the digest and reports AUTO-REFRESHED:
a matching digest IS a current attestation, so the only field a re-cut moves is
the timestamp. A required job that reds on a wall clock would freeze every pull
request in the repository while asserting nothing the digest does not already
assert. If that re-derivation cannot be applied for a readable reason, the
failure is attributed to STALENESS on the digest and names the exact `--recut`
command — never a bare red a lane has to reverse-engineer.

RESULT TOKENS (S12 asserts each is reachable, and that UNAVAILABLE is
distinguishable from DIVERGED): SATISFIED / DIVERGED / UNAVAILABLE. The
`--staleness` mode carries its own token map (FRESH / STALE / UNKNOWN /
DIGEST-DIVERGED) because its states are not the three-way clause outcome: a
matching-digest record and a diverged-digest record are both "not fresh"
yet demand opposite callers' actions, so the shared DIVERGED token cannot name
them.

FAIL-CLOSED POLARITY
--------------------
An unreadable, absent, or UNRECOGNISED value is never a pass. An unknown
injection mode, a duplicate YAML key, an unresolvable workflow parse, or a
missing record all exit 2 (UNAVAILABLE). Only a positively-satisfied clause
exits 0.

WHAT THE GUARD DELIBERATELY DOES *NOT* CLAIM
--------------------------------------------
Clause (viii)(a) is a SILENCE detector for TH6, not TH6's cover (§7): it cannot
see an emitting job's `if:`/`needs:`/`continue-on-error`/`steps`, so a PR that
guts a required job (which then reports Success while skipped — #2055/#5649) or
re-badges it with a second `name:` is caught by NO clause here. That vector
(TH2-gut/TH7) is out of the plan's bound (#5649). What this clause asserts is
that no change to the gate's DEFINITION is silent: the record must be re-cut.

I5 (a red job inside the required aggregate's `needs` reddens the aggregate) is
NOT re-implemented here — it is already asserted by
`tests/test_ci_selection.py::test_drift_gate_cannot_skip_the_test_matrix` and
`tests/test_ci_selection.py::test_required_gate_covers_the_long_legs`.
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/mergify_config_guard.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/mergify_config_guard.py`"
    )

import argparse
import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parent.parent

MERGIFY_REL = ".mergify.yml"
SETTINGS_REL = ".github/settings.yml"
RECORD_REL = "docs/ci/required-contexts.json"
WORKFLOW_REL = ".github/workflows"

DEFAULT_INJECTION_MODE = "queue"
KNOWN_INJECTION_MODES = ("queue", "merge")
HEAVY_CONTEXT = "python-ci-gate"

# I10's freshness threshold. It is a REFRESH TRIGGER, not a block: when the
# record's digest still matches HEAD, `--static` re-derives the digest and
# auto-refreshes instead of failing (see `_clause_viii_a`). Staleness alone must
# never red the REQUIRED `manifest-integrity` job — a timer-driven block would
# freeze every pull request in the repository while asserting nothing the digest
# does not already assert. I1's live read carries its own, looser quarterly
# window and is tracked in a separate key so the two are never conflated.
RECORD_FRESH_DAYS = 7
LIVE_FRESH_DAYS = 90

# The numbered clause inventory. A test pins this tuple, so a clause cannot be
# deleted or renamed silently (#5649 is the residual for a PR that edits the
# pinning test or the workflow together with the clause body).
CLAUSE_IDS = ("i", "ii", "iii", "iv", "v", "vi", "vii", "viii")

# Clause (vii) reads the repository's tracked file list from `git ls-files`. That
# is the one subprocess on the static path, so it carries a bound: an
# unresponsive git (stalled mount, a credential prompt) must not hang the
# required `manifest-integrity` job with output indistinguishable from a slow
# run. On timeout the read is treated as FAILED, not as an empty result.
GIT_TIMEOUT_S = 120

# I11 clause (1): files that may legitimately name `.github/settings.yml`. The
# guard READS it (I10's projection includes it) and its test proves that reading
# does not make the stale declaration authoritative — a DECLARATION-HOME CHECK
# is not an authoritative reader. Any OTHER reader is the bug I11 exists to
# catch, so exactly these two paths are exempt.
DECLARATION_HOME_CHECKERS = (
    "tools/mergify_config_guard.py",
    "tests/test_mergify_config_guard.py",
    # #6144: the required-set guard and its test CROSS-CHECK the declaration home
    # against `.mergify.yml` and live protection. They read it to assert
    # EQUALITY, never to take behaviour from it, so they are checkers in exactly
    # the sense this exemption exists for. Registered explicitly, as the design
    # requires: an unregistered checker is indistinguishable from a reader.
    ".github/scripts/check-required-set.py",
    "tests/test_required_set_sync.py",
)

EXIT_OK, EXIT_DIVERGED, EXIT_UNAVAILABLE = 0, 1, 2
RESULT_TOKEN = {0: "SATISFIED", 1: "DIVERGED", 2: "UNAVAILABLE"}

# `--staleness` needs a FOURTH state the three-way clause outcome cannot express:
# a stale record whose digest STILL MATCHES HEAD (safe — a re-cut moves only the
# timestamp) must be distinguishable, by exit code alone, from a record whose
# digest DISAGREES with HEAD (NOT safe — a re-cut would launder a real gate
# change). The divergence state is age-INDEPENDENT: it is reported whether or not
# the freshness window has elapsed, so its token names the DIGEST, never
# staleness. Both are non-zero and both are "not fresh", so `EXIT_DIVERGED` is
# the wrong code for the safe one and, used for both, makes the workflow's shell
# check undecidable without parsing prose.
EXIT_DIGEST_DIVERGED = 3
STALENESS_TOKEN = {
    EXIT_OK: "FRESH",
    EXIT_DIVERGED: "STALE",
    EXIT_UNAVAILABLE: "UNKNOWN",
    EXIT_DIGEST_DIVERGED: "DIGEST-DIVERGED",
}

# Shell operators that make a step a COMPOUND command. Clause (vii) requires the
# validator invocation to be the step's SOLE command: `python3 tool || true`,
# `python3 tool; exit 0`, `python3 tool && echo ok` and a trailing `echo done`
# all satisfy "the validator runs" while never failing.
_FORBIDDEN_SHELL = (";", "&&", "||", "&", "|", "$(", "`")

# `env:` keys that can neutralise a Python validator: a PR-authored
# `PYTHONPATH` + `sitecustomize.py` can shadow `sys.exit`; `PYTHONSTARTUP` runs
# on interactive start; `PYTHONHOME` re-roots the stdlib.
_PYTHON_ENV_SHADOWS = ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONOPTIMIZE")


class GuardUnreadable(Exception):
    """Evidence absent, unparseable, or carrying an unrecognised value (exit 2)."""


# ---------------------------------------------------------------------------
# Strict YAML loading — duplicate keys and merge keys are REFUSED (I10)
# ---------------------------------------------------------------------------


class _StrictLoader(yaml.SafeLoader):
    """A SafeLoader that refuses duplicate mapping keys and YAML merge keys.

    `yaml.safe_load` silently keeps the LAST duplicate key, which is exactly the
    shape a `merge=union` (or a careless edit) produces. I10's canonical form
    cannot be computed from a document that admits duplicates, so refusal is
    exit 2 (unreadable evidence), never a pass.
    """

    def construct_mapping(self, node: yaml.Node, deep: bool = False) -> Any:
        seen: list[Any] = []
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise GuardUnreadable("YAML merge key ('<<') is not permitted")
            if not isinstance(key_node, yaml.ScalarNode):
                raise GuardUnreadable("non-scalar mapping key is not permitted")
            # Compare RESOLVED keys, not raw text: `on` and `true` both resolve
            # to True in YAML 1.1, so a text-only check misses the collision that
            # PyYAML then silently collapses.
            try:
                key = self.construct_object(key_node, deep=deep)
            except yaml.YAMLError:
                key = key_node.value
            if key in seen:
                raise GuardUnreadable(f"duplicate mapping key {key!r}")
            seen.append(key)
        return super().construct_mapping(node, deep=deep)


def _load_yaml(text: str, what: str) -> Any:
    try:
        return yaml.load(text, Loader=_StrictLoader)
    except GuardUnreadable:
        raise
    except yaml.YAMLError as exc:
        raise GuardUnreadable(f"{what}: invalid YAML: {exc}") from exc


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GuardUnreadable(f"{path}: unreadable ({exc})") from exc


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------


def _load_mergify(root: Path) -> dict:
    path = root / MERGIFY_REL
    if not path.is_file():
        raise GuardUnreadable(f"{MERGIFY_REL} is absent")
    doc = _load_yaml(_read(path), MERGIFY_REL)
    if not isinstance(doc, dict):
        raise GuardUnreadable(f"{MERGIFY_REL}: top level is not a mapping")
    rules = doc.get("queue_rules")
    if not isinstance(rules, list) or not rules:
        raise GuardUnreadable(f"{MERGIFY_REL}: queue_rules must be a non-empty list")
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise GuardUnreadable(f"{MERGIFY_REL}: queue rule #{index} is not a mapping")
        if not isinstance(rule.get("name"), str) or not rule["name"]:
            raise GuardUnreadable(f"{MERGIFY_REL}: queue rule #{index} needs a string name")
        for key in ("queue_conditions", "merge_conditions"):
            if key in rule and not isinstance(rule[key], list):
                raise GuardUnreadable(f"{MERGIFY_REL}: rule #{index} {key} must be a list")
            for cond in rule.get(key) or []:
                if not isinstance(cond, str):
                    raise GuardUnreadable(
                        f"{MERGIFY_REL}: rule #{index} {key} carries a non-string condition"
                    )
    return doc


def _load_record(root: Path, record_path: Path | None = None) -> dict | None:
    path = record_path if record_path is not None else root / RECORD_REL
    if not path.is_file():
        return None
    doc = _load_yaml(_read(path), str(path))
    if not isinstance(doc, dict):
        raise GuardUnreadable(f"{path}: top level is not a mapping")
    return doc


def _success_names(conditions: Iterable[str]) -> list[str]:
    """The bare names of POSITIVE `check-success=` conditions, in list order.

    A NEGATED `-check-success=X` means "X must NOT succeed" (Mergify's grammar is
    `[ "-" ] <attribute> ...`), so it is deliberately excluded here: including it
    would let an inverted gate satisfy the requirement it inverts.
    """
    names: list[str] = []
    for cond in conditions:
        kind, name, negated = _split_check(cond)
        if kind == "check-success" and not negated:
            names.append(name)
    return names


def _split_check(cond: str) -> tuple[str | None, str | None, bool]:
    """(kind, name, negated) for a check condition, else (None, None, False).

    Classification is by CONDITION PREFIX (`check-*` vs anything else), never by
    an exception list of example non-check conditions (cycle 4). The negation
    flag is returned, not discarded: `-check-success=X` is the OPPOSITE of
    `check-success=X`, and a guard that strips the `-` enforces the inverse of
    what it claims.
    """
    if not isinstance(cond, str):
        return None, None, False
    negated = cond.startswith("-")
    body = cond[1:] if negated else cond
    if not body.startswith("check-"):
        return None, None, False
    kind, _, name = body.partition("=")
    return kind, name, negated


def _all_check_pairs(rules: Iterable[dict]) -> list[tuple[str, str, bool]]:
    pairs: list[tuple[str, str, bool]] = []
    for rule in rules:
        for key in ("queue_conditions", "merge_conditions"):
            for cond in rule.get(key) or []:
                kind, name, negated = _split_check(cond)
                if kind is not None:
                    pairs.append((kind, name, negated))
    return pairs


def _effective_mode(rule: dict) -> str:
    """The rule's effective injection mode (`queue` when absent)."""
    return rule.get("branch_protection_injection_mode", DEFAULT_INJECTION_MODE)


# ---------------------------------------------------------------------------
# Workflow emitters
# ---------------------------------------------------------------------------


def _workflow_files(root: Path) -> list[Path]:
    directory = root / WORKFLOW_REL
    if not directory.is_dir():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if p.is_file() and p.suffix in (".yml", ".yaml")
    )


def _triggers(doc: dict) -> Any:
    """The `on:` value. PyYAML parses an unquoted `on:` as the boolean key True."""
    for key in ("on", True):
        if key in doc:
            return doc[key]
    return None


# A check emitted by a workflow triggered this way is emittable AT QUEUE ENTRY: entry is
# evaluated against the author PR head, and these triggers run on the same pull-request
# events (`opened`/`synchronize`/`reopened`/`edited`) and report their check-runs against
# that head. The difference between them is which revision of the workflow is loaded and
# which secrets it may see — not whether a PR run produces the check. Deliberately NOT
# extended to `push`/`workflow_run`: those are not PR-scoped, so a check emitted only by
# them still cannot be relied on at entry (clause (vi)'s failure, kept red).
#
# This arm exists because `ai-review-gate` — this repo's review-record gate, and the ENTRY
# condition #5433 added to `.mergify.yml` — is `pull_request_target`-only, so the stricter
# spelling refused the one check the enforcement point needs, on a predicate that did not
# model how the check is emitted.
PR_TRIGGERS = ("pull_request", "pull_request_target")


def _has_pull_request(triggers: Any) -> bool:
    """Emission test for clause (vi): does a PR run produce this workflow's checks?

    True for either PR trigger. Use `_has_pull_request_strict` where the question is
    whether the job RUNS AGAINST THE PR'S TREE — see its docstring.
    """
    if isinstance(triggers, str):
        return triggers in PR_TRIGGERS
    if isinstance(triggers, (list, dict)):
        return any(trigger in triggers for trigger in PR_TRIGGERS)
    return False


def _has_pull_request_strict(triggers: Any) -> bool:
    """`pull_request` ONLY — the predicate for "runs against the PR's own tree".

    The two triggers are NOT interchangeable for that question. `pull_request_target`
    loads the workflow from the BASE revision and, absent an explicit checkout of the
    PR head, runs base code — so a job hosted there never validates the PR's tree, and
    an `if: github.event_name == 'pull_request'` predicate inside it is FALSE (the step
    is skipped while a static reader counts it as running). Clause (vi) only asks
    whether a check is EMITTED on a PR (so it takes both triggers), while
    `_validator_candidates` (clause (vii)) asks whether the validator SEES the PR —
    which only `pull_request` supports. Keeping the two questions on one widened
    predicate would have certified a union validator that cannot see the union.
    """
    if isinstance(triggers, str):
        return triggers == "pull_request"
    if isinstance(triggers, (list, dict)):
        return "pull_request" in triggers
    return False


def _workflow_docs(root: Path) -> dict[str, dict]:
    """basename -> parsed doc, for every workflow file.

    An unparseable workflow is UNREADABLE evidence -> exit 2, never skipped: a
    skipped file would let clause (vi) pass vacuously.
    """
    docs: dict[str, dict] = {}
    for path in _workflow_files(root):
        doc = _load_yaml(_read(path), path.name)
        if not isinstance(doc, dict):
            raise GuardUnreadable(f"{path.name}: top level is not a mapping")
        docs[path.name] = doc
    return docs


def _emitters(docs: dict[str, dict]) -> list[dict]:
    """Every job's effective check-run name, workflow, id, and PR availability.

    The effective name is the job's `name:` field when set, else its job id
    (cycle 10). Keying on the job id alone let a second job carrying
    `name: docs` shadow a required context.
    """
    emitters: list[dict] = []
    for workflow, doc in docs.items():
        has_pr = _has_pull_request(_triggers(doc))
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            name = job.get("name")
            effective = name if isinstance(name, str) and name else str(job_id)
            emitters.append(
                {
                    "workflow": workflow,
                    "job": str(job_id),
                    "name": effective,
                    "has_pr": has_pr,
                }
            )
    return emitters


def _emitter_map(emitters: Iterable[dict]) -> dict[str, list[list[str]]]:
    """`effective check-run name -> sorted [(workflow, job)]` (I10's projection)."""
    mapping: dict[str, list[list[str]]] = {}
    for emitter in emitters:
        mapping.setdefault(emitter["name"], []).append(
            [emitter["workflow"], emitter["job"]]
        )
    return {name: sorted(entries) for name, entries in sorted(mapping.items())}


# ---------------------------------------------------------------------------
# I10 — the gate digest
# ---------------------------------------------------------------------------


def _gate_projection(root: Path) -> dict:
    """The entry-gate definition, canonicalized for the digest (I10).

    The projection is: every `queue_rules[*]` IN FILE ORDER (name + full
    condition lists + effective injection mode + `autoqueue`), a top-level
    `merge_conditions` if present, `merge_protections_settings.auto_merge_conditions`,
    `.github/settings.yml`, and the effective emitter map. Order is semantic
    (first-match-wins), so `queue_rules` stays a list. Throughput knobs
    (`batch_size`, `batch_max_wait_time`, `merge_method`) are deliberately NOT in
    the projection: the digest keys on WHAT THE GATE REQUIRES, not on how the
    queue batches.
    """
    doc = _load_mergify(root)
    rules = []
    for rule in doc["queue_rules"]:
        rules.append(
            {
                "name": rule["name"],
                "queue_conditions": list(rule.get("queue_conditions") or []),
                "merge_conditions": list(rule.get("merge_conditions") or []),
                "branch_protection_injection_mode": _effective_mode(rule),
                "autoqueue": rule.get("autoqueue"),
                # `allow_queue_branch_edit: true` makes Mergify trust the queue
                # branch content, including commits never reviewed in a PR — a
                # documented protection loss, so it is part of the digest. (Not
                # named in §3's projection list; a safety-positive extension.)
                "allow_queue_branch_edit": rule.get("allow_queue_branch_edit"),
            }
        )
    settings_path = root / SETTINGS_REL
    settings_text = _read(settings_path) if settings_path.is_file() else None
    mps = doc.get("merge_protections_settings")
    return {
        "queue_rules": rules,
        "merge_conditions": doc.get("merge_conditions"),
        "merge_protections_settings": {
            "auto_merge_conditions": (
                mps.get("auto_merge_conditions") if isinstance(mps, dict) else None
            )
        },
        "emitters": _emitter_map(_emitters(_workflow_docs(root))),
        "settings_yml": settings_text,
    }


def gate_digest(root: Path) -> str:
    """`sha256(canonical(entry-gate projection))` — UTF-8 JSON, sorted keys.

    `queue_rules` retains FILE ORDER (it is a list, so `sort_keys` cannot reorder
    it). Duplicate/merge keys were already refused at load, so the projection is
    a well-defined function of the tree.
    """
    canonical = json.dumps(
        _gate_projection(root), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_iso(value: Any, what: str) -> datetime:
    if not isinstance(value, str):
        raise GuardUnreadable(f"{what}: expected an ISO-8601 timestamp, got {value!r}")
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise GuardUnreadable(f"{what}: invalid timestamp {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Clause (vii) — the TH4 union validator
# ---------------------------------------------------------------------------


def _walk_files(root: Path) -> list[Path]:
    """Filesystem fallback for a root that is NOT inside a git work tree."""
    return sorted(
        path for path in root.rglob("*") if path.is_file() and ".git" not in path.parts
    )


def _git_env() -> dict[str, str]:
    """The environment for the guard's OWN git reads: no ambient `GIT_*` set.

    `git ls-files` must read THIS checkout's index, but `GIT_DIR`,
    `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR` and the object-dir
    overrides redirect which repository and index it reads. A redirected or
    non-existent index makes `ls-files` exit 0 with EMPTY output — which would
    read as "no managed attributes file sets merge=union" while a tracked union
    IS active: a FAIL-OPEN in the clause. The guard runs inside a workflow the
    PR itself can edit, so ambient environment must not be able to point the
    read somewhere else.

    All `GIT_*` go, not just the three redirections — including `GIT_CONFIG_*`,
    which is read-affecting (a `safe.directory` carried that way is a real
    container pattern). That is deliberate: honouring ambient config here would
    let the environment shape the read, and the cost is fail-CLOSED — the read
    fails, `_has_git_link` sees the checkout, and the clause reports UNAVAILABLE
    rather than a silent pass.
    """
    return {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }


def _has_git_link(root: Path) -> bool:
    """True when `root` carries a git link: `.git` FILE, or a `.git` DIR with HEAD.

    A linked worktree carries `.git` as a FILE pointing at its real gitdir; a
    normal checkout carries a `.git` DIRECTORY that always contains `HEAD`.
    Deliberately NOT `(root / ".git").exists()`: a fixture or a stray directory
    merely NAMED `.git` (the `test_git_dir_is_never_unioned` tree) is not a
    repository, and calling it one would turn the non-git fallback into a hard
    failure for every such tree.
    """
    git = root / ".git"
    return git.is_file() or (git / "HEAD").is_file()


def _is_work_tree(root: Path) -> bool:
    """True when `root` is inside a git work tree — a probe, not the scan itself.

    Only consulted when `git ls-files` FAILED, and only as a positive signal: it
    cannot answer under `dubious ownership` (every git command fails together),
    which is why `_repository_files` treats `root/.git` as the other positive.
    """
    try:
        probe = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and probe.stdout.strip() == b"true"


def _repository_files(root: Path) -> list[Path]:
    """The REPOSITORY'S OWN files under `root`: git's tracked set when there is one.

    A plain filesystem walk descends into anything nested inside the working
    directory — including OTHER LANES' worktrees under `.worktrees/`, which are
    not part of this repository at all. Reading their `.gitattributes` made
    clause (vii) report a union this tree does not have, so the verdict depended
    on which worktrees happened to exist on the machine. Observed 2026-09-28:
    the hub checkout — carrying `.worktrees/merge-strategy-fix/.gitattributes`,
    `merge=union` on the two registries — failed clause (vii) naming
    `.worktrees/merge-strategy-fix/config/ci-surfaces.yml`, while the SAME
    commit passed in CI: `DIVERGED` reported for a repository that is not.

    `git ls-files` is git's answer for the TRACKED set — the files a merge on the
    refs actually carries, and what this guard gates: CI checks out clean and the
    queue merges refs, so neither ever sees a developer's untracked working-tree
    file. The plan for this precondition named this form already
    (`docs/plans/2026-09-26-5215-merge-throughput.md`, cycle 8(a)):
    `git ls-files -z '*.gitattributes' '.gitattributes'` plus
    `$GIT_DIR/info/attributes`.

    DELIBERATE NARROWING, stated because it is NOT a property git has: an
    UNTRACKED `.gitattributes` in the working tree is not seen. Git DOES consult
    the working tree when resolving the built-in `merge` attribute
    (gitattributes(5)), so such a file can drive a LOCAL merge — but it is not
    part of the repository, cannot be merged, and so is not part of the gate this
    guard asserts. Do not read the tracked-only read as "git cannot see it".

    Falls back to the walk only when `root` is NOT a git work tree (the test
    fixtures, a tarball export) — the caller's previous behaviour, which
    over-reads rather than under-reads. That test is NOT "did the read fail" but
    "does this checkout have a git": `root/.git` (a directory, or the file a
    linked worktree carries) counts, so a checkout whose git cannot run at all —
    `dubious ownership`, an unreadable `.git`, git missing from `PATH`, an index
    that resolves to nothing — RAISES instead of quietly walking into the
    worktrees again and re-reporting the false DIVERGED. (Declared residuals: a
    `--root` aimed at a SUBDIRECTORY of such a checkout has no `.git` of its own
    and would walk, and a truncated index that still parses into a partial list
    is not detected; the guard is invoked on a repository root, and a corrupt
    checkout is not an attacker capability when the same actor can edit this
    guard.)
    """
    proc: subprocess.CompletedProcess[bytes] | None = None
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "-z"],
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0:
        names = [
            name
            for name in proc.stdout.decode("utf-8", "surrogateescape").split("\0")
            if name
        ]
        # A tracked-but-deleted path is not on disk: keep the previous
        # `is_file()` filter so the unioned set names only files that exist here.
        resolved = sorted(path for name in names if (path := root / name).is_file())
        if resolved or not _has_git_link(root):
            return resolved
        # A real checkout of a repository tracks SOMETHING on disk, so a
        # git-linked root whose tracked list RESOLVES to nothing is unreadable
        # evidence, not an answer. `git ls-files --cached` exits 0 with an EMPTY
        # stdout when `.git/index` is missing or empty, and with unresolvable
        # entries when it is truncated; accepting either would report "no managed
        # attributes file sets merge=union" while a tracked union is active.
        # `_git_env` closes the ENV route to the same emptiness; this is the
        # on-disk one. DECLARED RESIDUAL: a truncated index that still parses
        # into a non-empty PARTIAL list is not detected — a corrupt checkout is
        # not an attacker capability here (whoever can truncate the runner's
        # index can edit this guard), so it is disclosed, not defended.
        detail = "the tracked file list resolved to NOTHING"
    elif not _is_work_tree(root) and not _has_git_link(root):
        return _walk_files(root)
    else:
        detail = (
            proc.stderr.decode("utf-8", "replace").strip()[:200]
            if proc is not None
            else "git could not be run"
        )
    raise GuardUnreadable(
        f"`git ls-files` could not be read in {root} ({detail}) and the root IS a "
        "work tree — refusing to fall back to a filesystem walk, which reads "
        "other lanes' worktrees under `.worktrees/` and reports DIVERGED for a "
        "repository that is not"
    )


def _attributes_files(
    root: Path, repository_files: list[Path] | None = None
) -> list[Path]:
    """Every managed attributes file (cycle 8(a)): `.gitattributes` at any depth,
    plus `$GIT_DIR/info/attributes`. A nested `docs/product/.gitattributes`
    carrying `merge=union` must not escape the precondition.

    The caller may pass the repository's own file list so ONE `git ls-files` read
    serves both the attribute scan and the glob expansion — two reads could
    disagree if the index moved between them. Omitting it reads once, for a
    standalone caller.
    """
    own = _repository_files(root) if repository_files is None else repository_files
    files: list[Path] = [path for path in own if path.name == ".gitattributes"]
    git_dir = root / ".git"
    if git_dir.is_dir():
        info = git_dir / "info" / "attributes"
    elif git_dir.is_file():
        # A linked worktree: `.git` is a file pointing at the real gitdir.
        info = None
        try:
            for line in _read(git_dir).splitlines():
                if line.startswith("gitdir:"):
                    target = Path(line.split(":", 1)[1].strip())
                    if not target.is_absolute():
                        target = (root / target).resolve()
                    info = target / "info" / "attributes"
                    break
        except GuardUnreadable:
            info = None
    else:
        info = None
    if info is not None and info.is_file():
        files.append(info)
    return files


def _class_body(body: str) -> str:
    """Escape a git character-class body, over-approximating a reversed range.

    Git matches the FIRST endpoint of `[z-a]` (undefined behaviour); emitting the
    class as a never-match was a silent fail-open, so both endpoints are kept —
    a superset that fails closed.
    """
    parts: list[str] = []
    i = 0
    while i < len(body):
        if i + 2 < len(body) and body[i + 1] == "-":
            lo, hi = body[i], body[i + 2]
            parts.append(
                re.escape(lo)
                + (re.escape(hi) if ord(lo) > ord(hi) else "-" + re.escape(hi))
            )
            i += 3
            continue
        parts.append(re.escape(body[i]))
        i += 1
    return "".join(parts)


def _attr_glob_regex(pattern: str) -> re.Pattern[str]:
    """A regex reproducing gitattributes/.gitignore glob semantics.

    `*` does not cross `/`, `**/` matches zero or more directories, `[!…]` is a
    NEGATED class (Python `re` spells that `[^…]`), and an empty/invalid class
    (`[]`, `[]]`) is a literal `[` that matches nothing — injecting it raw would
    raise `re.error` and make clause (vii) UNAVAILABLE on a git-legal line.
    Callers add the `(?:.*/)?` prefix for no-slash patterns.
    """
    out = ["^"]
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if pattern[i : i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i : i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "\\":
            # git unescapes `\x` to a literal x (`\*.yml` names the file `*.yml`).
            if i + 1 < len(pattern):
                out.append(re.escape(pattern[i + 1]))
                i += 2
                continue
            out.append(re.escape(ch))
            i += 1
            continue
        if ch == "[":
            # `]` as the first member is a LITERAL member; a leading `!`/`^` may
            # precede it (`[!]]` negates the class containing a literal `]`).
            j = i + 1
            negate = False
            if j < len(pattern) and pattern[j] in ("!", "^"):
                negate = True
                j += 1
            if j < len(pattern) and pattern[j] == "]":
                j += 1
            close = pattern.find("]", j)
            content = pattern[i + 1 : close] if close != -1 else ""
            if close == -1 or content in ("", "!", "^"):
                out.append(re.escape(ch))
                i += 1
                continue
            body = content[1:] if negate else content
            out.append("[" + ("^" if negate else "") + _class_body(body) + "]")
            i = close + 1
            continue
        out.append(re.escape(ch))
        i += 1
    out.append("$")
    try:
        return re.compile("".join(out))
    except re.error:
        # A reversed range (`[z-a]`) is git-legal and matches nothing; compile it
        # as a never-match rather than raising (which made clause (vii) UNAVAILABLE).
        return re.compile(r"(?!)")


def _unioned_files(root: Path) -> set[str]:
    unioned: set[str] = set()
    own_files = _repository_files(root)
    files = sorted(_attributes_files(root, own_files), key=lambda p: len(p.parts))
    # Macros are inherited DOWNWARD (a root `[attr]` is visible to a nested
    # file), and expand TRANSITIVELY (`[attr]b a` where `a` is a macro).
    macros: dict[str, list[str]] = {}
    file_lines: dict[Path, list[str]] = {}
    for path in files:
        file_lines[path] = _read(path).splitlines()
        for line in file_lines[path]:
            fields = line.strip().split()
            if len(fields) >= 2 and fields[0].startswith("[attr]"):
                macros[fields[0][len("[attr]") :]] = fields[1:]

    def expand(attrs: list[str]) -> list[str]:
        out: list[str] = []
        stack, seen = list(attrs), set()
        while stack:
            attr = stack.pop(0)
            if attr in macros and attr not in seen:
                seen.add(attr)
                stack.extend(macros[attr])
            else:
                out.append(attr)
        return out

    for path in files:
        # `$GIT_DIR/info/attributes` is scoped to the WORKTREE root, not `.git/info`.
        base = "." if ".git" in path.parts else path.parent.relative_to(root).as_posix()
        for line in file_lines[path]:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fields = stripped.split()
            if len(fields) < 2:
                continue
            pattern = fields[0].strip('"')
            if pattern.startswith("[attr]"):
                continue
            if "merge=union" not in expand(fields[1:]):
                continue
            prefix = "" if base == "." else f"{base}/"
            # A pattern with NO slash matches at ANY depth below its directory;
            # a `/` (or leading `/`) anchors it to that directory.
            anchored = pattern.startswith("/") or "/" in pattern
            body = pattern.lstrip("/") if pattern.startswith("/") else pattern
            pat = prefix + body if anchored else prefix + "**/" + body
            if any(ch in pat for ch in "*?["):
                regex = _attr_glob_regex(pat)
                for match in own_files:
                    rel = match.relative_to(root).as_posix()
                    if regex.match(rel):
                        unioned.add(rel)
                # A glob matching nothing contributes nothing (git unions nothing).
            else:
                # No glob metachar: a `\x` escape names the literal `x`
                # (`docs/README\.md` names `docs/README.md`).
                unioned.add(re.sub(r"\\(.)", r"\1", pat))
    return unioned


_PR_EVENT = r"(?:github\.)?event_name"

#: #15408's fork-PR skip guard, as the workflows spell it: `push`/`schedule`/
#: `workflow_dispatch`/`workflow_call` (no PR payload) OR a MEMBER pull request.
#: Recognised by `_fork_guard_remainder` below, and ONLY with BOTH arms — the shape
#: the repo requires on every `pull_request`-reachable job.
_FORK_GUARD_CORE = (
    r"github\.event_name\s*!=\s*['\"]pull_request['\"]\s*\|\|\s*"
    r"github\.event\.pull_request\.head\.repo\.full_name\s*==\s*github\.repository"
)
_GUARD = rf"(?:\({_FORK_GUARD_CORE}\)|{_FORK_GUARD_CORE})"
_GUARD_ALONE = re.compile(rf"^{_GUARD}$")
_GUARD_THEN = re.compile(rf"^{_GUARD}\s*&&\s*(.+)$")
_THEN_GUARD = re.compile(rf"^(.+?)\s*&&\s*{_GUARD}$")


def _unwrap_parens(text: str) -> str:
    """Strip one FULLY-ENCLOSING paren pair at a time (`((A))` -> `A`).

    A pair encloses only when its depth returns to 0 at the LAST character, so
    `(A) || (B)` is left alone instead of becoming `A) || (B`.
    """
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, char in enumerate(text):
            depth += (char == "(") - (char == ")")
            if depth == 0 and index != len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def _fork_guard_remainder(inner: str) -> str | None:
    """`inner` with #15408's fork guard removed, or None when it carries no guard.

    Returns `""` when the guard was the WHOLE predicate — the job is gated on
    nothing else, so a member PR reaches it on every event it can run.
    """
    if _GUARD_ALONE.fullmatch(inner):
        return ""
    for pattern in (_GUARD_THEN, _THEN_GUARD):
        match = pattern.fullmatch(inner)
        if match:
            return _unwrap_parens(match.group(1).strip())
    return None


def _if_excludes_pull_request(expr: Any) -> bool:
    """True unless the `if:` is PROVABLY safe to run on a `pull_request`.

    FAIL-CLOSED ALLOW-LIST. An earlier version tried to RECOGNISE every
    PR-reaching predicate and was fail-open in a new way each review:
    `!= 'pull_request'`, `!contains(...)`, `contains(...) == false`,
    `github.event.action == 'pull_request'`, `failure()`, `needs.*` all skip PR
    while looking PR-shaped. Enumerating the unsafe forms cannot converge, so the
    rule is now the narrow one the plan actually needs: the validator runs
    UNCONDITIONALLY, or under a predicate from a small auditable allow-list.

    Deliberately rejected even though they *can* reach PR: `!= 'push'`, a bare
    `github.event_name`, and general disjunctions. A conditionally-run gate is
    not a gate, and the remedy (drop the `if:`) is trivial — fail-closed
    over-rejection is preferred to any fail-open form.

    ⛔ ONE NAMED EXCEPTION: #15408's fork guard, and only in its exact two-arm
    spelling (`_FORK_GUARD_CORE`). It is a disjunction, but not of the rejected
    kind: its arms are `not a pull_request` and `a MEMBER pull request`, so the
    job runs on every landing PR and merely skips FORK ones. That IS the
    remedy-availability test failing in the other direction: #15408 requires the
    `if:` on every job that checks this repo out on `pull_request` — including
    the job hosting the union validator — so "drop the `if:`" is a security
    REGRESSION, not the trivial fix this docstring offers. The exception stays
    narrow: BOTH arms are mandatory (`event_name != 'push'` alone still reds),
    and an ANDed remainder is graded by this same allow-list, so an unrecognised
    core still excludes the job. Pinned by
    `test_mergify_config_guard.py::test_clause_vii_fork_guarded_job_still_validates`
    and its two fail-closed controls.
    """
    if expr is None:
        return False
    text = str(expr).strip().lower()
    # Strip a `${{ … }}` wrapper so the allow-list matches the inner expression.
    inner = re.sub(r"^\$\{\{\s*|\s*\}\}$", "", text).strip()
    if inner == "true":
        return False
    # GitHub's falsy conditionals: the step is SKIPPED, not unconditional.
    if inner in ("", "false", "0", "-0", "null", "none", "''", '\"\"'):
        return True
    if inner in ("always()", "success()", "!cancelled()", "!failure()"):
        return False
    if re.fullmatch(rf"{_PR_EVENT}\s*==\s*['\"]pull_request['\"]", inner):
        return False
    remainder = _fork_guard_remainder(_unwrap_parens(inner))
    if remainder is not None:
        # The guard alone gates on nothing else; any other core is graded on its
        # own merits, so an unrecognised remainder still excludes the job.
        return _if_excludes_pull_request(remainder) if remainder else False
    return not re.fullmatch(
        rf"contains\s*\(\s*{_PR_EVENT}\s*,\s*['\"]pull_request['\"]\s*\)", inner
    )


def _if_lets_pull_request_through(container: dict) -> bool:
    """False if the `if:` (incl. an explicit YAML null) is not allow-listed.

    Key-presence matters: `if:` with no value parses to `None`, which GitHub
    treats as falsy (the step is skipped), and `job.get("if")` cannot tell it
    from an absent key.
    """
    if "if" not in container:
        return True
    expr = container["if"]
    if expr is None:
        return False
    return not _if_excludes_pull_request(expr)


def _job_reaches_pull_request(job: dict) -> bool:
    return _if_lets_pull_request_through(job)


def _single_command_run(run: str) -> list[str] | None:
    """The argv of a run block iff it is ONE command with no shell operator.

    Returns None when the run is compound (multiple statements, a trailing
    operator, a line continuation, or command substitution). Comment-only lines
    are ignored.
    """
    lines = [
        line for line in run.splitlines() if line.strip() and not line.strip().startswith("#")
    ]
    # A newline separates shell statements: more than one non-comment line is a
    # COMPOUND command (`python3 tool\necho done` runs the echo regardless of
    # the tool's exit code), never a single statement.
    if len(lines) != 1:
        return None
    if lines[0].rstrip().endswith("\\"):
        return None
    for line in lines:
        if any(op in line for op in _FORBIDDEN_SHELL):
            return None
    joined = lines[0].strip()
    if not joined:
        return None
    try:
        return shlex.split(joined)
    except ValueError:
        return None


def _required_job_closures(docs: dict[str, dict]) -> list[tuple[str, set[str]]]:
    """Every (workflow, jobs reachable into a `python-ci-gate` job via `needs`).

    §7 requires the union validator to run *inside a job in `python-ci-gate.needs`*:
    a validator in an unrelated job satisfies the shape rules while never being
    able to red the required aggregate.

    ALL definitions are returned, never the first filename match: a second
    workflow that merely DEFINES a job id `python-ci-gate` would otherwise shadow
    the real gate and let clause (vii) certify a protection that does not exist
    (the caller rejects the ambiguity — a duplicate gate id is itself the
    #2055/#5649 hazard, since the wrong job can report the required check).
    """
    closures: list[tuple[str, set[str]]] = []
    for workflow in sorted(docs):
        jobs = docs[workflow].get("jobs")
        if not isinstance(jobs, dict) or "python-ci-gate" not in jobs:
            continue
        closure: set[str] = set()
        frontier = ["python-ci-gate"]
        while frontier:
            current = frontier.pop()
            if current in closure or current not in jobs:
                continue
            closure.add(current)
            job = jobs.get(current)
            if isinstance(job, dict):
                needs = job.get("needs") or []
                if isinstance(needs, str):
                    needs = [needs]
                frontier.extend(str(n) for n in needs)
        closures.append((workflow, closure))
    return closures


def _validator_candidates(docs: dict[str, dict], required_workflow: str, closure: set[str]) -> list[dict]:
    """Fail-closed validator steps: a direct `python3 <tool>.py` in a PR-true job
    ON THE REQUIRED PATH (a job `python-ci-gate` reaches through `needs`).

    Restricted to the UNIQUE workflow that defines the required gate (the caller
    has already rejected a duplicate definition). Excludes the guard itself and
    `ci_selection.py` (the drift gate is a different assertion). A candidate is
    still subject to the shape rules below.
    """
    candidates: list[dict] = []
    for workflow, doc in docs.items():
        if workflow != required_workflow or not _has_pull_request_strict(_triggers(doc)):
            continue
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if str(job_id) not in closure:
                continue
            if not isinstance(job, dict) or not _job_reaches_pull_request(job):
                continue
            for step in job.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                run = step.get("run")
                if not isinstance(run, str):
                    continue
                argv = _single_command_run(run)
                if not argv or len(argv) < 2:
                    continue
                tool = argv[1]
                if argv[0] not in ("python", "python3"):
                    continue
                if not tool.startswith("tools/") or not tool.endswith(".py"):
                    continue
                if tool in ("tools/ci_selection.py", "tools/mergify_config_guard.py"):
                    continue
                candidates.append(
                    {
                        "workflow": workflow,
                        "job": str(job_id),
                        "step": step,
                        "argv": argv,
                        "tool": tool,
                        "run": run,
                        "job_spec": job,
                    }
                )
    return candidates


_PATH_DELIMS = set(" \t\r\n'\"()[]{},;:=<>|&")


def _names_path(path: str, literal: str) -> bool:
    """True iff `literal` names `path` as a whole path token, not as a substring.

    A substring test accepted `backup/config/ci-surfaces.yml` as naming the unioned
    `config/ci-surfaces.yml` — a validator that never opens the real file. A
    leading `./` or a bare `/` (an f-string segment) still counts.
    """
    for match in re.finditer(re.escape(path), literal):
        start, end = match.start(), match.end()
        if end != len(literal) and literal[end] not in _PATH_DELIMS:
            continue
        if start == 0 or literal[start - 1] in _PATH_DELIMS:
            return True
        if literal[start - 1] == "/" and (
            start == 1
            or literal[start - 2] in _PATH_DELIMS
            or (start == 2 and literal[0] == ".")
        ):
            return True
    return False


def _string_constants(source: str) -> list[str]:
    """Every string literal in `source` (comments and non-literals excluded).

    A path named only in a COMMENT is not a reference the program can read, so
    the unioned-set check must not count it.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def _nonzero_exit_arg(args: list[ast.expr]) -> bool:
    """True iff an exit-like call's first argument can be non-zero."""
    if not args:
        return False  # `sys.exit()` / `SystemExit()` defaults to 0
    first = args[0]
    return not (isinstance(first, ast.Constant) and first.value in (0, None))


def _is_main_like(name: str) -> bool:
    """A `main`-like entry function (not `domain`/`remainder`)."""
    return name == "main" or name.startswith("main_") or name.endswith("_main")


def _source_can_fail(source: str) -> bool:
    """True iff the module contains a statement that can exit non-zero.

    An AST check, not a substring scan: a `raise`/`assert`/`return <nonzero>` or
    `sys.exit(<nonzero>)` inside a STRING LITERAL or a comment must not count
    (a no-op tool with the word "assert" in a message is not a validator).
    `sys.exit(0)`, `SystemExit(0)`, `assert <truthy constant>`, and a helper's
    `return <nonzero>` are NOT failures — only a `return` inside a `main`-like
    entry function is read as an exit status.

    Bound: a syntactically failing statement in unreachable code (`if False:`)
    still counts — the validator's actual behaviour is #5570's
    `test_validated_set_equals_unioned_set`, and this clause covers the
    presence/placement vectors only.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent

    def _called_names(scope: ast.AST) -> set[str]:
        names: set[str] = set()
        stack = list(ast.iter_child_nodes(scope))
        while stack:
            node = stack.pop()
            # A nested scope's calls belong to THAT scope; descending into them
            # credited a failure in a never-invoked inner function as live.
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    names.add(func.id)
                elif isinstance(func, ast.Attribute):
                    names.add(func.attr)
            stack.extend(ast.iter_child_nodes(node))
        return names

    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # A function is LIVE only if a MODULE-LEVEL statement reaches it, directly or
    # through other live functions: a `sys.exit(1)` inside a never-called helper
    # is not an exit status (a flat "referenced" set wrongly counted it).
    live: set[str] = set()
    for stmt in tree.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            live |= _called_names(stmt)
    frontier = list(live)
    while frontier:
        fn = functions.get(frontier.pop())
        if fn is None:
            continue
        for callee in _called_names(fn):
            if callee not in live:
                live.add(callee)
                frontier.append(callee)

    def enclosing_function(node: ast.AST) -> ast.AST | None:
        current: ast.AST | None = node
        while current is not None and id(current) in parents:
            current = parents[id(current)]
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return current
        return None

    def reachable(node: ast.AST) -> bool:
        """Module-level statements, or statements in a LIVE function.

        A fail-capable statement inside a never-called function
        (`def unused(): sys.exit(1)`) is not an exit status: the module exits 0.
        A lambda body never counts on its own (#5570 bound).
        """
        fn = enclosing_function(node)
        if fn is None:
            return True
        if isinstance(fn, ast.Lambda):
            return False
        return fn.name in live

    for node in ast.walk(tree):
        if not reachable(node):
            continue
        if isinstance(node, ast.Assert):
            test = node.test
            if isinstance(test, ast.Constant) and test.value:
                continue  # `assert <truthy constant>` can never fire
            return True
        if isinstance(node, ast.Raise):
            exc = node.exc
            if isinstance(exc, ast.Name) and exc.id == "SystemExit":
                continue  # `raise SystemExit` (no call) exits 0
            if (
                isinstance(exc, ast.Call)
                and isinstance(exc.func, ast.Name)
                and exc.func.id == "SystemExit"
            ) and not _nonzero_exit_arg(exc.args):
                continue  # `raise SystemExit(0)` exits 0
            return True
        if isinstance(node, ast.Return) and node.value is not None:
            fn = enclosing_function(node)
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not _is_main_like(fn.name):
                continue  # a helper's data `return` is not an exit status
            value = node.value
            if not (isinstance(value, ast.Constant) and value.value in (0, None)):
                return True
        if isinstance(node, ast.Call):
            func = node.func
            is_exit = (
                isinstance(func, ast.Attribute) and func.attr in ("exit", "_exit")
            ) or (isinstance(func, ast.Name) and func.id == "exit")
            if is_exit and _nonzero_exit_arg(node.args):
                return True
    return False


def _defaults_shell(spec: Any) -> Any:
    """The `defaults.run.shell` of a workflow or job document, if any."""
    if not isinstance(spec, dict):
        return None
    defaults = spec.get("defaults")
    if not isinstance(defaults, dict):
        return None
    run = defaults.get("run")
    if not isinstance(run, dict):
        return None
    return run.get("shell")


def _ancestor_jobs(jobs: dict, start: str) -> list[str]:
    """`start` plus every job it transitively `needs` (its required path)."""
    seen: list[str] = []
    frontier = [start]
    while frontier:
        current = frontier.pop()
        if current in seen or current not in jobs:
            continue
        seen.append(current)
        job = jobs.get(current)
        if isinstance(job, dict):
            needs = job.get("needs") or []
            if isinstance(needs, str):
                needs = [needs]
            frontier.extend(str(n) for n in needs)
    return seen


def _validate_union_protection(root: Path, docs: dict[str, dict]) -> tuple[int, str]:
    """Clause (vii): whenever `merge=union` is active, a fail-closed validator
    must be invoked as a step's SOLE, DIRECT command, ON THE REQUIRED PATH, and
    must name the real unioned set.

    The validator's own correctness is #5570's
    `tests/test_registry_integrity.py::test_validated_set_equals_unioned_set`;
    this clause covers the PRESENCE and PLACEMENT vectors only. It consumes that
    pairing by requiring the invoked tool to reference every unioned path and to
    contain a statement that can fail.
    """
    unioned = _unioned_files(root)
    if not unioned:
        return EXIT_OK, "no managed attributes file sets merge=union — no validator required"
    closures = _required_job_closures(docs)
    if len(closures) != 1:
        if not closures:
            return EXIT_DIVERGED, (
                "merge=union is active but no workflow defines a job id `python-ci-gate` "
                "— the required gate cannot be located"
            )
        return EXIT_DIVERGED, (
            "merge=union is active but job id `python-ci-gate` is defined in "
            f"{len(closures)} workflows {[w for w, _ in closures]} — the required gate "
            "is ambiguous, so an unrelated job could report it (#2055/#5649)"
        )
    required_workflow, closure = closures[0]
    jobs_doc = docs.get(required_workflow, {}).get("jobs")
    problems: list[str] = []
    accepted = 0
    for cand in _validator_candidates(docs, required_workflow, closure):
        step = cand["step"]
        job = cand["job_spec"]
        argv = cand["argv"]
        label = f"{cand['workflow']}:{cand['job']}"
        # A skipped ANCESTOR skips the validator (GitHub cascades a `needs` skip
        # downstream). Only the ACCEPTED validator's own ancestor path is checked:
        # inspecting every job in the closure reds the real `python-ci.yml`, whose
        # sibling jobs carry legitimate path-filter `if:`s that cannot skip it.
        if isinstance(jobs_doc, dict):
            bad_ancestors = sorted(
                jid
                for jid in _ancestor_jobs(jobs_doc, cand["job"])
                if isinstance(jobs_doc.get(jid), dict)
                and not _if_lets_pull_request_through(jobs_doc[jid])
            )
            if bad_ancestors:
                problems.append(
                    f"{label}: ancestor job(s) {bad_ancestors} can skip the validator "
                    "— a skipped ancestor skips the gate"
                )
                continue
        if any(arg in ("-h", "--help") for arg in argv):
            problems.append(f"{label}: validator invocation is `--help`-only")
            continue
        if "-c" in argv:
            problems.append(f"{label}: `python -c` payload is not a direct invocation")
            continue
        # A `shell:` can be set on the step, the job's `defaults.run`, or the
        # WORKFLOW's `defaults.run`; a step-level-only check left the last two
        # as bypasses of the whole shape rule.
        inherited_shell = (
            step.get("shell")
            or _defaults_shell(job)
            or _defaults_shell(docs.get(cand["workflow"]))
        )
        if inherited_shell:
            problems.append(
                f"{label}: validator runs under an overridden `shell:` ({inherited_shell!r})"
            )
            continue
        if step.get("continue-on-error"):
            problems.append(f"{label}: validator step is `continue-on-error`")
            continue
        if job.get("continue-on-error"):
            problems.append(f"{label}: validator JOB is `continue-on-error`")
            continue
        if not _if_lets_pull_request_through(step):
            problems.append(f"{label}: validator step's `if:` excludes pull_request")
            continue
        # `env:` can be set on the step, the job, or the WORKFLOW; all are
        # effective, and `PYTHONOPTIMIZE=1` alone strips every `assert`.
        effective_env: dict = {}
        for source in (
            docs.get(cand["workflow"], {}).get("env"),
            job.get("env"),
            step.get("env"),
        ):
            if isinstance(source, dict):
                effective_env.update(source)
        shadow = sorted(k for k in effective_env if k in _PYTHON_ENV_SHADOWS)
        if shadow:
            problems.append(f"{label}: validator shadows env {shadow}")
            continue
        # (c) the invocation must name the REAL path/config set, never /dev/null.
        # If `--paths` is given it must COVER the unioned set; otherwise the tool
        # source must reference every unioned path (the #5570 CLI shape).
        named: set[str] = set()
        if "--paths" in argv:
            values = [a for a in argv[argv.index("--paths") + 1 :] if not a.startswith("-")]
            if not values or any(v.startswith("/dev/null") for v in values):
                problems.append(f"{label}: `--paths` names no real file (got {values})")
                continue
            named.update(values)
            missing = sorted(unioned - named)
            if missing:
                problems.append(f"{label}: `--paths` does not cover the unioned set {missing}")
                continue
        tool_path = root / cand["tool"]
        if not tool_path.is_file():
            problems.append(f"{label}: validator {cand['tool']} does not exist")
            continue
        try:
            source = _read(tool_path)
        except GuardUnreadable as exc:
            problems.append(f"{label}: validator unreadable ({exc})")
            continue
        named.update(
            p for p in unioned if any(_names_path(p, s) for s in _string_constants(source))
        )
        missing = sorted(unioned - named)
        if missing:
            problems.append(
                f"{label}: validator {cand['tool']} does not name the unioned set {missing}"
            )
            continue
        # A source that cannot fail is not a validator: it must contain at least
        # one statement capable of a non-zero exit (the plan's "no-op statement
        # satisfies the shape rule while validating nothing"). Checked on the
        # AST so a fail-word inside a string literal cannot satisfy it.
        if not _source_can_fail(source):
            problems.append(
                f"{label}: validator {cand['tool']} carries no failing statement"
            )
            continue
        accepted += 1
    if accepted:
        return EXIT_OK, f"{accepted} fail-closed validator(s) cover {sorted(unioned)}"
    detail = "merge=union is active but no fail-closed validator invocation was found"
    if problems:
        detail += " — " + "; ".join(problems)
    return EXIT_DIVERGED, detail


# ---------------------------------------------------------------------------
# Clause (viii)(b) — I11, the declaration home
# ---------------------------------------------------------------------------


def _names_settings_home(data: bytes) -> bool:
    """Bytes that can build a path to `.github/settings.yml`.

    A RAW ASCII needle first: any codec that stores the name literally (UTF-8,
    Latin-1, Shift-JIS, a compiled module's marshalled constants) is caught
    without decoding, so a non-UTF-8 file is never silently skipped. Then
    decode-based heuristics for the forms a reader plausibly builds: a
    concatenation (`"settings" + ".yml"`) or a glob (`glob(".github/settings*")`).
    Bounded — it matches the NAME, not data flow (declared residual).
    """
    if b"settings.yml" in data or b"settings.yaml" in data:
        return True
    for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
        try:
            text = data.decode(encoding).lower()
        except (UnicodeDecodeError, ValueError):
            continue
        if _looks_like_settings_path(text):
            return True
    return False


def _looks_like_settings_path(text: str) -> bool:
    """The concatenation/glob forms of a path to the declaration home."""
    if "settings.yml" in text or "settings.yaml" in text:
        return True
    for match in re.finditer(r"settings", text):
        window = text[match.start() : match.start() + 60]
        if re.search(r"['\"]\s*\+\s*['\"]\.ya?ml", window):
            return True
    return bool(re.search(r"(?:rglob|glob)\s*\([^)]*settings", text))


def _settings_readers(root: Path) -> list[str]:
    """Readers of `.github/settings.yml` under `.github/`, `tests/`, `tools/`.

    Excludes the declaration-home CHECKERS (the guard and its test) by EXACT
    repo-relative path — a basename match would exempt any file that merely
    shares the name. Files are scanned as BYTES (plain/UTF-16LE/UTF-16BE) so a
    reader in a non-UTF-8 file is not silently skipped. Scope is the plan's
    declared set (`.github/`, `tests/`, `tools/`); a reader elsewhere is a
    declared residual, not a silent pass.
    """
    readers: list[str] = []
    for directory in (".github", "tests", "tools"):
        base = root / directory
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or ".git" in path.parts:
                continue
            # Skip only the interpreter's OWN cache directory. A stray compiled
            # module checked into the tree (outside `__pycache__`) is scanned —
            # its marshalled string constants can still name the declaration
            # home, and skipping it by suffix is an evasion route.
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(root).as_posix()
            if rel == SETTINGS_REL or rel in DECLARATION_HOME_CHECKERS:
                continue
            try:
                data = path.read_bytes()
            except OSError as exc:
                # Fail closed: an unreadable file under the scanned scope could
                # be a reader, so a skip is not a pass.
                raise GuardUnreadable(f"{rel} is unreadable ({exc})") from exc
            if _names_settings_home(data):
                readers.append(rel)
    return readers


def _settings_contexts(root: Path) -> list[str]:
    """The contexts declared in `.github/settings.yml` (the #3467 home)."""
    path = root / SETTINGS_REL
    if not path.is_file():
        raise GuardUnreadable(f"{SETTINGS_REL} is absent")
    doc = _load_yaml(_read(path), SETTINGS_REL)
    if not isinstance(doc, dict):
        raise GuardUnreadable(f"{SETTINGS_REL}: top level is not a mapping")
    repository = doc.get("repository")
    if not isinstance(repository, dict):
        raise GuardUnreadable(f"{SETTINGS_REL}: `repository` is not a mapping")
    protection = repository.get("branch-protection")
    if not isinstance(protection, list) or not protection:
        raise GuardUnreadable(f"{SETTINGS_REL}: `branch-protection` is not a non-empty list")
    contexts: list[str] = []
    for entry in protection:
        if not isinstance(entry, dict):
            continue
        checks = entry.get("required_status_checks")
        if isinstance(checks, dict):
            for context in checks.get("contexts") or []:
                if isinstance(context, str):
                    contexts.append(context)
    return contexts


# ---------------------------------------------------------------------------
# Clause implementations
# ---------------------------------------------------------------------------


def _clause_i(doc: dict) -> tuple[int, str]:
    """I2 structural well-formedness: no check twice within one list, and
    `python-ci-gate` in every queue rule's `merge_conditions` (the conjunct I1's
    empty-set escape depends on)."""
    problems: list[str] = []
    for rule in doc["queue_rules"]:
        for key in ("queue_conditions", "merge_conditions"):
            conditions = rule.get(key) or []
            seen_conditions: set[str] = set()
            seen_names: set[str] = set()
            for cond in conditions:
                if cond in seen_conditions:
                    problems.append(f"{rule['name']}.{key}: condition {cond!r} appears twice")
                seen_conditions.add(cond)
                _, name, _ = _split_check(cond)
                if name is not None:
                    if name in seen_names:
                        problems.append(f"{rule['name']}.{key}: check {name!r} named twice")
                    seen_names.add(name)
        merge_names = _success_names(rule.get("merge_conditions") or [])
        if HEAVY_CONTEXT not in merge_names:
            problems.append(
                f"{rule['name']}: {HEAVY_CONTEXT} is not a check-success in merge_conditions"
            )
    if problems:
        return EXIT_DIVERGED, "; ".join(problems)
    return EXIT_OK, "no duplicate check within a list; python-ci-gate gates every merge"


def _clause_ii(doc: dict) -> tuple[int, str]:
    """I2 mode-aware list structure. An UNRECOGNISED mode is exit 2 (cycle 5)."""
    problems: list[str] = []
    for rule in doc["queue_rules"]:
        mode = _effective_mode(rule)
        if mode not in KNOWN_INJECTION_MODES:
            raise GuardUnreadable(
                f"rule {rule['name']!r}: unrecognised branch_protection_injection_mode {mode!r}"
            )
        queue = set(rule.get("queue_conditions") or [])
        merge = set(rule.get("merge_conditions") or [])
        if mode == "queue":
            extra = sorted(merge - queue)
            if extra:
                problems.append(
                    f"{rule['name']}: mode=queue requires merge_conditions ⊆ queue_conditions; "
                    f"not in queue_conditions: {extra}"
                )
        else:  # merge
            overlap = sorted(queue & merge)
            if overlap:
                problems.append(
                    f"{rule['name']}: mode=merge requires queue ∩ merge == ∅; overlap: {overlap}"
                )
    if problems:
        return EXIT_DIVERGED, "; ".join(problems)
    return EXIT_OK, "every rule's list structure matches its effective injection mode"


def _clause_iii(doc: dict) -> tuple[int, str]:
    """I3: every `check-*` condition is `check-success` — scoped to check
    conditions only (`base=main` / `-draft` are legitimate non-check entries)."""
    problems: list[str] = []
    for rule in doc["queue_rules"]:
        for key in ("queue_conditions", "merge_conditions"):
            for cond in rule.get(key) or []:
                kind, _, negated = _split_check(cond)
                if kind is not None and (kind != "check-success" or negated):
                    problems.append(
                        f"{rule['name']}.{key}: {cond!r} is not a POSITIVE `check-success`"
                    )
    if problems:
        return EXIT_DIVERGED, "; ".join(problems)
    return EXIT_OK, "every check-* condition is check-success"


def _clause_iv(doc: dict, record: dict | None) -> tuple[int, str]:
    """I2b: under `merge` injection the cheap contexts are explicit
    `check-success` ENTRY conditions (the merge-time injected path accepts
    neutral/skipped — the named residual of E1)."""
    active = [rule for rule in doc["queue_rules"] if _effective_mode(rule) == "merge"]
    if not active:
        return EXIT_OK, "no rule uses merge injection — clause not active"
    if record is None:
        raise GuardUnreadable("merge injection is active but the gate record is absent")
    required = record.get("required_contexts")
    if not isinstance(required, list) or not all(isinstance(c, str) for c in required):
        raise GuardUnreadable("the gate record's required_contexts is not a list of strings")
    required_set = set(required)
    if HEAVY_CONTEXT not in required_set:
        return (
            EXIT_DIVERGED,
            f"the record's required set omits {HEAVY_CONTEXT} — clause (iv) would be vacuous",
        )
    # Ground truth: the record's required set must AGREE with the check names the
    # config actually enforces (the .mergify.yml contract's own invariant). Without
    # this agreement a record edit alone silences this clause — the vacuity the
    # reviewers measured (`cheap == []` => `PASS`).
    config_checks: set[str] = set()
    for rule in doc["queue_rules"]:
        for key in ("queue_conditions", "merge_conditions"):
            config_checks.update(_success_names(rule.get(key) or []))
    if config_checks != required_set:
        return (
            EXIT_DIVERGED,
            f"the record's required set {sorted(required_set)} != the config's "
            f"check-success set {sorted(config_checks)} (I1 agreement)",
        )
    cheap = sorted(required_set - {HEAVY_CONTEXT})
    if not cheap:
        return (
            EXIT_DIVERGED,
            "merge injection is active but the record names no cheap contexts — "
            "the clause would pass vacuously",
        )
    problems: list[str] = []
    for rule in active:
        entry = set(_success_names(rule.get("queue_conditions") or []))
        missing = sorted(c for c in cheap if c not in entry)
        if missing:
            problems.append(
                f"{rule['name']}: merge injection requires {missing} as explicit "
                "check-success entry conditions"
            )
    if problems:
        return EXIT_DIVERGED, "; ".join(problems)
    return EXIT_OK, f"merge injection: {cheap} are explicit entry conditions"


def _clause_v(doc: dict) -> tuple[int, str]:
    """The `autoqueue` ↔ `auto_merge_conditions` schema exclusion: setting both is
    rejected by Mergify's schema (`.mergify.yml` documents this decision)."""
    has_autoqueue = [rule["name"] for rule in doc["queue_rules"] if rule.get("autoqueue") is not None]
    mps = doc.get("merge_protections_settings")
    auto_merge = mps.get("auto_merge_conditions") if isinstance(mps, dict) else None
    if has_autoqueue and auto_merge is not None:
        return (
            EXIT_DIVERGED,
            f"rules {has_autoqueue} set `autoqueue` while auto_merge_conditions is set — "
            "the two are mutually exclusive by schema",
        )
    return EXIT_OK, "autoqueue and auto_merge_conditions are not both set"


def _clause_vi(doc: dict, emitters: list[dict]) -> tuple[int, str]:
    """Emission (structural): every check named in either list maps to a job's
    effective name in a workflow with a `pull_request` OR `pull_request_target` trigger.

    Both are PR-scoped and both report their check-runs against the PR head, so both
    can satisfy a `check-success` at queue entry — which is the property this clause
    exists to protect (a check no PR run emits would block entry forever).
    `pull_request_target` was added in #5433: this repo's own review gate is
    `pull_request_target`-only, so the narrower spelling refused the one check the
    enforcement point needs. For the DIFFERENT question — does the job run against the
    PR's own tree — see `_has_pull_request_strict`.
    """
    required = sorted({name for _, name, _ in _all_check_pairs(doc["queue_rules"])})
    pr_names = {e["name"] for e in emitters if e["has_pr"]}
    missing = [name for name in required if name not in pr_names]
    if missing:
        return (
            EXIT_DIVERGED,
            f"named checks with no PR-triggered workflow job: {missing}",
        )
    return EXIT_OK, f"{required} are emitted on a pull_request/pull_request_target workflow"


def _clause_viii_a(root: Path, record: dict | None) -> tuple[int, str]:
    """I10 — the HEAD-COMPUTED gate digest (TH6's silence detector)."""
    if record is None:
        raise GuardUnreadable(f"{RECORD_REL} is absent — the gate definition is unattested")
    head_digest = gate_digest(root)
    recorded = record.get("gate_digest")
    if recorded != head_digest:
        return (
            EXIT_DIVERGED,
            "gate_digest(head) != record.gate_digest — the gate definition changed; "
            "re-cut with `uv run python tools/mergify_config_guard.py --recut` "
            "(the documented fix path, never `--admin`)",
        )
    verified_at = _parse_iso(record.get("verified_at"), f"{RECORD_REL}.verified_at")
    age = _now() - verified_at
    if age < -timedelta(days=1):
        return (
            EXIT_DIVERGED,
            f"record verified_at {_iso(verified_at)} is in the future — a hand-set "
            "timestamp must not defeat the freshness window",
        )
    # A recorded non-clean LIVE read (I1 DIVERGED/UNAVAILABLE) must red `--static`:
    # otherwise the one state I1 exists to surface is only visible to a human
    # reading the JSON. Checked BEFORE the fresh/stale branch so a stale record
    # carrying a bad I1 read still reds.
    live_result = record.get("live_result")
    if isinstance(live_result, str) and live_result not in ("", "SATISFIED"):
        return (
            EXIT_DIVERGED,
            f"the live I1 read was {live_result} at {record.get('live_checked_at')} — "
            "re-run `--live` when the admin read succeeds",
        )
    if age > timedelta(days=RECORD_FRESH_DAYS):
        # SELF-HEAL, never block. Reaching here means the digest check ABOVE
        # already matched HEAD, so the record is a current attestation of the
        # gate definition and a re-cut could only move `verified_at`. A block on
        # an unattended timer here would freeze every PR in the repository while
        # asserting nothing the digest does not already assert (#6002).
        try:
            healed = gate_digest(root)
        except Exception as exc:
            # The refresh was ATTEMPTED and failed for a readable reason. The
            # block is attributable: it says STALENESS on the digest and names
            # the exact command. (The first `gate_digest` above succeeded, so an
            # unparseable tree already raised UNKNOWN before this point.)
            return (
                EXIT_DIVERGED,
                f"STALENESS: {RECORD_REL}.verified_at is {age.days}d old "
                f"(> {RECORD_FRESH_DAYS}d) and the automatic refresh of the gate "
                f"digest failed: {type(exc).__name__}: {exc} — refresh with "
                "`uv run python tools/mergify_config_guard.py --recut`",
            )
        if healed != head_digest:
            # Not staleness and not the ordinary divergence check (which already
            # passed): the digest changed BETWEEN two reads of the same tree, so
            # the refresh cannot be trusted. Fail closed on the instability.
            return (
                EXIT_DIVERGED,
                f"the gate digest is not stable across two reads "
                f"({healed[:12]}… != {head_digest[:12]}…) while refreshing a stale "
                f"{RECORD_REL} — a concurrent gate-definition change; re-run, then "
                "refresh with `uv run python tools/mergify_config_guard.py --recut`",
            )
        return (
            EXIT_OK,
            f"AUTO-REFRESHED: {RECORD_REL}.verified_at was {age.days}d old "
            f"(> {RECORD_FRESH_DAYS}d); digest already matched HEAD "
            f"({recorded[:12]}…), so re-cutting changes only the timestamp — "
            "persist it with `uv run python tools/mergify_config_guard.py --recut`",
        )
    return EXIT_OK, f"gate_digest matches head and was verified {_iso(verified_at)}"


def _clause_viii_b(root: Path, record: dict | None) -> tuple[int, str]:
    """I11 — the declaration home cannot become silently live."""
    readers = _settings_readers(root)
    if readers:
        return (
            EXIT_DIVERGED,
            f"a workflow/test/tool reads {SETTINGS_REL} as an authoritative source: {readers}",
        )
    consistent = bool(record.get("settings_home_consistent")) if record else False
    if not consistent:
        return EXIT_OK, "no reader of the declaration home; equality check inert (D9 pending)"
    try:
        declared = sorted(_settings_contexts(root))
    except GuardUnreadable as exc:
        raise GuardUnreadable(f"settings_home_consistent=true but {exc}") from exc
    required = sorted(record.get("required_contexts") or [])
    if declared != required:
        return (
            EXIT_DIVERGED,
            f"{SETTINGS_REL} declares {declared} but the record's required set is {required}",
        )
    return EXIT_OK, f"{SETTINGS_REL} agrees with the record ({required})"


# ---------------------------------------------------------------------------
# Static runner
# ---------------------------------------------------------------------------


def run_static(root: Path, record_path: Path | None = None) -> tuple[int, list[str]]:
    """Run every numbered clause. Returns (exit_code, output lines).

    Exit code is the aggregate: a clause that cannot read its evidence (2) is
    never downgraded by other clauses passing.
    """
    lines: list[str] = []
    root = Path(root)
    try:
        doc = _load_mergify(root)
        record = _load_record(root, record_path)
        docs = _workflow_docs(root)
        emitters = _emitters(docs)
    except Exception as exc:
        lines.append(f"(config) FAIL [2] {exc}")
        return EXIT_UNAVAILABLE, lines

    clauses: list[tuple[str, Callable[[], tuple[int, str]]]] = [
        ("i", lambda: _clause_i(doc)),
        ("ii", lambda: _clause_ii(doc)),
        ("iii", lambda: _clause_iii(doc)),
        ("iv", lambda: _clause_iv(doc, record)),
        ("v", lambda: _clause_v(doc)),
        ("vi", lambda: _clause_vi(doc, emitters)),
        ("vii", lambda: _validate_union_protection(root, docs)),
        (
            "viii",
            lambda: _combine(
                _clause_viii_a(root, record),
                _clause_viii_b(root, record),
            ),
        ),
    ]
    worst = EXIT_OK
    for clause_id, fn in clauses:
        try:
            code, detail = fn()
        except Exception as exc:
            code, detail = EXIT_UNAVAILABLE, str(exc)
        worst = max(worst, code)
        lines.append(f"{clause_id} {'PASS' if code == 0 else 'FAIL'} [{code}] {detail}")
    return worst, lines


def _combine(*results: tuple[int, str]) -> tuple[int, str]:
    worst = max(code for code, _ in results)
    detail = "; ".join(text for _, text in results)
    return worst, detail


def _print_result(
    mode: str, code: int, lines: list[str], tokens: dict[int, str] | None = None
) -> None:
    for line in lines:
        print(line)
    table = RESULT_TOKEN if tokens is None else tokens
    print(f"{mode} RESULT: {table[code]}")


# ---------------------------------------------------------------------------
# Live runner (I1) — operational, admin credential, NOT run by CI
# ---------------------------------------------------------------------------


def _gh_api(path: str) -> Any:
    proc = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise GuardUnreadable(f"gh api {path} failed: {proc.stderr.strip()[:200]}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GuardUnreadable(f"gh api {path} returned non-JSON") from exc


def _repo_slug(explicit: str | None) -> str:
    if explicit:
        return explicit
    proc = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    raise GuardUnreadable("cannot resolve the repository slug; pass --repo")


def _main_sha(slug: str) -> str | None:
    try:
        data = _gh_api(f"repos/{slug}/commits/main")
        sha = data.get("sha") if isinstance(data, dict) else None
        return sha if isinstance(sha, str) else None
    except GuardUnreadable:
        return None


def _write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _live_required_contexts(fetch: Callable[[str], Any], slug: str) -> list[str]:
    protection = fetch(f"repos/{slug}/branches/main/protection")
    if not isinstance(protection, dict):
        raise GuardUnreadable("branch protection read is not a mapping")
    checks = protection.get("required_status_checks")
    if not isinstance(checks, dict):
        raise GuardUnreadable("branch protection carries no required_status_checks")
    contexts = checks.get("contexts")
    if not isinstance(contexts, list) or not all(isinstance(c, str) for c in contexts):
        raise GuardUnreadable("required_status_checks.contexts is not a list of strings")
    return contexts


def run_live(
    root: Path,
    record_path: Path | None = None,
    slug: str | None = None,
    fetch: Callable[[str], Any] | None = None,
    write: bool = True,
) -> tuple[int, list[str]]:
    """I1: the live required set vs the check names the queue config enforces.

    UNAVAILABLE (no admin credential / read failure) is NON-CLEAN and is never
    recorded as satisfied. An UNAVAILABLE or DIVERGED read with an EXISTING
    record leaves `gate_digest`/`verified_at` intact and stores `live_result`.
    With an ABSENT record there is no attestation to correct and nothing is
    written — `--static` then reds clause (viii) until an admin re-cuts.
    """
    lines: list[str] = []
    root = Path(root)
    fetch = fetch or _gh_api
    try:
        doc = _load_mergify(root)
    except Exception as exc:
        lines.append(f"(config) FAIL [2] {exc}")
        return EXIT_UNAVAILABLE, lines
    prior_record: dict | None = None
    if record_path is not None:
        try:
            prior_record = _load_record(root, record_path)
        except Exception:
            prior_record = None
    if prior_record:
        prior = prior_record.get("live_verified_at")
        if isinstance(prior, str):
            try:
                prior_age = _now() - _parse_iso(prior, "live_verified_at")
                if prior_age > timedelta(days=LIVE_FRESH_DAYS):
                    lines.append(
                        f"prior live attestation was {prior_age.days}d old "
                        f"(> {LIVE_FRESH_DAYS}d I1 window) — re-attesting now"
                    )
            except GuardUnreadable:
                pass
    lhs = sorted(
        {
            name
            for rule in doc["queue_rules"]
            for key in ("queue_conditions", "merge_conditions")
            for name in _success_names(rule.get(key) or [])
        }
    )
    try:
        resolved = _repo_slug(slug)
        live = sorted(set(_live_required_contexts(fetch, resolved)))
    except GuardUnreadable as exc:
        lines.append(f"live read UNAVAILABLE: {exc}")
        if write and record_path is not None and record_path.is_file():
            _record_live_attempt(record_path, root, "UNAVAILABLE", None, None)
        return EXIT_UNAVAILABLE, lines
    if lhs == live:
        lines.append(f"live required contexts == the config's check set ({live})")
        if write and record_path is not None:
            _record_live_attempt(record_path, root, "SATISFIED", live, resolved)
        return EXIT_OK, lines
    lines.append(f"DIVERGED: config enforces {lhs} but the live required set is {live}")
    if write and record_path is not None:
        _record_live_attempt(record_path, root, "DIVERGED", live, resolved)
    return EXIT_DIVERGED, lines


def _record_live_attempt(
    path: Path,
    root: Path,
    result: str,
    observed: list[str] | None,
    slug: str | None,
) -> None:
    record: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if result != "SATISFIED":
                # A failed read must never launder an unreadable authoritative
                # record: skip the write rather than replace it with a stub.
                return
            # A SATISFIED live read IS authoritative (an admin re-cut), so it
            # rebuilds the unreadable record from the observed set below.
            loaded = None
        record = loaded if isinstance(loaded, dict) else {}
    record["live_result"] = result
    record["live_checked_at"] = _iso(_now())
    if observed is not None:
        record["live_observed_contexts"] = observed
    if result == "SATISFIED" and observed is not None:
        # A satisfied live read IS a re-cut: it re-attests the required set.
        record["required_contexts"] = observed
        record["live_verified_at"] = _iso(_now())
        record["verified_at"] = _iso(_now())
        record["gate_digest"] = gate_digest(root)
        record["emitters"] = _emitter_map(_emitters(_workflow_docs(root)))
        record["read_sha"] = _main_sha(slug) if slug else None
    _write_record(path, record)


def run_staleness(root: Path, record_path: Path | None = None) -> tuple[int, list[str]]:
    """NON-GATING, DIGEST-AWARE I10 freshness query.

    0 = fresh (digest matches HEAD, within the window)
    1 = stale, digest matches HEAD (SAFE: a re-cut moves only the timestamp)
    2 = unreadable/absent (UNKNOWN — never a pass, never auto-refreshed)
    3 = digest DISAGREES with HEAD, age-independent (NOT safe: the gate
        definition changed; an automatic re-cut would launder it, so the caller
        must refuse). Reported whether or not the freshness window has elapsed.

    Used by the weekly `mergify-guard-recut` workflow to make the refresh
    change-gated (no weekly PR when the record is fresh, so no bot spam). It is
    never run in the required path and can never red a pull request.

    The digest check runs FIRST and independently of age: age says whether an
    attestation is due for renewal, the digest says whether the record still
    attests anything HEAD can honour. A record that fails the second must never
    be renewed by the first, or the self-healer `--recut` (which overwrites
    `gate_digest` with HEAD's unconditionally) becomes the bypass the guard
    exists to catch.
    """
    root = Path(root)
    try:
        record = _load_record(root, record_path)
    except GuardUnreadable as exc:
        return EXIT_UNAVAILABLE, [str(exc)]
    if record is None:
        return EXIT_UNAVAILABLE, [f"{RECORD_REL} is absent — no freshness to report"]
    recorded = record.get("gate_digest")
    if not isinstance(recorded, str) or not recorded.strip():
        return EXIT_UNAVAILABLE, [
            f"UNKNOWN: {RECORD_REL}.gate_digest is absent or not a string — the "
            "record attests no gate definition; refusing to re-cut"
        ]
    try:
        head_digest = gate_digest(root)
    except Exception as exc:
        return EXIT_UNAVAILABLE, [
            f"UNKNOWN: could not compute gate_digest(HEAD): {type(exc).__name__}: "
            f"{exc} — refusing to re-cut"
        ]
    if recorded != head_digest:
        return EXIT_DIGEST_DIVERGED, [
            f"DIGEST-DIVERGED: {RECORD_REL}.gate_digest {recorded[:12]}… != "
            f"gate_digest(HEAD) {head_digest[:12]}… — the gate DEFINITION changed, "
            "so an automatic re-cut would launder a real gate change as a "
            "timestamp-only refresh. Refusing to re-cut; a human must review the "
            "gate diff and then re-cut with "
            "`uv run python tools/mergify_config_guard.py --recut`"
        ]
    try:
        verified_at = _parse_iso(record.get("verified_at"), f"{RECORD_REL}.verified_at")
    except GuardUnreadable as exc:
        return EXIT_UNAVAILABLE, [str(exc)]
    age = _now() - verified_at
    if age > timedelta(days=RECORD_FRESH_DAYS):
        return EXIT_DIVERGED, [
            f"STALE: {RECORD_REL}.verified_at is {age.days}d old "
            f"(> {RECORD_FRESH_DAYS}d) and gate_digest matches HEAD "
            f"({recorded[:12]}…) — only the attestation timestamp moves; refresh "
            "with `uv run python tools/mergify_config_guard.py --recut`"
        ]
    return EXIT_OK, [
        f"FRESH: {RECORD_REL}.verified_at is {age.days}d old (<= {RECORD_FRESH_DAYS}d) "
        f"and gate_digest matches HEAD ({recorded[:12]}…)"
    ]


def run_recut(root: Path, record_path: Path | None = None) -> tuple[int, list[str]]:
    """Recompute I10's digest from HEAD and refresh `verified_at` (fix path)."""
    root = Path(root)
    path = record_path if record_path is not None else root / RECORD_REL
    if not path.is_file():
        return EXIT_UNAVAILABLE, [f"{path} is absent — nothing to re-cut"]
    try:
        record = _load_record(root, path)
    except GuardUnreadable as exc:
        return EXIT_UNAVAILABLE, [str(exc)]
    assert record is not None
    record["gate_digest"] = gate_digest(root)
    record["emitters"] = _emitter_map(_emitters(_workflow_docs(root)))
    record["verified_at"] = _iso(_now())
    record.setdefault("settings_home_consistent", False)
    _write_record(path, record)
    return EXIT_OK, [f"re-cut: gate_digest={record['gate_digest']} verified_at={record['verified_at']}"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--static", action="store_true", help="run the static clauses (CI)")
    mode.add_argument("--live", action="store_true", help="I1 — needs an admin credential")
    mode.add_argument("--recut", action="store_true", help="re-cut I10's digest from HEAD")
    mode.add_argument(
        "--staleness",
        action="store_true",
        help=(
            "I10 freshness query (non-gating, digest-aware): 0=fresh, "
            "1=stale/digest-matches, 2=unreadable, "
            "3=digest-diverged (age-independent)"
        ),
    )
    mode.add_argument("--print-digest", action="store_true", help="print the head gate_digest")
    mode.add_argument("--clause-inventory", action="store_true", help="print the clause ids")
    parser.add_argument("--root", default=str(REPO), help="repository root to inspect")
    parser.add_argument("--record", default=None, help="path to the gate record JSON")
    parser.add_argument("--repo", default=None, help="owner/name for --live")
    parser.add_argument("--no-write", action="store_true", help="do not persist a live read")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    record_path = Path(args.record).resolve() if args.record else root / RECORD_REL

    if args.clause_inventory:
        print(" ".join(CLAUSE_IDS))
        return EXIT_OK
    if args.print_digest:
        try:
            print(gate_digest(root))
        except Exception as exc:
            print(f"UNREADABLE: {exc}", file=sys.stderr)
            return EXIT_UNAVAILABLE
        return EXIT_OK
    try:
        if args.live:
            code, lines = run_live(
                root, record_path, slug=args.repo, write=not args.no_write
            )
            _print_result("LIVE", code, lines)
            return code
        if args.staleness:
            code, lines = run_staleness(root, record_path)
            _print_result("STALENESS", code, lines, STALENESS_TOKEN)
            return code
        if args.recut:
            code, lines = run_recut(root, record_path)
            _print_result("RECUT", code, lines)
            return code
        code, lines = run_static(root, record_path)
        _print_result("STATIC", code, lines)
        return code
    except Exception as exc:
        # Fail closed: an exception on any path is UNREADABLE evidence, never a
        # pass and never a traceback a caller could mistake for a crash.
        _print_result("LIVE" if args.live else "STATIC", EXIT_UNAVAILABLE, [str(exc)])
        return EXIT_UNAVAILABLE


if __name__ == "__main__":
    sys.exit(main())
