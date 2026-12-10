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

The refusals are one test at the largest sensible grain, because the invariant is one
sentence: *the renderer only writes where losing the old bytes is recoverable.* The
BYPASS arms below are separate tests on purpose — each one `#14625` measured as a live
route to the write that no other guard sees, and `#14948`'s own category table puts
"a bypass — a PR or an agent can defeat a gate" in category A unconditionally:
inherited `GIT_DIR` / `GIT_INDEX_FILE`, a second NAME for git metadata (a hardlink),
a case-varied `.GIT` component, a tracking probe that cannot answer (a non-zero exit is
NOT a permit), and a scrub list that drifts from `tools/lane_stash.py`'s.
`docs/ONTOLOGY.md` was read before deleting: none of the deleted file held an ontology
invariant.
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


# --------------------------------------------------------------------------- #
# BYPASS ARMS (#14625) — each is a measured route PAST the guards above.
# --------------------------------------------------------------------------- #


def test_the_guards_are_not_defeated_by_an_INHERITED_GIT_DIR(scratch, monkeypatch, capsys):
    """An exported `GIT_DIR` must not make the probe describe ANOTHER repository.

    Measured at `4019fa5` from the tool's own bytes: with `GIT_DIR=<other>` and the
    destination an intact `--separate-git-dir` config, `--render` exited **0** and wrote
    145,745 bytes over 92, after which `git rev-parse --git-dir` answered 128 ("bad
    config line 1"). The same layout with a CLEAN env was refused — git exports `GIT_DIR`
    into hooks, and CI exports it routinely, so the environment was the whole hole.
    """
    meta = scratch.parent / "meta"
    repo = scratch.parent / "sgrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", f"--separate-git-dir={meta}", str(repo)], check=True)
    other = scratch.parent / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)

    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census())

    config = meta / "config"
    assert config.is_file(), "premise: this layout's metadata lives OUTSIDE the tree"
    before = config.read_bytes()
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert "GIT_DIR" not in census._git_env(), (
        "premise: the scrubber must drop the variable under test")
    rc = census.main(["--render", str(config)])
    assert rc == 2, (
        f"an inherited GIT_DIR must not retarget the metadata probe — pre-fix this "
        f"exited 0 having overwritten the intact config; got {rc}")
    assert config.read_bytes() == before, (
        "the render landed on git metadata because the probe answered about the "
        "repository `GIT_DIR` named instead of the destination's own")
    capsys.readouterr()


def test_the_tracked_path_guard_is_not_defeated_by_an_INHERITED_GIT_INDEX_FILE(
    scratch, monkeypatch, capsys
):
    """`git ls-files` reads the index `GIT_INDEX_FILE` names, so that index must not answer.

    Measured at `4019fa5`: `--render <tracked doc>` with `GIT_INDEX_FILE=<scratch>`
    exited **0** and wrote 145,745 bytes over 14, while the same destination with a clean
    env was refused. That is the self-locking corruption the refusal message describes —
    the rendered document is never committed, so nothing restores the tracked file.
    """
    repo = scratch
    (repo / "docs").mkdir(exist_ok=True)
    tracked = repo / "docs" / "TRACKED.md"
    tracked.write_text("# a tracked doc\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    before = tracked.read_bytes()
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo.parent / "junk.idx"))
    assert "GIT_INDEX_FILE" not in census._git_env(), (
        "premise: the scrubber must drop the variable under test")
    rc = census.main(["--render", "docs/TRACKED.md"])
    assert rc == 2, (
        "a tracked destination must be refused whatever index the caller's env names — "
        f"pre-fix this exited 0 having overwritten it; got {rc}")
    assert tracked.read_bytes() == before, (
        "the tracked document was overwritten because the probe read a FOREIGN index")
    assert "TRACKED path" in capsys.readouterr().err


