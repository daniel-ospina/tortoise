"""The embedding-writer register's own REFUSALS: a bad declaration must not silently win.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), not a new suite. It replaces
`tests/test_embed_writer_register.py` (5,526 lines, 54 tests, 148.13 s measured
locally), which pinned the DECLARATION TABLE, the instrument's discovery map, the
alias spellings its AST/regex walk cannot see, and one positive control per shape.
Those are pins on a census: they red when the walk is refactored and they name no
customer-visible defect.

What is kept is the register's own CONTRACT, because each of these is a refusal in
product code (`tortoise/embed_writer_register.py`, imported by
`tests/test_11641_runtime_vector_label.py` and read by
`tools/strip_graph_entity_vectors.py`):

* a duplicated key must RAISE — a plain dict comprehension would silently keep the
  second declaration, so the stale one survives a rewrite;
* `bypass` must never be a declarable class — an accepted exemption and an observed
  bypass cannot share a spelling;
* an undeclared writer must be a REFUSAL, never a default — a `.get()` that answers
  makes "no silent bypass" a claim the code cannot keep;
* a declaration with no seam, no owning issue, a bare function name, or an EMPTY
  register must be refused.

⚠️ What is NOT re-derived here: the INSTRUMENT's discovery map, the alias spellings its
AST/regex walk cannot see, and one positive control per shape. Those are pins on a
census. What IS re-derived here, at one grain each, are the two halves of `stores`, the
field `tools/strip_graph_entity_vectors.py` reads as a DESTRUCTIVE strip's population (so
a writer dropped from one label's tuple is not a quiet hole):
`test_every_declared_label_names_a_store_and_no_stored_label_is_undeclared` (both
directions of every label tuple, plus the two shapes that defeat the alias rule — a
constant-carried declaration and an interpolated store) and
`test_a_no_live_vector_declaration_executes_no_store_clause` (the absence claim), with
`test_the_stores_derivation_reds_on_a_retargeted_and_on_a_second_store` driving both so
neither can be a rule that always passes. The residual — the shapes those arms cannot
reach — is enumerated in the first test's own docstring.
"""

from __future__ import annotations

import ast
import functools
import io
import re
import sys
import tokenize
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import dod_5090_probe as probe  # noqa: E402
from tortoise import embed_writer_register as register  # noqa: E402
from tortoise.embed_writer_register import (  # noqa: E402
    CLASSES,
    EXEMPT,
    NO_LIVE_VECTOR,
    RECOGNISED_PRODUCER,
    DuplicateWriterDeclaration,
    UnclassifiedWriterKey,
    UnknownWriterClass,
    WriterClass,
)


def _record(
    cls: str = EXEMPT,
    reason: str = "`tortoise.z::_w` reads one",
    owner: str = "#11085",
    stores: tuple[str, ...] | str = NO_LIVE_VECTOR,
) -> WriterClass:
    return WriterClass(cls, reason, owner, stores)


def test_a_duplicate_declaration_raises_instead_of_the_last_one_winning() -> None:
    """D4: a duplicated declaration must not silently win."""
    key = "tortoise.z::_w"
    with pytest.raises(DuplicateWriterDeclaration) as excinfo:
        register.load([(key, _record()), (key, _record(RECOGNISED_PRODUCER))])
    assert key in str(excinfo.value)
    # …and the freeze is what raises it: a plain dict comprehension would keep the SECOND entry.
    assert register.load([(key, _record())])[key].cls == EXEMPT


def test_a_bypass_class_is_never_declarable() -> None:
    """`bypass` is a DEFECT the instrument can name — never a class a writer can hold."""
    assert "bypass" not in CLASSES
    assert probe.CENSUS_BYPASS not in CLASSES, (
        "the instrument's `bypass` class must never become declarable — an accepted "
        "exemption and an observed bypass cannot share a spelling")
    for bad in ("bypass", probe.CENSUS_BYPASS, "", "exmpt"):
        with pytest.raises(UnknownWriterClass):
            register.load([("tortoise.z::_w", _record(bad))])
    live = sorted({entry.cls for entry in register.EMBED_WRITER_CLASSES.values()})
    assert live == sorted(CLASSES), live


