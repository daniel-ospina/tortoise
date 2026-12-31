"""Hermetic tests for .github/scripts/check-migration-append-only (#1095).

Builds fixture git repos and drives the SHARED script via subprocess so the
test exercises the shipped logic (not a Python copy). Two modes:
- prefix: duplicate prefixes + non-conforming filenames
- diff: append-only (M/R/D rejected, A allowed) against a base SHA
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "scripts" / "check-migration-append-only"
_FIXTURE_TMP = None


def _tmp() -> Path:
    global _FIXTURE_TMP
    if _FIXTURE_TMP is None:
        _FIXTURE_TMP = Path(tempfile.mkdtemp(prefix="migration-append-only-"))
    return _FIXTURE_TMP


FIXTURES = _tmp()

MIG = 'supabase/migrations'


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _make_repo(base_migrations: list[str]) -> Path:
    """Create a fixture repo with an initial commit containing base migrations."""
    d = FIXTURES / "repo"
    if d.exists():
        subprocess.run(["rm", "-rf", str(d)], check=True)
    d.mkdir(parents=True)
    _git(d, "init", "-q", "-b", "main")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    (d / MIG).mkdir(parents=True)
    for f in base_migrations:
        (d / MIG / f).write_text("-- base\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "base")
    return d


def _run_script(mode: str, repo: Path, base_sha: str | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["DRIFT_REPO"] = str(repo)
    if base_sha:
        env["DRIFT_BASE_SHA"] = base_sha
    return subprocess.run(
        ["bash", str(SCRIPT), mode],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )


def test_prefix_duplicates_rejected():
    d = _make_repo(["0012_a.sql", "0012_b.sql"])
    r = _run_script("prefix", d)
    assert r.returncode == 1, r.stdout
    assert "0012" in r.stdout


def test_prefix_unique_ok():
    d = _make_repo(["0001_a.sql", "20260813000001_b.sql"])
    r = _run_script("prefix", d)
    assert r.returncode == 0, r.stderr


def test_prefix_non_conforming_rejected():
    d = _make_repo(["0001_a.sql", "scratch.sql"])
    r = _run_script("prefix", d)
    assert r.returncode == 1, r.stdout
    assert "scratch.sql" in r.stdout


def test_diff_modified_base_migration_rejected():
    d = _make_repo(["0001_a.sql"])
    base = _git_sha(d)
    (d / MIG / "0001_a.sql").write_text("-- changed\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "edit")
    r = _run_script("diff", d, base)
    assert r.returncode == 1, r.stdout
    assert "0001_a.sql" in r.stdout


def test_diff_deleted_base_migration_rejected():
    d = _make_repo(["0001_a.sql"])
    base = _git_sha(d)
    (d / MIG / "0001_a.sql").unlink()
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "delete")
    r = _run_script("diff", d, base)
    assert r.returncode == 1, r.stdout
    assert "0001_a.sql" in r.stdout


def test_diff_renamed_base_migration_rejected():
    d = _make_repo(["0001_a.sql"])
    base = _git_sha(d)
    (d / MIG / "0001_a.sql").rename(d / MIG / "20260813000099_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename")
    r = _run_script("diff", d, base)
    assert r.returncode == 1, r.stdout


def test_diff_added_migration_allowed():
    d = _make_repo(["0001_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_new.sql").write_text("-- new\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "add")
    r = _run_script("diff", d, base)
    assert r.returncode == 0, r.stderr


def test_diff_same_pr_added_then_edited_allowed():
    # A file ADDED in this PR (not in base) may be edited pre-merge.
    d = _make_repo(["0001_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_new.sql").write_text("-- new v1\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "add v1")
    (d / MIG / "20260813000099_new.sql").write_text("-- new v2 (fix)\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "fix own new migration")
    r = _run_script("diff", d, base)
    assert r.returncode == 0, r.stderr


def test_diff_missing_base_sha_exit_2():
    d = _make_repo(["0001_a.sql"])
    r = _run_script("diff", d)
    assert r.returncode == 2, r.stdout


def _git_sha(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


# ── #1235: pure-prefix rename of a PROVABLY UNAPPLIED migration is allowed ──
# (token present → Management API stub says old version NOT applied)
# #2240 widens it: the prod state is the authority, so the rename MAY also edit
# content — which is what the drift gate's "re-land as a FORWARD migration"
# remedy does when it corrects the file's self-referencing header.


def _stub_curl(
    versions: list[str],
    http_code: int = 201,
    names: dict[str, str] | None = None,
) -> Path:
    r"""Write a stub curl returning the fixture remote migration rows.

    `names` carries the recorded `schema_migrations.name` per version (the CLI's
    parse of `^<version>_<name>\.sql$`); an unlisted version records an EMPTY
    name, the shape a row written by older tooling has.
    """
    stub = FIXTURES / "stub-curl-append.sh"
    rows = "".join(
        '{{"version":"{}","name":"{}"}},'.format(v, (names or {}).get(v, ""))
        for v in versions
    ).rstrip(",")
    body = f"[{rows}]"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf \'%s\\n{http_code}\\n\' \'{body}\'\n'
    )
    stub.chmod(0o755)
    return stub


def _run_script_with_token(
    mode: str,
    repo: Path,
    base_sha: str,
    versions: list[str],
    extra_env: dict[str, str] | None = None,
    names: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    stub = _stub_curl(versions, names=names)
    env = dict(os.environ)
    env["DRIFT_REPO"] = str(repo)
    env["DRIFT_BASE_SHA"] = base_sha
    env["DRIFT_CURL"] = str(stub)
    env["DRIFT_API_URL"] = "https://api.supabase.invalid"
    env["DRIFT_TOKEN"] = "test-token"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), mode],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )


def test_diff_unapplied_rename_allowed_with_token():
    # Old version 20260813000099 is NOT in the remote applied set → the pure
    # prefix rename is the #1235 exception and must be ALLOWED.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename unapplied")
    r = _run_script_with_token("diff", d, base, versions=["0001"])
    assert r.returncode == 0, r.stdout
    assert "exception" in r.stdout.lower(), r.stdout


def test_diff_unapplied_renumber_with_edited_content_allowed():
    # #2240: the drift gate's remedy is "re-land its DDL as a FORWARD migration",
    # which corrects the file's own self-referencing header — i.e. a rename that
    # ALSO edits content. A FORWARD prefix rename of an unapplied version has no
    # schema_migrations row and sorts after REMOTE_MAX, so it cannot diverge prod
    # and must not be blocked. A realistic migration body keeps the similarity
    # high enough for git to report R<sim> (as the live R092 case does).
    body = (
        "-- Migration 20260813000099: metering capture tokens (#2240)\n"
        + "\n".join(
            f"-- explanatory line {i} about the CAPTURE lane workload"
            for i in range(12)
        )
        + "\nCREATE TABLE IF NOT EXISTS t (id int);\n"
    )
    d = _make_repo(["20260813000099_a.sql"])
    (d / MIG / "20260813000099_a.sql").write_text(body)
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "realistic base")
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    (d / MIG / "20260813100100_a.sql").write_text(
        body.replace("20260813000099", "20260813100100")
        + "-- re-landed forward (#2240)\n"
    )
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "renumber unapplied, header corrected")
    r = _run_script_with_token("diff", d, base, versions=["0001"])
    assert r.returncode == 0, r.stdout
    assert "exception" in r.stdout.lower(), r.stdout


def test_diff_applied_renumber_with_edited_content_still_blocked():
    # The safety property the byte-identity gate was reaching for is kept by the
    # PROD STATE test instead: if the old version IS applied, no rename —
    # identical or edited — may pass. Both directions are asserted.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    body = (d / MIG / "20260813100100_a.sql").read_text()
    (d / MIG / "20260813100100_a.sql").write_text(body + "-- edited\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "renumber applied, edited")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_diff_applied_rename_still_blocked_with_token():
    # Old version IS applied in prod (stub lists it) → rename must stay blocked.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename applied")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout
    assert "20260813000099_a.sql" in r.stdout or "20260813100100_a.sql" in r.stdout


def test_diff_applied_duplicate_prefix_peer_rename_allowed():
    # #9698 deadlock repair: when two base-tree migrations share a prefix that is
    # already in prod's applied set, the drift-gate remedy keeps the applied
    # sibling at old_ver and forward-renames the duplicate peer. The old version
    # is applied, so the both-endpoints-unapplied exemption alone refuses it.
    # prod's row NAMES the sibling it ran (`20260813000099_a.sql`), so the
    # exemption can tell the applied file from the never-applied duplicate.
    d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_b.sql").rename(d / MIG / "20260813100100_b.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename duplicate peer")
    r = _run_script_with_token(
        "diff", d, base, versions=["20260813000099"],
        names={"20260813000099": "a"},
    )
    assert r.returncode == 0, r.stdout
    assert "exception" in r.stdout.lower(), r.stdout
    # The peer path is an APPLIED version: its notice must not claim the version
    # has no schema_migrations row, and it must name the surviving sibling.
    assert "provably-unapplied" not in r.stdout.lower(), r.stdout
    assert "20260813000099_a.sql" in r.stdout, r.stdout


def test_diff_applied_duplicate_prefix_peer_rename_blocked_for_bad_destinations():
    # The peer clause only relaxes the OLD-version-applied gate; the destination
    # rules still apply. A backward prefix, a same-version relabel, a non-.sql
    # destination, and a destination prod already ran all stay violations.
    for name, dest in [
        ("backward", "20260813000050_b.sql"),
        ("relabel", "20260813000099_b.sql.bak"),
        ("non-sql", "20260813100100_b.txt"),
    ]:
        d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
        base = _git_sha(d)
        (d / MIG / "20260813000099_b.sql").rename(d / MIG / dest)
        _git(d, "add", "-A")
        _git(d, "commit", "-q", "-m", f"duplicate peer rename: {name}")
        r = _run_script_with_token(
            "diff", d, base, versions=["20260813000099"],
            names={"20260813000099": "a"},
        )
        assert r.returncode == 1, f"{name}: {r.stdout}"

    d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_b.sql").rename(d / MIG / "20260813100100_b.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "duplicate peer rename: applied destination")
    r = _run_script_with_token(
        "diff", d, base, versions=["20260813000099", "20260813100100"],
        names={"20260813000099": "a", "20260813100100": "b"},
    )
    assert r.returncode == 1, r.stdout


def test_diff_applied_duplicate_prefix_applied_sibling_rename_blocked():
    # The mirror image of the deadlock repair: prod ran `_b`, so renaming `_b`
    # forward leaves the NEVER-APPLIED `_a` owning an applied version (skipped by
    # every already-migrated env) and re-runs the applied DDL at the destination.
    # The exemption must not admit it (#1001).
    d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_b.sql").rename(d / MIG / "20260813100100_b.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename the APPLIED sibling forward")
    r = _run_script_with_token(
        "diff", d, base, versions=["20260813000099"],
        names={"20260813000099": "b"},
    )
    assert r.returncode == 1, r.stdout
    assert "20260813000099_b.sql" in r.stdout or "20260813100100_b.sql" in r.stdout


def test_diff_applied_duplicate_prefix_unnamed_row_grants_no_exemption():
    # A row with no recorded name cannot identify which sibling prod ran, so the
    # exemption fails closed rather than guessing (either guess can drop a
    # migration or re-run an applied one).
    d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_b.sql").rename(d / MIG / "20260813100100_b.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename with an unnamed applied row")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout


def test_diff_applied_duplicate_prefix_nested_sibling_grants_no_exemption():
    # The Supabase CLI applies the TOP-LEVEL `supabase/migrations/*.sql` files
    # only, so a nested file that shares the prefix (even one matching the
    # recorded name byte-for-byte) is not the applied migration and cannot own
    # the applied version.
    d = _make_repo(["20260813000099_a.sql"])
    (d / MIG / "sub").mkdir(parents=True)
    (d / MIG / "sub" / "20260813000099_a.sql").write_text("-- nested\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "nested sibling")
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename with only a nested sibling left")
    r = _run_script_with_token(
        "diff", d, base, versions=["20260813000099"],
        names={"20260813000099": "a"},
    )
    assert r.returncode == 1, r.stdout


def test_diff_applied_duplicate_prefix_non_sql_sibling_grants_no_exemption():
    # An unchanged NON-.sql file sharing the prefix is not a migration the CLI
    # can apply, so it does not own the applied version; exempting the rename on
    # it would drop the applied version's migration from the tree entirely.
    d = _make_repo(["20260813000099_a.sql", "20260813000099_notes.txt"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename on non-sql sibling")
    r = _run_script_with_token(
        "diff", d, base, versions=["20260813000099"],
        names={"20260813000099": "notes"},
    )
    assert r.returncode == 1, r.stdout
    assert "20260813100100_a.sql" in r.stdout, r.stdout


def test_diff_applied_duplicate_prefix_peer_rename_blocked_when_no_sibling_left():
    # Both files at the applied prefix moved away: no unchanged sibling owns
    # old_ver in HEAD any more, so the repair is refused.
    d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    (d / MIG / "20260813000099_b.sql").rename(d / MIG / "20260813100200_b.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename both duplicates")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout
    assert "20260813100100_a.sql" in r.stdout, r.stdout
    assert "20260813100200_b.sql" in r.stdout, r.stdout


def test_diff_applied_duplicate_prefix_peer_rename_blocked_when_sibling_modified():
    # The sibling must still be byte-identical to base at old_ver; editing it in
    # the same diff refuses the peer exemption as well as the edit itself.
    d = _make_repo(["20260813000099_a.sql", "20260813000099_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_b.sql").rename(d / MIG / "20260813100100_b.sql")
    (d / MIG / "20260813000099_a.sql").write_text("-- edited sibling\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename peer, edit sibling")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout
    assert "exception" not in r.stdout.lower(), r.stdout
    # The peer RENAME is refused too, not only the sibling's edit: without this
    # the row stays green when the identity check is dropped, because the M line
    # alone already makes rc 1.
    assert "20260813100100_b.sql" in r.stdout, r.stdout


def test_diff_unapplied_rename_blocked_without_token():
    # No token → cannot verify remote → fail-closed strict block (fork-safe).
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename unapplied, no token")
    r = _run_script("diff", d, base)
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_diff_applied_content_edit_never_exempt_with_token():
    # #1001 protection, PRESERVED under the #2240 rule: an edit to a migration
    # prod HAS applied must stay blocked — that divergence is the whole reason
    # this guard exists.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").write_text("-- changed content\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "edit applied")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_diff_unapplied_content_edit_is_blocked_with_token():
    # #2240 scope (c)+(a), never (b): an in-place edit (M) has NO destination
    # version, so there is no content-independent forward bound that can make it
    # safe against the applied-set API's documented multi-day lag. It is a
    # violation even when the edited version reads as unapplied.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").write_text("-- changed content\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "edit unapplied")
    r = _run_script_with_token("diff", d, base, versions=["0001"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout
    assert "20260813000099" in r.stdout, r.stdout


def _run_with_body(repo: Path, base_sha: str, raw_body: str,
                   http_code: int = 200) -> subprocess.CompletedProcess:
    """Drive the guard with an arbitrary (possibly malformed) API body."""
    stub = FIXTURES / "stub-raw.sh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n{http_code}\\n' '{raw_body}'\n"
    )
    stub.chmod(0o755)
    env = dict(os.environ)
    env["DRIFT_REPO"] = str(repo)
    env["DRIFT_BASE_SHA"] = base_sha
    env["DRIFT_CURL"] = str(stub)
    env["DRIFT_API_URL"] = "https://api.supabase.invalid"
    env["DRIFT_TOKEN"] = "test-token"
    return subprocess.run(
        ["bash", str(SCRIPT), "diff"],
        capture_output=True, text=True, env=env, cwd=REPO_ROOT,
    )


def _edited_applied_fixture() -> tuple[Path, str]:
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").write_text("-- edited\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "edit")
    return d, base


def test_api_body_that_is_not_a_json_array_fails_closed():
    # The #2240 widening admits M/D/T as well as R*, so an EMPTY applied set is
    # no longer harmless: it reads as "nothing is applied" and exempts an edit
    # to an APPLIED migration — the #1001 class. An HTTP 200 whose body is not a
    # JSON array must therefore keep the strict block, not silently pass.
    for body in ('{"message":"boom"}', "[]", '[{"name":"20260813000099"}]',
                 "[1,2]", '{"version":"20260813000099"}', "not json at all"):
        d, base = _edited_applied_fixture()
        r = _run_with_body(d, base, body)
        assert r.returncode == 1, (
            f"body={body!r} must fail CLOSED (got {r.returncode})\n{r.stdout}"
        )


def test_whitespace_in_applied_version_still_blocks():
    # A serialization difference (padding here) must not demote an APPLIED
    # version to exempt.
    d, base = _edited_applied_fixture()
    r = _run_with_body(d, base, '[{"version":" 20260813000099 "}]')
    assert r.returncode == 1, r.stdout


def test_multi_element_applied_set_still_blocks():
    # Guards a stream-joining regression: normalising the applied set with a
    # stream-wide `tr -d '[:space:]'` deletes the NEWLINE between versions and
    # merges them into one token, so `grep -qxF` matches NOTHING and the guard
    # exempts EVERYTHING as soon as prod has two or more migrations. A
    # single-element fixture cannot detect that — so this one has several.
    d, base = _edited_applied_fixture()
    r = _run_with_body(
        d, base,
        '[{"version":"20260813000098"},{"version":"20260813000099"},'
        '{"version":"20260813100100"}]',
    )
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_multi_element_unapplied_set_still_exempts():
    # The same multi-element shape in the safe direction: a FORWARD prefix rename
    # whose endpoints are genuinely absent must still be exempt. (A stream-wide
    # `tr -d '[:space:]'` would merge these tokens into one and make the match
    # fail, silently blocking every rename — so the multi-element case matters.)
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "forward renumber, multi-element applied set")
    r = _run_with_body(
        d, base,
        '[{"version":"20200101000000"},{"version":"20260813000001"}]',
    )
    assert r.returncode == 0, r.stdout
    assert "exception" in r.stdout.lower(), r.stdout


def test_wellformed_applied_body_still_blocks():
    # Control: the normal path is unchanged.
    d, base = _edited_applied_fixture()
    r = _run_with_body(d, base, '[{"version":"20260813000099"}]')
    assert r.returncode == 1, r.stdout


def test_rename_to_an_already_applied_new_version_is_blocked():
    # Both endpoints must be unapplied. Renaming an unapplied migration ONTO a
    # version prod already ran would put different content at that version.
    # (Byte-identical content here, so git reports R100 and this exercises the
    # R* branch; the D+A branch is pinned separately below.)
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813100100_a.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename onto applied version")
    r = _run_script_with_token("diff", d, base, versions=["20260813100100"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_d_plus_a_renumber_onto_an_applied_version_is_blocked():
    # The PRIMARY form of the #2240 remedy: a re-land with a real content delta
    # degrades to D+A rather than R<sim> (git pairs by similarity). The
    # destination must still be checked — an R*-only check misses this entirely.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").unlink()
    (d / MIG / "20260813100100_a.sql").write_text(
        "-- a wholly different body, so git reports D+A and not R\n" * 4
    )
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "D+A renumber onto applied version")
    r = _run_script_with_token("diff", d, base, versions=["20260813100100"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_d_plus_a_renumber_onto_an_unapplied_version_is_blocked():
    # A re-land whose content delta is large enough that git reports it as D+A
    # (not R<sim>) is NOT a prefix rename: the `D` line carries no destination
    # version and therefore no forward bound, so it cannot be exempted under
    # #2240 scope (c)+(a). Only a git-detected R* forward rename is admissible.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").unlink()
    (d / MIG / "20260813100100_a.sql").write_text(
        "-- a wholly different body, so git reports D+A and not R\n" * 4
    )
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "D+A renumber onto free version")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_added_file_at_an_already_applied_version_is_blocked():
    # An added file is not a violation by itself, but placing one at a version
    # prod has ALREADY applied is the #1001 divergence: prod skips it, so the
    # repo's content for that version never ran.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813100100_new.sql").write_text("-- new\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "add at applied version")
    r = _run_script_with_token("diff", d, base, versions=["20260813100100"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_added_file_at_an_unapplied_version_is_allowed():
    # A normal new migration must not be reported as an exception, and must pass.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813100100_new.sql").write_text("-- new\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "add at free version")
    r = _run_script_with_token("diff", d, base, versions=["0001"])
    assert r.returncode == 0, r.stdout
    # It is an ordinary new migration, not an "exception".
    assert "exception" not in r.stdout.lower(), r.stdout


def test_added_file_without_token_is_allowed():
    # Fork PRs have no token. Adding migrations is their normal case and must
    # NOT become a violation just because the applied set is unreadable.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813100100_new.sql").write_text("-- new\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "add, no token")
    r = _run_script("diff", d, base)
    assert r.returncode == 0, r.stdout


# ── #2240 scope fix: only a FORWARD R* prefix rename is exempt ─────────────
# The widened exemption admitted M/D/T because `new_ver` was empty for every
# non-R status; a `D` also had no direction check. Both are now closed, and an
# addition with no numeric prefix is no longer misread as an edit.


def test_diff_unapplied_deletion_is_a_violation():
    # Deleting an unapplied merged migration carries NO destination version, so
    # there is no forward bound that could make it safe against the applied-set
    # API's lag. It must be reported as a violation, never silently exempted.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").unlink()
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "delete unapplied")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout
    assert "20260813000099" in r.stdout, r.stdout


def test_diff_unapplied_migration_rewrite_is_a_violation():
    # An in-place rewrite (M) of an unapplied migration was the primary
    # fail-open: `new_ver` stayed empty, `[ -z "$new_ver" ]` was true, and the
    # branch exempted a content rewrite to arbitrary DDL. No destination version
    # means no forward bound, so M is never exempt.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").write_text("DROP TABLE users;\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rewrite unapplied")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout
    assert "20260813000099" in r.stdout, r.stdout


def test_diff_backward_renumber_is_a_violation():
    # A prefix rename whose destination sorts BEFORE the newest applied version
    # is a backward renumber: it could land under a version prod already ran,
    # and the applied-set API's lag means "absent" alone cannot prove it did not.
    # The forward bound must reject it even with both endpoints unapplied.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813000001_a.sql")
    (d / MIG / "20260813000001_a.sql").write_text(
        (d / MIG / "20260813000001_a.sql").read_text() + "-- content edit\n"
    )
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "backward renumber")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_diff_added_non_prefixed_file_is_allowed():
    # An ADDED file with no numeric prefix (e.g. a README) is not a migration: the
    # CLI cannot apply it, so diff mode must not invent a violation for it.
    # Pre-fix, its empty old_ver fell through to a violation with a misleading
    # "edit/rename/delete" message.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "README.md").write_text("# migrations\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "add README")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 0, r.stdout
    assert "::error::" not in r.stdout, r.stdout
    assert "exception" not in r.stdout.lower(), r.stdout


# ── #6862: the forward bound is not enough on its own ──────────────────────
# FIX 1 — REMOTE_MAX is derived from the SAME lagging applied set the bound
# exists to compensate for (#2240 records a ~4.6-day window in which a deploy
# reported success while the schema_migrations row was still missing), so a
# version prod HAS applied but the API omits still satisfies `new_ver >
# REMOTE_MAX`. The destination must therefore also sort strictly after EVERY
# version present in the BASE TREE — a renumber must never land on a version the
# repository has already carried. The base tree is read locally (`git ls-tree`
# against the ref already used for the diff), so it is not another view of the
# lagging API.


def test_rename_onto_a_version_already_in_the_base_tree_is_blocked():
    # The API stub LAGS: it omits 20260901000000, which the base tree already
    # carries (via _later.sql). `new_ver > REMOTE_MAX` therefore HOLDS, and the
    # pre-change guard exempted the rename (rc=0); the base-tree bound must
    # reject it.
    d = _make_repo(["20260813000099_src.sql", "20260901000000_later.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_src.sql").rename(d / MIG / "20260901000000_src.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename onto base-tree version, API lagging")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout
    assert "20260901000000" in r.stdout, r.stdout


def test_backward_in_numeric_forward_in_lex_rename_is_blocked():
    # A destination that is numerically EARLIER than the base-tree max but
    # lexicographically LATER than the lagging REMOTE_MAX: the old forward bound
    # admitted it (rc=0), the base-tree bound must reject it. The approved live
    # case (forward past base max) is pinned by
    # test_approved_live_forward_renumber_still_allowed.
    d = _make_repo(["20260926000001_src.sql", "20260927000001_later.sql"])
    base = _git_sha(d)
    (d / MIG / "20260926000001_src.sql").rename(d / MIG / "20260901000000_src.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "backward renumber past the lagging API")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


# FIX 2 — the exempt condition never required a strict renumber, so a
# same-version relabel escaped as an "effective deletion", contradicting the
# header's "M/T/D are NEVER exempt". The destination must be a real migration
# at a DIFFERENT version.


def test_same_version_relabel_to_bak_is_blocked():
    # Vector G4: `X_a.sql` → `X_a.sql.bak` applies NOTHING at that version — the
    # exact `D` outcome this guard reports as a violation — yet the pre-change
    # exemption admitted it (rc=0). In THIS fixture the blocker is the
    # destination-not-a-migration clause (basename must match ^[0-9]+_.*\.sql$):
    # a `.bak` fails that pattern whatever `new_ver` is, so this test does NOT
    # exercise the strict-renumber clause. That clause is defence-in-depth
    # against a base tree that does not contain the renamed source — pinned by
    # test_same_version_rename_from_a_base_tree_missing_the_source_is_blocked.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260813000099_a.sql.bak")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "same-version relabel to .bak")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_same_version_rename_from_a_base_tree_missing_the_source_is_blocked():
    # P2-1 (#6862): the `new_ver != old_ver` clause has exactly ONE load-bearing
    # world, and this fixture is it. The bound reads tree(DRIFT_BASE_SHA) while
    # `git diff "$DRIFT_BASE_SHA"...HEAD` diffs from merge-base(A,HEAD); when
    # the renamed source is DELETED between the merge-base and A, tree(A) no
    # longer carries the source's version, so BASE_VERSION_MAX sorts BELOW it
    # and a same-version destination satisfies `new_ver > BASE_VERSION_MAX`.
    # With the strict-renumber clause removed this rename is EXEMPTED (rc=0);
    # only that clause blocks it. In an ordinary history the source IS in the
    # base tree, so old_ver <= BASE_VERSION_MAX and the clause can never fire —
    # hence this fixture deliberately diverges the two trees.
    d = FIXTURES / "repo-divergent"
    if d.exists():
        subprocess.run(["rm", "-rf", str(d)], check=True)
    d.mkdir(parents=True)
    _git(d, "init", "-q", "-b", "main")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    (d / MIG).mkdir(parents=True)
    (d / MIG / "20260813000000_early.sql").write_text("-- early\n")
    (d / MIG / "20260813000099_src.sql").write_text("-- src body\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "merge-base: early + src")
    # The PR's BASE (A) deletes the source, so tree(A) lacks its version.
    _git(d, "checkout", "-q", "-b", "base")
    (d / MIG / "20260813000099_src.sql").unlink()
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "base deletes the source")
    base = _git_sha(d)
    # HEAD descends from the merge-base, not from A → A is not an ancestor of
    # HEAD, and the same version is renamed to a still-valid `.sql` file.
    _git(d, "checkout", "-q", "main")
    (d / MIG / "20260813000099_src.sql").rename(d / MIG / "20260813000099_dst.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "same-version rename")
    r = _run_script_with_token("diff", d, base, versions=["20260813000000"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_rename_to_a_non_sql_destination_is_blocked():
    # A destination the Supabase CLI cannot pick up (basename not
    # ^[0-9]+_.*\.sql$) is not a migration: exempting the rename would drop the
    # old file while adding nothing prod can apply. Pre-change: rc=0.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").rename(d / MIG / "20260901000000_a.txt")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "rename to non-sql destination")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 1, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_approved_live_forward_renumber_still_allowed():
    # The APPROVED live case (#2240): rename 20260926000001 → 20261001000001 when
    # the base tree's max is 20260927000001. It must stay ALLOWED — the FIX 1
    # base-tree bound tightens the exemption without breaking the forward renumber
    # the drift gate prescribes.
    d = _make_repo(["20260926000001_live.sql", "20260927000001_b.sql"])
    base = _git_sha(d)
    (d / MIG / "20260926000001_live.sql").rename(d / MIG / "20261001000001_live.sql")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "approved forward renumber")
    r = _run_script_with_token("diff", d, base, versions=["20260813000098"])
    assert r.returncode == 0, r.stdout
    assert "exception" in r.stdout.lower(), r.stdout


# ── #7628 class: which base a pull_request MERGE REF is diffed against ────────
# CI checks out refs/pull/N/merge, so HEAD is GitHub's synthetic merge commit
# (first parent = the base branch TIP) while DRIFT_BASE_SHA is
# `pull_request.base.sha` = the PR's MERGE BASE (fork point). Diffed literally,
# the base branch's own new migrations arrive as this PR's `A` — and an added
# file at a version prod already applied is a violation, so a PR that touches no
# migration is failed for one the base added. Measured on tortoise#10110.


def _merge_ref_fixture(pr_change: str = "unrelated") -> tuple[Path, str]:
    """A `pull_request` merge-ref shape: base tip + PR head, merged.

    Layout (all in one fixture repo, returned at the synthetic merge commit):

        B  (fork point)                     <- DRIFT_BASE_SHA in CI
        ├── M1 on main: a NEW migration     <- the base branch's own work
        └── P  on the PR branch: `pr_change`

    The merge commit's first parent is M1, exactly as GitHub builds
    refs/pull/N/merge. Returns (repo, fork_point_sha).
    """
    d = _make_repo(["20260813000099_a.sql"])
    fork_point = _git_sha(d)
    # The BASE branch gains a migration after the PR forked.
    (d / MIG / "20261029000001_base_owns_this.sql").write_text("-- base branch\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "base: new migration on main")
    # The PR branch, forked at the fork point, touches nothing under migrations.
    _git(d, "checkout", "-q", "-b", "pr", fork_point)
    if pr_change == "edit-base-migration":
        # The guard's real subject: the PR EDITS a migration that is in the base
        # tree. Narrowing the base must not hide this (the base parent is the
        # tree the PR merges into, and the file differs from it).
        (d / MIG / "20260813000099_a.sql").write_text("-- edited by the PR\n")
    else:
        (d / "unrelated.txt").write_text("pr change\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "pr change")
    # GitHub's synthetic merge commit: first parent = base tip, second = PR head.
    _git(d, "checkout", "-q", "main")
    _git(d, "merge", "--no-ff", "-q", "-m", "Merge pull request", "pr")
    return d, fork_point


def test_merge_ref_does_not_blame_the_pr_for_the_base_branch_migration():
    # DISCRIMINATING (#7628, tortoise#10110): DRIFT_BASE_SHA is the fork point AND
    # the base branch added a migration afterwards. The base's migration is
    # already applied in prod (its version is in the remote set), which is what
    # turns the spurious `A` into a reported violation. Must be rc 0 — this PR
    # changed nothing under supabase/migrations/.
    d, fork_point = _merge_ref_fixture()
    r = _run_script_with_token(
        "diff",
        d,
        fork_point,
        versions=["20260813000099", "20261029000001"],
        extra_env=_as_merge_ref(d),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "20261029000001" not in r.stdout, r.stdout


def test_merge_ref_still_reports_an_edit_of_a_base_tree_migration():
    # Guard against a narrowing that silences the guard: an EDIT of a base-tree
    # migration is still a violation on a merge-ref checkout whose
    # DRIFT_BASE_SHA is the fork point.
    d, fork_point = _merge_ref_fixture(pr_change="edit-base-migration")
    r = _run_script_with_token(
        "diff",
        d,
        fork_point,
        versions=["20260813000099", "20261029000001"],
        extra_env=_as_merge_ref(d),
    )
    assert r.returncode == 1, r.stdout
    assert "20260813000099" in r.stdout, r.stdout
    assert "append-only" in r.stdout.lower(), r.stdout


def test_plain_commit_checkout_still_diffs_against_drift_base_sha():
    # No merge commit → DRIFT_BASE_SHA IS the base, and the base-parent derivation
    # must NOT fire. Pinned BEHAVIOURALLY rather than by a log line: the sensitive
    # edit sits in the FIRST of two PR commits, so a derivation that (wrongly)
    # fell back to HEAD^1 would diff only the last commit, miss the edit and pass
    # — an UNDER-block on a plain-commit checkout.
    d = _make_repo(["20260813000099_a.sql"])
    base = _git_sha(d)
    (d / MIG / "20260813000099_a.sql").write_text("-- edited\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "edit (first PR commit)")
    (d / "unrelated.txt").write_text("second\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "second PR commit")
    r = _run_script_with_token("diff", d, base, versions=["20260813000099"])
    assert r.returncode == 1, r.stdout
    assert "20260813000099" in r.stdout, r.stdout


def _as_merge_ref(d: Path, n: str = "10110") -> dict[str, str]:
    """Make the repo look like actions/checkout's `refs/pull/N/merge` checkout.

    The #4396 identity, not the commit shape: the EVENT ref says refs/pull/N/merge
    and the remote-tracking ref actions/checkout creates exists AND HEAD is it.
    """
    _git(d, "update-ref", f"refs/remotes/pull/{n}/merge", _git_sha(d))
    return {"GITHUB_REF": f"refs/pull/{n}/merge"}


def _local_merge_fixture() -> tuple[Path, str]:
    """A LOCAL branch that merged main: the same 2-parent SHAPE as a merge ref,
    but `HEAD^1` is the branch's own earlier commit and `HEAD^2` is main.

        fork ── C1 "pr edits a landed migration"
          └──── M  "main moves"
        HEAD = merge(C1, main)   # created by `git merge main` on the branch
    """
    d = _make_repo(["20260813000099_a.sql"])
    fork_point = _git_sha(d)
    _git(d, "checkout", "-q", "-b", "pr", fork_point)
    (d / MIG / "20260813000099_a.sql").write_text("-- EDITED by the PR\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "pr edits a landed migration")
    _git(d, "checkout", "-q", "main")
    (d / "main-moves.txt").write_text("main\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "main moves")
    _git(d, "checkout", "-q", "pr")
    _git(d, "merge", "--no-ff", "-q", "-m", "merge main into feature", "main")
    assert _git_sha(d) != fork_point
    return d, fork_point


def test_local_merge_commit_does_not_narrow_the_base():
    # FAIL-OPEN PIN (#10144 review P1). The commit SHAPE is not proof of the
    # checkout: a feature branch that merged main locally has HEAD^1 = its own
    # earlier commit, so a shape-blind narrowing diffs HEAD^1...HEAD, sees only
    # the merge delta, and reports rc 0 for a PR that EDITED a landed migration.
    # Without the #4396 identity the base must stay DRIFT_BASE_SHA.
    d, fork_point = _local_merge_fixture()
    r = _run_script_with_token("diff", d, fork_point, versions=["20260813000099"])
    # BEHAVIOURAL, not a log marker: if the base narrowed, the edit lands in the
    # merge's delta and the guard would report rc 0 (measured against the
    # shape-blind draft). rc 1 AND the file named is the fail-open pin.
    assert r.returncode == 1, r.stdout
    assert "20260813000099" in r.stdout, r.stdout


def test_event_ref_alone_does_not_narrow_the_base():
    # Same pin, second conjunct: `GITHUB_REF` names the EVENT, not the checkout.
    # With the event ref set but HEAD NOT being refs/remotes/pull/N/merge, the
    # base must stay DRIFT_BASE_SHA (a bare GITHUB_REF is not proof).
    d, fork_point = _local_merge_fixture()
    r = _run_script_with_token(
        "diff",
        d,
        fork_point,
        versions=["20260813000099"],
        extra_env={"GITHUB_REF": "refs/pull/10110/merge"},
    )
    assert r.returncode == 1, r.stdout
    assert "20260813000099" in r.stdout, r.stdout


def test_merge_ref_checkout_narrows_only_with_the_full_identity():
    # Positive control for the two pins above: the SAME local graph narrows once
    # the checkout satisfies the identity (remote merge ref == HEAD) — which is
    # what proves the pins fail for the missing conjunct, not for a broken fixture.
    d, fork_point = _local_merge_fixture()
    r = _run_script_with_token(
        "diff",
        d,
        fork_point,
        versions=["20260813000099"],
        extra_env=_as_merge_ref(d),
    )
    # HEAD^1 is the PR's earlier commit, so the diff is the merge delta only and
    # the edit is invisible — rc 0 is the BEHAVIOURAL signal that the identity
    # predicate fired (and is why the two pins above must exist: the same graph
    # without the identity must NOT narrow).
    assert r.returncode == 0, r.stdout
