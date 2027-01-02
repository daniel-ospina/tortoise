"""Contract tests for AST-driven ``record_postgres`` CI selection (agent-infra#5113).

Verifies that:
1. ``tools/select_record_postgres_tests.py`` discovers every marked test module
   via AST (without importing optional extras) and always places
   ``tests/test_9567_record_capstone.py`` strictly last (or omits it under
   ``--exclude-capstone`` while still failing closed if unmarked).
2. The selector fails closed when no files are marked or when the required
   capstone file loses its marker.
3. ``tests/conftest.py::pytest_collection_modifyitems`` keeps capstone items
   strictly last even when items arrive out of order.
4. ``.github/workflows/python-ci.yml``'s ``test-record-postgres`` job uses
   ``tools/select_record_postgres_tests.py --exclude-capstone`` plus explicit
   ``tests/test_9567_record_capstone.py`` and ``-m record_postgres`` so routine
   PRs never need to edit the human-gated workflow file.
5. Real pytest ``--collect-only -m record_postgres`` over the selected files
   collects cleanly, includes both single-function targets (without pulling
   unmarked sibling unit tests from those two files), includes both
   ``ARMED_LEG_FILES``, and places capstone items strictly last.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools.select_record_postgres_tests import (
    CAPSTONE_REL_PATH,
    file_has_record_postgres_marker,
    select_record_postgres_files,
)
from tools.select_record_postgres_tests import (
    main as selector_main,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_selector_discovers_all_marked_files_with_capstone_last():
    selected = select_record_postgres_files(REPO_ROOT)
    assert len(selected) >= 43, f"expected >= 43 record_postgres files, got {len(selected)}"
    assert selected[-1] == CAPSTONE_REL_PATH, (
        f"capstone must be strictly last, got {selected[-1]!r}"
    )
    assert selected.count(CAPSTONE_REL_PATH) == 1
    assert selected[:-1] == sorted(selected[:-1]), "non-capstone files must be sorted"

    without_capstone = select_record_postgres_files(REPO_ROOT, exclude_capstone=True)
    assert CAPSTONE_REL_PATH not in without_capstone
    assert without_capstone == selected[:-1]

    # Required armed-leg files from .github/scripts/record-postgres-leg-gate.py
    assert "tests/test_9078_record_written_by_production_path.py" in selected
    assert "tests/test_9555_narrative_carrier.py" in selected
    # Single-function decorated modules
    assert "tests/test_18042_decision_graph_record_fault_in.py" in selected
    assert "tests/test_17664_cold_exact_relevance.py" in selected
    # Skipif-combined modules
    assert "tests/test_14860_non_ulid_id_two_stores.py" in selected
    assert "tests/test_12894_record_cursor_live.py" in selected
    assert "tests/test_17666_connected_agent_pg_concurrency.py" in selected


def test_selector_fails_closed_when_empty_or_capstone_missing(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_unmarked.py").write_text("def test_ok():\n    assert True\n")

    with pytest.raises(RuntimeError, match="no test files carrying"):
        select_record_postgres_files(tmp_path)
    assert selector_main([str(tmp_path)]) == 1

    (tests_dir / "test_marked_only.py").write_text(
        "import pytest\npytestmark = pytest.mark.record_postgres\n"
    )
    with pytest.raises(RuntimeError, match=r"missing pytest\.mark\.record_postgres"):
        select_record_postgres_files(tmp_path)
    assert selector_main(["--exclude-capstone", str(tmp_path)]) == 1

    (tests_dir / "test_9567_record_capstone.py").write_text(
        "import pytest\n@pytest.mark.record_postgres\ndef test_cap():\n    pass\n"
    )
    selected = select_record_postgres_files(tmp_path)
    assert selected == ["tests/test_marked_only.py", CAPSTONE_REL_PATH]
    assert select_record_postgres_files(tmp_path, exclude_capstone=True) == [
        "tests/test_marked_only.py"
    ]
    assert selector_main(["--exclude-capstone", str(tmp_path)]) == 0


def test_ast_detector_ignores_comments_and_unmarked_files(tmp_path):
    f_comment = tmp_path / "test_comment_only.py"
    f_comment.write_text("# pytest.mark.record_postgres\ndef test_plain(): pass\n")
    assert not file_has_record_postgres_marker(f_comment)

    f_func = tmp_path / "test_func_marked.py"
    f_func.write_text(
        "import pytest\n@pytest.mark.record_postgres\ndef test_pg(): pass\n"
    )
    assert file_has_record_postgres_marker(f_func)


def test_conftest_hook_pins_capstone_strictly_last():
    from tests.conftest import pytest_collection_modifyitems

    a = SimpleNamespace(path=REPO_ROOT / "tests/test_9567_record_capstone.py", name="cap_1")
    b = SimpleNamespace(path=REPO_ROOT / "tests/test_alpha.py", name="alpha_1")
    c = SimpleNamespace(path=REPO_ROOT / "tests/test_9567_record_capstone.py", name="cap_2")
    d = SimpleNamespace(path=REPO_ROOT / "tests/test_zeta.py", name="zeta_1")
    items = [a, b, c, d]
    pytest_collection_modifyitems(None, None, items)
    assert [i.name for i in items] == ["alpha_1", "zeta_1", "cap_1", "cap_2"]


def test_python_ci_uses_record_postgres_selector_and_marker():
    wf = yaml.safe_load((REPO_ROOT / ".github/workflows/python-ci.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["test-record-postgres"]["steps"]
    leg_steps = [
        s for s in steps if str(s.get("name", "")).startswith("Run the record's Postgres legs")
    ]
    assert len(leg_steps) == 1, f"expected 1 Run the record's Postgres legs step, got {len(leg_steps)}"
    run_script = str(leg_steps[0].get("run", ""))
    assert "python3 tools/select_record_postgres_tests.py --exclude-capstone" in run_script
    assert CAPSTONE_REL_PATH in run_script
    assert "-m record_postgres" in run_script
    assert "tests/test_16154_empty_issue_lookup.py" not in run_script


def test_pytest_collect_only_record_postgres_matches_contract():
    non_capstone = select_record_postgres_files(REPO_ROOT, exclude_capstone=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *non_capstone,
            CAPSTONE_REL_PATH,
            "-m",
            "record_postgres",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"pytest --collect-only failed:\n{proc.stdout}\n{proc.stderr}"
    nodeids = [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith("tests/") and "::" in line
    ]
    assert nodeids, "no tests collected under -m record_postgres"

    # Both single-function targets collected, unmarked sibling tests in those files excluded
    assert any(
        n == "tests/test_18042_decision_graph_record_fault_in.py::test_postgres_record_decision_graph_fault_in"
        for n in nodeids
    )
    fault_in_nodes = [
        n for n in nodeids if n.startswith("tests/test_18042_decision_graph_record_fault_in.py::")
    ]
    assert fault_in_nodes == [
        "tests/test_18042_decision_graph_record_fault_in.py::test_postgres_record_decision_graph_fault_in"
    ]
    cold_rel_nodes = [
        n for n in nodeids if n.startswith("tests/test_17664_cold_exact_relevance.py::")
    ]
    assert cold_rel_nodes and all(
        "::test_point_space_sql_projection[" in n for n in cold_rel_nodes
    )

    # Required armed leg files collected
    assert any(n.startswith("tests/test_9078_record_written_by_production_path.py::") for n in nodeids)
    assert any(n.startswith("tests/test_9555_narrative_carrier.py::") for n in nodeids)

    # Capstone items strictly at the tail, collected exactly once
    capstone_indices = [
        i for i, n in enumerate(nodeids) if n.startswith(f"{CAPSTONE_REL_PATH}::")
    ]
    assert capstone_indices, "capstone tests were not collected"
    assert capstone_indices == list(range(len(nodeids) - len(capstone_indices), len(nodeids))), (
        "all capstone tests must appear strictly last in collection order"
    )
    assert len(nodeids) == len(set(nodeids)), "duplicate test nodeids collected"