def test_an_undeclared_writer_is_a_refusal_not_a_default() -> None:
    """No fallback. A writer nobody declared must raise."""
    missing = "tortoise.sdk::_a_writer_nobody_declared"
    assert not register.is_declared(missing)
    assert register.EMBED_WRITER_CLASSES.get(missing) is None, (
        "a `.get()` that answers is a default, and a default makes 'no silent bypass' "
        "a claim the code cannot keep")
    with pytest.raises(UnclassifiedWriterKey) as excinfo:
        register.classify(missing)
    assert missing in str(excinfo.value)
    # The refusal's REMEDY is the only instruction the next declaration's author reads,
    # so it must name the field that is now REQUIRED. `stores` (#11492) is defaultless: a
    # remedy of `WriterClass(cls, reason, "#N")` raises a bare TypeError at import instead
    # of this register's designed, NAMED refusal.
    assert "stores" in str(excinfo.value), (
        f"the refusal tells an author how to declare a writer; `stores` is required, so "
        f"a remedy that omits it cannot be followed: {str(excinfo.value)!r}")
    assert register.undeclared([missing, *register.EMBED_WRITER_CLASSES]) == (missing,)


def test_a_declaration_without_a_seam_an_owner_or_a_key_is_refused() -> None:
    """`{class, reason, owner_issue, stores}` — a class with no seam behind it is a claim."""
    with pytest.raises(ValueError):
        register.load([("tortoise.z::_w", _record(reason="   "))])
    with pytest.raises(ValueError):
        register.load([("tortoise.z::_w", _record(owner="11085"))])
    with pytest.raises(ValueError):
        register.load([("_w", _record())])  # a bare function name is not an identity
    with pytest.raises(ValueError):
        register.load([])


# --------------------------------------------------------------------------- #
# `stores` re-derived at HEAD — the arm `#14948` wave 2 deleted with the census.
# --------------------------------------------------------------------------- #

_ALIAS_LABEL = re.compile(r"(?:MERGE|CREATE|MATCH)\s*\(\s*(\w+)\s*:\s*(\w+)")
_STORE_CALL_ALIAS = re.compile(
    r"(?:set_embedding_clause|clear_then_set_prefix)\(\s*[\"'](\w+)[\"']")
_STORE_SET_ALIAS = re.compile(r"\b(\w+)\.embedding\s*=(?!\s*NULL)")
_STORE_MARKERS = ("vecf32(", "set_embedding_clause(", "clear_then_set_prefix(")

#: Rows where a store marker is RENDERED rather than executed, keyed by register key, with the
#: EXACT needles they excuse. ⛔ NEEDLE-scoped, never symbol-wide: a symbol-wide `continue` would
#: excuse every store added to that body later, which is the fail-open this arm exists to close.
_NO_STORE_EXEMPTIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "tortoise.vector_write::set_embedding_clause": (
        ("vecf32(",),
        "the clause BUILDER itself: its body renders the fragment another (declared) writer "
        "executes, so the marker is the string it builds, not a store of its own",
    ),
}

#: Writers whose store clause passes an alias their own body never BINDS to a label, with the
#: reason nothing static can attribute it. ⛔ PER-ALIAS on purpose: keyed by writer alone, one
#: reviewed entry would excuse every unattributed alias of that writer — including a second,
#: genuinely unserved store that arrives later.
_UNATTRIBUTED_STORE_ALIASES: dict[tuple[str, str], str] = {
    ("tortoise.hosted_backup::restore_graph", "n"): (
        "the restore's clause is `MATCH (n:{label} {__dump_id:r.id})` — the label is "
        "INTERPOLATED from `_VECTOR_RESTORE_LABELS`, so nothing static binds `n`. The label "
        "SET is carried by that constant (`_LABEL_CONSTANTS` has a row for it), and "
        "`_require_served_restore_labels` REFUSES a vector-bearing node outside it at the seam"
    ),
}

#: Writers whose label set is CARRIED BY A CONSTANT rather than by a literal binding, keyed by
#: register key -> `(module, constant)`. The declaration is compared with the constant's own label
#: set in BOTH directions.
#: TWO rows, and they are the shapes no alias rule can reach:
#:
#: * `_update_entity` stores caller props through `MATCH (n:<label>) … SET n += $p` — a MAP MERGE
#:   (`UNDECIDABLE_WRITE_SHAPES`), which is not a store clause at all, so no alias tie sees it;
#: * `restore_graph` stores through `MATCH (n:{label} …)` — an INTERPOLATED label, so no alias is
#:   ever bound to one and `_UNATTRIBUTED_STORE_ALIASES` is what keeps the alias arm quiet.
#:
#: The row is a PAIR, not a label list: the labels are re-derived from the constant at HEAD, so
#: editing the constant reds until the declaration follows, and editing the declaration reds
#: against the constant.
_LABEL_CONSTANTS: dict[str, tuple[str, str]] = {
    "tortoise.sdk::_update_entity": ("tortoise.projection", "_CANONICAL_ENTITY_ID_PROPS"),
    # …and the writer whose store alias is INTERPOLATED (`MATCH (n:{label} …)`): the label SET
    # is the constant, so the tuple is graded in both directions here rather than only by the
    # seam test that owns the bound (`tests/test_11641_runtime_vector_label.py`).
    "tortoise.hosted_backup::restore_graph": ("tortoise.hosted_backup", "_VECTOR_RESTORE_LABELS"),
}


