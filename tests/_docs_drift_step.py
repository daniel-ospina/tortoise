"""The ONE source of truth for the `docs` job's generated-artifact drift step.

`ci.yml`'s `docs` job is a REQUIRED context with **no** `paths:` filter, so it is
the only gate that reaches a docs-only edit — and its drift step is where the
`--check` guards for generated artifacts actually run. Two pins assert that the
step's `run:` block is EXACTLY this list, in this order, and nothing else
(`tests/test_merge_throughput.py` and `tests/test_mcp_rename_table.py`): a
trailing `|| true`, `; true`, `| true`, an `echo` decoy or a commented-out
command must not satisfy them, because any of those makes a REAL failure report
green (#2656).

**Why the list lives here.** It was hand-typed twice, in two files, so #11084's
fifth invocation (`python3 tools/test_design_map_check.py`, the #5090 surface
map) reded BOTH `test (b)` and the `test (a)`/`(c)` shards on every PR in the
repository at once (#11412, root 2) — one workflow edit, two stale expectations,
two red required checks, no diff at fault. Both copies were repaired for that
red, byte-identical (measured), which leaves the next addition one edit away
from reding two shards again: one list means it is ONE edit.

**The count is deliberately not in the prose.** An expectation whose message
says "the four `--check` commands" cannot absorb a fifth invocation that takes
no `--check` flag (this one verifies by default), which is precisely how the
duplication went stale.
"""

# Every invocation the step's `run:` block must carry, in order. The `pip
# install` is first because the siblings after it need the package installed;
# the tool listed last is stdlib-only but is pinned INSIDE the exact list rather
# than exempted — the exactness is the point (#5086, #11084).
DOCS_DRIFT_STEP_COMMANDS = (
    "pip install -e . --quiet",
    "python3 tools/bridge_table.py --check",
    "python3 tools/mcp_rename_table.py --check",
    "python3 tools/sdk_surface.py --check",
    # #5086: the substrate map's doc↔tree guard, which also needs the
    # `fetch-depth: 0` history this job checks out (its `measured_at_commit`
    # ancestry claim cannot be answered on a grafted `fetch-depth: 1` graph).
    "python3 tools/substrate_map_check.py --check",
    # #2820 (landed on `main` while this de-duplication was in flight): the
    # problem map's doc↔tree guard joins the same step for the same `#4454`
    # reason, and it needs HISTORY for the same anchor-ancestry claim its #5086
    # sibling above does.
    "python3 tools/problem_map_check.py --check",
    # #11084: the #5090 vector-layer surface map's own guard. It takes no
    # `--check` — it verifies by default and exits 2 when the map cannot be read.
    "python3 tools/test_design_map_check.py",
    # #11084: the map guard's SECOND arm. `--self-test` proves the checker still
    # catches the mutations its "not trusted" claim rests on; an arm nothing runs
    # would let a quietly weakened rule pass green. `#11292` added it to the step
    # while this branch was de-duplicating the pin, so it is carried here rather
    # than dropped by that refactor.
    "python3 tools/test_design_map_check.py --self-test",
    # #2852: the findings ledger's doc↔tree guard. Same reason as its #5086/#2820
    # siblings — a docs-only edit of the ledger selects NO surface — plus one of
    # its own: the page's §3 is a CORRECTIONS log, and re-measuring it found seven
    # of its twelve rows no longer read as written (four of them overtaken by the
    # fixes they motivated). A verdict
    # outside the closed vocabulary, or a `path:line` that stopped resolving,
    # reads exactly like evidence to the next lane. It needs HISTORY for the
    # `measured_at_commit` ancestry claim, which the depth-1 `test` job cannot
    # answer at all.
    "python3 tools/findings_ledger_check.py --check",
    # #2852: the same guard's second arm. `--self-test` proves it still catches
    # its own mutations (invented verdict, dangling citation, out-of-range line,
    # deleted correction row, a §6 count that disagrees with its own list) and
    # that a cosmetic edit leaves the verdict unchanged. An arm nothing runs is
    # not a guard.
    "python3 tools/findings_ledger_check.py --self-test",
    # #13998: the wall-clock document's citation guard, whose claim needs HISTORY —
    # the `git show --stat <sha> -- docs/ops/ci-wall-clock.md` its §2 rests on must
    # name a commit this checkout can resolve. The pytest pin for the same claim
    # (`tests/test_ci_check_repair.py`, surface `core`) runs in the depth-1 `test`
    # job, where an absent ancestor and a bogus sha are both missing objects — so it
    # can only SKIP there, and a gate that runs only where it cannot answer is a
    # no-op gate (#11057 review P2 — the marker names the note inside `python-ci.yml`'s
    # own checkout step). It is pinned INSIDE
    # this exact list rather than exempted,
    # for the reason this module's docstring gives: the exactness is the point.
    "python3 tools/ci_check_repair.py --check-doc-citations",
)

