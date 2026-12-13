#!/usr/bin/env python3
"""*Keep this resident* + *see what's outside* — the two controls the notices promise (#14012).

`#13998`'s approved copy offers *"add capacity · keep specific things fast (pin) · see
what's outside"*, and `website/docs.html#storage` states both in the plain voice a
customer reads. A promise in an email that no control can honour is worse than no email,
so this verb is the control behind the copy:

    # keep two points resident (their connected nodes come with them)
    uv run python tools/resident.py pin --graph-uri docker://:falkordb@localhost:6379/tortoise \\
        --graph tortoise --key 4f2a… --key 9b11… --window-nodes 20000

    # what is kept resident, how much of the fast layer it claims, and whether it is legal
    uv run python tools/resident.py show --graph-uri … --graph tortoise --window-nodes 20000

    # what is outside the fast layer — how much, roughly when, and what it was about
    uv run python tools/resident.py outside --graph-uri … --graph tortoise \\
        --dsn postgresql://… --org-id org_… --graph-id g_…

    uv run python tools/resident.py unpin --graph-uri … --graph tortoise --key 4f2a…

⛔ THE THREE RULES THAT MAKE THE COPY TRUE, AND WHERE EACH ONE LIVES
--------------------------------------------------------------------
1. **"together with the things connected to them"** — a pin resolves to its 1-hop
   closure and the eviction gate holds back the CLOSURE, not just the declared key
   (`tortoise/resident_pin.py`).
2. **"has a limit, so it can never take over the fast layer"** — the budget. `pin`
   REFUSES a declaration over it (`exit 3`, the number named), and `show` reports a set
   that already exceeds it. ⛔ The cap is never enforced by trimming: a pin that silently
   became "most of what you asked for" misreports the user's declaration as honoured.
3. **"nothing is lost"** — neither verb deletes anything from the record. `pin`/`unpin`
   write one `:Meta` declaration in the cache; `outside` only reads. The record is
   untouched by both, and `outside`'s own count comes FROM the record.

Exit codes — the census's vocabulary, so a scheduler keys on one table
---------------------------------------------------------------------
    0  OK          the declaration was applied / read cleanly, or the view was measured
    3  REFUSED     a DECLARED refusal: over the pin budget, over the degree ceiling, a
                   key the fast layer does not hold, an unreadable declaration, a pin
                   set whose budget no longer covers it, or a `--label`/`--key-prop`
                   that is not a bare identifier. Nothing was written.
    4  UNMEASURED  the question this verb exists to answer could not be measured: what
                   is outside (a partial resident read, an unreachable record), or —
                   for `show` — whether a DECLARED set is inside its cap, when no
                   residency window is resolvable. ⛔ NOT zero and NOT OK: a missing
                   measurement read as a healthy pass is the defect both controls exist
                   to avoid, and a scheduler keys on this code.
    1  usage       a flag, import or IO mistake — including a `--label` the record
                   has no table for, and a `--topic-column` that is not a real column
                   of it
"""
from __future__ import annotations

import sys

# The #5128 interpreter guard precedes every other import: a 3.12-only import at module
# level raises ImportError before a later guard could run, and the refusal then looks
# like a broken tool rather than a floor. Mirrors `tools/cache_evict.py`; exit 1 is this
# tool's usage code and must not be 3/4, which are this verb's REFUSED/UNMEASURED codes.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/resident.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/resident.py`",
        file=sys.stderr,
    )
    raise SystemExit(1)

import argparse
import contextlib
import json
import os
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import resident_pin
from tortoise.cache_projection import KEY_PROPERTY

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_REFUSED = 3
EXIT_UNMEASURED = 4