def test_a_HARDLINK_to_git_metadata_is_refused(scratch, capsys):
    """A second NAME for the metadata satisfies every path-based guard — the link count is the tell.

    `ln -f <repo>/.git/config /tmp/x/doc.md` gives ONE inode TWO names: the destination
    carries no `.git` component, is untracked, and sits in no repository. Measured at
    `059a0382` with every other guard in place: rc **0**, and the repository's 92-byte
    config became 391,249 bytes. `Path.resolve()` cannot see it — it follows symlinks,
    and a hardlink is not one.
    """
    repo = scratch
    config = repo / ".git" / "config"
    assert config.is_file(), "premise: the scratch repo carries its own config"
    outside = repo.parent / "outside"
    outside.mkdir(exist_ok=True)
    hard = outside / "doc.md"
    os.link(config, hard)
    assert hard.stat().st_nlink == 2, "premise: ONE inode under TWO names"
    before = config.read_bytes()
    rc = census.main(["--render", str(hard)])
    assert rc == 2, (
        "`--render` must refuse a destination that is a second name for git metadata — "
        f"pre-fix this exited 0 and the write landed THROUGH the link; got {rc}")
    assert config.read_bytes() == before, (
        "the repository's config was overwritten through a hardlink")
    err = capsys.readouterr().err
    assert "hard" in err.lower() and "link" in err.lower(), (
        f"the refusal must name the property it refused on (the link count); stderr:\n{err}")


def test_an_UPPERCASE_dot_GIT_component_is_refused(scratch, capsys):
    """`.GIT/config` is the same directory on a case-insensitive filesystem (macOS default).

    A round-3 reviewer found this arm missing: `part.lower() == ".git"` is what makes the
    guard case-insensitive, and `grep -c '.GIT'` in the tool answered **0**, so reverting
    `part.lower()` to `part` left every test green while re-opening the fail-open on every
    case-insensitive checkout.
    """
    repo = scratch
    target = repo / ".GIT" / "config"
    assert ".GIT" in target.parts and ".git" not in target.parts, (
        "premise: the component is upper-case, so only a case-insensitive test sees it")
    rc = census.main(["--render", ".GIT/config"])
    assert rc == 2, (
        f"a `.GIT` component is git metadata and must be refused — got {rc}")
    assert not target.exists(), "the render created `.GIT/config`"
    assert "GIT METADATA" in capsys.readouterr().err


def test_an_UNANSWERABLE_tracking_probe_is_REFUSED_not_read_as_untracked(scratch, monkeypatch, capsys):
    """Only git's own ANSWER is a permit; a non-zero exit is not.

    The documented non-match is exit **1**; three measured states answer **128** (corrupt
    index, unreadable index, an index that is a directory). The guard used to read EVERY
    non-zero exit as "untracked", so `--render` over a TRACKED path in a checkout whose
    index was unreadable WROTE at exit 0.
    """
    repo = scratch
    target = repo / "docs" / "unanswerable.md"
    target.parent.mkdir(exist_ok=True)
    real_run = census.subprocess.run

    def fake_run(cmd, **kwargs):
        if list(cmd[:2]) == ["git", "ls-files"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=128, stdout="",
                stderr="fatal: .git/index: index file smaller than expected\n",
            )
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(census.subprocess, "run", fake_run)
    rc = census.main(["--render", target.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a tracking probe that cannot answer must exit 2 (could not run); got {rc} — 0 "
        "means it was read as 'untracked', which is how the write landed")
    err = capsys.readouterr().err
    assert "for tracking" in err and "could not probe" in err, (
        f"the refusal must name the TRACKING probe; stderr:\n{err}")
    assert "exited 128" in err, f"the refusal must carry git's own exit code; stderr:\n{err}"
    assert not target.exists(), "the guard must refuse before writing"


def test_the_retargeting_scrub_list_is_the_one_lane_stash_also_uses():
    """ONE list, not a seventh copy: `tools/lane_stash.py` carries the same set.

    Two hand-maintained copies drift the moment git adds a variable or one is extended,
    and this module's list decides whether a DESTRUCTIVE guard can be retargeted.
    """
    from tools import lane_stash

    assert set(census._GIT_RETARGETING_ENV) == set(lane_stash._RETARGETING_ENV), (
        "the metadata/tracked-path guards and lane_stash must scrub the same GIT_* "
        f"retargeting set; census={sorted(census._GIT_RETARGETING_ENV)} "
        f"lane_stash={sorted(lane_stash._RETARGETING_ENV)}")


# --------------------------------------------------------------------------- #
# BOUNDARY-WALK ARMS (#14625 rounds 10-12) — the guard asks EVERY boundary, not
# just ROOT and the destination. Each was a MEASURED fail-open: `--render` at
# exit 0 over content a repository's index AND HEAD both hold.
# --------------------------------------------------------------------------- #


def _commit(repo: Path, *extra: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "msg", *extra],
        check=True,
    )


