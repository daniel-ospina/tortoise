"""Repo-wide guard against the #9127 class: a fixture timestamp with a shelf life.

The defect has recurred seven times across two modules, always the same shape:
a test fixture writes a literal ISO date, that date feeds a freshness bound (a
manifest capture age, a reading's staleness window, a weekly sweep's basis
label), and the required check goes red on a calendar date with no code change.
One correction at a time never retired the class, so this guard refuses the
shape statically:

1. A freshness-bound keyword (``measured_at``, ``graph_storage_measured_at``,
   …) may not be handed a literal ISO instant — derive it from the clock through
   ``tests/_freshness.py``.
2. A test that asserts the manifest freshness gate
   (``ci_timing.integrity_problems``) may not render the durations map at a
   literal ISO stamp.
3. A test that renders the COMMITTED durations map (``config/ci-surfaces.yml``)
   may not use a literal ISO stamp or a ``sample_label`` carrying a literal
   calendar date — a fixed date collides with the map's real basis once a sweep
   reaches it (#11602).

Literal dates used as pure parse inputs on a SYNTHETIC manifest stay allowed:
they cannot expire because nothing ages them and the committed map never
collides with them. The guard states that boundary explicitly instead of
blanket-banning every date literal in the test tree.
"""
from __future__ import annotations

import ast
import re
import sys
import warnings
from pathlib import Path

TESTS_ROOT = Path(__file__).resolve().parent
ISO_INSTANT_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
#: Cheap textual prefilter: only a file that names a freshness field/call AND
#: carries an ISO instant can violate. It must NOT require a quote right after
#: `=`/`:` — that missed the alias, f-string and default-parameter shapes
#: (#9127 review P2-1); the AST decides, the prefilter only avoids parsing
#: unrelated files.
_FRESHNESS_KEYWORD_RE = re.compile(
    r"\b(?:measured_at|graph_storage_measured_at|gauge_measured_at|"
    r"last_served_at|last_read_at)\b"
)
#: Call-shaped, so a comment or docstring mention of the function is skipped.
#: Matches both attribute calls (`ci_timing.render_refreshed_manifest(`) and
#: bare imported calls (`render_refreshed_manifest(`) (#9127 review P3-2).
_RENDER_CALL_RE = re.compile(
    r"(?<![\w])(?:render_refreshed_manifest|refresh_durations)\s*\("
)
#: Calls that hand `measured_at` over POSITIONALLY (index is 0-based).
_POSITIONAL_CALL_RE = re.compile(r"(?:_failed_reading|MeterReading)\s*\(")
#: The positional slot each of those carries `measured_at` in.
POSITIONAL_MEASURED_AT_INDEX = {
    "MeterReading": 1,       # (used, measured_at, estimated, …)
    "_failed_reading": 3,    # (graph_name, samples, repeats, measured_at, error)
}
#: Fields a freshness bound reads. A literal here ages out of the bound.
FRESHNESS_KEYWORDS = frozenset({
    "measured_at",
    "graph_storage_measured_at",
    "gauge_measured_at",
    "last_served_at",
    "last_read_at",
})

