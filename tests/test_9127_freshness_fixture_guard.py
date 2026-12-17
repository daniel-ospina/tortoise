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
#: Cheap textual prefilter: only a literal instant/basis call-site can violate.
_PREFILTER_RE = re.compile(
    r"[\"']?(?:measured_at|graph_storage_measured_at|gauge_measured_at|"
    r"last_served_at|last_read_at)[\"']?\s*[:=]\s*[\"'][^\"']*\d{4}-\d{2}-\d{2}T"
)
#: Call-shaped, so a comment or docstring mention of the function is skipped.
_RENDER_CALL_RE = re.compile(
    r"\.(?:render_refreshed_manifest|refresh_durations)\s*\("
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
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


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

    # Rule 1 — a freshness-bound field handed a literal ISO instant: keyword,
    # dict-key, or a known positional slot. A keyword-only check missed the
    # positional `_failed_reading(...)` and the `{"measured_at": …}` dicts this
    # PR itself migrated (review P2-1).
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg not in FRESHNESS_KEYWORDS:
                    continue
                value = _literal_str(kw.value)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: `{kw.arg}={value!r}` is a literal "
                        "ISO instant in a freshness-bound field — a calendar bomb that "
                        "expires the fixture with no code change (#9127). Derive it "
                        "from the clock via `tests/_freshness.py`.")
            index = POSITIONAL_MEASURED_AT_INDEX.get(_call_name(node.func) or "")
            if index is not None and len(node.args) > index:
                value = _literal_str(node.args[index])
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
                value = _literal_str(value_node)
                if value and ISO_INSTANT_RE.search(value):
                    found.append(
                        f"{filename}:{node.lineno}: dict key `{key.value}` is a "
                        f"literal ISO instant ({value!r}) in a freshness-bound "
                        "field — a calendar bomb that expires the fixture with no "
                        "code change (#9127). Derive it from the clock via "
                        "`tests/_freshness.py`.")

    # Rules 2 and 3 — manifest renders that age or collide with committed data.
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        segment = ast.get_source_segment(source, fn) or ""
        renders = [
            node for node in ast.walk(fn)
            if isinstance(node, ast.Call)
            and _call_name(node.func) in MANIFEST_RENDER_CALLS
        ]
        if not renders:
            continue
        asserts_integrity = any(
            isinstance(node, ast.Call)
            and _call_name(node.func) == "integrity_problems"
            for node in ast.walk(fn)
        )
        reads_committed_map = (
            "ci-surfaces.yml" in segment or "cs.MANIFEST" in segment
        )
        for call in renders:
            stamp = _literal_str(_stamp_argument(call))
            if stamp and ISO_INSTANT_RE.search(stamp):
                if asserts_integrity:
                    found.append(
                        f"{filename}:{call.lineno}: `{fn.name}` renders the "
                        f"durations map at a literal stamp ({stamp!r}) and asserts "
                        "`integrity_problems` — the capture-age term reddens it on "
                        "a calendar date (#9127). Derive the stamp from "
                        "`tests/_freshness.py` or from the committed map.")
                if reads_committed_map:
                    found.append(
                        f"{filename}:{call.lineno}: `{fn.name}` renders the "
                        f"COMMITTED durations map at a literal stamp ({stamp!r}); "
                        "it can collide with a sweep's real basis date (#11602). "
                        "Derive it from the committed map (newest basis date + 1 "
                        "day, e.g. `_next_sweep_date` in tests/test_ci_timing.py).")
            if reads_committed_map:
                for kw in call.keywords:
                    if kw.arg != "sample_label":
                        continue
                    label = _literal_str(kw.value)
                    if label and ISO_DATE_RE.search(label):
                        found.append(
                            f"{filename}:{call.lineno}: `{fn.name}` labels a "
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
            or _PREFILTER_RE.search(text)
            or (
                _POSITIONAL_CALL_RE.search(text)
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
    good = (
        "from tests._freshness import fresh_iso, fresh_utc_z\n"
        "def test_ok():\n"
        "    record_graph_storage_reading(org, measured_at=fresh_iso())\n"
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
    assert violations_in_source(good) == []
    assert violations_in_source(synthetic_parse_input) == []


def test_the_guard_selects_files_by_its_prefilter(monkeypatch, tmp_path) -> None:
    """Non-vacuity for the prefilter and file selection (fail-open guard).

    Every other self-check bypasses `_test_files`; a regression in
    `_PREFILTER_RE` or the positional clause would silently stop the guard from
    OPENING a file whose only banned shape is a keyword, dict-key, or positional
    literal. Also pins that non-`test_` helper modules under `tests/` are scanned.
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
    for text in (keyword_only, dict_only):
        assert _PREFILTER_RE.search(text)
    (tmp_path / "test_keyword.py").write_text(keyword_only)
    (tmp_path / "test_dict.py").write_text(dict_only)
    (tmp_path / "test_positional.py").write_text(positional_only)
    (tmp_path / "helper_fixture.py").write_text(dict_only)
    (tmp_path / "prose_only.py").write_text("x = 1\n")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "TESTS_ROOT", tmp_path)
    selected = [p.name for p in _test_files()]
    assert selected == [
        "helper_fixture.py", "test_dict.py", "test_keyword.py",
        "test_positional.py",
    ], selected
