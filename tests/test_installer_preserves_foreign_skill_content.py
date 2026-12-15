"""#4327 — the installer must not silently strip foreign content it did not write.

The destination (``~/.pi/agent/skills`` for the Pi harness) is a flat, SHARED
namespace. Measured 2026-09-20: a different owner's tool (agent-infra) had
already written three of the basenames, byte-identical to its
``origin/main``, and the install replaced them verbatim — no merge, no backup,
no message — silently dropping two machine-wide conventions carried by 95-96
of 122 installed skills:

  * the ``subjects.team: organisation-design-team`` frontmatter key, and
  * the ``⛔ … MUST be read in full — not skimmed.`` banner + its trailing
    ``> Continue following the workflow …`` line.

Owner ruling (on #4327, 2026-09-20): those conventions are **required**, so
preserving foreign keys and foreign seam blocks is an acceptance criterion.

Every test here drives the REAL installer end-to-end — a temporary copy with
ONLY the ``SKILLS_BASE`` URL substituted for a local ``file://`` fixture — and
asserts the resolved bytes on disk, never source text.

Mutations that turn these RED (each verified RED before merge):
  * restore the plain ``mv "$tmp" "$DEST/$s/SKILL.md"`` write  -> the foreign
    key/banner/trailer assertions in ``test_merge_preserves_foreign_content``
    fail (that is the pre-fix behaviour: whole-file replacement);
  * drop the frontmatter union  -> ``subjects.team`` assertion fails;
  * drop the leading-banner seam -> the banner assertion fails;
  * drop the trailing-block seam -> the trailer assertion fails;
  * drop the ``.bak`` write      -> the backup assertion fails;
  * make the fresh path rewrite the payload -> the fresh-install byte-identity
    assertion fails.
"""

from __future__ import annotations

import os
import pty
import re
import select
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALLER = (REPO_ROOT / "website" / "apps" / "dashboard" / "public"
             / "install-tortoise-skills.sh")

# #4365: the installer ships the 3 reusable capabilities. Onboarding is
# DELIVERED AS INSTRUCTIONS (a served document), never installed as a skill —
# so it is deliberately absent here; re-adding it must red the suite.
SKILLS = ("how-to-use-tortoise", "tortoise-decide", "tortoise-file-finding")

# The machine-wide conventions agent-infra adds to the skills it installs.
FOREIGN_KEY = "subjects.team: organisation-design-team"
BANNER = (
    "> ⛔ **This skill MUST be read in full — not skimmed.** "
    "Formal review gates depend on its workflow.\n"
    "> Skipping steps silently bypasses quality checks. "
    "Missing gates = undetected breakages."
)
TRAILER = (
    "> Continue following the workflow as mandated by this skill. "
    "Do not skip steps."
)

# Distinctive body markers so a merge (new payload wins) can be told from a
# replace (old body survives) or a union (both survive).
OLD_MARKER = "OLD-ONLY-BODY-MARKER-THAT-MUST-BE-GONE"
NEW_MARKER = "NEW-BODY-MARKER-THAT-MUST-BE-PRESENT"

ALLOWED_TOOLS = {
    "how-to-use-tortoise": "read write edit bash grep find",
    "tortoise-decide": "read write bash grep",
    "tortoise-file-finding": (
        "mcp__tortoise__tortoise_create_entity, "
        "mcp__tortoise__tortoise_register_source, "
        "mcp__tortoise__tortoise_link_entities, "
        "mcp__tortoise__tortoise_search_knowledge, "
        "mcp__tortoise__tortoise_graph_overview"),
}


def _payload(name: str, body: str, allowed_tools: str | None = None) -> str:
    tools = ALLOWED_TOOLS[name] if allowed_tools is None else allowed_tools
    return (
        "---\n"
        f"name: {name}\n"
        f"description: fixture payload for {name}\n"
        "domain: capability\n"
        "type: Workflow\n"
        "status: live\n"
        "updated: 2026-09-20\n"
        f"allowed-tools: {tools}\n"
        "---\n"
        "\n"
        "> ⛔ **Read this skill in full before using it.** "
        "Fixture own-banner line.\n"
        "\n"
        f"# {name}\n"
        "\n"
        f"{body}\n"
    )


def _foreign_skill(name: str, body: str) -> str:
    """An older Tortoise payload as a FOREIGN tool would have left it: the
    machine convention inserted (extra frontmatter key + banner + trailer)."""
    return (
        "---\n"
        f"name: {name}\n"
        f"description: stale fixture payload for {name}\n"
        "domain: capability\n"
        f"{FOREIGN_KEY}\n"
        "type: Workflow\n"
        "status: live\n"
        "updated: 2026-01-01\n"
        f"allowed-tools: {ALLOWED_TOOLS[name]}\n"
        "---\n"
        f"{BANNER}\n"
        "\n"
        "> ⛔ **Read this skill in full before using it.** "
        "Fixture own-banner line.\n"
        "\n"
        f"# {name}\n"
        "\n"
        f"{body}\n"
        "---\n"
        f"{TRAILER}\n"
    )


def _write_fixture_tree(root: Path, bodies: dict[str, str]) -> Path:
    """Materials a local `file://` skills tree: <root>/<name>/SKILL.md."""
    base = root / "served-skills"
    for name in SKILLS:
        d = base / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            _payload(name, bodies.get(name, f"fixture body for {name}")),
            encoding="utf-8")
    return base


def _patched_installer(tmp_path: Path, base_uri: str) -> Path:
    """The REAL installer, with only its download base swapped for `base_uri`."""
    src = INSTALLER.read_text(encoding="utf-8")
    patched, n = re.subn(r'^SKILLS_BASE=.*$', f'SKILLS_BASE="{base_uri}"', src,
                         count=1, flags=re.M)
    assert n == 1, "installer SKILLS_BASE anchor not found — update this test"
    out = tmp_path / "installer.sh"
    out.write_text(patched, encoding="utf-8")
    return out