def test_a_repository_BETWEEN_ROOT_and_the_destination_cannot_permit_what_it_tracks(
    scratch, monkeypatch, capsys
):
    """Asking only ROOT and the destination misses every boundary BETWEEN them.

    Round 7 fixed the destination's own repository, round 8 added ROOT. The shape both
    miss: `ROOT/inner` tracks `deeper/docs/DOC.md`, `ROOT/inner/deeper` is a second
    repository whose commit does NOT name it, and ROOT does not track it either — so
    both named halves answer "untracked" and `--render` replaced 11 bytes that
    `inner`'s index AND HEAD both hold, at rc 0 with no stderr.
    """
    repo = scratch
    inner = repo / "inner"
    keeper = inner / "deeper" / "docs" / "DOC.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(inner), "add", "--", "deeper/docs/DOC.md"], check=True)
    _commit(inner)

    deeper = inner / "deeper"
    # ⛔ The DEEPER repository gets a commit that does NOT name the keeper — and NOT via
    # `git add -A`, which would put the keeper in THIS index and make the destination
    # half refuse for the wrong reason (the vacuous-fixture trap).
    subprocess.run(["git", "-C", str(deeper), "init", "-q"], check=True)
    (deeper / "placeholder.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(deeper), "add", "--", "placeholder.txt"], check=True)
    _commit(deeper)

    # ALL THREE HALVES OF THE PREMISE MEASURED: only the INTERMEDIATE repository knows it.
    def tracked(cwd: Path, path: str) -> int:
        return subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", path],
            cwd=cwd, capture_output=True, text=True, env=census._git_env(),
        ).returncode

    assert tracked(repo, "inner/deeper/docs/DOC.md") == 1, "premise: ROOT does not track it"
    assert tracked(inner, "deeper/docs/DOC.md") == 0, (
        "premise: the INTERMEDIATE repository must track it, or there is nothing to refuse")
    assert tracked(deeper, "docs/DOC.md") == 1, (
        "premise: the destination's OWN repository must not name it")

    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"an INTERMEDIATE repository must not permit what it tracks; got {rc} — asking "
        "only ROOT and the destination misses every boundary between them")
    assert "TRACKED path" in capsys.readouterr().err
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the guard asked two providers and the "
        "repository that tracks the path was neither of them")