# The step's `run:` block, as `_code()`-filtered text, must equal this exactly.
EXPECTED_DOCS_DRIFT_STEP = "\n".join(DOCS_DRIFT_STEP_COMMANDS)


#: `env:` keys permitted on `ci.yml` ABOVE the docs drift step, mapped to the ONE value each may
#: carry. The KEY SET is an allow-list and the VALUE is pinned with it, because the two are one
#: decision: `env:` above the step reaches the step's shell, so a `PATH` edit shadows `python3` and
#: the `--check`s exit 0 without running — and pinning only the key leaves the value free, which is
#: the same lever one step removed.
#:
#: Why ONE key is admitted at all (#15284). This job's drift step opens with
#: `pip install -e . --quiet` (`DOCS_DRIFT_STEP_COMMANDS[0]`), and that install resolves FRESH from
#: PyPI because `pyproject.toml` carries floors, not pins. On 2026-12-04 the float paired
#: `fastapi 0.165.1` with `opentelemetry-api 1.46.0`, whose changed `get_logger` signature raised
#: `TypeError` in every FastAPI-app test's SETUP and reded ~10 legs on trees that touch no Python
#: (#15284/#15286, aggregate red seen as `python-ci-gate`, #12399). `PIP_CONSTRAINT` is how the
#: prefix is pinned to the lock, and it has to sit at WORKFLOW scope: of `ci.yml`'s 22 jobs, 7 run
#: `pip install -e ...` and 9 run some `pip install`, so a per-job export has to be right in nine
#: places and silently absent in the tenth a later PR adds.
#:
#: Why the VALUE is pinned. `pip` honours INDEX OPTIONS inside a constraints file
#: (`req_file._handle_option_line`), so a free value is a way to pull an arbitrary wheel into the
#: interpreter that later runs these `--check`s. The permitted value is the repo's own committed
#: pin set (`.github/pip-constraints.txt`), which `.github/scripts/pip-constraints-check.py` grades
#: against `uv.lock`/`requirements.txt` — so the key and the file are pinned together, and neither
#: drifts on its own.
#:
#: The same pair is pinned for `python-ci.yml`'s gate by
#: `tests/test_capstone_preregistration_9075.py` (`_SAFE_WORKFLOW_ENV` + `_SAFE_ENV_VALUES`, #15284).
#: That file's job is a different workflow, so the allow-list is stated per workflow rather than
#: shared; the REASONING is the same one, and this is where the `ci.yml` half of it lives.
GATE_ENV_ALLOWANCE: dict[str, str] = {
    "PIP_CONSTRAINT": "${{ github.workspace }}/.github/pip-constraints.txt",
}


def gate_env_violations(
    scope: dict, label: str, permitted: dict[str, str] | None = None,
) -> list[str]:
    """Every way `scope`'s `env:` could silence the docs drift step above it.

    `permitted` is the allow-list for THIS scope — key to its one permitted value. The default is
    the workflow-scope allowance; pass `{}` for a scope that may carry no `env:` at all (the docs
    job does, because the workflow-scope allowance already reaches it and a second copy is a second
    place for the pin to drift).

    Returns violations rather than asserting, so a caller can report every one at once; an empty
    list means the `env:` (present or absent) cannot shim the step.
    """
    allowed = GATE_ENV_ALLOWANCE if permitted is None else permitted
    env_here = scope.get("env") or {}
    violations: list[str] = []
    for key in sorted(env_here):
        if key not in allowed:
            violations.append(
                f"`env.{key}` on {label} — any key above the drift step can hook its interpreter "
                "or shell (`BASH_ENV`, a `PYTHONPATH` `sitecustomize.py`, `LD_PRELOAD`, `PATH`) so "
                "`python3` exits 0 with the real `--check` never running; only "
                f"{sorted(allowed)} are permitted (#2656, #15284)"
            )
        elif env_here[key] != allowed[key]:
            violations.append(
                f"`env.{key}` on {label} is {env_here[key]!r}, not the one permitted value "
                f"{allowed[key]!r} — pip honours INDEX OPTIONS inside a constraints file "
                "(`--extra-index-url` via `req_file._handle_option_line`), so the key with a free "
                "value can pull a wheel whose top-level `sitecustomize.py` runs before the `--check` "
                "(#15284)"
            )
    return violations