def _run(installer: Path, home: Path, cwd: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HOME"] = str(home)
    # No stdin is provided: a non-interactive install must never block.
    return subprocess.run(
        ["bash", str(installer), "--harness", "pi"],
        env=env, cwd=str(cwd), capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL,
    )


def _fixture(tmp_path: Path, bodies: dict[str, str]):
    """Returns (installer, home, skills_dir, served_base)."""
    served = _write_fixture_tree(tmp_path, bodies)
    installer = _patched_installer(tmp_path, f"file://{served}")
    home = tmp_path / "home"
    skills = home / ".pi" / "agent" / "skills"
    return installer, home, skills, served


def test_merge_preserves_foreign_content_and_backs_up(tmp_path):
    """A same-named foreign file is merged, not replaced: foreign frontmatter
    key + banner + trailer survive, the new payload wins, the old body is gone,
    and the pre-existing bytes are recoverable from a `.bak`."""
    installer, home, skills, _ = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})

    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "SKILL.md"
    foreign_original = _foreign_skill("tortoise-decide", OLD_MARKER)
    dest.write_text(foreign_original, encoding="utf-8")

    res = _run(installer, home, tmp_path)
    assert res.returncode == 0, f"installer failed:\n{res.stdout}\n{res.stderr}"

    merged = dest.read_text(encoding="utf-8")

    # Foreign content preserved (the owner's acceptance criteria).
    assert FOREIGN_KEY in merged, "foreign frontmatter key was stripped"
    assert BANNER in merged, "foreign banner block was stripped"
    assert TRAILER in merged, "foreign trailer block was stripped"
    # New payload wins; the stale body must not survive.
    assert NEW_MARKER in merged, "new payload body missing"
    assert OLD_MARKER not in merged, "stale body survived a merge"
    # Exactly one of each convention — no duplication across a merge.
    assert merged.count("MUST be read in full — not skimmed") == 1
    assert merged.count("Continue following the workflow as mandated") == 1
    assert merged.count(FOREIGN_KEY) == 1
    # Frontmatter is still valid YAML and keeps the payload's own fields.
    assert merged.startswith("---\nname: tortoise-decide\n")
    assert "updated: 2026-09-20" in merged

    # The pre-existing bytes are recoverable, verbatim.
    bak = dest.with_name("SKILL.md.bak")
    assert bak.exists(), "no backup of the pre-existing foreign copy was made"
    assert bak.read_text(encoding="utf-8") == foreign_original, (
        "the backup is not the pre-existing copy")

    # It said what it did.
    assert "preserved-frontmatter: subjects.team" in res.stdout
    assert "preserved-banner" in res.stdout
    assert "preserved-trailer" in res.stdout
    assert str(bak) in res.stdout


def test_merge_is_idempotent_and_first_backup_wins(tmp_path):
    """A re-run changes nothing on disk and does not overwrite the single
    pre-Tortoise backup with its own merged output."""
    installer, home, skills, _ = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "SKILL.md"
    foreign_original = _foreign_skill("tortoise-decide", OLD_MARKER)
    dest.write_text(foreign_original, encoding="utf-8")

    assert _run(installer, home, tmp_path).returncode == 0
    first = dest.read_bytes()

    res2 = _run(installer, home, tmp_path)
    assert res2.returncode == 0, res2.stderr
    assert dest.read_bytes() == first, "re-run was not idempotent"
    assert dest.with_name("SKILL.md.bak").read_text(
        encoding="utf-8") == foreign_original, "second run clobbered the backup"


def test_fresh_install_is_byte_identical_to_the_payload(tmp_path):
    """No pre-existing file (the customer path) — the payload is written
    verbatim, with no backup and no merge.**"""
    installer, home, skills, served = _fixture(tmp_path, {})
    res = _run(installer, home, tmp_path)
    assert res.returncode == 0, res.stderr

    for name in SKILLS:
        installed = (skills / name / "SKILL.md").read_bytes()
        served_bytes = (served / name / "SKILL.md").read_bytes()
        assert installed == served_bytes, (
            f"fresh install of {name} is not the payload verbatim")
        assert not (skills / name / "SKILL.md.bak").exists()
    assert "merged" not in res.stdout


def test_uncollided_skill_is_written_verbatim_even_when_a_sibling_collides(
        tmp_path):
    """Preservation is per-skill: only the colliding destination is merged;
    an untouched destination is still the payload verbatim."""
    installer, home, skills, served = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    (dest_dir / "SKILL.md").write_text(
        _foreign_skill("tortoise-decide", OLD_MARKER), encoding="utf-8")

    assert _run(installer, home, tmp_path).returncode == 0

    for name in ("how-to-use-tortoise", "tortoise-file-finding"):
        assert (skills / name / "SKILL.md").read_bytes() == (
            served / name / "SKILL.md").read_bytes()


def test_onboarding_is_not_installed_even_when_a_copy_is_present(tmp_path):
    """#4365: onboarding is not in the installed set. A pre-existing
    ``tortoise-onboarding/`` in the destination is neither overwritten nor
    merged — the installer never touches a skill it does not ship."""
    installer, home, skills, _ = _fixture(tmp_path, {})
    dest = skills / "tortoise-onboarding" / "SKILL.md"
    dest.parent.mkdir(parents=True)
    original = "PRE-EXISTING ONBOARDING COPY\n"
    dest.write_text(original, encoding="utf-8")

    res = _run(installer, home, tmp_path)
    assert res.returncode == 0, f"installer failed:\n{res.stdout}\n{res.stderr}"
    assert dest.read_text(encoding="utf-8") == original, (
        "the installer must not touch tortoise-onboarding — it is not shipped")
    assert not dest.with_name("SKILL.md.bak").exists(), (
        "no backup is made for a skill the installer does not ship")


def test_payload_name_sanity_check_still_refuses_a_wrong_payload(tmp_path):
    """Constraint honoured: the existing `^name: <skill>$` payload check is not
    weakened — a payload whose frontmatter name does not match is refused and
    the destination is left untouched."""
    installer, home, skills, served = _fixture(tmp_path, {})
    # Corrupt one served payload's name, leaving its body intact.
    bad = served / "tortoise-decide" / "SKILL.md"
    bad.write_text(
        bad.read_text(encoding="utf-8").replace(
            "name: tortoise-decide", "name: some-other-skill"),
        encoding="utf-8")

    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "SKILL.md"
    dest.write_text("PRE-EXISTING\n", encoding="utf-8")

    res = _run(installer, home, tmp_path)
    assert res.returncode != 0, "wrong-name payload was accepted"
    assert "payload was not the skill file" in res.stdout + res.stderr
    assert dest.read_text(encoding="utf-8") == "PRE-EXISTING\n", (
        "destination was touched despite the failed sanity check")


def test_installer_has_no_leftover_temp_files(tmp_path):
    """The merge leaves no `.merged.`/`.preserved.` scratch files behind."""
    installer, home, skills, _ = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    (dest_dir / "SKILL.md").write_text(
        _foreign_skill("tortoise-decide", OLD_MARKER), encoding="utf-8")
    assert _run(installer, home, tmp_path).returncode == 0

    leftovers = [p.name for p in skills.rglob("*")
                 if ".merged." in p.name or ".preserved." in p.name
                 or p.name.endswith(".tmp")]
    assert leftovers == [], f"leftover temp files: {leftovers}"


def _payload_plain_body(name: str, body: str) -> str:
    """A payload whose body starts with a heading, NOT a blockquote — the
    real `tortoise-file-finding` shape (no leading banner in the payload)."""
    return (
        "---\n"
        f"name: {name}\n"
        f"description: fixture payload for {name}\n"
        "domain: capability\n"
        "updated: 2026-09-20\n"
        "---\n"
        "\n"
        f"# {name}\n"
        "\n"
        f"{body}\n"
    )


def test_merge_is_idempotent_when_the_payload_has_no_leading_banner(tmp_path):
    """The seam logic must not depend on the payload opening with a blockquote
    (the real `tortoise-file-finding` body opens with a heading)."""
    installer, home, skills, served = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    (served / "tortoise-decide" / "SKILL.md").write_text(
        _payload_plain_body("tortoise-decide", NEW_MARKER), encoding="utf-8")
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "SKILL.md"
    dest.write_text(_foreign_skill("tortoise-decide", OLD_MARKER),
                    encoding="utf-8")

    assert _run(installer, home, tmp_path).returncode == 0
    first = dest.read_bytes()
    merged = dest.read_text(encoding="utf-8")
    assert FOREIGN_KEY in merged and BANNER in merged and TRAILER in merged
    assert NEW_MARKER in merged and OLD_MARKER not in merged
    # The foreign banner still precedes the payload's heading.
    assert merged.index("MUST be read in full — not skimmed") < merged.index(
        "# tortoise-decide")

    assert _run(installer, home, tmp_path).returncode == 0
    assert dest.read_bytes() == first, "re-run was not idempotent"