#: Calls that write the durations map (3rd positional arg is the stamp).
MANIFEST_RENDER_CALLS = frozenset({"render_refreshed_manifest", "refresh_durations"})


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _literal_str(node: ast.expr | None) -> str | None:
    """The text of a string literal, folding an f-string's literal parts.

    `f"2026-12-17T00:00:00Z"` carries the same expiry as a plain literal. An
    interpolated component may be a 2-digit month/day or a 4-digit year, so
    each `FormattedValue` is expanded at both widths and the candidate that
    preserves a date/instant shape is returned: both
    `f"2026-{month}-17T00:00:00Z"` and `f"{year}-12-17T00:00:00Z"` are
    flagged (#9127 review P2-1). A literal string inside a FormattedValue is
    folded directly.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        texts = [""]
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                texts = [text + part.value for text in texts]
            elif isinstance(part, ast.FormattedValue):
                inner = part.value
                if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                    texts = [text + inner.value for text in texts]
                elif len(texts) * 2 > 32:
                    texts = [text + "0000" for text in texts]
                else:
                    texts = [
                        text + width
                        for text in texts
                        for width in ("00", "0000")
                    ]
        for pattern in (ISO_INSTANT_RE, ISO_DATE_RE):
            for text in texts:
                if pattern.search(text):
                    return text
        return texts[0] if texts else None
    return None


def _bind_target(
    target: ast.expr,
    value: ast.expr | None,
    lineno: int,
    out: list[tuple[int, str, ast.expr | None]],
) -> None:
    """Record `(lineno, name, value)` for a binding target (including unpacking)."""
    if isinstance(target, ast.Name):
        out.append((lineno, target.id, value))
    elif isinstance(target, (ast.Tuple, ast.List)):
        if (isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)):
            for sub_target, sub_value in zip(target.elts, value.elts, strict=True):
                _bind_target(sub_target, sub_value, lineno, out)
        else:
            for sub_target in target.elts:
                _bind_target(sub_target, None, lineno, out)
    elif isinstance(target, ast.Starred):
        _bind_target(target.value, None, lineno, out)


def _collect_bindings(stmts: list[ast.stmt]) -> list[tuple[int, str, ast.expr | None]]:
    """Every name binding in a scope as `(lineno, name, value_or_None)`.

    Keeps the line so a call site resolves only the bindings that REACH it:
    last-write-wins over the whole body missed a literal reassigned away AFTER
    the call and flagged a derived call later rebound to a literal
    (#9127 review P2-2). Unpacking, loop/with targets and imports bind their
    names to unknown (`None`), so a module constant cannot leak through a
    shadowing parameter or loop variable.
    """
    bindings: list[tuple[int, str, ast.expr | None]] = []

    def walk(body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    _bind_target(target, stmt.value, stmt.lineno, bindings)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    _bind_target(stmt.target, stmt.value, stmt.lineno, bindings)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _bind_target(stmt.target, None, stmt.lineno, bindings)
                walk(stmt.body)
                walk(stmt.orelse)
                continue
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        _bind_target(item.optional_vars, None, stmt.lineno, bindings)
                walk(stmt.body)
                continue
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bindings.append((stmt.lineno, stmt.name, None))
                continue
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bindings.append((
                        stmt.lineno,
                        alias.asname or alias.name.split(".")[0],
                        None,
                    ))
                continue
            elif isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    bindings.append((stmt.lineno, alias.asname or alias.name, None))
                continue
            for attr in ("body", "orelse", "finalbody"):
                child = getattr(stmt, attr, None)
                if isinstance(child, list):
                    walk(child)
            for handler in getattr(stmt, "handlers", None) or []:
                if handler.name:
                    bindings.append((handler.lineno, handler.name, None))
                walk(handler.body)

    walk(stmts)
    return bindings


def _text_from_value(
    value: ast.expr | None,
    scopes: tuple[list[tuple[int, str, ast.expr | None]], ...],
    lineno: int,
    depth: int = 0,
) -> str | None:
    """Resolve `value` to a literal string, following reaching name bindings."""
    if value is None or depth > 8:
        return None
    text = _literal_str(value)
    if text is not None:
        return text
    if not isinstance(value, ast.Name):
        return None
    return _lookup_name(value.id, scopes, lineno, depth + 1)


def _lookup_name(
    name: str,
    scopes: tuple[list[tuple[int, str, ast.expr | None]], ...],
    lineno: int,
    depth: int,
) -> str | None:
    """Resolve `name` at `lineno`; fail-closed when any reaching binding is a literal."""
    if depth > 8:
        return None
    for index, scope in enumerate(scopes):
        named = [(ln, value) for ln, n, value in scope if n == name]
        if not named:
            continue
        is_module = index == len(scopes) - 1
        # A module binding is in effect for every test call regardless of the
        # line it sits on (the module executes before pytest runs any test); a
        # function-local binding must precede the use.
        reaching = named if is_module else [(ln, v) for ln, v in named if ln <= lineno]
        if not reaching:
            # Bound only later in this function: the name is local for the whole
            # body, so an OUTER binding is not the value that reaches the use.
            return None
        # Fail-closed: if ANY reaching binding resolves to a literal ISO
        # instant, report it — a branch or earlier assignment may reach it.
        for ln, value in reversed(reaching):
            text = _text_from_value(value, scopes, ln, depth + 1)
            if text is not None and ISO_INSTANT_RE.search(text):
                return text
        return _text_from_value(reaching[-1][1], scopes, reaching[-1][0], depth + 1)
    return None


def _resolved_text(
    node: ast.expr | None,
    scopes: tuple[list[tuple[int, str, ast.expr | None]], ...],
    lineno: int,
) -> str | None:
    """The literal text `node` resolves to at `lineno`."""
    return _text_from_value(node, scopes, lineno)


def _scoped_nodes(tree: ast.Module):
    """Yield `(node, scopes)` with lexical name bindings applied.

    `scopes` is `(bindings, ...)` innermost-first; the last element is the
    module scope. Function/class decorators and bases are walked (the earlier
    version dropped them — #9127 review P3-1), class bodies get their own
    bindings, and a function's defaults are yielded with the ENCLOSING scope
    because that is where Python evaluates them.
    """
    module_bindings = _collect_bindings(tree.body)

    def walk(node: ast.AST, scopes: tuple[list[tuple[int, str, ast.expr | None]], ...]):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node, scopes
            for decorator in node.decorator_list:
                yield from walk(decorator, scopes)
            for default in node.args.defaults:
                yield from walk(default, scopes)
            for default in node.args.kw_defaults:
                if default is not None:
                    yield from walk(default, scopes)
            params = [
                *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                *[p for p in (node.args.vararg, node.args.kwarg) if p is not None],
            ]
            param_bindings = [(0, param.arg, None) for param in params]
            inner = (param_bindings + _collect_bindings(node.body), *scopes)
            for stmt in node.body:
                yield from walk(stmt, inner)
            return
        if isinstance(node, ast.ClassDef):
            yield node, scopes
            for decorator in node.decorator_list:
                yield from walk(decorator, scopes)
            for base in node.bases:
                yield from walk(base, scopes)
            for kw in node.keywords:
                yield from walk(kw.value, scopes)
            inner = (_collect_bindings(node.body), *scopes)
            for stmt in node.body:
                yield from walk(stmt, inner)
            return
        if isinstance(node, ast.Lambda):
            yield node, scopes
            for default in node.args.defaults:
                yield from walk(default, scopes)
            for default in node.args.kw_defaults:
                if default is not None:
                    yield from walk(default, scopes)
            yield from walk(node.body, scopes)
            return
        yield node, scopes
        for child in ast.iter_child_nodes(node):
            yield from walk(child, scopes)

    for stmt in tree.body:
        yield from walk(stmt, (module_bindings,))


def _collect_module_calls(stmts: list[ast.stmt]) -> list[ast.Call]:
    """Calls in module-level code, excluding function/class bodies."""
    calls: list[ast.Call] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for attr in ("body", "orelse", "finalbody"):
            child = getattr(stmt, attr, None)
            if isinstance(child, list):
                calls.extend(_collect_module_calls(child))
        for handler in getattr(stmt, "handlers", None) or []:
            calls.extend(_collect_module_calls(handler.body))
        for field, value in ast.iter_fields(stmt):
            if field in ("body", "orelse", "finalbody", "handlers"):
                continue
            for item in (value if isinstance(value, list) else [value]):
                if isinstance(item, ast.AST):
                    calls.extend(c for c in ast.walk(item) if isinstance(c, ast.Call))
    return calls


def _stamp_argument(call: ast.Call) -> ast.expr | None:
    """The captured-at argument of a manifest render/refresh call."""
    if len(call.args) >= 3:
        return call.args[2]
    for kw in call.keywords:
        if kw.arg in {"captured_at", "stamp"}:
            return kw.value
    return None


def violations_in_source(source: str, *, filename: str = "<source>") -> list[str]:
    """Every #9127-shaped literal in `source`, each with its reason and fix."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    found: list[str] = []
    module_bindings = _collect_bindings(tree.body)

    # Rule 1 — a freshness-bound field handed a literal ISO instant: keyword,
    # dict-key, known positional slot, or a freshness-named default parameter.
    # Every value is RESOLVED through the bindings that reach the use site (and
    # f-strings), so an alias, an unpack or a default cannot hide it
    # (#9127 review P2-1/P2-2).
    for node, scopes in _scoped_nodes(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg not in FRESHNESS_KEYWORDS:
                    continue
                value = _resolved_text(kw.value, scopes, node.lineno)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: `{kw.arg}={value!r}` is a literal "
                        "ISO instant in a freshness-bound field — a calendar bomb that "
                        "expires the fixture with no code change (#9127). Derive it "
                        "from the clock via `tests/_freshness.py`.")
            index = POSITIONAL_MEASURED_AT_INDEX.get(_call_name(node.func) or "")
            if index is not None and len(node.args) > index:
                value = _resolved_text(node.args[index], scopes, node.lineno)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: `{_call_name(node.func)}` "
                        f"positional arg {index} is a literal ISO instant "
                        f"({value!r}) in a freshness-bound field — a calendar bomb "
                        "that expires the fixture with no code change (#9127). "
                        "Derive it from the clock via `tests/_freshness.py`.")
        elif isinstance(node, ast.Dict):
            for key, value_node in zip(node.keys, node.values, strict=True):
                if not isinstance(key, ast.Constant):
                    continue
                if key.value not in FRESHNESS_KEYWORDS:
                    continue
                value = _resolved_text(value_node, scopes, node.lineno)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: dict key `{key.value}` is a "
                        f"literal ISO instant ({value!r}) in a freshness-bound "
                        "field — a calendar bomb that expires the fixture with no "
                        "code change (#9127). Derive it from the clock via "
                        "`tests/_freshness.py`.")
        elif isinstance(node, ast.ClassDef):
            # A freshness-named class attribute default is the same fixture
            # default on a shared class (#9127 review P3).
            class_bindings = _collect_bindings(node.body)
            class_scopes = (class_bindings, *scopes)
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    targets, value_node = stmt.targets, stmt.value
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    targets, value_node = [stmt.target], stmt.value
                else:
                    continue
                for target in targets:
                    if not (
                        isinstance(target, ast.Name)
                        and target.id in FRESHNESS_KEYWORDS
                    ):
                        continue
                    value = _resolved_text(value_node, class_scopes, stmt.lineno)
                    if value and ISO_INSTANT_RE.search(value):
                        found.append(
                            f"{filename}:{stmt.lineno}: class attribute "
                            f"`{target.id}={value!r}` is a literal ISO instant in a "
                            "freshness-bound field — a calendar bomb that expires "
                            "the fixture with no code change (#9127). Derive it "
                            "from the clock via `tests/_freshness.py`.")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            positional_args = [*args.posonlyargs, *args.args]
            positional = list(zip(
                positional_args[len(positional_args) - len(args.defaults):],
                args.defaults,
                strict=True,
            ))
            keyword = [
                (arg, default)
                for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True)
                if default is not None
            ]
            for arg, default in positional + keyword:
                if arg.arg not in FRESHNESS_KEYWORDS:
                    continue
                value = _resolved_text(default, scopes, node.lineno)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: default parameter "
                        f"`{arg.arg}={value!r}` is a literal ISO instant in a "
                        "freshness-bound field — a calendar bomb that expires the "
                        "fixture with no code change (#9127). Derive it from the "
                        "clock via `tests/_freshness.py`.")

    # Rules 2 and 3 — manifest renders that age or collide with committed data.
    # Module-level renders are checked too: a bare render at module scope has no
    # enclosing function node (#9127 review P3-1).
    contexts: list[tuple[str, str, tuple, list[ast.Call]]] = [
        ("<module>", source, (module_bindings,), _collect_module_calls(tree.body)),
    ]
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def nested_in_function(node: ast.AST) -> bool:
        parent = parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return True
            parent = parents.get(parent)
        return False

    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if nested_in_function(fn):
            # An outer function's walk already covers a nested helper's calls.
            continue
        contexts.append((
            fn.name,
            ast.get_source_segment(source, fn) or "",
            (_collect_bindings(fn.body), module_bindings),
            [node for node in ast.walk(fn) if isinstance(node, ast.Call)],
        ))

    for name, segment, scopes, calls in contexts:
        renders = [
            call for call in calls
            if _call_name(call.func) in MANIFEST_RENDER_CALLS
        ]
        if not renders:
            continue
        asserts_integrity = any(
            _call_name(call.func) == "integrity_problems" for call in calls
        )
        reads_committed_map = (
            "ci-surfaces.yml" in segment or "cs.MANIFEST" in segment
        )
        for call in renders:
            stamp = _resolved_text(_stamp_argument(call), scopes, call.lineno)
            if stamp and ISO_INSTANT_RE.search(stamp):
                if asserts_integrity:
                    found.append(
                        f"{filename}:{call.lineno}: `{name}` renders the "
                        f"durations map at a literal stamp ({stamp!r}) and asserts "
                        "`integrity_problems` — the capture-age term reddens it on "
                        "a calendar date (#9127). Derive the stamp from "
                        "`tests/_freshness.py` or from the committed map.")
                if reads_committed_map:
                    found.append(
                        f"{filename}:{call.lineno}: `{name}` renders the "
                        f"COMMITTED durations map at a literal stamp ({stamp!r}); "
                        "it can collide with a sweep's real basis date (#11602). "
                        "Derive it from the committed map (newest basis date + 1 "
                        "day, e.g. `_next_sweep_date` in tests/test_ci_timing.py).")
            if reads_committed_map:
                for kw in call.keywords:
                    if kw.arg != "sample_label":
                        continue
                    label = _resolved_text(kw.value, scopes, call.lineno)
                    if label and ISO_DATE_RE.search(label):
                        found.append(
                            f"{filename}:{call.lineno}: `{name}` labels a "
                            f"COMMITTED-map render with a literal date "
                            f"({label!r}); a sweep reaching that date makes the "
                            "label collide with the row's own basis (#11602). "
                            "Derive the label from the committed map.")
    return found