def test_a_repository_ABOVE_an_OUT_of_ROOT_destination_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """The walk must not be skipped for a destination OUTSIDE `ROOT`.

    The walk was built INSIDE `if rel is not None:` — so this shape took the other
    branch, produced exactly ONE provider, and one `git -C` answers from the INNERMOST
    repository git discovers (`--error-unmatch` is a membership test on the CURRENT
    repository's index; it does not search ancestors). `--render` exited **0** and
    replaced content the OUTER repository's index AND HEAD both hold.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    peer = tmp_path / "peer"  # the OUTER repository: NOT ROOT, which is the whole point
    keeper = peer / "inner" / "deeper" / "docs" / "DOC.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(peer), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(peer), "add", "--", "inner/deeper/docs/DOC.md"], check=True)
    _commit(peer)

    deeper = peer / "inner" / "deeper"
    subprocess.run(["git", "-C", str(deeper), "init", "-q"], check=True)
    (deeper / "placeholder.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(deeper), "add", "--", "placeholder.txt"], check=True)
    _commit(deeper)

    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census())

    # THE PREMISE THAT MAKES THIS ARM GRADES THE `rel is None` BRANCH AT ALL.
    with pytest.raises(ValueError):
        keeper.relative_to(repo)

    def tracked(cwd: Path, path: str) -> int:
        return subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", path],
            cwd=cwd, capture_output=True, text=True, env=census._git_env(),
        ).returncode

    assert tracked(peer, "inner/deeper/docs/DOC.md") == 0, (
        "premise: the OUTER repository must track the destination")
    assert tracked(deeper, "docs/DOC.md") == 1, (
        "premise: the destination's own repository must not name it")

    before = keeper.read_bytes()
    rc = census.main(["--render", str(keeper)])
    assert rc == 2, (
        f"a repository ABOVE the destination must not permit what it tracks; got {rc} — "
        "the walk ran only when the destination sat under ROOT, so an OUTSIDE-ROOT "
        "destination asked ONE provider and that provider is the INNERMOST repository")
    assert "TRACKED path" in capsys.readouterr().err
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the guard asked only the destination's own "
        "repository, and the repository that tracks the path was above it")


def test_the_boundary_walk_reaches_and_PASSES_root() -> None:
    """ROOT must stay IN the walk — a ROOT stop is what created the exemption.

    `#14625` round 12: with the walk stopping AT ROOT, a `.git` entry ON ROOT that the
    probe could not read was skipped and the answer became the repository ABOVE it
    (rc 1, a permit), so `--render` replaced ROOT's committed bytes at rc 0 with empty
    stderr.

    ⚠️ SCOPE, stated because it is a SOURCE pin and not the behavioural arm that was
    deleted: it catches the two SPELLINGS the round-12 fix removed, not every way a
    `ROOT` stop can be written (a `break` guarded by `cursor == ROOT` passes it). The
    failure mode itself still has an independent BEHAVIOURAL witness —
    `test_an_UNANSWERABLE_tracking_probe_is_REFUSED_not_read_as_untracked` refuses the
    dangling-`.git`-on-ROOT shape for the same reason (measured: with a `break` mutant
    the render is still refused at rc 2 and the bytes are preserved), so this is
    defence-in-depth erosion rather than a live fail-open. Stated rather than left
    implied covered.
    """
    source = (ROOT / "tools" / "cypher_inventory.py").read_text(encoding="utf-8")
    assert "and cursor != ROOT" not in source and "while cursor != ROOT" not in source, (
        "the boundary walk stops at ROOT again — that stop is what made a dangling "
        "`.git` entry on ROOT read as a PERMIT (#14625 round 12). Keep ROOT in the walk")


# --------------------------------------------------------------------------- #
# `--check` can PASS and can FAIL — the drift gate is not a no-op.
# --------------------------------------------------------------------------- #


def test_check_passes_on_the_tracked_source_and_reds_on_a_drifted_pin(tmp_path) -> None:
    """`check()` grades the tracked doc, and it CAN red — both directions, one grain.

    ⛔ WHY THIS EXISTS (`#14948` wave 2 review, P1). This file's justification for
    deleting the 5,045-line census suite says, in two places, *"the document is still
    graded — by `tools/cypher_inventory.py --check`, a TOOL step in
    `cypher-diff.yml`"*. No surviving test CALLED it: the only importer of the module
    under `tests/` exercised `--render`. A parser or comparator regression that made
    `check()` answer 0 would leave `CYPHER-INVENTORY.src.md` ungraded with
    `cypher-diff` green — the no-op-gate class, where the guard runs and protects
    nothing.

    ⛔ THE PASS ARM IS THE TRACKED SOURCE, not a synthetic document, because the
    synthetic version proves only that the comparator is wired to itself: the reading
    that matters is "the 25 pins this tree SHIPS agree with the tree that ships them",
    which is exactly what the CI step asserts on a matching PR. `check()` is a pure
    function (`check(doc, result)`), so the reading costs one census walk and no
    process, no git and no DB.

    ⛔ THE FAIL ARM IS A MUTATED PIN, at the largest grain: one pin, off by one, in a
    `tmp_path` copy. A document whose pin disagrees with the tool is the drift the gate
    exists to name (exit **1**); "could not run" is **2** and is a different verdict, so
    answering 0 or 2 here is a fail-open in a test that is about being able to fail.
    """
    tracked = ROOT / "docs" / "architecture" / "CYPHER-INVENTORY.src.md"
    # The same call `--check` makes (`census(("tortoise",))` — the PRODUCT surface; the
    # pins are not an `--all-surface` reading, which `main()` refuses for this verb).
    result = census.census(("tortoise",))
    assert census.check(tracked, result) == 0, (
        "the tracked source's pinned counts do not match this tree. Re-cut the pins with "
        "`uv run python tools/cypher_inventory.py --render <tmp>` (never paste the "
        "appendix back) — the CI step `cypher-diff.yml` reads the same verb")

    text = tracked.read_text(encoding="utf-8")
    pin = census.PINNED.search(text)
    assert pin, (
        "the tracked source carries no `<!-- cypher-inventory:<key> = <n> -->` pin at "
        "all, so the mutation below would have nothing to move — and the green above "
        "would be a document with no pins to grade")
    drifted = tmp_path / "CYPHER-INVENTORY.drifted.md"
    drifted.write_text(
        text[: pin.start()]
        + f"<!-- cypher-inventory:{pin.group(1)} = {int(pin.group(2)) + 1} -->"
        + text[pin.end():],
        encoding="utf-8",
    )
    rc = census.check(drifted, result)
    assert rc == 1, (
        f"`check()` answered {rc} on a copy whose `{pin.group(1)}` pin is off by one — "
        "0 is a FALSE PASS over a wrong number (the one thing this verb exists to "
        "refuse) and 2 claims the document cannot be graded at all")