def test_pre_existing_backup_is_never_clobbered(tmp_path):
    """First-backup-wins: an existing `.bak` (e.g. from an earlier install)
    must survive untouched, so the oldest recoverable revision is not lost."""
    installer, home, skills, _ = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "SKILL.md"
    dest.write_text(_foreign_skill("tortoise-decide", OLD_MARKER),
                    encoding="utf-8")
    bak = dest.with_name("SKILL.md.bak")
    sentinel = "PRIOR-BACKUP-SENTINEL — must not be overwritten\n"
    bak.write_text(sentinel, encoding="utf-8")

    res = _run(installer, home, tmp_path)
    assert res.returncode == 0, res.stderr
    assert bak.read_text(encoding="utf-8") == sentinel
    assert "existing backup kept" in res.stdout
    assert FOREIGN_KEY in dest.read_text(encoding="utf-8")


def test_multi_paragraph_foreign_banner_keeps_its_blank_line(tmp_path):
    """A foreign banner made of two blockquote paragraphs is preserved with
    the blank line between them (not flattened into one paragraph)."""
    installer, home, skills, _ = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "SKILL.md"
    two_para = (
        "---\n"
        "name: tortoise-decide\n"
        f"{FOREIGN_KEY}\n"
        "domain: capability\n"
        "updated: 2026-01-01\n"
        "allowed-tools: read write bash grep\n"
        "---\n"
        "> ⛔ **This skill MUST be read in full — not skimmed.** para one, line one\n"
        "> para one, line two\n"
        "\n"
        "> ⛔ **Second foreign banner paragraph.** para two\n"
        "\n"
        "# tortoise-decide\n"
        "\n"
        f"{OLD_MARKER}\n"
        "---\n"
        f"{TRAILER}\n"
    )
    dest.write_text(two_para, encoding="utf-8")

    res = _run(installer, home, tmp_path)
    assert res.returncode == 0, res.stderr
    merged = dest.read_text(encoding="utf-8")
    assert (
        "> para one, line two\n"
        "\n"
        "> ⛔ **Second foreign banner paragraph.** para two" in merged
    ), "the blank line between the two banner paragraphs was lost"
    # 2 lines + the separating blank + 1 line are all preserved.
    assert "preserved-banner: 4 line(s)" in res.stdout


def test_real_agent_infra_convention_shape_is_preserved(tmp_path):
    """Regression shape: the EXACT two-line banner + trailing line measured on
    the machine survive, and the merged document keeps the convention's own
    layout (banner immediately after `---`; trailer after a `---` rule)."""
    installer, home, skills, _ = _fixture(
        tmp_path, {"tortoise-decide": NEW_MARKER})
    dest_dir = skills / "tortoise-decide"
    dest_dir.mkdir(parents=True)
    (dest_dir / "SKILL.md").write_text(
        _foreign_skill("tortoise-decide", OLD_MARKER), encoding="utf-8")

    assert _run(installer, home, tmp_path).returncode == 0
    lines = (dest_dir / "SKILL.md").read_text(encoding="utf-8").splitlines()

    # Frontmatter closes, then the foreign banner begins immediately.
    assert lines[0] == "---", "frontmatter must open the file"
    close = lines.index("---", 1)  # the closing marker, after the opener
    assert lines[close + 1].startswith("> ⛔ **This skill MUST be read in full")
    assert lines[close + 2].startswith("> Skipping steps silently bypasses")
    # Trailer is the last line, preceded by a `---` rule.
    assert lines[-1] == TRAILER
    assert lines[-2] == "---"


# ── #16312: recoverable public skills update ────────────────────────────────

def _rewrite_served(served: Path, tag: str, allowed: dict[str, str] | None = None,
                    raw: dict[str, str] | None = None) -> None:
    for name in SKILLS:
        d = served / name
        d.mkdir(parents=True, exist_ok=True)
        if raw and name in raw:
            text = raw[name]
        else:
            tools = None if not allowed else allowed.get(name)
            text = _payload(name, f"{tag}-BODY-{name}", allowed_tools=tools)
        (d / "SKILL.md").write_text(text, encoding="utf-8")


def _curl_double(tmp_path: Path, served: Path, *, pause_mv: bool = False) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "curl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "out=''; url=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -o) out=\"$2\"; shift 2 ;;\n"
        "    -*) shift ;;\n"
        "    *) url=\"$1\"; shift ;;\n"
        "  esac\n"
        "done\n"
        "skill=\"${url##*/skills/}\"; skill=\"${skill%%/*}\"\n"
        "[ -n \"${STUB_REQUEST_LOG:-}\" ] && printf '%s\\n' \"$skill\" >> \"$STUB_REQUEST_LOG\"\n"
        "[ \"${STUB_FAIL_ALL:-0}\" = 1 ] && exit 22\n"
        "[ \"${STUB_FAIL_SKILL:-}\" = \"$skill\" ] && exit 22\n"
        "src=\"${STUB_SERVED:-}/$skill/SKILL.md\"\n"
        "[ -f \"$src\" ] || exit 22\n"
        "cp \"$src\" \"$out\"\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    if pause_mv:
        real_mv = shutil.which("mv")
        mv = bindir / "mv"
        mv.write_text(
            "#!/bin/sh\n"
            "last=''; src=''\n"
            "for a in \"$@\"; do\n"
            "  case \"$a\" in -*) ;; *) if [ -n \"$last\" ]; then src=\"$last\"; fi; last=\"$a\" ;; esac\n"
            "done\n"
            "pause_skill=0; pause_done=0\n"
            "case \"$last\" in\n"
            "  */SKILL.md)\n"
            "    if [ -n \"${STUB_MV_PAUSED:-}\" ] && [ ! -e \"$STUB_MV_PAUSED\" ]; then pause_skill=1; fi ;;\n"
            "  */meta)\n"
            "    if [ -n \"${STUB_MV_DONE_MARKER:-}\" ] && [ ! -e \"$STUB_MV_DONE_MARKER\" ] \\\n"
            "       && grep -q '^phase=completed$' \"$src\" 2>/dev/null; then pause_done=1; fi ;;\n"
            "esac\n"
            f"'{real_mv}' \"$@\"\n"
            "rc=$?\n"
            "if [ \"$pause_skill\" = 1 ]; then : > \"$STUB_MV_PAUSED\"; sleep 300; fi\n"
            "if [ \"$pause_done\" = 1 ]; then : > \"$STUB_MV_DONE_MARKER\"; sleep 300; fi\n"
            "exit $rc\n",
            encoding="utf-8",
        )
        mv.chmod(0o755)
    return bindir