def _test_files() -> list[Path]:
    """Candidate modules under `tests/`: only files that can carry a violation.

    Scans every module in the tree, not only `test_*.py`: a shared fixture/helper
    module can carry the same literal, and skipping it left the "repo-wide guard"
    with a selection hole (#9127 review P3-4). The prefilter is textual and
    cheap; without it the guard parsed every large module that merely MENTIONS
    `measured_at` in prose (~28 s).
    """
    me = Path(__file__).resolve()
    candidates: list[Path] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        if path.resolve() == me:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if (
            _RENDER_CALL_RE.search(text)
            or (
                (_FRESHNESS_KEYWORD_RE.search(text) or _POSITIONAL_CALL_RE.search(text))
                and ISO_INSTANT_RE.search(text)
            )
        ):
            candidates.append(path)
    return candidates


def test_no_test_hands_a_freshness_bound_a_literal_timestamp() -> None:
    """The class-wide rule: no fixture timestamp with a shelf life (#9127)."""
    violations: list[str] = []
    for path in _test_files():
        source = path.read_text(encoding="utf-8", errors="replace")
        violations.extend(
            violations_in_source(source, filename=str(path.relative_to(TESTS_ROOT)))
        )
    assert not violations, (
        "a fixture hardcodes a timestamp that a freshness bound or sweep will "
        "expire/collide with (#9127):\n  " + "\n  ".join(violations)
    )