class _UsageParser(argparse.ArgumentParser):
    """``error()`` → exit 1, never argparse's 2 (which is the census's PLAN code)."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)


def _emit(body: dict[str, Any], out: Path | None) -> None:
    text = json.dumps(body, indent=2, sort_keys=True, default=str)
    if out is None:
        print(text)
        return
    # ⛔ AN UNWRITABLE `--out` MUST NOT EAT THE VERDICT. Unguarded this raised straight
    # out of `main()`: a REFUSED (3) became a traceback with exit 1 — this tool's USAGE
    # code, i.e. "retry the FLAGS" for an IO fault — and on `pin`/`unpin` it sat AFTER the
    # write, so a declaration that HAD been written was reported as a flag error with no
    # report body. `tools/cache_evict.py::_emit` already fixes exactly this class; this is
    # the same fix, and the exit code the verb computed is what survives.
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"#14012: could not write --out {out} ({type(exc).__name__}: {exc}); the "
              f"report follows on stdout and the exit code is unchanged",
              file=sys.stderr)
        print(text)


def _contract_key_prop(label: str, key_prop: str | None) -> str:
    """The label's CONTRACT key property, or a USAGE refusal.

    ⛔ ONE RESOLVER FOR EVERY VERB THAT KEYS THE GRAPH. `outside_view.read` already
    resolved the label's contract key (`cache_projection.KEY_PROPERTY`) and REFUSED an
    explicit non-contract property — but `pin` kept a hardcoded `or "id"`, while the
    `--key-prop` help (shared by both subparsers) promises the contract default AND the
    refusal. MEASURED on a `:Source` population the record keys by `url`:
    `pin(g, ["https://a.example/x"], label="Source")` came back
    `REFUSED code=unknown-node — "1 key(s) are not in the fast layer at all …"`, i.e. it
    told the operator the KEY is missing when it was the PROPERTY that was wrong — a
    remedy that cannot clear the state. On a graph that happened to carry `id`, the
    declaration was written and reported `written: true` into a key space nothing reads,
    so `pin` and `outside` disagreed about the same flag.
    """
    # ⛔ THE LABEL'S SPELLING IS CHECKED FIRST, so an empty or non-bare `--label` is
    # refused for what it IS rather than for the consequence (there is no contract entry
    # to find under `""`). Both are REFUSED/config; this one names the fixable thing.
    resident_pin.bare_identifier(label, what="label")
    default = KEY_PROPERTY.get(label)
    if key_prop is None:
        if not default:
            raise resident_pin.PinConfigError(
                f"no contract key property is declared for {label!r} "
                f"(cache_projection.KEY_PROPERTY): name one with --key-prop"
            )
        return default
    if default and key_prop != default:
        raise resident_pin.PinConfigError(
            f"key property {key_prop!r} is not the contract key for {label} "
            f"({default!r}) — the graph is read by this property and the record's "
            f"node_key is compared against it, so any other property measures a "
            f"different population"
        )
    return key_prop


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    parser = _UsageParser(
        description=("Keep things resident in the fast layer, and see what is outside "
                     "it (#14012). Nothing here deletes anything from your record."),
    )
    sub = parser.add_subparsers(dest="verb", required=True, parser_class=_UsageParser)

    def _graph_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--graph-uri", required=True,
                       help="docker://[:pass@]host:port/graph (the fast layer)")
        p.add_argument("--graph", required=True, help="the graph name inside that URI")
        # ⛔ NO DEFAULTS on the pair: `pin` needs one and supplies `Point`/`id`
        # explicitly, while `unpin` must be able to say "I named nothing", so an
        # explicit mismatch can be refused instead of silently overriding the set's own
        # population. A flag default here would be indistinguishable from an operator
        # naming it (the failure `unpin` was just fixed for, one layer up).
        p.add_argument("--label", default=None,
                       help="the label a pin addresses (default for `pin`: Point)")
        p.add_argument("--key-prop", default=None, metavar="PROP",
                       help=("the node property holding the record key (default: the label's "
                      "CONTRACT key from cache_projection.KEY_PROPERTY — `id` for Point/"
                      "Subject/Object/Session, `eventId` for Event, `url` for Source; a "
                      "non-contract property is REFUSED, because the outside view reads "
                      "the graph by it and compares the record's node_key)"))
        p.add_argument("--window-nodes", type=int, default=None, metavar="N",
                       help=("the residency window's node budget — the number the pin "
                             "cap is derived from. Defaults to "
                             "$TORTOISE_CACHE_MAX_NODES."))
        p.add_argument("--max-pins", type=int, default=None, metavar="N",
                       help=("the pin budget, closure included. Defaults to a tenth of "
                             "the window; it may never equal the window. ⛔ A "
                             "per-invocation cap is NOT recorded in the declaration: a "
                             "SWEEP resolves its own from $TORTOISE_PIN_MAX_NODES (or a "
                             "tenth of the window), so set that variable if the cap is "
                             "meant to bind the sweep too — otherwise `show --max-pins "
                             "N` and `tools/cache_evict.py` can disagree about whether "
                             "the set is over budget."))
        p.add_argument("--max-degree", type=int, default=None, metavar="N",
                       help="the degree ceiling (§7); a bigger hub is refused.")
        p.add_argument("--out", type=Path,
                       help="write the report here (default: stdout)")

    p_pin = sub.add_parser("pin", help="declare keys resident (with their neighbours)")
    _graph_flags(p_pin)
    p_pin.add_argument("--key", action="append", required=True, metavar="KEY",
                       help="a record key to keep resident (repeatable)")

    p_unpin = sub.add_parser("unpin", help="withdraw keys from the declaration")
    _graph_flags(p_unpin)
    p_unpin.add_argument("--key", action="append", required=True, metavar="KEY",
                         help="a record key to release (repeatable)")

    p_show = sub.add_parser("show", help="what is kept resident, and is it within budget")
    _graph_flags(p_show)

    p_out = sub.add_parser("outside", help="what the fast layer does not hold")
    _graph_flags(p_out)
    p_out.add_argument("--dsn", default=None,
                       help=("the record DSN (default: $TORTOISE_RECORD_DSN). The view "
                             "is read FROM the record — it is the superset."))
    p_out.add_argument("--org-id", required=True, help="the tenant scope")
    p_out.add_argument("--graph-id", required=True, help="the graph's record id")
    p_out.add_argument("--topic-column", default=None, metavar="COL",
                       help="what 'what it was about' groups by (default: point_kind)")
    p_out.add_argument("--top", type=int, default=None, metavar="N",
                       help="how many dominant kinds to name (default: 5)")
    p_out.add_argument("--max-keys", type=int, default=None, metavar="N",
                       help=("the most resident keys ONE read may pull. Exceeding it is "
                             "UNMEASURED (exit 4), never a shortened count."))

    args = parser.parse_args(argv)

    # ⛔ ONE construction, not a second: the census owns the URI parser, the bounded
    # client and the side-effect-free existence check.
    from tools.cache_eviction_census import _connection, _endpoint

    try:
        endpoint = _endpoint(args.graph_uri)
    except ValueError as exc:
        parser.error(str(exc))
        return EXIT_USAGE  # unreachable; parser.error exits
    if endpoint.graph_name != args.graph:
        parser.error(
            f"--graph {args.graph!r} disagrees with the URI's graph "
            f"{endpoint.graph_name!r} — refusing to act on one graph and name another"
        )

    from tortoise import outside_view, resident_pin

    window = args.window_nodes
    if window is None:
        raw = os.environ.get(resident_pin.EVICTION_MAX_NODES_ENV)
        if raw is not None and raw.strip():
            try:
                window = int(raw)
            except ValueError:
                parser.error(
                    f"{resident_pin.EVICTION_MAX_NODES_ENV}={raw!r} is not an integer"
                )
    # ⛔ `show` and `unpin` do not NEED a budget: `show` reports one when it can (so an
    # over-budget set is visible) and `unpin` is the documented REMEDY for that state —
    # so requiring a budget for either made the remedy unreachable exactly when it was
    # needed (a lowered window or a window too small for a pin). Only `pin` requires one.
    budget: resident_pin.PinBudget | None
    try:
        budget = resident_pin.PinBudget.resolve(
            max_nodes=args.max_pins, max_degree=args.max_degree, window_nodes=window
        )
    except resident_pin.PinConfigError as exc:
        if args.verb == "pin":
            # ⛔ THE SAME ENVELOPE AS `_refused()`, not a second shape: this arm used to
            # emit only `{verdict, reason}`, so a consumer keying on `code` (the exit-code
            # vocabulary's own discriminator) got a KeyError on the one refusal an
            # operator reaches for FIRST — a bad `--max-pins`/window pair. `_refused` is
            # declared below because it closes over `budget`; the fields are restated
            # here rather than reordering the module, and
            # `test_a_declared_budget_without_a_resolvable_window_is_refused` grades them.
            _emit({"verdict": "REFUSED", "graph": args.graph, "code": "config",
                   "reason": f"config refused: {exc}", "budget": None}, args.out)
            return EXIT_REFUSED
        budget = None
        if args.verb == "show":
            print(f"#14012: no pin budget could be resolved ({exc}); the declaration is "
                  f"reported WITHOUT a cap check", file=sys.stderr)

    def _refused(reason: str, code: str) -> int:
        """ONE refusal envelope, so a new refusal path cannot invent a second shape."""
        _emit({"verdict": "REFUSED", "graph": args.graph, "code": code,
               "reason": reason,
               # ⛔ `show`/`unpin` may hold NO budget (they do not need one — `unpin` is
               # the documented remedy for an over-budget set), so an unconditional
               # `budget.as_dict()` here is an AttributeError on exactly the refusal an
               # operator reaches for the remedy.
               "budget": budget.as_dict() if budget else None}, args.out)
        return EXIT_REFUSED

    client = graph = None
    try:
        try:
            client, graph = _connection(endpoint)
        except Exception as exc:  # any dial fault is a refusal, never a traceback
            _emit({"verdict": "REFUSED",
                   "reason": (f"the fast layer could not be reached "
                              f"({type(exc).__name__}: {exc}) — nothing is claimed")},
                  args.out)
            return EXIT_REFUSED
        # A graph that is not on the instance is REFUSED, never opened: reading a
        # non-existent graph CREATES it (the census's rule, unchanged).
        from tools.cache_eviction_census import _absent_graph_refusal
        absent = _absent_graph_refusal(client, args.graph)
        if absent is not None:
            _emit({"verdict": "REFUSED", "reason": absent}, args.out)
            return EXIT_REFUSED

        if args.verb == "pin":
            try:
                # ⛔ THE LABEL DECIDES THE KEY PROPERTY, for `pin` as much as for
                # `outside` — a declaration written into a key space nobody reads is the
                # silent half of the same defect (see `_contract_key_prop`).
                result = resident_pin.pin(
                    graph, args.key,
                    # ⛔ `is None`, NEVER `or`, for an IDENTIFIER too: `--label "$LABEL"` with
                    # `$LABEL` unset was silently rewritten to `Point`, so the caller was
                    # answered about a population they never named — the same falsy-default
                    # substitution the numeric flags below forbid. `""` now reaches
                    # `bare_identifier`, which refuses it.
                    label=(args.label if args.label is not None else "Point"),
                    # ⛔ AND THE KEY PROPERTY IS THE LABEL'S CONTRACT KEY, not a literal
                    # `id` (see `_contract_key_prop`): the graph is read by this property,
                    # and every label (`Point`, `Event`, `Subject`, `Object`, `Source`,
                    # `Session`) declares its contract key via `KEY_PROPERTY`.
                    key_prop=_contract_key_prop(
                        args.label if args.label is not None else "Point",
                        args.key_prop),
                    budget=budget,
                )
            except resident_pin.PinRefused as exc:
                return _refused(exc.reason, exc.code)
            except resident_pin.PinConfigError as exc:
                # ⛔ A REFUSAL WITH A CODE, not a traceback. A non-bare
                # `--label`/`--key-prop` reaches `bare_identifier` INSIDE `pin` (via
                # `_closure_for`) on a graph with no declaration yet, because `read()`
                # validates the DECLARATION's pair and returns early when there is
                # nothing declared — and uncaught it escaped as a traceback whose exit 1
                # is this tool's USAGE code, telling a scheduler to retry flags against a
                # declaration that will never parse.
                return _refused(f"config refused: {exc}", "config")
            _emit({"verdict": "OK", "graph": args.graph, "pin": result.as_dict()},
                  args.out)
            return EXIT_OK

        if args.verb == "unpin":
            try:
                result = resident_pin.unpin(
                    graph, args.key, label=args.label, key_prop=args.key_prop,
                    budget=budget,
                )
            except resident_pin.PinRefused as exc:
                return _refused(exc.reason, exc.code)
            except resident_pin.PinConfigError as exc:
                return _refused(f"config refused: {exc}", "config")
            _emit({"verdict": "OK", "graph": args.graph, "pin": result.as_dict()},
                  args.out)
            return EXIT_OK

        if args.verb == "show":
            reading = resident_pin.read(graph, budget=budget)
            # ⛔ `show` ACCEPTS `--label`/`--key-prop` (they are on the shared flag set)
            # and used to IGNORE both, while their help promises the contract key and a
            # refusal — so `show --key-prop bogus` exited 0 where the help says it
            # refuses, and `show --label Source` on a `Point` declaration answered `OK`
            # about a population the operator named and the verb never consulted: the
            # same "answered about a population they never named" defect this PR fixed
            # one verb over. A named pair that DISAGREES with the declaration is a usage
            # error; naming none is fine.
            for named, actual, what in (
                    (args.label, reading.label, "--label"),
                    (args.key_prop, reading.key_prop, "--key-prop")):
                if named is not None and actual and named != actual:
                    parser.error(
                        f"{what} {named!r} names a different population than the "
                        f"declaration's ({actual!r}) — `show` reports ONE declaration, so "
                        f"name its own pair or none"
                    )
            refusal = reading.gate_reason()
            # ⛔ `cap_checked` EXISTS BECAUSE THE VERDICT CANNOT CARRY THIS ON ITS OWN.
            # With no resolvable budget (a lowered-but-unreadable window, or a window too
            # small for a pin to exist) `show` deliberately still reads the declaration —
            # but `over_budget()` then answers `None` by design, so `verdict: OK` meant
            # "read fine, cap never checked", which a scheduler keying on the verdict
            # records as "within budget". The skip is now a FIELD, and the reason says
            # so, instead of a stderr note a consumer never reads.
            # ⛔ THE CAP IS THE QUESTION `show` EXISTS TO ANSWER, so "no budget could be
            # resolved" is an UNMEASURED answer, not a healthy one. It used to emit
            # `verdict: OK` / exit 0 over an unchecked declaration, disclosing the gap
            # only on stderr and in `pin.budget: null` — so a scheduler or a `--out`
            # consumer keying on the verdict read a pass, while `pin` REFUSES the same
            # configuration: the two halves of one control disagreeing.
            # ⛔ `unpin` stays budget-free on purpose (it is the documented remedy, and
            # `resident_pin.unpin` re-derives nothing), so nothing reachable is blocked.
            if budget is None and reading.keys:
                _emit({
                    "verdict": "UNMEASURED",
                    "graph": args.graph,
                    #: The same field the OK arm carries, so a consumer reads ONE key for
                    #: "was the cap checked" whether the answer is OK or UNMEASURED.
                    "cap_checked": False,
                    "reason": (f"the pin set's cap cannot be checked: no residency "
                               f"window was resolvable, so whether these "
                               f"{len(reading.keys)} key(s) are inside the pin budget is "
                               f"UNKNOWN — pass --window-nodes or set "
                               f"{resident_pin.EVICTION_MAX_NODES_ENV}"),
                    "pin": reading.as_dict(),
                }, args.out)
                return EXIT_UNMEASURED
            _emit({
                "verdict": "REFUSED" if refusal else "OK",
                "graph": args.graph,
                "cap_checked": budget is not None,
                "reason": refusal or (
                    "" if budget is not None else
                    "the declaration was read, but no pin budget could be resolved, so "
                    "whether it is WITHIN BUDGET was not checked — `cap_checked` is "
                    "false and every sweep will resolve its own budget"
                ),
                "pin": reading.as_dict(),
            }, args.out)
            return EXIT_REFUSED if refusal else EXIT_OK

        # `outside`
        dsn = args.dsn or os.environ.get("TORTOISE_RECORD_DSN")
        if not dsn:
            parser.error(
                "--dsn (or $TORTOISE_RECORD_DSN) is required: what is outside is "
                "measured FROM the record, which is the superset"
            )
        try:
            import psycopg
        except ImportError:  # pragma: no cover — the parquet/psycopg extra
            _emit({"verdict": "UNMEASURED",
                   "reason": ("the record driver is not installed (psycopg) — how much "
                              "is outside cannot be measured, so nothing is claimed")},
                  args.out)
            return EXIT_UNMEASURED
        try:
            conn = psycopg.connect(dsn)
        except Exception as exc:
            _emit({"verdict": "UNMEASURED",
                   "reason": (f"the record could not be reached "
                              f"({type(exc).__name__}: {exc}) — nothing is claimed")},
                  args.out)
            return EXIT_UNMEASURED
        try:
            try:
                view = outside_view.read(
                    graph, conn,
                    org_id=args.org_id, graph_id=args.graph_id,
                    # ⛔ `or` the documented defaults: the flags default to `None` so
                    # `unpin` can tell "the operator named nothing" from "the operator
                    # named a different population" (an explicit mismatch is REFUSED, not
                    # silently overridden). `pin`/`outside` resolve their own defaults.
                    # ⛔ THE LABEL DECIDES THE KEY PROPERTY (`cache_projection.KEY_PROPERTY`):
                    # `id` is the contract key for four of six labels and the WRONG one
                    # for `Event` (`eventId`) and `Source` (`url`). Defaulting to `id`
                    # here was the fabricated-measurement path — the graph read returned
                    # nothing and the record complement reported the whole population as
                    # outside, with `complete=True` and exit 0. `None` hands the decision
                    # to the module, which also REFUSES a non-contract property.
                    label=(args.label if args.label is not None else "Point"),
                    key_prop=args.key_prop,
                    # ⛔ `is None`, NEVER `or`: `--max-keys 0` was silently rewritten to
                    # the DEFAULT — 200,000, the WIDENING direction — which also made the
                    # module's own floor refusal ("a bound of zero cannot read any key",
                    # pinned by `test_a_useless_key_bound_is_refused_rather_than_read_as_an_empty_cache`)
                    # unreachable from the command line: the guard refuses zero, and the
                    # verb handed it the maximum instead. `--top 0` had the same shape.
                    topic_column=args.topic_column,
                    top=(args.top if args.top is not None
                         else outside_view.DEFAULT_TOP_TOPICS),
                    key_limit=(args.max_keys if args.max_keys is not None
                               else outside_view.DEFAULT_RESIDENT_KEY_LIMIT),
                )
            except (ValueError, resident_pin.PinConfigError) as exc:
                # A `--label` the record has no table for, or a `--topic-column` that is
                # not a real column of it: a FLAG mistake, so it is a usage error with the
                # flag named — not a traceback, and not UNMEASURED (which would tell a
                # scheduler the measurement failed rather than the command). `conn` is
                # closed by the `finally` below.
                parser.error(str(exc))
                return EXIT_USAGE  # unreachable; parser.error exits
        finally:
            with contextlib.suppress(Exception):
                conn.close()
        _emit({"verdict": "OK" if view.complete else "UNMEASURED",
               "graph": args.graph, "outside": view.as_dict()}, args.out)
        return EXIT_OK if view.complete else EXIT_UNMEASURED
    finally:
        for handle in (client, graph):
            closer = getattr(handle, "close", None)
            if callable(closer):
                with contextlib.suppress(Exception):
                    closer()


if __name__ == "__main__":
    raise SystemExit(main())