def _run_double(installer: Path, home: Path, cwd: Path, bindir: Path,
                served: Path, *, harness: str = "pi",
                extra_env: dict[str, str] | None = None,
                stdin=subprocess.DEVNULL,
                timeout: int = 60) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
    env["STUB_SERVED"] = str(served)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(installer), "--harness", harness],
        cwd=str(cwd), env=env, capture_output=True, text=True,
        timeout=timeout, stdin=stdin,
    )


def _snapshot(root: Path) -> dict:
    out = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            out[rel] = ("link", os.readlink(p))
        elif p.is_dir():
            out[rel] = ("dir",)
        else:
            out[rel] = ("file", p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
    return out


def _pending_dir_for(st) -> Path:
    marker = st["skills"] / ".tortoise-skills.pending"
    pid = re.search(r"^id=(.+)$", marker.read_text(encoding="utf-8"), re.M).group(1)
    found = list((st["home"] / ".tortoise" / "skill-recovery").glob(f"*/pending-{pid}"))
    assert len(found) == 1, found
    return found[0]


def _has_leftovers(skills: Path) -> list[str]:
    out = []
    for p in skills.rglob("*"):
        if p.name == ".tortoise-skills.pending":
            continue
        if (".stage-" in p.name or ".restore." in p.name
                or ".new." in p.name or ".bak." in p.name
                or p.name.startswith(".tortoise-skills.stage")):
            out.append(p.name)
    return out


def _fixture_with_double(tmp_path: Path, *, pause_mv: bool = False):
    served = tmp_path / "served"
    _rewrite_served(served, "A")
    installer = _patched_installer(tmp_path, "https://fixture.invalid/skills")
    bindir = _curl_double(tmp_path, served, pause_mv=pause_mv)
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir(parents=True, exist_ok=True)
    return installer, bindir, served, home, project


def test_failed_preparation_leaves_the_installed_set_and_receipt_unchanged(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"

    # A fresh failure at the third skill creates no live partial skill set.
    bad = _run_double(installer, home, project, bindir, served,
                      extra_env={"STUB_FAIL_SKILL": SKILLS[2]})
    assert bad.returncode == 1, bad.stdout + bad.stderr
    assert not list(skills.glob("*/SKILL.md")), "partial fresh skills were published"
    assert not (skills / ".tortoise-skills-version").exists()

    ok = _run_double(installer, home, project, bindir, served)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    before = _snapshot(skills)
    assert not _has_leftovers(skills), _has_leftovers(skills)

    # A second transfer failure (and malformed payload variants) leave A intact.
    failures = [
        {"STUB_FAIL_SKILL": SKILLS[1]},
        {"STUB_FAIL_SKILL": SKILLS[2]},
    ]
    for env in failures:
        res = _run_double(installer, home, project, bindir, served, extra_env=env)
        assert res.returncode == 1, res.stdout + res.stderr
        assert _snapshot(skills) == before, f"failed preparation changed disk: {env}"

    malformed = {
        "bad-name": {"tortoise-decide": _payload("tortoise-decide", "B").replace(
            "name: tortoise-decide", "name: wrong-name")},
        "empty-body": {"tortoise-decide": (
            "---\nname: tortoise-decide\ndescription: x\n"
            "allowed-tools: read write bash grep\n---\n\n   \n")},
        "incomplete-header": {"tortoise-decide": (
            "---\nname: tortoise-decide\ndescription: x\n"
            "allowed-tools: read write bash grep\n")},
        "name-in-body-only": {"tortoise-decide": (
            "# name: tortoise-decide\nbody only\n")},
    }
    for label, raw in malformed.items():
        _rewrite_served(served, "bad", raw=raw)
        res = _run_double(installer, home, project, bindir, served)
        assert res.returncode == 1, f"{label}: {res.stdout}{res.stderr}"
        assert _snapshot(skills) == before, f"{label} changed the installed set"
        assert not _has_leftovers(skills), (label, _has_leftovers(skills))

    # Normal B succeeds, keeps A in .bak, and repeat B causes no drift.
    _rewrite_served(served, "B")
    ok = _run_double(installer, home, project, bindir, served)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    for name in SKILLS:
        live = (skills / name / "SKILL.md").read_text(encoding="utf-8")
        assert f"B-BODY-{name}" in live
        assert (skills / name / "SKILL.md.bak").exists()
    after_b = _snapshot(skills)
    again = _run_double(installer, home, project, bindir, served)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _snapshot(skills) == after_b, "same B was not idempotent"


def test_tool_ceiling_and_new_access_decision_are_observable(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"

    # A fictional tool in a fresh set is refused before any write, backup or Codex block.
    _rewrite_served(served, "A", raw={"tortoise-file-finding": _payload(
        "tortoise-file-finding", "A-BODY",
        allowed_tools=ALLOWED_TOOLS["tortoise-file-finding"] + ", fictional_tool")})
    res = _run_double(installer, home, project, bindir, served, harness="codex")
    assert res.returncode == 1, res.stdout + res.stderr
    assert not list(skills.glob("*/SKILL.md"))
    assert not (skills / ".tortoise-skills-version").exists()
    assert not (project / "AGENTS.md").exists()

    # A narrower existing declaration updates automatically with no prompt.
    _rewrite_served(served, "A", allowed={"how-to-use-tortoise": "read write"})
    ok = _run_double(installer, home, project, bindir, served)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    _rewrite_served(served, "B", allowed={"how-to-use-tortoise": "read write"})
    ok = _run_double(installer, home, project, bindir, served)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    live = (skills / "how-to-use-tortoise" / "SKILL.md").read_text(encoding="utf-8")
    assert "B-BODY-how-to-use-tortoise" in live
    assert "allowed-tools: read write\n" in live
    snapshot = _snapshot(skills)

    # New access inside the reviewed ceiling needs an interactive decision; no TTY
    # leaves the working set intact and explains the actual difference.
    _rewrite_served(served, "C", allowed={"how-to-use-tortoise": "read write edit"})
    blocked = _run_double(installer, home, project, bindir, served)
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert _snapshot(skills) == snapshot, "new access changed files without consent"
    assert "new tool access" in (blocked.stdout + blocked.stderr)
    assert "edit" in (blocked.stdout + blocked.stderr)

    # Ambiguous/duplicated declaration is refused against the unchanged control.
    _rewrite_served(served, "C", raw={"how-to-use-tortoise": (
        "---\nname: how-to-use-tortoise\ndescription: x\n"
        "allowed-tools: read write\n"
        "allowed-tools: read write edit\n---\n\n# body\n")})
    amb = _run_double(installer, home, project, bindir, served)
    assert amb.returncode == 1, amb.stdout + amb.stderr
    assert _snapshot(skills) == snapshot

    # A missing sibling uses the reviewed ceiling: an added fictional tool is refused.
    (skills / "tortoise-decide" / "SKILL.md").unlink()
    snapshot = _snapshot(skills)
    _rewrite_served(served, "C", raw={"tortoise-decide": _payload(
        "tortoise-decide", "C-BODY",
        allowed_tools=ALLOWED_TOOLS["tortoise-decide"] + " fictional_tool")})
    miss = _run_double(installer, home, project, bindir, served)
    assert miss.returncode == 1, miss.stdout + miss.stderr
    assert _snapshot(skills) == snapshot


def _run_pty(installer: Path, home: Path, cwd: Path, bindir: Path,
             served: Path, reply: str, *, harness: str = "pi",
             extra_env: dict[str, str] | None = None) -> tuple[int, str]:
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
        env["STUB_SERVED"] = str(served)
        if extra_env:
            env.update(extra_env)
        os.execvpe("bash", ["bash", str(installer), "--harness", harness], env)
    output = b""
    sent = False
    deadline = time.monotonic() + 30
    status = None
    while time.monotonic() < deadline:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                chunk = b""
            if chunk:
                output += chunk
                if not sent and b"[y/N]" in output:
                    os.write(fd, reply.encode())
                    sent = True
        done, st = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            status = st
            break
    if status is None:
        os.kill(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
    try:
        os.close(fd)
    except OSError:
        pass
    rc = os.waitstatus_to_exitcode(status)
    return rc, output.decode("utf-8", "replace")


def test_new_access_is_declined_or_accepted_once_in_an_interactive_profile(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"
    _rewrite_served(served, "A", allowed={"how-to-use-tortoise": "read write"})
    assert _run_double(installer, home, project, bindir, served).returncode == 0
    snapshot = _snapshot(skills)
    _rewrite_served(served, "C", allowed={"how-to-use-tortoise": "read write edit"})

    rc, out = _run_pty(installer, home, project, bindir, served, "n\n")
    assert rc != 0, out
    assert "edit" in out and "editing files" in out
    assert _snapshot(skills) == snapshot, "declining new access changed the working set"

    rc, out = _run_pty(installer, home, project, bindir, served, "y\n")
    assert rc == 0, out
    live = (skills / "how-to-use-tortoise" / "SKILL.md").read_text(encoding="utf-8")
    assert "C-BODY-how-to-use-tortoise" in live
    assert "allowed-tools: read write edit\n" in live
    assert out.count("[y/N]") == 1

    # The accepted request is unchanged now, so even a noninteractive retry is silent.
    again = _run_double(installer, home, project, bindir, served)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "[y/N]" not in (again.stdout + again.stderr)


def test_two_paragraph_trailer_round_trips_without_duplication(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"
    # Existing compatible skills with a multi-paragraph trailer, a single-paragraph
    # trailer, and an ordinary old-body quotation (not after a --- rule).
    tools = ALLOWED_TOOLS
    (skills / "tortoise-decide").mkdir(parents=True)
    (skills / "how-to-use-tortoise").mkdir(parents=True)
    (skills / "tortoise-file-finding").mkdir(parents=True)
    (skills / "tortoise-decide" / "SKILL.md").write_text(
        "---\nname: tortoise-decide\ndescription: old\n"
        f"{FOREIGN_KEY}\nallowed-tools: {tools['tortoise-decide']}\n---\n"
        "# tortoise-decide\n\nOLD-DECIDE\n---\n"
        "> first paragraph line one\n> first paragraph line two\n\n"
        "> second paragraph line\n", encoding="utf-8")
    (skills / "how-to-use-tortoise" / "SKILL.md").write_text(
        "---\nname: how-to-use-tortoise\ndescription: old\n"
        f"allowed-tools: {tools['how-to-use-tortoise']}\n---\n"
        "# how-to-use-tortoise\n\nOLD-GUIDE\n---\n> single trailer\n",
        encoding="utf-8")
    (skills / "tortoise-file-finding" / "SKILL.md").write_text(
        "---\nname: tortoise-file-finding\ndescription: old\n"
        f"allowed-tools: {tools['tortoise-file-finding']}\n---\n"
        "# tortoise-file-finding\n\nOLD-FIND\n\n> ordinary old body quotation\n",
        encoding="utf-8")

    _rewrite_served(served, "B")
    for attempt in range(2):
        res = _run_double(installer, home, project, bindir, served)
        assert res.returncode == 0, res.stdout + res.stderr
        decide = (skills / "tortoise-decide" / "SKILL.md").read_text(encoding="utf-8")
        assert decide.count("> first paragraph line one") == 1
        assert decide.count("> second paragraph line") == 1
        assert "> first paragraph line two\n\n> second paragraph line" in decide, (
            f"attempt {attempt}: blank separator lost:\n{decide}")
        guide = (skills / "how-to-use-tortoise" / "SKILL.md").read_text(encoding="utf-8")
        assert guide.count("> single trailer") == 1
        find = (skills / "tortoise-file-finding" / "SKILL.md").read_text(encoding="utf-8")
        assert "> ordinary old body quotation" not in find
        assert FOREIGN_KEY in decide and "OLD-DECIDE" not in decide
        if attempt == 0:
            first = _snapshot(skills)
        else:
            assert _snapshot(skills) == first, "repeat changed the merged result"


def test_edited_update_keeps_first_backup_and_latest_edit_recoverable_offline(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"
    _rewrite_served(served, "A")
    assert _run_double(installer, home, project, bindir, served).returncode == 0
    a_decide = (skills / "tortoise-decide" / "SKILL.md").read_bytes()

    _rewrite_served(served, "B")
    assert _run_double(installer, home, project, bindir, served).returncode == 0
    assert (skills / "tortoise-decide" / "SKILL.md.bak").read_bytes() == a_decide

    live = skills / "tortoise-decide" / "SKILL.md"
    edited_b = live.read_text(encoding="utf-8") + "\nLOCAL-EDIT-B-TO-KEEP\n"
    live.write_text(edited_b, encoding="utf-8")
    live.chmod(0o600)
    edited_b_bytes = live.read_bytes()

    _rewrite_served(served, "C")
    res = _run_double(installer, home, project, bindir, served)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "edited locally" in res.stderr
    assert "new-empty-folder" in res.stdout and "previous copy saved" in res.stdout
    matches = re.findall(r"(/\S*prior-tortoise-decide\.copy1)", res.stdout)
    assert matches, res.stdout
    recovery = Path(matches[0])
    assert recovery.exists()
    assert recovery.read_bytes() == edited_b_bytes
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o600
    # First backup still A, live is merged C preserving the prior (0600) mode.
    assert (skills / "tortoise-decide" / "SKILL.md.bak").read_bytes() == a_decide
    merged_c = live.read_text(encoding="utf-8")
    assert "C-BODY-tortoise-decide" in merged_c
    assert "LOCAL-EDIT-B-TO-KEEP" not in merged_c
    assert stat.S_IMODE(live.stat().st_mode) == 0o600

    # A newer edit stays intact and the old recovery copy is not auto-copied over it.
    newer = merged_c + "\nNEWER-C-EDIT\n"
    live.write_text(newer, encoding="utf-8")
    failed = _run_double(installer, home, project, bindir, served,
                         extra_env={"STUB_FAIL_ALL": "1"})
    assert failed.returncode == 1
    assert live.read_text(encoding="utf-8") == newer
    assert recovery.read_bytes() == edited_b_bytes
    # Copy the reported file into a new empty folder offline and compare it.
    outdir = tmp_path / "empty-recovery"
    outdir.mkdir()
    copied = outdir / "SKILL.md"
    shutil.copyfile(recovery, copied)
    assert copied.read_bytes() == edited_b_bytes


def _setup_interrupted_update(tmp_path: Path, *, no_sha: bool = False,
                              drop_receipt: bool = False):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path, pause_mv=True)
    skills = home / ".pi" / "agent" / "skills"
    _rewrite_served(served, "A")
    base_env = {}
    if no_sha:
        tp = tmp_path / "noshapath"
        tp.mkdir()
        for cmd in ("bash", "sh", "cp", "mv", "rm", "mkdir", "chmod", "cat", "grep",
                    "awk", "sed", "tr", "cut", "sort", "uniq", "head", "tail", "cmp",
                    "cksum", "stat", "ln", "rmdir", "id", "uname", "hostname", "od",
                    "date", "mktemp", "env", "dirname", "basename", "sleep",
                    "perl", "wc"):
            real = shutil.which(cmd)
            if real and not (tp / cmd).exists():
                (tp / cmd).symlink_to(real)
        base_env["PATH_NO_SHA"] = str(tp)
    if no_sha:
        run_env = {"PATH": f"{bindir}{os.pathsep}{base_env['PATH_NO_SHA']}"}
        assert _run_double(installer, home, project, bindir, served,
                           extra_env=run_env).returncode == 0
    else:
        assert _run_double(installer, home, project, bindir, served).returncode == 0
    if drop_receipt:
        (skills / ".tortoise-skills-version").unlink()
    a_snapshot = _snapshot(skills)
    a_receipt = (skills / ".tortoise-skills-version").read_bytes() if (
        skills / ".tortoise-skills-version").exists() else None

    _rewrite_served(served, "B")
    log = tmp_path / "requests.log"
    paused = tmp_path / "mv-paused"
    full_env = dict(os.environ)
    full_env["HOME"] = str(home)
    if no_sha:
        full_env["PATH"] = f"{bindir}{os.pathsep}{base_env['PATH_NO_SHA']}"
    else:
        full_env["PATH"] = f"{bindir}{os.pathsep}{full_env['PATH']}"
    full_env["STUB_SERVED"] = str(served)
    full_env["STUB_REQUEST_LOG"] = str(log)
    full_env["STUB_MV_PAUSED"] = str(paused)
    proc = subprocess.Popen(
        ["bash", str(installer), "--harness", "pi"],
        cwd=str(project), env=full_env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if paused.exists() or proc.poll() is not None:
            break
        time.sleep(0.01)
    assert paused.exists(), proc.communicate(timeout=5)
    marker = skills / ".tortoise-skills.pending"
    assert marker.exists()
    marker_text = marker.read_text(encoding="utf-8")
    assert "state=pending" in marker_text
    assert str(home) not in marker_text
    for name in SKILLS:
        assert name not in marker_text
    assert not _has_leftovers(skills), _has_leftovers(skills)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    return {
        "installer": installer, "bindir": bindir, "served": served,
        "home": home, "project": project, "skills": skills,
        "a_snapshot": a_snapshot, "a_receipt": a_receipt,
        "paused": paused, "log": log, "no_sha": no_sha,
        "base_env": base_env,
    }


def _retry_env(setup, fail_all: bool = True):
    extra = {"STUB_FAIL_ALL": "1" if fail_all else "0",
             "STUB_REQUEST_LOG": str(setup["log"])}
    if setup["no_sha"]:
        extra["PATH"] = f"{setup['bindir']}{os.pathsep}{setup['base_env']['PATH_NO_SHA']}"
    return extra


def test_interrupted_update_recovers_offline_and_removes_its_new_state(tmp_path):
    st = _setup_interrupted_update(tmp_path)
    skills = st["skills"]
    # One B file is visible, the rest still A, and the old receipt is parked.
    b_count = sum("B-BODY-" in (skills / n / "SKILL.md").read_text(encoding="utf-8")
                  for n in SKILLS)
    assert b_count == 1
    assert not (skills / ".tortoise-skills-version").exists()

    # Offline retry restores A, its receipt, and removes this attempt's backup.
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode == 1
    assert _snapshot(skills) == st["a_snapshot"], (
        "offline retry did not restore the exact previous set and receipt")
    assert not (skills / ".tortoise-skills.pending").exists()

    # A later complete retry succeeds and repeat is stable.
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st, fail_all=False))
    assert res.returncode == 0, res.stdout + res.stderr
    after = _snapshot(skills)
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st, fail_all=False))
    assert res.returncode == 0, res.stdout + res.stderr
    assert _snapshot(skills) == after


def test_interrupted_update_conflict_preserves_later_edit_and_makes_no_requests(tmp_path):
    st = _setup_interrupted_update(tmp_path)
    skills = st["skills"]
    changed = next(n for n in SKILLS
                   if "B-BODY-" in (skills / n / "SKILL.md").read_text(encoding="utf-8"))
    live = skills / changed / "SKILL.md"
    live.write_text(live.read_text(encoding="utf-8") + "\nLATER-EDIT-AFTER-KILL\n",
                    encoding="utf-8")
    st["log"].write_text("", encoding="utf-8")
    mix = {k: v for k, v in _snapshot(skills).items()
           if k != ".tortoise-skills.pending"}
    pending_id = re.search(r"^id=(.+)$", (skills / ".tortoise-skills.pending").read_text(),
                           re.M).group(1)

    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode != 0
    assert st["log"].read_text(encoding="utf-8") == "", "requested a skill despite conflict"
    assert {k: v for k, v in _snapshot(skills).items()
            if k != ".tortoise-skills.pending"} == mix, "later edit or mix was modified"
    assert (skills / ".tortoise-skills.pending").exists()
    assert re.search(r"^id=(.+)$", (skills / ".tortoise-skills.pending").read_text(),
                     re.M).group(1) == pending_id
    assert "unresolved" in res.stderr or "neither saved state" in res.stderr

    # Corrupt one saved original (same length, one byte) with SHA present.
    pdir = _pending_dir_for(st)
    target = pdir / f"prior-{changed}.copy1"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] = (data[len(data) // 2] + 1) % 256
    target.write_bytes(bytes(data))
    st["log"].write_text("", encoding="utf-8")
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode != 0
    assert st["log"].read_text(encoding="utf-8") == ""
    assert {k: v for k, v in _snapshot(skills).items()
            if k != ".tortoise-skills.pending"} == mix
    assert target.exists() and (pdir / f"prior-{changed}.copy2").exists()


def test_recovery_without_sha_utility_and_with_damaged_record(tmp_path):
    st = _setup_interrupted_update(tmp_path, no_sha=True, drop_receipt=True)
    skills = st["skills"]
    assert st["a_receipt"] is None
    # Offline retry restores A with receipt absence, using the paired byte copies.
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode == 1
    assert _snapshot(skills) == st["a_snapshot"]
    assert not (skills / ".tortoise-skills-version").exists()

    # A clean no-SHA success reports missing digests and records none.
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st, fail_all=False))
    assert res.returncode == 0, res.stdout + res.stderr
    receipt = (skills / ".tortoise-skills-version").read_text(encoding="utf-8")
    assert "sha256." not in receipt
    assert "no SHA-256 utility" in (res.stdout + res.stderr)


def test_recovery_conflict_for_corrupt_copy_without_sha(tmp_path):
    st = _setup_interrupted_update(tmp_path, no_sha=True)
    skills = st["skills"]
    pdir = _pending_dir_for(st)
    changed = next(n for n in SKILLS
                   if "B-BODY-" in (skills / n / "SKILL.md").read_text(encoding="utf-8"))
    target = pdir / f"prior-{changed}.copy1"
    data = bytearray(target.read_bytes())
    data[0] = (data[0] + 1) % 256
    target.write_bytes(bytes(data))
    mix = {k: v for k, v in _snapshot(skills).items()
           if k != ".tortoise-skills.pending"}
    st["log"].write_text("", encoding="utf-8")
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode != 0
    assert st["log"].read_text(encoding="utf-8") == ""
    assert {k: v for k, v in _snapshot(skills).items()
            if k != ".tortoise-skills.pending"} == mix
    assert target.exists() and (pdir / f"prior-{changed}.copy2").exists()


def test_shared_destination_reports_compatible_harnesses_and_keeps_codex_separate(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = project / ".agents" / "skills"
    _rewrite_served(served, "A")
    res = _run_double(installer, home, project, bindir, served, harness="codex")
    assert res.returncode == 0, res.stdout + res.stderr
    receipt = (skills / ".tortoise-skills-version").read_text(encoding="utf-8")
    assert "harness=codex" in receipt
    assert "skipped" not in receipt
    assert "compatible_harnesses=antigravity codex" in receipt
    assert "sha256.how-to-use-tortoise=" in receipt
    agents_after_codex = (project / "AGENTS.md").read_bytes()

    # Caller switch updates only receipt metadata, keeps one set and does not rotate .bak.
    _rewrite_served(served, "B")
    assert _run_double(installer, home, project, bindir, served,
                       harness="codex").returncode == 0
    bak_before = {n: (skills / n / "SKILL.md.bak").read_bytes() for n in SKILLS}
    res = _run_double(installer, home, project, bindir, served, harness="antigravity")
    assert res.returncode == 0, res.stdout + res.stderr
    receipt = (skills / ".tortoise-skills-version").read_text(encoding="utf-8")
    assert "harness=antigravity" in receipt
    assert "compatible_harnesses=antigravity codex" in receipt
    assert {n: (skills / n / "SKILL.md.bak").read_bytes() for n in SKILLS} == bak_before
    assert (project / "AGENTS.md").read_bytes() == agents_after_codex

    # Antigravity never creates or rewrites AGENTS.md in a clean project.
    other = tmp_path / "other"
    other.mkdir()
    res = _run_double(installer, home, other, bindir, served, harness="antigravity")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (other / "AGENTS.md").exists()
    receipt_other = (other / ".agents" / "skills" / ".tortoise-skills-version").read_text()
    assert "compatible_harnesses=antigravity codex" in receipt_other

    # A Codex refusal still exits 3 after the skills were delivered.
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "AGENTS.md").write_bytes(
        b"\xef\xbb\xbf<!-- tortoise:start -->\nstale\n<!-- tortoise:end -->\n")
    res = _run_double(installer, home, broken, bindir, served, harness="codex")
    assert res.returncode == 3, res.stdout + res.stderr
    assert (broken / ".agents" / "skills" / ".tortoise-skills-version").exists()
    for name in SKILLS:
        assert (broken / ".agents" / "skills" / name / "SKILL.md").exists()


def test_antigravity_after_interrupted_codex_does_not_resume_codex_or_download_in_wrong_home(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path, pause_mv=True)
    skills = project / ".agents" / "skills"
    _rewrite_served(served, "A")
    res = _run_double(installer, home, project, bindir, served, harness="codex")
    assert res.returncode == 0, res.stdout + res.stderr
    (project / "AGENTS.md").write_text("# House\n\nsentinel\n", encoding="utf-8")
    agents_before = (project / "AGENTS.md").read_bytes()

    _rewrite_served(served, "B")
    log = tmp_path / "requests.log"
    paused = tmp_path / "mv-paused"
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "PATH": f"{bindir}{os.pathsep}{env['PATH']}",
        "STUB_SERVED": str(served),
        "STUB_MV_PAUSED": str(paused),
        "STUB_REQUEST_LOG": str(log),
    })
    proc = subprocess.Popen(["bash", str(installer), "--harness", "codex"],
                            cwd=str(project), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if paused.exists() or proc.poll() is not None:
            break
        time.sleep(0.01)
    assert paused.exists(), proc.communicate(timeout=5)
    marker = skills / ".tortoise-skills.pending"
    marker_id = re.search(r"^id=(.+)$", marker.read_text(encoding="utf-8"), re.M).group(1)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    live_mix = _snapshot(skills)

    # A different HOME has no verified recovery record: it must stop before any request.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    log.write_text("", encoding="utf-8")
    res = _run_double(installer, empty_home, project, bindir, served,
                      harness="antigravity")
    assert res.returncode != 0
    assert log.read_text(encoding="utf-8") == "", "wrong HOME requested a skill"
    assert _snapshot(skills) == live_mix
    assert marker.exists()
    assert re.search(r"^id=(.+)$", marker.read_text(encoding="utf-8"), re.M).group(1) == marker_id
    assert (project / "AGENTS.md").read_bytes() == agents_before

    # Retry through Antigravity in the original HOME with transfers unavailable:
    # restores A and its old receipt, and never emits Codex.
    log.write_text("", encoding="utf-8")
    res = _run_double(installer, home, project, bindir, served,
                      harness="antigravity", extra_env={"STUB_FAIL_ALL": "1"})
    assert res.returncode == 1
    assert (project / "AGENTS.md").read_bytes() == agents_before
    receipt = skills / ".tortoise-skills-version"
    assert receipt.exists()
    for name in ("how-to-use-tortoise", "tortoise-decide", "tortoise-file-finding"):
        assert "A-BODY" in (skills / name / "SKILL.md").read_text(encoding="utf-8")
    assert not marker.exists()

    # A different project with no pending work upgrades normally.
    fresh = tmp_path / "fresh-project"
    fresh.mkdir()
    log.write_text("", encoding="utf-8")
    res = _run_double(installer, home, fresh, bindir, served, harness="antigravity")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (fresh / "AGENTS.md").exists()


def test_reservation_distinguishes_live_owner_unknown_and_abandoned(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"
    assert _run_double(installer, home, project, bindir, served).returncode == 0
    marker = skills / ".tortoise-skills.pending"
    host = subprocess.check_output(["hostname"], text=True).strip()
    dead = subprocess.Popen(["sleep", "0"])
    dead.wait()
    dead_pid = dead.pid

    # A live owner blocks without changing anything.
    marker.write_text(
        f"id=liveowner\nhost={host}\npid={os.getpid()}\nstate=active\n",
        encoding="utf-8")
    before = _snapshot(skills)
    res = _run_double(installer, home, project, bindir, served)
    assert res.returncode == 1, res.stdout + res.stderr
    assert _snapshot(skills) == before
    assert "another skills update holds the reservation" in res.stderr

    # Unknown ownership is not taken over by age.
    marker.write_text(
        "id=foreignowner\nhost=elsewhere.invalid\npid=424242\nstate=active\n",
        encoding="utf-8")
    before = _snapshot(skills)
    res = _run_double(installer, home, project, bindir, served)
    assert res.returncode == 1, res.stdout + res.stderr
    assert _snapshot(skills) == before

    # A confirmed abandoned same-host active reservation is taken over.
    marker.write_text(
        f"id=abandoned\nhost={host}\npid={dead_pid}\nstate=active\n",
        encoding="utf-8")
    res = _run_double(installer, home, project, bindir, served)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not marker.exists()


def test_interruption_after_completion_keeps_the_new_set_and_receipt(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path, pause_mv=True)
    skills = home / ".pi" / "agent" / "skills"
    _rewrite_served(served, "A")
    assert _run_double(installer, home, project, bindir, served).returncode == 0
    _rewrite_served(served, "B")
    done_marker = tmp_path / "mv-done"
    log = tmp_path / "requests.log"
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "PATH": f"{bindir}{os.pathsep}{env['PATH']}",
        "STUB_SERVED": str(served),
        "STUB_MV_DONE_MARKER": str(done_marker),
        "STUB_REQUEST_LOG": str(log),
    })
    proc = subprocess.Popen(["bash", str(installer), "--harness", "pi"],
                            cwd=str(project), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if done_marker.exists() or proc.poll() is not None:
            break
        time.sleep(0.01)
    assert done_marker.exists(), proc.communicate(timeout=5)
    for name in SKILLS:
        assert "B-BODY-" in (skills / name / "SKILL.md").read_text(encoding="utf-8")
    assert (skills / ".tortoise-skills-version").exists()
    assert (skills / ".tortoise-skills.pending").exists()
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)

    # Offline retry sees the verified completed change and closes pending cleanly.
    res = _run_double(installer, home, project, bindir, served,
                      extra_env={"STUB_FAIL_ALL": "1", "STUB_REQUEST_LOG": str(log)})
    assert res.returncode == 1
    assert not (skills / ".tortoise-skills.pending").exists()
    for name in SKILLS:
        assert "B-BODY-" in (skills / name / "SKILL.md").read_text(encoding="utf-8")
    assert (skills / ".tortoise-skills-version").exists()