def test_the_guard_recognizes_each_bad_shape_and_accepts_the_fixes() -> None:
    """Non-vacuity: every banned shape is detected, and its fix is not."""
    bad_freshness = (
        "def test_x():\n"
        "    record_graph_storage_reading(org, measured_at='2026-12-17T00:00:00Z')\n"
    )
    bad_dict = (
        "def test_d():\n"
        "    return {'measured_at': '2026-12-17T00:00:00Z'}\n"
    )
    bad_positional_failed_reading = (
        "def test_p():\n"
        "    return _failed_reading('g', 100, 1, '2026-12-17T00:00:00Z', 'err')\n"
    )
    bad_positional_meterreading = (
        "def test_q():\n"
        "    return MeterReading(1.0, '2026-12-17T00:00:00Z')\n"
    )
    bad_integrity = (
        "from datetime import UTC, datetime\n"
        "def test_y():\n"
        "    text, _ = ci_timing.render_refreshed_manifest(before, {}, '2026-09-28T00:00:00Z')\n"
        "    assert ci_timing.integrity_problems(text) == []\n"
    )
    bad_committed_stamp_only = (
        "def test_z():\n"
        "    text = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    new, _ = ci_timing.render_refreshed_manifest(\n"
        "        text, {}, '2026-11-09T00:00:00Z',\n"
        "        sample_label=f'ci-timing top-15 {sweep_date} (run 1)')\n"
    )
    bad_committed_label_only = (
        "def test_l():\n"
        "    text = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    new, _ = ci_timing.render_refreshed_manifest(\n"
        "        text, {}, fresh_utc_z(),\n"
        "        sample_label='ci-timing junit-census+top-15 2026-11-09 (run 1)')\n"
    )
    # An alias, an f-string and a default parameter are the ordinary ways a
    # fixture carries the same literal (#9127 review P2-1).
    bad_alias = (
        "def test_a():\n"
        "    stamp = '2026-12-17T00:00:00Z'\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    bad_module_alias = (
        "STAMP = '2026-12-17T00:00:00Z'\n"
        "def test_m():\n"
        "    record_graph_storage_reading(org, measured_at=STAMP)\n"
    )
    bad_fstring = (
        "def test_f():\n"
        "    record_graph_storage_reading(org, measured_at=f'2026-12-17T00:00:00Z')\n"
    )
    # The two ordinary interpolated shapes: a month/day field and a YEAR field.
    bad_fstring_month = (
        "def test_fm():\n"
        "    record_graph_storage_reading(org, measured_at=f'2026-{month}-17T00:00:00Z')\n"
    )
    bad_fstring_year = (
        "YEAR = 2026\n"
        "def test_fy():\n"
        "    record_graph_storage_reading(org, measured_at=f'{YEAR}-12-17T00:00:00Z')\n"
    )
    bad_class_default_attr = (
        "class Reading:\n"
        "    measured_at: str = '2026-12-17T00:00:00Z'\n"
    )
    bad_default = (
        "def _reading(measured_at='2026-12-17T00:00:00Z'):\n"
        "    return measured_at\n"
    )
    # Positional-only defaults must not crash the arm; aliases/unpack/decorator/
    # class/enclosing-scope/module-render shapes are the order-aware residuals.
    bad_posonly_default = (
        "def _r(measured_at='2026-12-17T00:00:00Z', /):\n"
        "    return measured_at\n"
    )
    bad_lambda_default = (
        "FN = lambda measured_at='2026-12-17T00:00:00Z': measured_at\n"
    )
    bad_reassigned_after = (
        "from tests._freshness import fresh_iso\n"
        "def test_r():\n"
        "    stamp = '2026-12-17T00:00:00Z'\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
        "    stamp = fresh_iso()\n"
    )
    bad_unpack = (
        "def test_u():\n"
        "    stamp, label = '2026-12-17T00:00:00Z', 'x'\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    bad_decorator = (
        "@dec(measured_at='2026-12-17T00:00:00Z')\n"
        "def test_d():\n"
        "    pass\n"
    )
    bad_class_attr = (
        "class C:\n"
        "    stamp = '2026-12-17T00:00:00Z'\n"
        "    x = record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    bad_enclosing_default = (
        "def outer():\n"
        "    STAMP = '2026-12-17T00:00:00Z'\n"
        "    def inner(measured_at=STAMP):\n"
        "        return measured_at\n"
    )
    bad_module_render = (
        "TEXT, _ = ci_timing.render_refreshed_manifest(\n"
        "    before, {}, '2026-09-28T00:00:00Z')\n"
        "assert ci_timing.integrity_problems(TEXT) == []\n"
    )
    good = (
        "from tests._freshness import fresh_iso, fresh_utc_z\n"
        "def test_ok():\n"
        "    record_graph_storage_reading(org, measured_at=fresh_iso())\n"
        "    stamp = fresh_iso()\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
        "    text, _ = ci_timing.render_refreshed_manifest(\n"
        "        before, {}, fresh_utc_z(),\n"
        "        sample_label=f'ci-timing top-15 {sweep_year}-01-01 (run 1)')\n"
        "    assert ci_timing.integrity_problems(text) == []\n"
    )
    # Literal dates as pure parse inputs on a SYNTHETIC manifest stay allowed.
    synthetic_parse_input = (
        "def test_parse():\n"
        "    text, _ = ci_timing.render_refreshed_manifest(\n"
        "        'surfaces:\\n  core:\\n    - test_a.py\\ndurations:\\n  test_a.py: 1.0\\n',\n"
        "        {'test_a.py': 2.0}, '2026-10-19T05:02:37Z')\n"
        "    assert '2026-10-19' in text\n"
    )
    # Order-aware positives: a derived call later rebound to a literal is NOT a
    # violation at the call, and a parameter shadows a module constant.
    good_reassigned_before = (
        "from tests._freshness import fresh_iso\n"
        "def test_g():\n"
        "    stamp = fresh_iso()\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
        "    stamp = '2026-01-01T00:00:00Z'\n"
    )
    good_param_shadow = (
        "STAMP = '2026-12-17T00:00:00Z'\n"
        "def test_s(STAMP):\n"
        "    record_graph_storage_reading(org, measured_at=STAMP)\n"
    )

    assert violations_in_source(bad_freshness)
    assert violations_in_source(bad_dict)
    # Each positional arm independently: deleting one entry in
    # POSITIONAL_MEASURED_AT_INDEX must redden its own assertion.
    assert violations_in_source(bad_positional_failed_reading)
    assert violations_in_source(bad_positional_meterreading)
    assert violations_in_source(bad_integrity)
    # Each committed-map arm independently: a stamp-only and a label-only shape.
    assert violations_in_source(bad_committed_stamp_only)
    assert violations_in_source(bad_committed_label_only)
    assert violations_in_source(bad_alias)
    assert violations_in_source(bad_module_alias)
    assert violations_in_source(bad_fstring)
    assert violations_in_source(bad_fstring_month)
    assert violations_in_source(bad_fstring_year)
    assert violations_in_source(bad_class_default_attr)
    assert violations_in_source(bad_default)
    assert violations_in_source(bad_posonly_default)
    assert violations_in_source(bad_lambda_default)
    assert violations_in_source(bad_reassigned_after)
    assert violations_in_source(bad_unpack)
    assert violations_in_source(bad_decorator)
    assert violations_in_source(bad_class_attr)
    assert violations_in_source(bad_enclosing_default)
    assert violations_in_source(bad_module_render)
    assert violations_in_source(good) == []
    assert violations_in_source(synthetic_parse_input) == []
    assert violations_in_source(good_reassigned_before) == []
    assert violations_in_source(good_param_shadow) == []


