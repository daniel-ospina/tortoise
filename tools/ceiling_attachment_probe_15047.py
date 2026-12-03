#!/usr/bin/env python3
"""Acceptance oracle for the `as the <ceiling noun>` attachment guard — #15045 / PR #15047.

WHY THIS EXISTS
---------------
Five review rounds on PR #15047 each closed the spellings they were shown and opened new ones,
because "is `as the ceiling` ATTACHED to the figure?" is a syntactic question and the guard in
`tortoise/constraint_incompatibility.py::_ceiling_marker_governs` is a regex over lexical lists.
Every round was green on the test suite; none of them was a measurement. This file is the
measurement, so the next lane does not have to re-derive it (and so a scorecard cannot die with
the worktree that made it).

GROUND TRUTH IS STATED PER ROW, not read off `main`. `main` is a COLUMN here, not an authority:
the base module is loaded straight from a git ref and measured beside the working tree, so a row
where base and head disagree is visible as a disagreement rather than as a regression claim.

  expected "silent" — the pair is SATISFIABLE (e.g. 8 reserved of a stated 20, plus 12 needed).
                      A verdict here is a FABRICATED NAND — the one outcome this module forbids
                      more strongly than silence.
  expected "fire"   — the reserved figure IS the ceiling, so the demand really does exceed it.
                      No verdict here is a REAL CONFLICT RECORDED NOWHERE.

USAGE
-----
    uv run python tools/ceiling_attachment_probe_15047.py                  # base=origin/main
    uv run python tools/ceiling_attachment_probe_15047.py --base <ref>
    uv run python tools/ceiling_attachment_probe_15047.py --head <path>    # measure a mutant

Exit 0 when the head matches ground truth on every row, 1 on any mismatch, 2 when the base
module cannot be loaded (a probe that cannot measure its comparison must not report CLEAN —
the #10591 class).

NOT WIRED INTO PYTEST OR CI, DELIBERATELY. The head this ships with is RED (9 fabricated NANDs), so
wiring it would red every unrelated PR on this tree; it becomes a CI gate in the same commit that
makes the last row green, not before. Until then it is a MEASUREMENT, read by a reviewer or the
next lane, never by `pytest`.

⚠️ EVERY ROW MUST CARRY A QUANTITY AND MUST BE GUARD-SENSITIVE. A row with no figure in it measures
`silent` however the guard behaves, so it pins nothing — the round-43 `ceiling figure` row shipped
that way once (catch credit: a fresh-context reviewer) and was replaced with a sentence that has an
8 in it. When you add a row, check it flips under `_ceiling_marker_governs -> True`; a row that does
not flip is testing some other arm.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE every other import — a module-level
# 3.12+-only construct would otherwise fail first, and it would fail with an
# ImportError traceback instead of this refusal. This tool landed in #15047 without
# the guard, which reds `python-ci-gate` on every PR built on that main
# (tortoise#15072).
#
# 4, not 2 and not the historical `raise SystemExit(<message>)` shape (which CPython
# maps to status 1): `main()` returns 2 for CANNOT MEASURE (the base ref did not load)
# and 0/1 for the verdict pair, so an environment refusal wearing any of those would
# be read as a finding this run never reached — the #11342 collision this guard's
# census row exists to prevent. `SystemExit(<int>)` carries no message, so the
# refusal prints its own. Pinned in
# tests/test_entry_point_python_guard.py:REFUSAL_CODES / REFUSAL_WHY.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/ceiling_attachment_probe_15047.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/ceiling_attachment_probe_15047.py`",
        file=sys.stderr,
    )
    raise SystemExit(4)

import argparse
import importlib.util
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
MODULE_REL = "tortoise/constraint_incompatibility.py"

DEMAND12 = "Twelve people need access to the Acme licence."
DEMAND35 = "Thirty-five people need access to the Acme licence."


def _spec(bound: int) -> SimpleNamespace:
    """A `capacity` declaration with every attribute BOTH module versions read.

    Deliberately a namespace rather than `declared_constraints.ConstraintSpec`: the probe has to
    load the base module standalone, so it must not depend on either version's constructor.
    """
    return SimpleNamespace(id="licence-seats", kind="capacity", on="dev:licence",
                           bound=bound, unit="seat",
                           capacity_by_unit={"seat": "person"},
                           comparator="<=", scope=(), description="")


#: (name, ceiling statement, demand statement, bound, expected)
ROWS: list[tuple[str, str, str, int, str]] = [
    # --- fabrications: the 8-seat figure is a RESERVATION of a pool whose ceiling is 20 ---
    ("postmodifier + predicate 'on headcount varies'",
     "The Acme licence has 8 seats reserved as the ceiling on headcount varies.",
     DEMAND12, 20, "silent"),
    ("postmodifier + predicate 'on headcount doubled last year'",
     "The Acme licence has 8 seats reserved as the ceiling on headcount doubled last year.",
     DEMAND12, 20, "silent"),
    ("postmodifier + predicate 'in the contract grew'",
     "The Acme licence has 8 seats reserved as the ceiling in the contract grew.",
     DEMAND12, 20, "silent"),
    ("postmodifier + predicate 'for contractors varies by region'",
     "The Acme licence has 8 seats reserved as the ceiling for contractors varies by region.",
     DEMAND12, 20, "silent"),
    ("value stated in the NEXT sentence ('vendor states 20')",
     "The Acme licence has 8 seats reserved as the ceiling on headcount. The vendor states 20.",
     DEMAND12, 20, "silent"),
    ("value stated in the NEXT sentence ('board approved 20 more')",
     "The Acme licence has 8 seats reserved as the ceiling on headcount. The board approved 20 more.",
     DEMAND12, 20, "silent"),
    ("noun adjunct + complement 'ceiling statement in the contract'",
     "The Acme licence has 8 seats reserved as the ceiling statement in the contract.",
     DEMAND12, 20, "silent"),
    ("noun adjunct + complement 'ceiling requirement in the annex'",
     "The Acme licence has 8 seats reserved as the ceiling requirement in the annex.",
     DEMAND12, 20, "silent"),
    ("cross-reference 'in section 2'",
     "The Acme licence has 8 seats reserved as the ceiling in section 2.",
     DEMAND12, 20, "silent"),
    ("noun adjunct + complement 'ceiling total for the pool'",
     "The Acme licence has 8 seats reserved as the ceiling total for the pool.",
     DEMAND12, 20, "silent"),
    ("noun adjunct + complement 'ceiling summary of the contract'",
     "The Acme licence has 8 seats reserved as the ceiling summary of the contract.",
     DEMAND12, 20, "silent"),
    ("noun adjunct 'ceiling figure' (with a figure to mis-type)",
     "The Acme licence has 8 seats reserved as the ceiling figure.",
     DEMAND12, 20, "silent"),
    # --- the marker IS the ceiling and a following clause restates the SAME value ---
    (", which was set at 30 (ceiling IS 30)",
     "The Acme licence has 30 seats reserved as the ceiling, which was set at 30.",
     DEMAND35, 30, "fire"),
    (", currently 30 (ceiling IS 30)",
     "The Acme licence has 30 seats reserved as the ceiling, currently 30.",
     DEMAND35, 30, "fire"),
    (", of which 30 are usable (ceiling IS 30)",
     "The Acme licence has 30 seats reserved as the ceiling, of which 30 are usable.",
     DEMAND35, 30, "fire"),
    # --- stated ceilings with a benign continuation: a real conflict must be recorded ---
    ("'; renewal is annual' (ceiling IS 30)",
     "The Acme licence has 30 seats reserved as the ceiling; renewal is annual.",
     DEMAND35, 30, "fire"),
    ("'; the term is annual' (ceiling IS 30)",
     "The Acme licence has 30 seats reserved as the ceiling; the term is annual.",
     DEMAND35, 30, "fire"),
    (", renewed each year' (ceiling IS 30)",
     "The Acme licence has 30 seats reserved as the ceiling, renewed each year.",
     DEMAND35, 30, "fire"),
    # --- the recall defect 2 of #15045 exists to gain (a postmodifier keeps the NP head) ---
    ("'the cap on headcount'",
     "The Acme licence has 30 seats reserved as the cap on headcount.",
     DEMAND35, 30, "fire"),
    ("'the ceiling agreed in the contract'",
     "The Acme licence has 30 seats reserved as the ceiling agreed in the contract.",
     DEMAND35, 30, "fire"),
    ("'the quota for this year'",
     "The Acme licence has 30 seats reserved as the quota for this year.",
     DEMAND35, 30, "fire"),
    ("'the limit for the period'",
     "The Acme licence has 30 seats reserved as the limit for the period.",
     DEMAND35, 30, "fire"),
    ("'the limit set by the board'",
     "The Acme licence has 30 seats reserved as the limit set by the board.",
     DEMAND35, 30, "fire"),
    # --- defect 3: a comma-introduced clause stating a DIFFERENT ceiling ---
    ("', which was set at 20' beside a 12-person demand is SATISFIABLE",
     "The Acme licence has 8 seats reserved as the ceiling, which was set at 20.",
     DEMAND12, 20, "silent"),
    # --- the share half (#15045 defect 1) must stay fixed ---
    ("share: '.5%' is 1/2 of one percent, so 0.5 + 99.4 is satisfiable",
     "Marketing takes .5% of the advertising budget.",
     "Sales takes 99.4% of the advertising budget.", 0, "silent"),
    ("share: '0.5%' control",
     "Marketing takes 0.5% of the advertising budget.",
     "Sales takes 99.4% of the advertising budget.", 0, "silent"),
    ("share: '50%' + '60%' exceeds the whole and must fire",
     "Marketing takes 50% of the advertising budget.",
     "Sales takes 60% of the advertising budget.", 0, "fire"),
]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - unreadable file
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_base(ref: str):
    blob = subprocess.run(["git", "-C", str(REPO), "show", f"{ref}:{MODULE_REL}"],
                          capture_output=True, text=True)
    if blob.returncode != 0:
        return None, blob.stderr.strip()
    tmp = Path(tempfile.mkdtemp(prefix="ci-base-")) / "base_constraint.py"
    tmp.write_text(blob.stdout)
    return _load("ci_base_probe_15047", tmp), None


def _measure(module, rows) -> list[str | None]:
    """The verdict each row gets: 'fire', 'silent', or the import/measure error."""
    out: list[str | None] = []
    for _name, a, b, bound, _expected in rows:
        constraints = [_spec(bound)] if bound else None
        try:
            verdict = module.check_pair(a, b, constraints=constraints)
        except Exception as exc:  # a probe reports a crash, it does not hide one
            out.append(f"ERROR: {type(exc).__name__}: {exc}")
            continue
        out.append("fire" if verdict is not None else "silent")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="origin/main",
                    help="git ref the base module is loaded from (default: origin/main)")
    ap.add_argument("--head", default=str(REPO / MODULE_REL),
                    help="path to the module to measure (default: the working tree)")
    args = ap.parse_args(argv)

    head = _load("ci_head_probe_15047", Path(args.head))
    base, base_error = _load_base(args.base)
    if base is None:
        print(f"CANNOT MEASURE: base {args.base!r} did not load: {base_error}")
        print("This probe's whole job is the base-vs-head comparison; no verdict is published.")
        return 2

    head_v = _measure(head, ROWS)
    base_v = _measure(base, ROWS)

    width = max(len(r[0]) for r in ROWS)
    print(f"base = {args.base}   head = {args.head}")
    print(f"{'row'.ljust(width)}  {'base':>6}  {'head':>6}  {'truth':>6}  ")
    print("-" * (width + 30))
    head_bad = 0
    for (name, _a, _b, _bound, expected), b, h in zip(ROWS, base_v, head_v, strict=True):
        mark = "" if h == expected else "  <-- MISMATCH"
        if h != expected:
            head_bad += 1
        print(f"{name.ljust(width)}  {b!s:>6}  {h!s:>6}  {expected:>6}{mark}")

    fab = sum(1 for r, h in zip(ROWS, head_v, strict=True) if r[4] == "silent" and h == "fire")
    lost = sum(1 for r, h in zip(ROWS, head_v, strict=True) if r[4] == "fire" and h == "silent")
    b_fab = sum(1 for r, b in zip(ROWS, base_v, strict=True) if r[4] == "silent" and b == "fire")
    b_lost = sum(1 for r, b in zip(ROWS, base_v, strict=True) if r[4] == "fire" and b == "silent")
    print("-" * (width + 30))
    print(f"fabricated NANDs : base {b_fab}   head {fab}")
    print(f"lost real conflicts: base {b_lost}   head {lost}")
    print(f"HEAD vs GROUND TRUTH: {len(ROWS) - head_bad}/{len(ROWS)} agree — "
          + ("CLEAN" if head_bad == 0 else f"{head_bad} MISMATCH"))
    if head_bad:
        print("Acceptance oracle for #15045: a clean attestation over this is a FALSE PASS.")
    return 0 if head_bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
