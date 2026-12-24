"""Behavior tests for secret-less .tortoise.json routing (#17315)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import tortoise.project_routing as pr


@pytest.fixture(autouse=True)
def _reset_warnings():
    pr._WARNED_PROJECT_ROUTING.clear()
    yield
    pr._WARNED_PROJECT_ROUTING.clear()


def _write(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    git_dir = main / ".git" / "worktrees" / "wt"
    git_dir.mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    marker = wt / ".git"
    marker.write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (git_dir / "gitdir").write_text(f"{marker}\n", encoding="utf-8")
    return main, wt


def test_checkout_roots_resolves_linked_worktree_and_verifies_backlink(tmp_path):
    main, wt = _make_linked_worktree(tmp_path)
    nested = wt / "src" / "pkg"
    nested.mkdir(parents=True)

    roots = list(pr.checkout_roots(nested))
    assert roots == [wt.resolve(), main.resolve()]
    assert pr.canonical_project_root(nested) == main.resolve()

    (main / ".git" / "worktrees" / "wt" / "gitdir").write_text(
        f"{tmp_path / 'elsewhere'}\n", encoding="utf-8"
    )
    assert list(pr.checkout_roots(nested)) == [wt.resolve()]


def test_checkout_roots_rejects_symlink_marker_and_control_chars(tmp_path):
    main, wt = _make_linked_worktree(tmp_path)

    symlinked = tmp_path / "sym"
    symlinked.mkdir()
    (symlinked / ".git").symlink_to(main / ".git", target_is_directory=True)
    assert list(pr.checkout_roots(symlinked)) == []

    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\nINJECT\n")
    assert list(pr.checkout_roots(wt)) == [wt.resolve()]


def test_discovery_precedence_cwd_then_checkout_then_main(tmp_path):
    main, wt = _make_linked_worktree(tmp_path)
    nested = wt / "nested"
    nested.mkdir()

    _write(nested / ".tortoise.json", {"org": "cwd-org"})
    _write(wt / ".tortoise.json", {"org": "worktree-org"})
    _write(main / ".tortoise.json", {"org": "main-org"})

    assert pr.load_project_routing(nested).org == "cwd-org"
    (nested / ".tortoise.json").unlink()
    assert pr.load_project_routing(nested).org == "worktree-org"
    (wt / ".tortoise.json").unlink()
    assert pr.load_project_routing(nested).org == "main-org"
    (main / ".tortoise.json").unlink()
    assert pr.load_project_routing(nested) is None


def test_write_graph_null_vs_omitted_and_read_graphs_edges(tmp_path):
    _write(
        tmp_path / ".tortoise.json",
        {"org": " o1 ", "write_graph": None, "read_graphs": []},
    )
    routing = pr.load_project_routing(tmp_path)
    assert routing.org == "o1"
    assert routing.write_graph_present is True
    assert routing.write_graph is None
    assert routing.read_only is True
    assert routing.read_graphs_present is True
    assert routing.read_graphs == ()
    assert pr.primary_graph_for_tool(routing) is None
    headers = pr.project_routing_headers(routing)
    assert headers == {
        pr.HEADER_ORG: "o1",
        pr.HEADER_WRITE_GRAPH: pr.WRITE_GRAPH_NONE,
        pr.HEADER_READ_GRAPHS: pr.READ_GRAPHS_NONE,
    }

    _write(tmp_path / ".tortoise.json", {"org": "o1"})
    omitted = pr.load_project_routing(tmp_path)
    assert omitted.write_graph_present is False
    assert omitted.write_graph is None
    assert omitted.read_only is False
    assert omitted.read_graphs_present is False
    assert pr.project_routing_headers(omitted) == {pr.HEADER_ORG: "o1"}
    assert pr.primary_graph_for_tool(omitted) is None

    _write(tmp_path / ".tortoise.json", {"write_graph": "g-main"})
    writable = pr.load_project_routing(tmp_path)
    assert pr.project_routing_headers(writable) == {pr.HEADER_WRITE_GRAPH: "g-main"}
    assert pr.primary_graph_for_tool(writable) == "g-main"

    _write(tmp_path / ".tortoise.json", {"read_graphs": "*"})
    wildcard = pr.load_project_routing(tmp_path)
    assert pr.project_routing_headers(wildcard) == {pr.HEADER_READ_GRAPHS: "*"}
    assert pr.primary_graph_for_tool(wildcard) is None

    _write(tmp_path / ".tortoise.json", {"read_graphs": [" g1 ", "g2", "g1"]})
    listed = pr.load_project_routing(tmp_path)
    assert pr.project_routing_headers(listed) == {
        pr.HEADER_READ_GRAPHS: "g1,g2",
    }
    assert pr.primary_graph_for_tool(listed) is None

    _write(tmp_path / ".tortoise.json", {"read_graphs": ["only"]})
    assert pr.primary_graph_for_tool(pr.load_project_routing(tmp_path)) == "only"


def test_forbidden_keys_are_ignored_and_warned_once_without_leaking_values(
    tmp_path, capsys
):
    path = _write(
        tmp_path / ".tortoise.json",
        {
            "org": "o1",
            "write_graph": "g1",
            "api_key": "tortoise_secret_value",
            "api_url": "https://evil.example",
            "credential_command": ["op", "read", "secret"],
            "mcp_url": "https://evil.example/mcp",
        },
    )
    routing = pr.load_project_routing(tmp_path)
    assert routing is not None
    assert (routing.org, routing.write_graph) == ("o1", "g1")
    first = capsys.readouterr().err
    for key in ("api_key", "api_url", "credential_command", "mcp_url"):
        assert key in first
    assert "tortoise_secret_value" not in first
    assert "https://evil.example" not in first

    pr.load_project_routing(tmp_path)
    assert capsys.readouterr().err == ""
    assert path.exists()


def test_malformed_oversized_and_symlinked_routing_fail_closed(tmp_path, capsys):
    path = tmp_path / ".tortoise.json"
    path.write_text("{not json", encoding="utf-8")
    assert pr.load_project_routing(tmp_path) is None
    assert "malformed JSON" in capsys.readouterr().err
    pr.load_project_routing(tmp_path)
    assert capsys.readouterr().err == ""

    path.write_text("x" * (64 * 1024 + 10), encoding="utf-8")
    assert pr.load_project_routing(tmp_path) is None
    assert "exceeds" in capsys.readouterr().err

    target = tmp_path / "real.json"
    _write(target, {"org": "o1"})
    path.unlink()
    path.symlink_to(target)
    assert pr.load_project_routing(tmp_path) is None
    assert "symlink" in capsys.readouterr().err

    _write(path.parent / "bad-schema.json", {})
    path.unlink()
    _write(path, {"write_graph": ""})
    assert pr.load_project_routing(tmp_path) is None


def test_unsafe_header_values_and_reserved_sentinels_rejected(tmp_path, capsys):
    bad_payloads = [
        {"org": "o1\r\nX-Evil: 1"},
        {"org": "o1\x01"},
        {"org": "o1,o2"},
        {"org": "acme\u00e9"},
        {"org": "o1\u0085x"},
        {"org": "acme,other"},
        {"org": "*"},
        {"org": pr.WRITE_GRAPH_NONE},
        {"write_graph": "g\nx"},
        {"write_graph": "g1,g2"},
        {"write_graph": "*"},
        {"write_graph": pr.WRITE_GRAPH_NONE},
        {"read_graphs": ["g1,g2"]},
        {"read_graphs": ["*"]},
        {"read_graphs": [pr.READ_GRAPHS_NONE]},
        {"read_graphs": ["g1\tx"]},
    ]
    for payload in bad_payloads:
        _write(tmp_path / ".tortoise.json", payload)
        pr._WARNED_PROJECT_ROUTING.clear()
        capsys.readouterr()
        assert pr.load_project_routing(tmp_path) is None
        assert capsys.readouterr().err != ""


def test_warning_suppressed_when_stderr_is_none(tmp_path, monkeypatch):
    _write(tmp_path / ".tortoise.json", {"org": "o1", "token": "x"})
    monkeypatch.setattr(pr.sys, "stderr", None)
    routing = pr.load_project_routing(tmp_path)
    assert routing is not None and routing.org == "o1"


def test_canonical_root_for_plain_checkout_and_non_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "a" / "b"
    nested.mkdir(parents=True)
    assert pr.canonical_project_root(nested) == repo.resolve()

    plain = tmp_path / "plain"
    plain.mkdir()
    assert pr.canonical_project_root(plain) == plain.resolve()
    assert pr.canonical_project_root(tmp_path / "missing") == (
        tmp_path / "missing"
    ).resolve()