def _module_paths(module: str) -> list[Path]:
    """Both spellings a module can live at — `pkg.py` and `pkg/__init__.py`.

    ⛔ BOTH, because the tree really does carry both for at least one package
    (`tortoise/projection.py` re-exports from `tortoise/projection/__init__.py`), and a
    resolver that stops at the first existing file reports a DECLARED writer as
    undefined — a false red on a correct declaration, which is the cry-wolf direction
    that gets a guard switched off.
    """
    base = REPO_ROOT / module.replace(".", "/")
    return [path for path in (base.with_suffix(".py"), base / "__init__.py") if path.is_file()]


@functools.cache
def _parsed(path: Path) -> tuple[list[str], ast.Module]:
    """`(lines, tree)` for a file, parsed ONCE.

    ⛔ Cached, and lines are sliced rather than fetched with `ast.get_source_segment`:
    that helper re-splits the WHOLE source on every call, which is quadratic on this
    tree's `tortoise/sdk.py` — measured at ~1.5 min for this file's five readings
    before the cache and the slicing (`#14948` wave 2 review, P1: a re-derivation that
    costs more than the suite it replaces is not a survivor).
    """
    source = path.read_text(encoding="utf-8")
    return source.splitlines(), ast.parse(source)


def _segment(lines: list[str], node: ast.AST) -> str:
    """The node's own source, sliced by LINE AND COLUMN, with its `#` comments removed.

    ⛔ COMMENTS OUT, and BOTH halves of that matter (`#15805` round-2 review, measured).
    A comment quoting `clear_then_set_prefix("z", …)` read as an unbound store clause (a
    FALSE RED), and a comment mentioning `:Batch` kept a stale declaration green (a FALSE
    PASS in the population the destructive strip reads). A test about what the code
    EXECUTES may not read prose — the same rule `_without_comments` enforces in the
    deleted census suite for the same reason.

    The slice is by column first (an AST node ends at its closing paren, so a trailing
    comment is outside it) and `tokenize` then blanks any comment INSIDE a multi-line
    statement, where the columns of the interior lines are not the node's. A fragment the
    tokenizer cannot read is returned with its comments INTACT rather than dropped: a
    silent fallback that hid a store would be the fail-open this file exists to refuse.
    """
    first, last = node.lineno - 1, node.end_lineno - 1
    segment = (
        lines[first][node.col_offset:node.end_col_offset]
        if first == last
        else "\n".join(
            [lines[first][node.col_offset:], *lines[first + 1:last],
             lines[last][:node.end_col_offset]]
        )
    )
    try:
        comments = [
            token
            for token in tokenize.generate_tokens(io.StringIO(segment).readline)
            if token.type == tokenize.COMMENT
        ]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return segment
    stripped = segment.splitlines()
    for token in comments:
        (row, start), (_, end) = token.start, token.end
        if row - 1 < len(stripped):
            stripped[row - 1] = stripped[row - 1][:start] + " " + stripped[row - 1][end:]
    return "\n".join(stripped)


def _symbol_statements(key: str) -> list[str]:
    """The statements `key` EXECUTES: its own def, docstrings excluded, plus constants it names.

    ⛔ Docstrings are dropped, not just `#` comments: `_drop_vector_props` and
    `search_knowledge` QUOTE `set_embedding_clause(` in their prose, and a scan that reads
    prose reports a store the code never runs.

    ⛔ Module-level constants are followed TRANSITIVELY (bounded), because a declaration's
    labels are often named one hop out: `hosted_backup::restore_graph` binds its label set
    through `_VECTOR_RESTORE_LABEL_SET`, which names `_VECTOR_RESTORE_LABELS` — stop at one
    hop and the five declared labels read as absent.
    """
    module, symbol = key.split("::")
    for path in _module_paths(module):
        lines, tree = _parsed(path)
        node = next(
            (
                n
                for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == symbol
            ),
            None,
        )
        if node is None:
            continue
        docstrings = {
            id(statement)
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            for statement in n.body[:1]
            if isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        }
        statements = [
            _segment(lines, child)
            for child in ast.walk(node)
            if id(child) not in docstrings
            and isinstance(child, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return, ast.AugAssign))
        ]
        constants = {}
        for constant in tree.body:
            targets = constant.targets if isinstance(constant, ast.Assign) else (
                [constant.target] if isinstance(constant, ast.AnnAssign) else [])
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = constant
        included: set[str] = set()
        frontier = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        for _hop in range(3):
            fresh = {name for name in constants if name in frontier} - included
            if not fresh:
                break
            for name in fresh:
                included.add(name)
                statements.append(_segment(lines, constants[name]))
                frontier |= {n.id for n in ast.walk(constants[name]) if isinstance(n, ast.Name)}
        return statements
    raise AssertionError(
        f"{key}: no `def {symbol}` in any of {[str(p) for p in _module_paths(module)]} — the "
        "declaration names neither its module nor a symbol the tree defines")