def test_the_guard_selects_files_by_its_prefilter(monkeypatch, tmp_path) -> None:
    """Non-vacuity for the prefilter and file selection (fail-open guard).

    Every other self-check bypasses `_test_files`; a regression in the textual
    selection (keyword AND ISO instant, or a positional call AND ISO instant)
    would silently stop the guard from OPENING a file whose only banned shape is
    a keyword, dict-key, positional, alias, f-string or default literal. Also
    pins that non-`test_` helper modules under `tests/` are scanned and that a
    prose mention without an ISO instant is not selected.
    """
    keyword_only = (
        "def test_k():\n"
        "    record_graph_storage_reading(org, measured_at='2026-12-17T00:00:00Z')\n"
    )
    dict_only = (
        "def test_d():\n"
        "    return {'measured_at': '2026-12-17T00:00:00Z'}\n"
    )
    positional_only = (
        "def test_p():\n"
        "    return _failed_reading('g', 100, 1, '2026-12-17T00:00:00Z', 'err')\n"
    )
    alias_only = (
        "def test_a():\n"
        "    stamp = '2026-12-17T00:00:00Z'\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    default_only = (
        "def _r(measured_at='2026-12-17T00:00:00Z'):\n"
        "    return measured_at\n"
    )
    render_only = (
        "def test_r():\n"
        "    text = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    ci_timing.render_refreshed_manifest(text, {}, fresh_utc_z())\n"
    )
    for text in (keyword_only, dict_only, alias_only, default_only):
        assert _FRESHNESS_KEYWORD_RE.search(text) and ISO_INSTANT_RE.search(text)
    # The render leg is the only thing selecting a file with no freshness
    # keyword and no ISO instant (e.g. tests/test_ci_timing.py) (P3-2).
    assert _RENDER_CALL_RE.search(render_only)
    assert _RENDER_CALL_RE.search("render_refreshed_manifest(before, {}, stamp)")
    (tmp_path / "test_keyword.py").write_text(keyword_only)
    (tmp_path / "test_dict.py").write_text(dict_only)
    (tmp_path / "test_positional.py").write_text(positional_only)
    (tmp_path / "test_alias.py").write_text(alias_only)
    (tmp_path / "test_default.py").write_text(default_only)
    (tmp_path / "test_render.py").write_text(render_only)
    (tmp_path / "helper_fixture.py").write_text(dict_only)
    (tmp_path / "prose_only.py").write_text(
        "# measured_at is mentioned in prose only\nx = 1\n")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "TESTS_ROOT", tmp_path)
    selected = [p.name for p in _test_files()]
    assert selected == [
        "helper_fixture.py", "test_alias.py", "test_default.py",
        "test_dict.py", "test_keyword.py", "test_positional.py",
        "test_render.py",
    ], selected
