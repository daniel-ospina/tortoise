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
#: Date/instant SHAPE with interpolated fields: an f-string like
#: `f"{year}-12-17T00:00:00Z"` or `f"2026-{month}-17T00:00:00Z"` contains no
#: literal `\d{4}-\d{2}-\d{2}T\d{2}:\d{2}` substring, so the textual prefilter
#: needs this shape or it drops the file before the AST can flag it
#: (#9127 review P2-1).
_ISO_SHAPE_RE = re.compile(
    r"(?:\d{4}|\{[^{}]*\})-(?:\d{2}|\{[^{}]*\})-"
    r"(?:\d{2}|\{[^{}]*\})T(?:\d{2}|\{[^{}]*\}):(?:\d{2}|\{[^{}]*\})"
)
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
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_str(node.left)
        right = _literal_str(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.NamedExpr):
        return _literal_str(node.value)
    if isinstance(node, ast.IfExp):
        for candidate in (_literal_str(node.body), _literal_str(node.orelse)):
            if candidate is not None and (
                ISO_INSTANT_RE.search(candidate) or ISO_DATE_RE.search(candidate)
            ):
                return candidate
    return None


def _record_binding(
    target: ast.expr,
    value: ast.expr | None,
    raw: dict[str, list[ast.expr | None]],
) -> None:
    """Record `target = value` (including tuple/list unpacking) in `raw`."""
    if isinstance(target, ast.Name):
        raw.setdefault(target.id, []).append(value)
    elif isinstance(target, ast.Attribute):
        # `obj.stamp = '2026-…'` is resolved conservatively by attribute name,
        # matching `_resolved_text`'s Attribute lookup (P3-4).
        raw.setdefault(target.attr, []).append(value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        if (isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)):
            for sub_target, sub_value in zip(target.elts, value.elts, strict=True):
                _record_binding(sub_target, sub_value, raw)
        else:
            for sub_target in target.elts:
                _record_binding(sub_target, None, raw)
    elif isinstance(target, ast.Starred):
        _record_binding(target.value, None, raw)


def _literal_names(tree: ast.Module) -> dict[str, str]:
    """Names bound to a literal string ANYWHERE in the file, with its text.

    Deliberately SCOPE-FREE and conservative. Modelling Python's scoping —
    last binding wins, order relative to the call, branches, nested helpers,
    class vs method scope, lambda parameters — lost an arms race: each
    refinement closed one hole and opened another (#9127 reviews at
    cfc0327718f and 0a3f6579415). A name bound to a literal ISO instant in ANY
    scope and used at a freshness-bound field is refused, even if a later
    assignment rebinds it or a parameter shadows it. The remedy is the same
    either way: derive the stamp from the clock via `tests/_freshness.py`.
    The map stores every date-like literal string (ISO instant or date) so a
    date-only `sample_label` bound to a name still resolves (#9127 review
    P2-2); each call site applies the pattern its field needs.
    """
    raw: dict[str, list[ast.expr | None]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _record_binding(target, node.value, raw)
        elif (
            (isinstance(node, ast.AnnAssign) and node.value is not None)
            or isinstance(node, ast.NamedExpr)
        ):
            _record_binding(node.target, node.value, raw)
    _record_parametrize(tree, raw)
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension))
            and isinstance(node.iter, (ast.Tuple, ast.List))
        ):
            for entry in node.iter.elts:
                _record_binding(node.target, entry, raw)

    def resolves_text(value: ast.expr | None, depth: int = 0) -> str | None:
        if value is None or depth > 8:
            return None
        text = _literal_str(value)
        if text is not None:
            return text
        if isinstance(value, ast.Name):
            # Prefer a date-like binding: a placeholder `stamp = 'pending'`
            # must not mask a later literal even through a chained alias (P3-3).
            fallback: str | None = None
            for bound in raw.get(value.id, ()):
                resolved = resolves_text(bound, depth + 1)
                if resolved is None:
                    continue
                if ISO_INSTANT_RE.search(resolved) or ISO_DATE_RE.search(resolved):
                    return resolved
                if fallback is None:
                    fallback = resolved
            return fallback
        return None

    names: dict[str, str] = {}
    for name, bindings in raw.items():
        for bound in bindings:
            text = resolves_text(bound)
            # Keep only date-like literals, and prefer ANY date-like binding
            # over an earlier plain string: a placeholder `stamp = "pending"`
            # must not mask a later `stamp = "2026-…"` (P2-2).
            if text is not None and (
                ISO_INSTANT_RE.search(text) or ISO_DATE_RE.search(text)
            ):
                names[name] = text
                break
    return names