def _labels_named(statements: list[str], declared) -> list[str]:
    """The DECLARED labels this code still names as a node label (`:Label`, `"Label"`)."""
    return [
        label
        for label in declared
        if not any(re.search(rf"[:'\"]{re.escape(label)}\b", statement) for statement in statements)
    ]


def _store_target_undeclared(statements: list[str], declared, *, key: str = "") -> list[str]:
    """Labels a store clause TARGETS that the declaration does not name, and aliases it never binds.

    Three things are reported, and they are three faces of "the declaration may be too small":

    * a store through alias A where the body binds A to a label the declaration omits;
    * a store through alias A that the body binds to NO label at all — the case the deleted
      suite recorded as measured ("an alias it names is bound to no label at all"). The second
      loop reports it, because an `aliases & bound` intersection silently drops it.
      `_UNATTRIBUTED_STORE_ALIASES` is the only escape and it is PER-ALIAS, so a second
      unattributed store in the same writer still reds.

    ⛔ THE TIE IS READ ACROSS THE WHOLE BODY, not within one statement. A writer may bind a
    label in one query and store through that alias in the next, and that shape is a real
    under-declaration route: measured (`#15805` round-4 review) with
    `MATCH (b:Batch …) RETURN b` in one call and `set_embedding_clause("b", …)` in another,
    BOTH directions were green. ⛔ Two earlier revisions of THIS docstring justified the
    narrower scope with statements about this tree that were measured FALSE: that
    `_rebuild_all_replay`'s pre-wipe labels make a body-wide tie false-red (they do not — its
    only store alias is `n`, bound to `Point`), and that `restore_graph` binds `:Document`
    (it does not — `:Document` appears only in its docstring and a comment, both stripped).

    ⛔ AND A MAP MERGE IS NOT A STORE CLAUSE. `SET <alias> += $map` is how
    `_rebuild_all_replay` carries its pre-wipe SNAPSHOT on `:Batch`/`:Session` with no vector,
    so counting it as a store false-reds that correct declaration; whether the merged map
    carries a vector is DATA FLOW (`UNDECIDABLE_WRITE_SHAPES`). The one writer that stores a
    vector through a map merge (`_update_entity`, `SET n += $p`) is therefore carried by a
    `_LABEL_CONSTANTS` row rather than by this rule.
    """
    problems: list[str] = []
    bound_anywhere: dict[str, set[str]] = {}
    store_aliases: set[str] = set()
    for statement in statements:
        for alias, label in _ALIAS_LABEL.findall(statement):
            bound_anywhere.setdefault(alias, set()).add(label)
        store_aliases |= set(_STORE_CALL_ALIAS.findall(statement)) | set(
            _STORE_SET_ALIAS.findall(statement))
    for alias in sorted(store_aliases & set(bound_anywhere)):
        extra = sorted(bound_anywhere[alias] - set(declared))
        if extra:
            problems.append(
                f"a store through `{alias}` targets {extra}, which the declaration "
                f"{tuple(declared)} does not name")
    for alias in sorted(store_aliases - set(bound_anywhere)):
        if (key, alias) in _UNATTRIBUTED_STORE_ALIASES:
            continue
        problems.append(
            f"a store clause passes `{alias}`, which this body never binds to a label — the "
            "label cannot be attributed, so the declaration is trusted for what it OMITS. Bind "
            "the alias, carry the labels in a `_LABEL_CONSTANTS` row, or — only where the alias "
            "is legitimately bound in a caller — add a per-alias `_UNATTRIBUTED_STORE_ALIASES` "
            "entry with the reason")
    return problems