def test_injected_backup_and_receipt_failures_restore_the_previous_complete_set(tmp_path):
    installer, bindir, served, home, project = _fixture_with_double(tmp_path)
    skills = home / ".pi" / "agent" / "skills"
    _rewrite_served(served, "A")
    assert _run_double(installer, home, project, bindir, served).returncode == 0
    base = _snapshot(skills)
    _rewrite_served(served, "B")

    # Failure while preparing the first backup leaves the prior set and receipt.
    real_cp = shutil.which("cp")
    cp = bindir / "cp"
    cp.write_text(
        "#!/bin/sh\n"
        "for a in \"$@\"; do\n"
        "  case \"$a\" in */.SKILL.md.bak.*) exit 1 ;; esac\n"
        "done\n"
        f"exec '{real_cp}' \"$@\"\n", encoding="utf-8")
    cp.chmod(0o755)
    res = _run_double(installer, home, project, bindir, served)
    assert res.returncode == 1
    assert _snapshot(skills) == base
    cp.unlink()

    # Failure publishing the receipt once (with a valid prior receipt) undoes both
    # the skill replacements and the receipt update.
    real_mv = shutil.which("mv")
    once = tmp_path / "mv-once"
    mv = bindir / "mv"
    mv.write_text(
        "#!/bin/sh\n"
        "last=''; for a in \"$@\"; do last=\"$a\"; done\n"
        "if [ \"$last\" = \"$STUB_FAIL_STAMP_MV\" ] && [ ! -e \"$STUB_FAIL_ONCE\" ]; then\n"
        "  : > \"$STUB_FAIL_ONCE\"; exit 1\n"
        "fi\n"
        f"exec '{real_mv}' \"$@\"\n", encoding="utf-8")
    mv.chmod(0o755)
    res = _run_double(
        installer, home, project, bindir, served,
        extra_env={"STUB_FAIL_STAMP_MV": str(skills / ".tortoise-skills-version"),
                   "STUB_FAIL_ONCE": str(once)})
    assert res.returncode == 1
    assert _snapshot(skills) == base
    assert not (skills / ".tortoise-skills.pending").exists()
    mv.unlink()

    res = _run_double(installer, home, project, bindir, served)
    assert res.returncode == 0, res.stdout + res.stderr


