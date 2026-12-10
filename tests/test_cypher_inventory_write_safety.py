"""`tools/cypher_inventory.py --render` refuses every destination whose overwrite is
unrecoverable, and writes the ones that are safe.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), not a new suite. It replaces
`tests/test_13098_cypher_inventory.py` (5,045 lines, 138 tests, 83.35 s measured
locally), which torture-tested the census's classifier precedence, its `--json` /
`--markdown` verbs, the differential harness's diff semantics and ~1,300 lines of
git-probe permutations. Those are pins on a DEV TOOL's own bookkeeping: they red
when the tool is refactored and cannot name a customer-visible defect. What is kept
is the one class in that file that is category A under `#14948`'s own ruling — the
write path can DESTROY uncommitted work, silently and irreversibly:

* `--render <the source>` wrote the appendix over `CYPHER-INVENTORY.src.md` and then
  left the tool unable to grade OR repair the tree it had just written (§7 tells every
  lane to run this verb, so a mistyped path is the plausible route);
* `--render .git/config` exited 0 having written 144,193 bytes over a 92-byte
  repository config — `git ls-files` cannot see git metadata, so the tracked-path
  probe was blind to it by construction;
* any TRACKED path is an uncommitted edit away from being taken with it.

One test, three refusals and the positive control, because the invariant is one
sentence: *the renderer only writes where losing the old bytes is recoverable.*
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import cypher_inventory as census  # noqa: E402


def _scratch_repo(tmp_path: Path) -> Path:
    """A throwaway git work tree, so a regressed guard writes into `tmp_path` only."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def _stub_census() -> dict:
    """The `census()` shape `--render` reads — no tree walk, no git."""
    return {
        "sites": [], "prefixes": ("tortoise",), "files_scanned": 0,
        "files_with_sites": 0, "non_cypher_door_calls": 0, "partial": 0,
        "unparsed_files": [], "excluded_test_modules": 0, "ast_door_calls": 0,
    }


@pytest.fixture()
def scratch(tmp_path, monkeypatch):
    """A scratch repo with a rendered source, wired into the census module."""
    repo = _scratch_repo(tmp_path)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", src.name], check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census())
    return repo


def test_the_renderer_refuses_every_destination_whose_overwrite_is_unrecoverable(
    scratch, capsys
) -> None:
    """Source, git metadata and tracked paths are refused; a plain new path renders.

    Each of the three WAS a silent overwrite (measured in `#14625`'s review and
    re-stated in the deleted suite's docstrings), which is why they are one
    invariant rather than three rows: `--render` may only write where the previous
    bytes were not the only copy of anything.
    """
    repo = scratch

    # (a) the SOURCE itself — self-locking: `--check` then exits 1 (rows present) and
    # `--render` exits 2 (it refuses a rowed source), so nothing can repair the tree.
    source = repo / "CYPHER-INVENTORY.src.md"
    before = source.read_bytes()
    assert census.main(["--render", source.name]) == 2
    assert source.read_bytes() == before, "the SOURCE was rewritten — guard must refuse first"
    assert "over the SOURCE" in capsys.readouterr().err

    # (b) GIT METADATA — invisible to `git ls-files`, and unrecoverable once clobbered.
    config = repo / ".git" / "config"
    assert config.is_file(), "premise: `git init` wrote .git/config"
    before = config.read_bytes()
    assert census.main(["--render", ".git/config"]) == 2
    assert config.read_bytes() == before, "git metadata was rewritten — unrecoverable"
    assert "GIT METADATA" in capsys.readouterr().err

    # (c) any TRACKED path — a mistyped `--render docs/…` would take an uncommitted edit.
    tracked = repo / "tracked.md"
    tracked.write_text("# a tracked document\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", tracked.name], check=True)
    before = tracked.read_bytes()
    assert census.main(["--render", tracked.name]) == 2
    assert tracked.read_bytes() == before, "a TRACKED file was rewritten"
    assert "TRACKED path" in capsys.readouterr().err

    # (d) the POSITIVE CONTROL: a path that holds nothing worth keeping still renders,
    # so the guard is not just "refuse everything" and the test cannot pass vacuously.
    fresh = repo / "fresh.md"
    assert census.main(["--render", fresh.name]) == 0
    assert fresh.is_file() and fresh.read_text(encoding="utf-8").strip(), (
        "a plain untracked destination must still render — otherwise the three "
        "refusals above prove nothing about the guard's discrimination")