def _store_clause_hits(statements: list[str]) -> list[str]:
    """The store-clause markers a body EXECUTES — the scan the absence arm is built on.

    ⛔ FACTORED OUT SO IT CAN BE DRIVEN (`#15805` round-6 review): while this scan lived
    inline in the test, setting `remaining = []` left the whole file green, and the deleted
    census suite had already measured the same inertness for its own marker tuple
    (`STORE_CLAUSE_MARKERS = ()` → 26 passed). An absence claim whose scanner can be
    neutered is a guard that protects nothing.
    """
    body = "\n".join(statements)
    hits = [marker for marker in _STORE_MARKERS if marker in body]
    if _STORE_SET_ALIAS.search(body):
        hits.append(_STORE_SET_ALIAS.pattern)
    return hits


def _no_store_excuses(
    statements: list[str], excused: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """`(offenders, stale)` for a `no-live-vector` body — the ABSENCE arm's whole derivation.

    ⛔ FACTORED OUT SO IT CAN BE DRIVEN (`#15805` round-7 review). Round 6 drove the SCAN
    (`_store_clause_hits`) but not the step that turns hits into offenders: with
    `remaining = []` in the arm, all 25 prescribed tests still passed, so the one line that
    produces a finding was still neuterable. A guard whose last step can be disabled is a
    guard that protects nothing.
    """
    hits = _store_clause_hits(statements)
    stale = [needle for needle in excused if needle not in hits]
    return [hit for hit in hits if hit not in excused], stale


def _constant_labels(module: str, name: str) -> frozenset[str]:
    """The label set a module-level label constant still names at HEAD.

    Reads a `tuple[tuple[str, str], ...]` identity map: the FIRST element of each pair is the
    graph label, the second its primary-key property. ⛔ Derived, never restated — a copy of the
    five names here would be the second hand-maintained list this whole arm exists to avoid.
    """
    for path in _module_paths(module):
        lines, tree = _parsed(path)
        for constant in tree.body:
            targets = constant.targets if isinstance(constant, ast.Assign) else (
                [constant.target] if isinstance(constant, ast.AnnAssign) else [])
            if not any(isinstance(t, ast.Name) and t.id == name for t in targets):
                continue
            found = frozenset(
                re.findall(r"\(\s*[\"']([A-Za-z_]\w*)[\"']\s*,", _segment(lines, constant)))
            assert found, (
                f"{module}::{name} no longer reads as a `(\"<Label>\", \"<id prop>\")` table, "
                "so the declaration it carries is no longer re-derivable from it")
            return found
    raise AssertionError(
        f"{module}::{name} is named by `_LABEL_CONSTANTS` but that module no longer defines it "
        "at module level — the row would be excusing a declaration it cannot read")


def _declaration_matches_constant(declared, constant_labels) -> bool:
    """Both directions in one comparison: no declared label the constant lacks, none the reverse."""
    return set(declared) == set(constant_labels)


def test_every_declared_label_names_a_store_and_no_stored_label_is_undeclared() -> None:
    """Both directions of a `stores` tuple, re-derived against the writer's own body.

    ⛔ WHY THIS EXISTS (`#14948` wave 2 review, P1). The register's `stores` field is what
    `#5090` DoD row 2 is scored on, and it is the ONLY writer population
    `tools/strip_graph_entity_vectors.py` reads that is not a hand-maintained list — the
    gate that decides a DESTRUCTIVE strip. Deleting the census suite removed the only
    thing that re-derived it, which leaves an UNDER-declaration (a writer dropped from one
    label's tuple) silently opening that gate. The declarations were unchanged by the
    deletion; the witness was.

    The two directions are one test because they are one invariant read from two sides:

    * every DECLARED label is still named by the code that stores it — a writer
      re-targeted to another label cannot leave a stale declaration behind;
    * no label a store clause TARGETS is missing from the declaration — the direction a
      hand-written evidence table cannot close, and the one `#11530` measured: a second
      store on an unserved `Batch` kept every test green. Both the one-statement and the
      two-statement (`bind here, store there`) forms are graded — the tie is read across
      the whole body, and the driven test below holds a two-query pair red.

    Two shapes are unreachable by that rule, and each has ONE narrow, liveness-checked
    escape rather than a blanket exemption:

    * a store whose alias the body never BINDS — `restore_graph`'s `MATCH (n:{label} …)`,
      whose label is interpolated. `_UNATTRIBUTED_STORE_ALIASES` carries one row, keyed
      PER ALIAS, and the test drives it: delete the row and the same writer reds.
    * a store that never ties a label to it at all — `_update_entity`'s
      `MATCH (n:<label>) … SET n += $p` map merge (`UNDECIDABLE_WRITE_SHAPES`) — and the
      interpolated one, `MATCH (n:{label} …)`. `_LABEL_CONSTANTS` carries a row for each,
      naming the constant that enumerates the labels, and the declaration is compared with
      THAT constant's own label set in both directions. Measured: dropping `Subject` from
      `_update_entity` redded nothing before that row existed, while
      `strip._writers_for("Subject")` silently lost `_update_entity`.

    ⚠️ The residual, stated at its true size: this reads the writer's own body (plus a
    bounded constant hop, and a `_LABEL_CONSTANTS` row where the shape defeats that), so
    it cannot see
    (a) a label rendered by interpolation outside the escape;
    (b) a store written as a MAP MERGE (`SET n += $p`) — a map merge is not a store clause
        at all, so a store through it is INVISIBLE whether or not the alias is bound
        (measured: `SET b += $p` on a bound, undeclared `:Batch` is green). The blindness is
        in DETECTION, not in attribution; `_update_entity` is the one live case and is
        carried by a `_LABEL_CONSTANTS` row. ⛔ A plain "bind the label here, store through
        the alias there" pair IS graded now: the tie is read across the whole body, not
        within one statement;
    (c) a store written through a helper the alias patterns do not name;
    (d) a statement the writer executes from a caller (`sdk::_event_raw_write_door`,
        bounded at its own seam instead, `#11641`);
    (e) the READ half of direction 1: `_labels_named` asks whether a declared label is
        still NAMED by the body, so a writer that stopped STORING on a label but still
        `MATCH`es it keeps a stale declaration green — the over-block direction (the strip
        gate then refuses a strip that is safe), not a data-loss one, and not covered here.
    Those are the register's own stated residual, one level in; this arm narrows them and
    does not close them.
    """
    labelled = {
        key: entry
        for key, entry in register.EMBED_WRITER_CLASSES.items()
        if not isinstance(entry.stores, str)
    }
    assert labelled, (
        "no declaration names a label at all — row 2 would resolve nothing, and this test "
        "would assert nothing either")
    for key, entry in sorted(labelled.items()):
        statements = _symbol_statements(key)
        undeclared = _store_target_undeclared(statements, entry.stores, key=key)
        assert not undeclared, (
            f"{key} declares stores={entry.stores} but " + "; ".join(undeclared)
            + ". Row 2 (and the strip gate's population) read this tuple, so a store on a "
            "label it omits is a vector nothing accounts for — declare the label")
        missing = _labels_named(statements, entry.stores)
        assert not missing, (
            f"{key} declares stores={entry.stores} but its body no longer names "
            f"{missing} as a node label — the store moved or the declaration is stale, and "
            "either way the strip gate would refuse a label this writer still writes")
    # …and the two shapes no alias rule can reach: the constant-carried declaration (checked
    # against the constant's OWN label set, both directions) and the escape table's liveness.
    assert set(_LABEL_CONSTANTS) <= set(labelled), (
        "a `_LABEL_CONSTANTS` row names a writer that no longer declares labels, so the row "
        f"carries nothing: {sorted(set(_LABEL_CONSTANTS) - set(labelled))}")
    for key, (module, constant) in sorted(_LABEL_CONSTANTS.items()):
        labels = _constant_labels(module, constant)
        assert _declaration_matches_constant(labelled[key].stores, labels), (
            f"{key} declares stores={labelled[key].stores} while {module}::{constant} names "
            f"{sorted(labels)} — this writer's label set is carried by that constant (a map "
            "merge, or a label interpolated into the statement), so the constant is the only "
            "place it is written down, and a declaration that disagrees with it is either an "
            "UNDER-declaration (the strip gate loses a writer) or a stale label (the gate "
            "refuses a label nobody writes)")
    assert set(_UNATTRIBUTED_STORE_ALIASES) <= {
        (key, alias)
        for key, entry in labelled.items()
        for alias in set(
            _STORE_CALL_ALIAS.findall("\n".join(_symbol_statements(key)))
        ) | set(_STORE_SET_ALIAS.findall("\n".join(_symbol_statements(key))))
    }, (
        "a `_UNATTRIBUTED_STORE_ALIASES` row names a writer/alias pair that no longer carries "
        "a store clause, so the escape is stale and would silently excuse a future alias")

    # the alias-level escape must still be REQUIRED, not merely present: without its row the
    # same writer reds, which is what makes the row an escape rather than a blanket.
    restore = "tortoise.hosted_backup::restore_graph"
    without_escape = _store_target_undeclared(
        _symbol_statements(restore),
        labelled[restore].stores,
        key=restore,
    )
    _UNATTRIBUTED_STORE_ALIASES.pop((restore, "n"))
    try:
        assert _store_target_undeclared(
            _symbol_statements(restore), labelled[restore].stores, key=restore
        ), (
            "`restore_graph`'s interpolated store alias must RED without its per-alias "
            "escape — otherwise the escape table is decorative and the rule is inert")
    finally:
        _UNATTRIBUTED_STORE_ALIASES[(restore, "n")] = (
            "the restore's clause is `MATCH (n:{label} {__dump_id:r.id})` — the label is "
            "INTERPOLATED from `_VECTOR_RESTORE_LABELS`, so nothing static binds `n`. The "
            "declaration is carried by that constant instead (`_LABEL_CONSTANTS`), and "
            "`_require_served_restore_labels` REFUSES a vector-bearing node outside it at the seam")
    assert without_escape == [], "premise: the live declaration is clean WITH the escape"


def test_a_no_live_vector_declaration_executes_no_store_clause() -> None:
    """`no-live-vector` is a claim about ABSENCE, so it is graded on the body, not on trust.

    A false `no-live-vector` removes the writer from the map row 2 audits: the verdict
    still prints `stored-without-a-query-path: none` while a live store exists. That is
    the shape `#11492` round 1 measured twice wrong, and the reason the deleted suite
    grew this arm.

    ⚠️ It proves the symbol's own body (plus one bounded constant hop) executes no store
    clause. It does NOT prove the writer stores nothing — a door that EXECUTES A
    CALLER-SUPPLIED statement (`sdk::_event_raw_write_door`) is outside a body-shaped pin
    altogether, and is bounded at its own seam instead (`#11641`).
    """
    no_vector = sorted(
        key for key, entry in register.EMBED_WRITER_CLASSES.items()
        if entry.stores == NO_LIVE_VECTOR
    )
    assert no_vector, (
        "no declaration is `no-live-vector` — this arm would assert nothing at all")
    assert set(_NO_STORE_EXEMPTIONS) <= set(no_vector), (
        "an exemption names a writer that is no longer `no-live-vector`, so it excuses "
        f"nothing: {sorted(set(_NO_STORE_EXEMPTIONS) - set(no_vector))}")
    offenders: dict[str, list[str]] = {}
    stale: dict[str, list[str]] = {}
    for key in no_vector:
        excused, _reason = _NO_STORE_EXEMPTIONS.get(key, ((), ""))
        remaining, gone = _no_store_excuses(_symbol_statements(key), excused)
        if gone:
            stale[key] = gone
        if remaining:
            offenders[key] = remaining
    assert not stale, (
        f"these exemptions excuse a needle their writer no longer holds, so the row covers "
        f"nothing and a clause that moved went unnoticed: {stale}")
    assert not offenders, (
        "these writers declare `no-live-vector` while their own body executes a store "
        f"clause {offenders} — row 2 removes such a writer from the map it audits, so a "
        "real store would still print `stored-without-a-query-path: none`. Declare the "
        "label, or name that exact needle in `_NO_STORE_EXEMPTIONS` with the reason it is "
        "RENDERED rather than executed")


def test_the_stores_derivation_reds_on_a_retargeted_and_on_a_second_store() -> None:
    """The arms above are DRIVEN here, so none can be a rule that always passes.

    Every shape is a `#11492`/`#11496` measurement rather than an invented input: the second
    store is the `MERGE (b:Batch …) SET b.embedding = vecf32(…)` that once kept
    `tests/test_dod_5090_probe.py` and the register suite byte-identically green; the re-target
    is a declaration that still names a label the code stopped storing; the map-merge case is
    the `#15805` review's own mutation (`Subject` dropped from `_update_entity`, which redded
    NOTHING until the constant arm was added); and the unattributed alias is the deleted
    suite's measured `clear_then_set_prefix("z", …)`.
    """
    key = "tortoise.sdk::_write_capture_turns"
    declared = register.EMBED_WRITER_CLASSES[key].stores
    statements = _symbol_statements(key)
    assert _store_target_undeclared(statements, declared, key=key) == [], (
        "premise: the live declaration is clean, so the reds below are the mutation's")
    assert _labels_named(statements, declared) == [], "premise: the live label is still named"

    second_store = 'MERGE (b:Batch {id: t.id}) SET b.embedding = vecf32(t.emb)'
    assert _store_target_undeclared([second_store], declared), (
        "a SECOND store on a label the declaration omits must red — this is the false "
        "PASS #11530 measured, and an arm that misses it grades nothing")
    assert _store_target_undeclared([second_store.replace("Batch", "Point")], declared) == [], (
        "…and the same statement on the DECLARED label must stay green, so the arm above "
        "is not a rule that reds on every store")

    assert _labels_named(statements, ("Batch",)) == ["Batch"], (
        "a declaration naming a label the writer no longer stores must red")

    # ---- the ABSENCE arm's scanner, driven: a neutered scan must red something.
    real_store = [
        'g.query("MATCH (e:Event {eventId:$eid}) ", '
        'set_embedding_clause("e", "v"))'
    ]
    assert _store_clause_hits(real_store), (
        "the store-clause scan must SEE a real clause, or the `no-live-vector` arm is inert: "
        "an over-declared writer then leaves the map row 2 audits with every test green "
        "(measured in the deleted census suite, and again here at `#15805` round 6)")
    assert not _store_clause_hits(
        ['g.query("MATCH (e:Event {eventId:$eid}) SET e.embedding = NULL")']), (
        "…and a WIPE is not a store: `SET e.embedding = NULL` REMOVES the property, so a "
        "writer whose only vector statement clears it is correctly `no-live-vector`")
    # …and the ASSIGNMENT-shaped store has a positive control too: a `no-live-vector` body
    # that writes the property with no clause builder and no marker text must still be
    # caught, or `_STORE_SET_ALIAS`'s branch can be deleted with every test green.
    assigned = ['g.query("MATCH (e:Event {eventId:$eid}) SET e.embedding = $v")']
    assert _store_clause_hits(assigned), (
        "an assignment-shaped store (`SET e.embedding = $v`) must be seen — no live "
        "`no-live-vector` writer depends on that branch today, which is exactly why nothing "
        "else in this tree would notice it being removed")
    offenders, stale = _no_store_excuses(assigned, ())
    assert offenders and not stale, (
        "the ABSENCE arm's derivation must turn a store hit into a finding: with "
        "`remaining = []` this stayed green and the whole file passed (round-7 review)")
    assert _no_store_excuses(assigned, (_STORE_SET_ALIAS.pattern,)) == ([], []), (
        "…and a needle-scoped exclusion still clears exactly what it names")
    offenders, stale = _no_store_excuses(assigned, ("vecf32(",))
    assert stale == ["vecf32("], (
        "…while a needle that no longer matches is reported STALE, not silently dropped")
    assert offenders, (
        "…and the hit that stale needle failed to excuse is STILL a finding — an exemption "
        "covers the needles it names and nothing else")

    # ---- an alias a store clause passes and the body never binds to a label.
    unbound = 'MATCH (t:Point {id: x}) SET t.embedding = vecf32(y)\nclear_then_set_prefix("z", "v")'
    assert _store_target_undeclared([unbound], declared), (
        "a store through an alias the body never binds (here `z`) must red: the label cannot "
        "be attributed, so the declaration is trusted for what it OMITS — the shape the "
        "deleted suite measured and an `aliases & bound` intersection silently drops")

    # ---- a label bound in ONE statement and stored through in ANOTHER (`#15805` round-4).
    cross_statement = [
        'MATCH (b:Batch {id: x}) RETURN b.id',
        'MATCH (t:Point {id: y}) SET t.embedding = vecf32(y)',
        'set_embedding_clause("b", "v")',
    ]
    assert _store_target_undeclared(cross_statement, declared), (
        "a TWO-QUERY bind-then-store pair must red: measured in round 4 as green in BOTH "
        "directions under a one-statement tie, with `:Batch` stored and undeclared — the "
        "under-declaration route into the destructive strip's population")
    assert not _store_target_undeclared(
        [line.replace("Batch", "Point") for line in cross_statement], declared), (
        "…and the same pair on the DECLARED label must stay green")

    # ---- the MAP-MERGE shape, where no statement ties a label to the store at all.
    constant = _constant_labels(*_LABEL_CONSTANTS["tortoise.sdk::_update_entity"])
    map_merge = "tortoise.sdk::_update_entity"
    assert _declaration_matches_constant(
        register.EMBED_WRITER_CLASSES[map_merge].stores, constant), (
        "premise: the live map-merge declaration agrees with the constant it is carried by")
    assert not _declaration_matches_constant(
        tuple(label for label in register.EMBED_WRITER_CLASSES[map_merge].stores
              if label != "Subject"), constant), (
        "dropping ONE label from a map-merge declaration must red. Measured on the `#15805` "
        "review's own mutation: before the constant arm existed it redded nothing, while "
        "`strip._writers_for(\"Subject\")` silently lost `_update_entity` — the destructive "
        "strip proceeding without the writer that still writes `:Subject`")