def test_failed_undo_keeps_pending_conflict_and_next_retry_finishes(tmp_path):
    st = _setup_interrupted_update(tmp_path)
    skills = st["skills"]
    mix = {k: v for k, v in _snapshot(skills).items()
           if k != ".tortoise-skills.pending"}
    # Fail the first restore mv (the shim sees a `.SKILL.md.restore.` source).
    real_mv = shutil.which("mv")
    bad_mv = st["bindir"] / "mv.bad"
    bad_mv.write_text(
        "#!/bin/sh\n"
        "for a in \"$@\"; do\n"
        "  case \"$a\" in *SKILL.md.restore.*) exit 1 ;; esac\n"
        "done\n"
        f"exec '{real_mv}' \"$@\"\n", encoding="utf-8")
    bad_mv.chmod(0o755)
    # Replace the pausing shim with the failing one for this retry.
    pausing = st["bindir"] / "mv"
    pausing.rename(st["bindir"] / "mv.pausing")
    bad_mv.rename(pausing)
    st["log"].write_text("", encoding="utf-8")
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode != 0
    assert st["log"].read_text(encoding="utf-8") == ""
    assert {k: v for k, v in _snapshot(skills).items()
            if k != ".tortoise-skills.pending"} == mix
    assert (skills / ".tortoise-skills.pending").exists()

    pausing.unlink()
    (st["bindir"] / "mv.pausing").unlink()
    res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                      st["served"], extra_env=_retry_env(st))
    assert res.returncode == 1
    assert _snapshot(skills) == st["a_snapshot"]
    assert not (skills / ".tortoise-skills.pending").exists()