def _record_parametrize(tree: ast.Module, raw: dict[str, list[ast.expr | None]]) -> None:
    """`@pytest.mark.parametrize("stamp", ["2026-…"])` binds `stamp` per case."""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _call_name(node.func) == "parametrize"):
            continue
        names_node = node.args[0] if len(node.args) >= 1 else None
        values_node = node.args[1] if len(node.args) >= 2 else None
        for kw in node.keywords:
            if kw.arg == "argnames" and names_node is None:
                names_node = kw.value
            elif kw.arg == "argvalues" and values_node is None:
                values_node = kw.value
        if names_node is None or values_node is None:
            continue
        if isinstance(names_node, ast.Constant) and isinstance(names_node.value, str):
            names = [p.strip() for p in names_node.value.split(",") if p.strip()]
        elif isinstance(names_node, (ast.Tuple, ast.List)):
            names = [
                n.value for n in names_node.elts
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            ]
        else:
            continue
        if not isinstance(values_node, (ast.Tuple, ast.List)):
            continue
        for entry in values_node.elts:
            if len(names) == 1:
                raw.setdefault(names[0], []).append(entry)
            elif (isinstance(entry, (ast.Tuple, ast.List))
                  and len(entry.elts) == len(names)):
                for name, value in zip(names, entry.elts, strict=True):
                    raw.setdefault(name, []).append(value)


def _resolved_text(node: ast.expr | None, literal_names: dict[str, str]) -> str | None:
    """A literal's text, or a bound name's/attribute's text from the file map."""
    text = _literal_str(node)
    if text is not None:
        return text
    if isinstance(node, ast.Name):
        return literal_names.get(node.id)
    if isinstance(node, ast.Attribute):
        # `C.STAMP` / `self.STAMP`: conservative lookup by the attribute name,
        # which the file-wide map collected from any class-body assignment.
        return literal_names.get(node.attr)
    if isinstance(node, ast.IfExp):
        return (_resolved_text(node.body, literal_names)
                or _resolved_text(node.orelse, literal_names))
    return None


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
        for case in getattr(stmt, "cases", None) or []:
            calls.extend(_collect_module_calls(case.body))
        for field, value in ast.iter_fields(stmt):
            if field in ("body", "orelse", "finalbody", "handlers", "cases"):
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


def _manifest_argument(call: ast.Call) -> ast.expr | None:
    """The durations-map argument of a manifest render/refresh call."""
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg in {"manifest", "text", "durations", "surfaces"}:
            return kw.value
    return None


def _raw_bindings_in(stmts: list[ast.stmt]) -> dict[str, list[ast.expr | None]]:
    """Assignment/loop-target bindings in one scope as `name -> values`.

    Stops at nested function/class bodies (their own scopes). Loop targets over
    a literal tuple of tuples keep their matching element, and a tuple target
    unpacked from a call keeps the call, so a render's output can be followed to
    its call site (#9127 review P2-2).
    """
    raw: dict[str, list[ast.expr | None]] = {}

    def record(target: ast.expr, value: ast.expr | None) -> None:
        if isinstance(target, ast.Name):
            raw.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if (
                isinstance(value, (ast.Tuple, ast.List))
                and len(value.elts) == len(target.elts)
            ):
                for sub_target, sub_value in zip(
                    target.elts, value.elts, strict=True
                ):
                    record(sub_target, sub_value)
            elif isinstance(value, ast.Call):
                for sub_target in target.elts:
                    record(sub_target, value)
            else:
                for sub_target in target.elts:
                    record(sub_target, None)
        elif isinstance(target, ast.Starred):
            record(target.value, None)

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                record(target, node.value)
        elif (
            (isinstance(node, ast.AnnAssign) and node.value is not None)
            or isinstance(node, ast.NamedExpr)
        ):
            record(node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            if (
                isinstance(node.target, (ast.Tuple, ast.List))
                and isinstance(node.iter, (ast.Tuple, ast.List))
            ):
                for item in node.iter.elts:
                    if (
                        isinstance(item, (ast.Tuple, ast.List))
                        and len(item.elts) == len(node.target.elts)
                    ):
                        for sub_target, sub_value in zip(
                            node.target.elts, item.elts, strict=True
                        ):
                            record(sub_target, sub_value)
                    else:
                        for sub_target in node.target.elts:
                            record(sub_target, None)
            else:
                record(node.target, None)
        for child in ast.iter_child_nodes(node):
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            visit(child)

    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        visit(stmt)
    return raw


def _node_has_committed_marker(node: ast.AST) -> bool:
    for part in ast.walk(node):
        if (
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and "ci-surfaces.yml" in part.value
        ):
            return True
        if isinstance(part, ast.Attribute) and part.attr == "MANIFEST":
            return True
    return False


def _committed_tainted(
    node: ast.expr | None,
    chain: list[ast.AST],
    raw_cache: dict[int, dict[str, list[ast.expr | None]]],
    module_raw: dict[str, list[ast.expr | None]],
    depth: int = 0,
) -> bool:
    """True when `node` may derive from the COMMITTED durations map.

    Follows name bindings (innermost enclosing scope outward to module scope),
    render outputs and tuple/loop unpacks so a committed map bound to an alias,
    passed to a helper parameter, or returned by a render is still recognized
    (#9127 review P2-2). Scope-aware so a same-named synthetic fixture in a
    different test is not mistaken for the committed map.
    """
    if node is None or depth > 8:
        return False
    if _node_has_committed_marker(node):
        return True
    if isinstance(node, ast.Name):
        values = None
        for fn in chain:
            scope = raw_cache.get(id(fn))
            if scope and node.id in scope:
                values = scope[node.id]
                break
        if values is None:
            values = module_raw.get(node.id, ())
        return any(
            _committed_tainted(value, chain, raw_cache, module_raw, depth + 1)
            for value in values
        )
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(
            _committed_tainted(elt, chain, raw_cache, module_raw, depth + 1)
            for elt in node.elts
        )
    if isinstance(node, ast.Call):
        if _call_name(node.func) in MANIFEST_RENDER_CALLS:
            return _committed_tainted(
                _manifest_argument(node), chain, raw_cache, module_raw,
                depth + 1)
        return any(
            _committed_tainted(arg, chain, raw_cache, module_raw, depth + 1)
            for arg in node.args
        )
    if isinstance(node, ast.Subscript):
        return _committed_tainted(
            node.value, chain, raw_cache, module_raw, depth + 1)
    if isinstance(node, ast.Attribute):
        return _committed_tainted(
            node.value, chain, raw_cache, module_raw, depth + 1)
    return False


def violations_in_source(source: str, *, filename: str = "<source>") -> list[str]:
    """Every #9127-shaped literal in `source`, each with its reason and fix."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(source)
    found: list[str] = []
    literal_names = _literal_names(tree)

    # Rule 1 — a freshness-bound field handed a literal ISO instant: keyword,
    # dict-key, known positional slot, or a freshness-named default parameter.
    # Values resolve through the file-wide literal-name map (f-strings and
    # unpacking included), so no scope or alias can hide a literal (#9127
    # review P2).
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg not in FRESHNESS_KEYWORDS:
                    continue
                value = _resolved_text(kw.value, literal_names)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: `{kw.arg}={value!r}` is a literal "
                        "ISO instant in a freshness-bound field — a calendar bomb that "
                        "expires the fixture with no code change (#9127). Derive it "
                        "from the clock via `tests/_freshness.py`.")
            index = POSITIONAL_MEASURED_AT_INDEX.get(_call_name(node.func) or "")
            if index is not None and len(node.args) > index:
                value = _resolved_text(node.args[index], literal_names)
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
                value = _resolved_text(value_node, literal_names)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: dict key `{key.value}` is a "
                        f"literal ISO instant ({value!r}) in a freshness-bound "
                        "field — a calendar bomb that expires the fixture with no "
                        "code change (#9127). Derive it from the clock via "
                        "`tests/_freshness.py`.")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            # A freshness-named assignment — class attribute default, or an
            # instance/data attribute (`self.measured_at = …`) — is the same
            # bomb (#9127 review P3).
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if node.value is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    target_name = target.id
                elif isinstance(target, ast.Attribute):
                    target_name = target.attr
                else:
                    continue
                if target_name not in FRESHNESS_KEYWORDS:
                    continue
                value = _resolved_text(node.value, literal_names)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: assignment to freshness-bound "
                        f"`{target_name}={value!r}` is a literal ISO instant in a "
                        "freshness-bound field — a calendar bomb that expires the "
                        "fixture with no code change (#9127). Derive it from the "
                        "clock via `tests/_freshness.py`.")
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
                value = _resolved_text(default, literal_names)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: default parameter "
                        f"`{arg.arg}={value!r}` is a literal ISO instant in a "
                        "freshness-bound field — a calendar bomb that expires the "
                        "fixture with no code change (#9127). Derive it from the "
                        "clock via `tests/_freshness.py`.")

    # Rules 2 and 3 — manifest renders that age or collide with committed data.
    # A render is judged across its FULL enclosing chain (innermost helper up to
    # the outermost test, or <module>), so a helper extracted from a test keeps
    # the caller's `integrity_problems` assertion and committed-map read
    # (#9127 review P2-1). A path constant bound to `ci-surfaces.yml` counts as
    # a committed-map read even when the render's function never spells it.
    map_path_names = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        else:
            continue
        value_text = ast.get_source_segment(source, stmt.value) or ""
        if "ci-surfaces.yml" not in value_text:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                map_path_names.add(target.id)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def enclosing_chain(node: ast.AST) -> list[ast.AST]:
        chain: list[ast.AST] = []
        parent = parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                chain.append(parent)
            parent = parents.get(parent)
        return chain

    calls_cache: dict[int, list[ast.Call]] = {}

    def calls_of(fn: ast.AST) -> list[ast.Call]:
        key = id(fn)
        if key not in calls_cache:
            calls_cache[key] = [
                node for node in ast.walk(fn) if isinstance(node, ast.Call)
            ]
        return calls_cache[key]

    module_calls = _collect_module_calls(tree.body)
    module_raw = _raw_bindings_in(tree.body)
    raw_cache: dict[int, dict[str, list[ast.expr | None]]] = {
        id(node): _raw_bindings_in(node.body)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    all_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    # A helper whose render draws its manifest from a PARAMETER is a
    # committed-map render when any call site passes a committed-tainted value
    # (e.g. `_assert_...(text)` called with a committed render's output).
    helper_committed: set[int] = set()
    for candidate in all_calls:
        if _call_name(candidate.func) not in MANIFEST_RENDER_CALLS:
            continue
        candidate_chain = enclosing_chain(candidate)
        if not candidate_chain:
            continue
        fn = candidate_chain[0]
        args_node = getattr(fn, "args", None)
        manifest = _manifest_argument(candidate)
        if args_node is None or not isinstance(manifest, ast.Name):
            continue
        positional = [*args_node.posonlyargs, *args_node.args]
        names = [arg.arg for arg in positional]
        if manifest.id not in names:
            continue
        index = names.index(manifest.id)
        fn_name = getattr(fn, "name", None)
        for site in all_calls:
            if fn_name is None or _call_name(site.func) != fn_name:
                continue
            arg = None
            if len(site.args) > index:
                arg = site.args[index]
            else:
                for kw in site.keywords:
                    if kw.arg == manifest.id:
                        arg = kw.value
                        break
            if arg is not None and _committed_tainted(
                arg, enclosing_chain(site), raw_cache, module_raw
            ):
                helper_committed.add(id(fn))
                break

    for call in all_calls:
        if _call_name(call.func) not in MANIFEST_RENDER_CALLS:
            continue
        chain = enclosing_chain(call)
        if chain:
            name = getattr(chain[-1], "name", "<function>")
            segment = "\n".join(
                ast.get_source_segment(source, fn) or "" for fn in chain
            )
            calls: list[ast.Call] = []
            for fn in chain:
                calls.extend(calls_of(fn))
            calls.extend(module_calls)
        else:
            name = "<module>"
            segment = source
            calls = module_calls
        asserts_integrity = any(
            _call_name(other.func) == "integrity_problems" for other in calls
        )
        reads_committed_map = (
            "ci-surfaces.yml" in segment
            or "cs.MANIFEST" in segment
            or "ci_manifest.MANIFEST" in segment
            or "ci_selection.MANIFEST" in segment
            or any(
                re.search(rf"\b{re.escape(map_name)}\b", segment)
                for map_name in map_path_names
            )
            or _committed_tainted(
                _manifest_argument(call), chain, raw_cache, module_raw)
            or any(id(fn) in helper_committed for fn in chain)
        )
        stamp = _resolved_text(_stamp_argument(call), literal_names)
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
                label = _resolved_text(kw.value, literal_names)
                if label and ISO_DATE_RE.search(label):
                    found.append(
                        f"{filename}:{call.lineno}: `{name}` labels a "
                        f"COMMITTED-map render with a literal date "
                        f"({label!r}); a sweep reaching that date makes the "
                        "label collide with the row's own basis (#11602). "
                        "Derive the label from the committed map.")
    return list(dict.fromkeys(found))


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
                and (
                    ISO_INSTANT_RE.search(text)
                    or _ISO_SHAPE_RE.search(text)
                    or ISO_DATE_RE.search(text)
                )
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
        "        text, {}, fresh_iso(),\n"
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
        "from tests._freshness import fresh_iso\n"
        "def test_ok():\n"
        "    record_graph_storage_reading(org, measured_at=fresh_iso())\n"
        "    stamp = fresh_iso()\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
        "    text, _ = ci_timing.render_refreshed_manifest(\n"
        "        before, {}, fresh_iso(),\n"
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
    # Conservative direction (documented in `_literal_names`): a name bound to a
    # literal ISO instant anywhere in the file is refused at that name's
    # freshness use, even if a later assignment rebinds it or a parameter
    # shadows it. Fail-closed, so no scope model can open a hole.
    conservative_literal_then_rebind = (
        "from tests._freshness import fresh_iso\n"
        "def test_g():\n"
        "    stamp = '2026-01-01T00:00:00Z'\n"
        "    stamp = fresh_iso()\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    conservative_shadow = (
        "STAMP = '2026-12-17T00:00:00Z'\n"
        "def test_s(STAMP):\n"
        "    record_graph_storage_reading(org, measured_at=STAMP)\n"
    )
    bad_nested_helper_render = (
        "def test_x():\n"
        "    def helper():\n"
        "        stamp = '2026-12-17T00:00:00Z'\n"
        "        new, _ = ci_timing.render_refreshed_manifest(before, {}, stamp)\n"
        "        assert ci_timing.integrity_problems(new) == []\n"
        "    helper()\n"
    )
    bad_map_path_constant = (
        "MANIFEST_PATH = REPO_ROOT / 'config' / 'ci-surfaces.yml'\n"
        "def test_x():\n"
        "    text = MANIFEST_PATH.read_text()\n"
        "    ci_timing.render_refreshed_manifest(\n"
        "        text, {}, '2026-11-09T00:00:00Z',\n"
        "        sample_label='ci-timing junit-census+top-15 2026-11-09 (run 1)')\n"
    )
    single_match_case_render = (
        "match z:\n"
        "    case 1:\n"
        "        def f():\n"
        "            T, _ = ci.render_refreshed_manifest(x, {}, '2026-09-28T00:00:00Z')\n"
        "            assert ci.integrity_problems(T) == []\n"
    )
    # A render extracted into a nested helper keeps its CALLER's committed-map
    # read and its caller's `integrity_problems` assertion (P2-1).
    bad_nested_helper_caller_map = (
        "def test_x():\n"
        "    text = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    stamp = '2026-11-09T00:00:00Z'\n"
        "    def _r():\n"
        "        return ci_timing.render_refreshed_manifest(text, {}, stamp)\n"
    )
    bad_nested_helper_caller_assert = (
        "def test_y():\n"
        "    def helper():\n"
        "        new, _ = ci_timing.render_refreshed_manifest(\n"
        "            before, {}, '2026-09-28T00:00:00Z')\n"
        "        return new\n"
        "    new = helper()\n"
        "    assert ci_timing.integrity_problems(new) == []\n"
    )
    # A date-only `sample_label` bound to a name is still a literal date (P2-2).
    bad_label_name = (
        "LABEL = 'ci-timing junit-census+top-15 2026-11-09 (run 1)'\n"
        "def test_x():\n"
        "    text = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    ci_timing.render_refreshed_manifest(\n"
        "        text, {}, fresh_iso(), sample_label=LABEL)\n"
    )
    bad_attribute_instant = (
        "class C:\n"
        "    STAMP = '2026-12-17T00:00:00Z'\n"
        "def test_a():\n"
        "    record_graph_storage_reading(org, measured_at=C.STAMP)\n"
    )
    bad_walrus = (
        "def test_w():\n"
        "    record_graph_storage_reading(\n"
        "        org, measured_at=(stamp := '2026-12-17T00:00:00Z'))\n"
    )
    bad_concat = (
        "def test_c():\n"
        "    record_graph_storage_reading(\n"
        "        org, measured_at='2026-12-17' + 'T00:00:00Z')\n"
    )
    bad_ifexp = (
        "def test_i(cond):\n"
        "    record_graph_storage_reading(\n"
        "        org, measured_at=('2026-12-17T00:00:00Z' if cond else fresh_iso()))\n"
    )
    bad_annassign_path_constant = (
        "MANIFEST_PATH: Path = REPO_ROOT / 'config' / 'ci-surfaces.yml'\n"
        "def test_x():\n"
        "    text = MANIFEST_PATH.read_text()\n"
        "    ci_timing.render_refreshed_manifest(\n"
        "        text, {}, '2026-11-09T00:00:00Z')\n"
    )
    bad_manifest_attr = (
        "def test_x():\n"
        "    text = ci_manifest.MANIFEST.read_text()\n"
        "    ci_timing.render_refreshed_manifest(\n"
        "        text, {}, '2026-11-09T00:00:00Z')\n"
    )
    bad_attr_assignment = (
        "def test_a(obj):\n"
        "    obj.measured_at = '2026-12-17T00:00:00Z'\n"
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
    assert violations_in_source(conservative_literal_then_rebind)
    assert violations_in_source(conservative_shadow)
    assert violations_in_source(bad_nested_helper_render)
    assert violations_in_source(bad_map_path_constant)
    # One render is one finding: a module-level `match` case's nested function
    # must not be reported both as `<module>` and as the function (P3-4).
    assert len(violations_in_source(single_match_case_render)) == 1
    assert violations_in_source(bad_nested_helper_caller_map)
    assert violations_in_source(bad_nested_helper_caller_assert)
    assert violations_in_source(bad_label_name)
    assert violations_in_source(bad_attribute_instant)
    assert violations_in_source(bad_walrus)
    assert violations_in_source(bad_concat)
    assert violations_in_source(bad_ifexp)
    assert violations_in_source(bad_annassign_path_constant)
    assert violations_in_source(bad_manifest_attr)
    assert violations_in_source(bad_attr_assignment)
    # An earlier non-date literal must not mask a later literal stamp (P2-2).
    bad_mask_then_literal = (
        "def test_a():\n"
        "    stamp = 'pending'\n"
        "def test_b():\n"
        "    stamp = '2026-12-17T00:00:00Z'\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    # A literal delivered through pytest.mark.parametrize (positional or
    # keyword form), a loop, or a comprehension is the same fixture.
    bad_parametrize = (
        "import pytest\n"
        "@pytest.mark.parametrize('stamp', ['2026-12-17T00:00:00Z'])\n"
        "def test_p(stamp):\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    bad_parametrize_kw = (
        "import pytest\n"
        "@pytest.mark.parametrize(\n"
        "    argnames='stamp', argvalues=['2026-12-17T00:00:00Z'])\n"
        "def test_p(stamp):\n"
        "    record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    bad_loop = (
        "def test_l():\n"
        "    for stamp in ['2026-12-17T00:00:00Z']:\n"
        "        record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    bad_comprehension = (
        "def test_c():\n"
        "    return [record_graph_storage_reading(org, measured_at=stamp)\n"
        "            for stamp in ['2026-12-17T00:00:00Z']]\n"
    )
    bad_chained_alias_mask = (
        "def test_m():\n"
        "    stamp = 'pending'\n"
        "    stamp = '2026-12-17T00:00:00Z'\n"
        "    s = stamp\n"
        "    record_graph_storage_reading(org, measured_at=s)\n"
    )
    bad_attr_write_alias = (
        "def test_a(obj):\n"
        "    obj.stamp = '2026-12-17T00:00:00Z'\n"
        "    record_graph_storage_reading(org, measured_at=obj.stamp)\n"
    )
    # A committed map reached through an alias, a helper parameter, or a
    # render-output/loop-flow is still a committed-map render (P2-2).
    bad_committed_alias = (
        "COMMITTED = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "def test_ca():\n"
        "    sub, _ = ci_timing.render_refreshed_manifest(\n"
        "        COMMITTED, {}, '2026-09-28T00:00:00Z')\n"
        "    return sub\n"
    )
    bad_committed_helper_param = (
        "def helper(text):\n"
        "    sub, _ = ci_timing.render_refreshed_manifest(\n"
        "        text, {}, '2026-09-28T00:00:00Z')\n"
        "    return sub\n"
        "def test_ch():\n"
        "    committed = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    return helper(committed)\n"
    )
    bad_committed_helper_flow = (
        "def helper(text):\n"
        "    sub, _ = ci_timing.render_refreshed_manifest(\n"
        "        text, {}, '2026-09-28T00:00:00Z')\n"
        "    return sub\n"
        "def test_cf():\n"
        "    text = (REPO_ROOT / 'config' / 'ci-surfaces.yml').read_text()\n"
        "    adopted, _ = ci_timing.render_refreshed_manifest(\n"
        "        text, {}, fresh_utc_z())\n"
        "    for swept, outcome in ((adopted, 'ADOPT'),):\n"
        "        helper(swept)\n"
    )
    assert violations_in_source(bad_mask_then_literal)
    assert violations_in_source(bad_parametrize)
    assert violations_in_source(bad_parametrize_kw)
    assert violations_in_source(bad_loop)
    assert violations_in_source(bad_comprehension)
    assert violations_in_source(bad_chained_alias_mask)
    assert violations_in_source(bad_attr_write_alias)
    assert violations_in_source(bad_committed_alias)
    assert violations_in_source(bad_committed_helper_param)
    assert violations_in_source(bad_committed_helper_flow)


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
        "    ci_timing.render_refreshed_manifest(text, {}, fresh_iso())\n"
    )
    fstring_only = (
        "def test_fy(year):\n"
        "    record_graph_storage_reading(org, measured_at=f'{year}-12-17T00:00:00Z')\n"
    )
    concat_only = (
        "def test_c():\n"
        "    record_graph_storage_reading(\n"
        "        org, measured_at='2026-12-17' + 'T00:00:00Z')\n"
    )
    loop_only = (
        "def test_l():\n"
        "    for stamp in ['2026-12-17T00:00:00Z']:\n"
        "        record_graph_storage_reading(org, measured_at=stamp)\n"
    )
    for text in (keyword_only, dict_only, alias_only, default_only):
        assert _FRESHNESS_KEYWORD_RE.search(text) and ISO_INSTANT_RE.search(text)
    # An interpolated f-string has no literal ISO instant substring: the shape
    # prefilter is the only thing selecting it (P2-1).
    assert _FRESHNESS_KEYWORD_RE.search(fstring_only)
    assert _ISO_SHAPE_RE.search(fstring_only)
    # A split-literal concat has no adjacent ISO instant either (P2-1).
    assert _FRESHNESS_KEYWORD_RE.search(concat_only)
    assert ISO_DATE_RE.search(concat_only)
    assert _FRESHNESS_KEYWORD_RE.search(loop_only)
    # The render leg is the only thing selecting a file with no freshness
    # keyword and no ISO instant (e.g. tests/test_ci_timing.py) (P3-2).
    assert _RENDER_CALL_RE.search(render_only)
    assert _RENDER_CALL_RE.search("render_refreshed_manifest(before, {}, stamp)")
    (tmp_path / "test_keyword.py").write_text(keyword_only)
    (tmp_path / "test_dict.py").write_text(dict_only)
    (tmp_path / "test_positional.py").write_text(positional_only)
    (tmp_path / "test_alias.py").write_text(alias_only)
    (tmp_path / "test_default.py").write_text(default_only)
    (tmp_path / "test_fstring.py").write_text(fstring_only)
    (tmp_path / "test_concat.py").write_text(concat_only)
    (tmp_path / "test_loop.py").write_text(loop_only)
    (tmp_path / "test_render.py").write_text(render_only)
    (tmp_path / "helper_fixture.py").write_text(dict_only)
    (tmp_path / "prose_only.py").write_text(
        "# measured_at is mentioned in prose only\nx = 1\n")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "TESTS_ROOT", tmp_path)
    selected = [p.name for p in _test_files()]
    assert selected == [
        "helper_fixture.py", "test_alias.py", "test_concat.py",
        "test_default.py", "test_dict.py", "test_fstring.py",
        "test_keyword.py", "test_loop.py", "test_positional.py",
        "test_render.py",
    ], selected