def test_interrupted_update_conflicts_on_inconsistent_saved_mode_or_receipt(tmp_path):
    for kind in ("mode", "receipt"):
        case = tmp_path / kind
        case.mkdir()
        st = _setup_interrupted_update(case)
        skills = st["skills"]
        pdir = _pending_dir_for(st)
        changed = next(n for n in SKILLS
                       if "B-BODY-" in (skills / n / "SKILL.md").read_text(encoding="utf-8"))
        if kind == "mode":
            other = next(n for n in SKILLS if n != changed)
            (pdir / f"prior-{other}.mode").write_text("600\n", encoding="utf-8")
        else:
            target = pdir / "receipt-prior.copy1"
            data = bytearray(target.read_bytes())
            data[0] = (data[0] + 1) % 256
            target.write_bytes(bytes(data))
        mix = {k: v for k, v in _snapshot(skills).items()
               if k != ".tortoise-skills.pending"}
        st["log"].write_text("", encoding="utf-8")
        res = _run_double(st["installer"], st["home"], st["project"], st["bindir"],
                          st["served"], extra_env=_retry_env(st))
        assert res.returncode != 0, (kind, res.stdout, res.stderr)
        assert st["log"].read_text(encoding="utf-8") == "", kind
        assert {k: v for k, v in _snapshot(skills).items()
                if k != ".tortoise-skills.pending"} == mix, kind
