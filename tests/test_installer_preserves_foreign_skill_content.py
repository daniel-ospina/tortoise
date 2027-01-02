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

import contextlib
import hashlib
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

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALLER = (REPO_ROOT / "website" / "apps" / "dashboard" / "public"
             / "install-tortoise-skills.sh")

# #4365/#17419: the installer ships the 2 reusable capabilities. Onboarding is
# DELIVERED AS INSTRUCTIONS (a served document), never installed as a skill —
# so it is deliberately absent here; re-adding it must red the suite.
SKILLS = ("how-to-use-tortoise", "tortoise-decide")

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

    for name in ("how-to-use-tortoise",):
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


def test_retired_file_finding_copy_is_left_untouched_but_named(tmp_path):
    """#17419: v3 shipped tortoise-file-finding; v4 retires it. A pre-existing
    copy is neither overwritten nor deleted (#4327), but the installer must
    name it as stale so the retired skill does not stay live silently."""
    installer, home, skills, _ = _fixture(tmp_path, {})
    dest = skills / "tortoise-file-finding" / "SKILL.md"
    dest.parent.mkdir(parents=True)
    original = "PRE-EXISTING FILE-FINDING COPY\n"
    dest.write_text(original, encoding="utf-8")

    res = _run(installer, home, tmp_path)
    assert res.returncode == 0, f"installer failed:\n{res.stdout}\n{res.stderr}"
    assert dest.read_text(encoding="utf-8") == original, (
        "the installer must not touch a retired skill's copy")
    assert not dest.with_name("SKILL.md.bak").exists(), (
        "no backup is made for a skill the installer does not ship")
    assert (
        f"A superseded copy is still at {dest}" in res.stdout
        and f'rm -rf "{dest.parent}"' in res.stdout
    ), "the installer must name the retired copy and how to remove it"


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
        f"allowed-tools: {ALLOWED_TOOLS[name]}\n"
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
# These journeys drive the UNMODIFIED installer through `bash -s` with the
# script bytes on stdin, the committed public payloads via a restricted curl
# double, and isolated fake homes/projects. Terminal replies travel on a pty
# separate from the piped script.

PUBLIC_SKILLS = (REPO_ROOT / "website" / "apps" / "dashboard" / "public"
                 / "skills")
SCRIPT_BYTES = INSTALLER.read_bytes()
ACTUAL_PAYLOADS = {name: (PUBLIC_SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
                   for name in SKILLS}
CURL_URL = "https://app.premiselabs.co/skills"


def _serve_version(served: Path, tag: str,
                   tools: dict[str, str] | None = None) -> None:
    for name in SKILLS:
        text = ACTUAL_PAYLOADS[name]
        if tools and name in tools:
            text = re.sub(r"^allowed-tools: .*$", f"allowed-tools: {tools[name]}",
                          text, count=1, flags=re.M)
        if tag:
            text = text.rstrip("\n") + f"\n\nFIXTURE-{tag}-BODY-{name}\n"
        d = served / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(text, encoding="utf-8")


def _install_journey(tmp_path: Path) -> dict:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir(parents=True)
    served = tmp_path / "served"
    served.mkdir(parents=True)
    _serve_version(served, "")
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    shim = bindir / "curl"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        "out=''; url=''; saw_proto=0; saw_proto_redir=0\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -o) out=\"$2\"; shift 2 ;;\n"
        "    --max-time) shift 2 ;;\n"
        "    --proto) [ \"$2\" = \"=https\" ] || { echo \"curl --proto must be =https, got $2\" >&2; exit 2; }; saw_proto=1; shift 2 ;;\n"
        "    --proto-redir) [ \"$2\" = \"=https\" ] || { echo \"curl --proto-redir must be =https, got $2\" >&2; exit 2; }; saw_proto_redir=1; shift 2 ;;\n"
        "    -fsSL) shift ;;\n"
        "    *) if [ -z \"$url\" ]; then url=\"$1\"; shift; else echo \"unexpected curl arg: $1\" >&2; exit 2; fi ;;\n"
        "  esac\n"
        "done\n"
        "case \"$url\" in\n"
        f"  {CURL_URL}/*/SKILL.md) ;;\n"
        "  *) exit 22 ;;\n"
        "esac\n"
        "# #16312: the HTTPS pin is a hard contract — omit --proto/--proto-redir and\n"
        "# the shim fails so curl_fetch cannot silently downgrade the transport.\n"
        "case \"$url\" in\n"
        "  https://*)\n"
        "    [ \"$saw_proto\" = 1 ] || { echo \"curl --proto omitted for https URL\" >&2; exit 2; }\n"
        "    [ \"$saw_proto_redir\" = 1 ] || { echo \"curl --proto-redir omitted for https URL\" >&2; exit 2; }\n"
        "    ;;\n"
        "esac\n"
        f"skill=\"${{url#{CURL_URL}/}}\"; skill=\"${{skill%/SKILL.md}}\"\n"
        "case \"$skill\" in\n"
        "  how-to-use-tortoise|tortoise-decide) ;;\n"
        "  *) exit 22 ;;\n"
        "esac\n"
        "if [ -n \"${STUB_REQUEST_LOG:-}\" ]; then printf '%s\\n' \"$skill\" >> \"$STUB_REQUEST_LOG\"; fi\n"
        "[ \"${STUB_FAIL_ALL:-0}\" = 1 ] && exit 22\n"
        "[ \"${STUB_FAIL_SKILL:-}\" = \"$skill\" ] && exit 22\n"
        "src=\"${STUB_SERVED:?}/$skill/SKILL.md\"\n"
        "[ -f \"$src\" ] || exit 22\n"
        "[ -n \"$out\" ] || exit 22\n"
        "cp \"$src\" \"$out\"\n", encoding="utf-8")
    shim.chmod(0o755)
    real_mv = shutil.which("mv")
    mvshim = bindir / "mv"
    mvshim.write_text(
        "#!/bin/sh\n"
        "nf=0; a1=''; a2=''\n"
        "for a in \"$@\"; do\n"
        "  case \"$a\" in -*) ;; *) if [ \"$nf\" = 0 ]; then a1=\"$a\"; nf=1; else a2=\"$a\"; fi ;; esac\n"
        "done\n"
        "src=\"$a1\"; dest=\"$a2\"\n"
        "if [ -n \"${STUB_FAIL_RESTORE_ONCE:-}\" ]; then\n"
        "  case \"$src\" in *SKILL.md.restore.*)\n"
        "    if [ ! -e \"$STUB_FAIL_RESTORE_ONCE\" ]; then : > \"$STUB_FAIL_RESTORE_ONCE\"; exit 1; fi ;;\n"
        "  esac\n"
        "fi\n"
        "if [ -n \"${STUB_FAIL_NEW_ONCE:-}\" ]; then\n"
        "  case \"$src\" in *SKILL.md.new.*)\n"
        "    _match=1\n"
        "    if [ -n \"${STUB_FAIL_NEW_MATCH:-}\" ]; then\n"
        "      case \"$dest\" in *\"$STUB_FAIL_NEW_MATCH\"*) _match=1 ;; *) _match=0 ;; esac\n"
        "    fi\n"
        "    if [ \"$_match\" = 1 ] && [ ! -e \"$STUB_FAIL_NEW_ONCE\" ]; then\n"
        "      : > \"$STUB_FAIL_NEW_ONCE\"; exit 1\n"
        "    fi ;;\n"
        "  esac\n"
        "fi\n"
        "if [ -n \"${STUB_FAIL_TAKEOVER_MV_ONCE:-}\" ]; then\n"
        "  case \"$src:$dest\" in *.tortoise-skills.res.*:*.tortoise-skills.pending)\n"
        "    if [ ! -e \"$STUB_FAIL_TAKEOVER_MV_ONCE\" ]; then\n"
        "      : > \"$STUB_FAIL_TAKEOVER_MV_ONCE\"\n"
        "      exit 1\n"
        "    fi ;;\n"
        "  esac\n"
        "fi\n"
        f"'{real_mv}' \"$@\"; rc=$?\n"
        "if [ -n \"${STUB_PAUSE_READY:-}\" ] && [ ! -e \"$STUB_PAUSE_READY\" ]; then\n"
        "  _pause=0\n"
        "  case \"${STUB_PAUSE_AT:-}\" in\n"
        "    skill) case \"$dest\" in */SKILL.md) case \"$src\" in *SKILL.md.new.*) _pause=1 ;; esac ;; esac ;;\n"
        "    completed) case \"$dest\" in */meta) if grep -q '^phase=completed$' \"$dest\" 2>/dev/null; then _pause=1; fi ;; esac ;;\n"
        "  esac\n"
        "  if [ \"$_pause\" = 1 ]; then\n"
        "    : > \"$STUB_PAUSE_READY\"\n"
        "    i=0\n"
        "    while [ \"$i\" -lt 400 ]; do\n"
        "      [ -n \"${STUB_PAUSE_RELEASE:-}\" ] && [ -e \"$STUB_PAUSE_RELEASE\" ] && break\n"
        "      sleep 0.05\n"
        "      i=$((i + 1))\n"
        "    done\n"
        "  fi\n"
        "fi\n"
        "exit $rc\n", encoding="utf-8")
    mvshim.chmod(0o755)
    real_ln = shutil.which("ln")
    lnshim = bindir / "ln"
    lnshim.write_text(
        "#!/bin/sh\n"
        f"'{real_ln}' \"$@\"; rc=$?\n"
        "if [ \"$rc\" -eq 0 ] && [ -n \"${STUB_CLAIM_REPLACE_PENDING_ONCE:-}\" ]; then\n"
        "  case \"${2:-}\" in *.tortoise-skills.claim-*)\n"
        "    if [ ! -e \"$STUB_CLAIM_REPLACE_PENDING_ONCE\" ]; then\n"
        "      : > \"$STUB_CLAIM_REPLACE_PENDING_ONCE\"\n"
        "      _d=\"$(dirname \"$2\")\"; _pm=\"$_d/.tortoise-skills.pending\"\n"
        "      awk -v p=\"${STUB_CLAIM_REPLACE_PID:-}\" -v r=\"live-race-rev\" "
        "'{ if ($0 ~ /^pid=/) print \"pid=\" p; else if ($0 ~ /^rev=/) print \"rev=\" r; else print }' "
        "\"$_pm\" > \"$_pm.rw\"\n"
        "      chmod 600 \"$_pm.rw\"\n"
        f"      '{real_mv}' -f \"$_pm.rw\" \"$_pm\"\n"
        "    fi ;;\n"
        "  esac\n"
        "fi\n"
        "exit $rc\n", encoding="utf-8")
    lnshim.chmod(0o755)
    return {"home": home, "project": project, "served": served,
            "bindir": bindir, "tmp_path": tmp_path}


def _base_env(j: dict, *, home: Path | None = None,
              extra: dict[str, str] | None = None,
              log: Path | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("STUB_")}
    # #16312: a host-exported HERMES_HOME would make `--harness hermes` resolve
    # its skill root into a REAL profile instead of the disposable fake home.
    env.pop("HERMES_HOME", None)
    env["HOME"] = str(home or j["home"])
    env["PATH"] = f"{j['bindir']}{os.pathsep}{env['PATH']}"
    env["STUB_SERVED"] = str(j["served"])
    if log is not None:
        env["STUB_REQUEST_LOG"] = str(log)
    if extra:
        env = {**env, **extra}
    return env


def _bash_binaries() -> list[str]:
    """The bash binaries a core journey must pass under: the PATH ``bash``,
    plus the system ``/bin/bash`` when it exists and is a DIFFERENT binary
    (macOS ships Bash 3.2 at /bin/bash while PATH may resolve a newer one)."""
    bins = ["bash"]
    if os.path.exists("/bin/bash"):
        path_bash = shutil.which("bash")
        if path_bash and os.path.realpath(path_bash) != os.path.realpath("/bin/bash"):
            bins.append("/bin/bash")
    return bins


def _run_piped(j: dict, harness: str, *, extra: dict[str, str] | None = None,
               home: Path | None = None, cwd: Path | None = None,
               log: Path | None = None,
               timeout: int = 60,
               bash_bin: str = "bash") -> subprocess.CompletedProcess:
    return subprocess.run(
        [bash_bin, "-s", "--", "--harness", harness],
        input=SCRIPT_BYTES.decode("utf-8"),
        cwd=str(cwd or j["project"]),
        env=_base_env(j, home=home, extra=extra, log=log),
        capture_output=True, text=True, timeout=timeout, start_new_session=True)


def _run_pty_piped(j: dict, harness: str, reply: str | None = "y\n", *,
                   on_prompt=None, extra: dict[str, str] | None = None,
                   home: Path | None = None, cwd: Path | None = None,
                   log: Path | None = None,
                   deadline_s: float = 25.0) -> tuple[int, str]:
    r_script, w_script = os.pipe()
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.close(w_script)
            os.dup2(r_script, 0)
            if r_script != 0:
                os.close(r_script)
            env = _base_env(j, home=home, extra=extra, log=log)
            os.chdir(str(cwd or j["project"]))
            os.execvpe("bash", ["bash", "-s", "--", "--harness", harness], env)  # noqa: S606 — deliberate exec of the system bash to drive the installer
        except BaseException:
            os._exit(127)
    os.close(r_script)
    os.set_blocking(w_script, False)
    os.set_blocking(master, False)
    pos = 0
    output = b""
    sent = False
    status = None
    closed_w = False
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        rlist = [master]
        wlist = [] if closed_w or pos >= len(SCRIPT_BYTES) else [w_script]
        r, w, _ = select.select(rlist, wlist, [], 0.05)
        if w:
            try:
                n = os.write(w_script, SCRIPT_BYTES[pos:pos + 4096])
                pos += n
            except (BlockingIOError, BrokenPipeError):
                closed_w = True
        if pos >= len(SCRIPT_BYTES) and not closed_w:
            with contextlib.suppress(OSError):
                os.close(w_script)
            closed_w = True
        if master in r:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                chunk = b""
                if status is not None:
                    break
            if chunk:
                output += chunk
                if not sent and b"[y/N]" in output:
                    if on_prompt is not None:
                        on_prompt()
                    if reply is not None:
                        os.write(master, reply.encode())
                    sent = True
            elif status is not None:
                break
        if status is None:
            done, st = os.waitpid(pid, os.WNOHANG)
            if done == pid:
                status = st
        else:
            r2, _, _ = select.select([master], [], [], 0.05)
            if not r2:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
    if status is None:
        os.kill(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
    if not closed_w:
        with contextlib.suppress(OSError):
            os.close(w_script)
    with contextlib.suppress(OSError):
        os.close(master)
    return os.waitstatus_to_exitcode(status), output.decode("utf-8", "replace")


def _skills_dir(j: dict, harness: str) -> Path:
    return {
        "claude": j["project"] / ".claude" / "skills",
        "codex": j["project"] / ".agents" / "skills",
        "cursor": j["project"] / ".cursor" / "skills",
        "pi": j["home"] / ".pi" / "agent" / "skills",
        "hermes": j["home"] / ".hermes" / "skills",
        "antigravity": j["project"] / ".agents" / "skills",
        # #17969 — the seven added harnesses, each into its documented root.
        "copilot": j["project"] / ".github" / "skills",
        "gemini": j["project"] / ".gemini" / "skills",
        "windsurf": j["project"] / ".devin" / "skills",
        "opencode": j["project"] / ".opencode" / "skills",
        "kiro": j["project"] / ".kiro" / "skills",
        "cline": j["project"] / ".cline" / "skills",
        "kilocode": j["project"] / ".kilo" / "skills",
    }[harness]


def _snap(root: Path, *, ignore: set[str] | None = None) -> dict:
    ignore = ignore or set()
    out: dict = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if rel in ignore:
            continue
        if p.is_symlink():
            out[rel] = ("link", os.readlink(p))
        elif p.is_dir():
            out[rel] = ("dir",)
        else:
            out[rel] = ("file", p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
    return out


def _leftovers(skills: Path) -> list[str]:
    out = []
    for p in skills.rglob("*"):
        if p.name == ".tortoise-skills.pending":
            continue
        if (".stage-" in p.name or ".restore." in p.name or ".new." in p.name
                or ".bak." in p.name or ".res." in p.name or ".stale." in p.name
                or ".claim-" in p.name or ".tortoise-stamp." in p.name):
            out.append(p.name)
    return out


def _assert_no_requests(log: Path) -> None:
    """The curl shim logs every requested skill; an empty (or absent) log
    proves the run made no download request before it stopped."""
    assert log.read_text(encoding="utf-8") == "" if log.exists() else True


def _assert_receipt_matches(skills: Path) -> None:
    receipt = (skills / ".tortoise-skills-version").read_text(encoding="utf-8")
    hashes = dict(re.findall(r"^sha256\.(\S+)=([0-9a-f]+)$", receipt, re.M))
    for name in SKILLS:
        assert hashes.get(name) == hashlib.sha256(
            (skills / name / "SKILL.md").read_bytes()).hexdigest(), (
            f"receipt hash for {name} must match installed disk bytes")


def _pending_dir(j: dict) -> Path:
    candidates = list(j["project"].glob("**/.tortoise-skills.pending"))
    candidates += list(j["home"].glob("**/.tortoise-skills.pending"))
    assert len(candidates) == 1, candidates
    marker = candidates[0]
    pid = re.search(r"^id=(.+)$", marker.read_text(encoding="utf-8"), re.M).group(1)
    found = list((j["home"] / ".tortoise" / "skill-recovery").glob(
        f"*/pending-{pid}"))
    assert len(found) == 1, found
    return found[0]


def _no_sha_extra(j: dict) -> dict:
    tp = j["tmp_path"] / "noshapath"
    tp.mkdir(exist_ok=True)
    for cmd in ("bash", "sh", "cp", "mv", "rm", "mkdir", "chmod", "cat", "grep",
                "awk", "sed", "tr", "cut", "sort", "uniq", "head", "tail", "cmp",
                "cksum", "stat", "ln", "rmdir", "id", "uname", "hostname", "od",
                "date", "mktemp", "env", "dirname", "basename", "sleep", "perl",
                "wc"):
        real = shutil.which(cmd)
        if real and not (tp / cmd).exists():
            (tp / cmd).symlink_to(real)
    return {"PATH": f"{j['bindir']}{os.pathsep}{tp}"}


def _spawn_paused(j: dict, harness: str, pause_at: str, *,
                  extra: dict[str, str] | None = None,
                  cwd: Path | None = None, home: Path | None = None,
                  log: Path | None = None) -> dict:
    import threading
    ready = j["tmp_path"] / f"pause-{pause_at}-ready"
    env_extra = {**(extra or {}), "STUB_PAUSE_AT": pause_at, "STUB_PAUSE_READY": str(ready)}
    proc = subprocess.Popen(
        ["bash", "-s", "--", "--harness", harness],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(cwd or j["project"]),
        env=_base_env(j, home=home, extra=env_extra, log=log),
        start_new_session=True)

    def feed() -> None:
        try:
            proc.stdin.write(SCRIPT_BYTES)
            proc.stdin.flush()
            proc.stdin.close()
        except Exception:
            pass
    threading.Thread(target=feed, daemon=True).start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if ready.exists() or proc.poll() is not None:
            break
        time.sleep(0.01)
    assert ready.exists(), (
        f"installer never reached pause point {pause_at}: "
        + proc.communicate(timeout=5)[1].decode("utf-8", "replace"))
    return {"proc": proc, "ready": ready}


def _kill_group(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream:
                stream.close()
        except Exception:
            pass


def _run_pty_paused(j: dict, harness: str, pause_at: str, reply: str = "y\n",
                    *, extra: dict[str, str] | None = None,
                    cwd: Path | None = None, home: Path | None = None) -> None:
    """Drive the installer under a PTY (so consent prompts reach a real
    /dev/tty) until the mv-shim ``pause_at`` point is reached, then SIGKILL the
    process group — leaving a paused/interrupted installer state to recover."""
    ready = j["tmp_path"] / f"pause-{pause_at}-ready"
    env_extra = {**(extra or {}), "STUB_PAUSE_AT": pause_at,
                 "STUB_PAUSE_READY": str(ready)}
    r_script, w_script = os.pipe()
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.close(w_script)
            os.dup2(r_script, 0)
            if r_script != 0:
                os.close(r_script)
            env = _base_env(j, home=home, extra=env_extra)
            os.chdir(str(cwd or j["project"]))
            os.execvpe("bash", ["bash", "-s", "--", "--harness", harness], env)  # noqa: S606
        except BaseException:
            os._exit(127)
    os.close(r_script)
    os.set_blocking(w_script, False)
    os.set_blocking(master, False)
    pos = 0
    sent = False
    closed_w = False
    output = b""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not ready.exists():
        rlist = [master]
        wlist = [] if closed_w or pos >= len(SCRIPT_BYTES) else [w_script]
        r, w, _ = select.select(rlist, wlist, [], 0.05)
        if w:
            try:
                n = os.write(w_script, SCRIPT_BYTES[pos:pos + 4096])
                pos += n
            except (BlockingIOError, BrokenPipeError):
                closed_w = True
        if pos >= len(SCRIPT_BYTES) and not closed_w:
            with contextlib.suppress(OSError):
                os.close(w_script)
            closed_w = True
        if master in r:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                chunk = b""
            if chunk:
                output += chunk
                if not sent and b"[y/N]" in output:
                    if reply is not None:
                        os.write(master, reply.encode())
                    sent = True
    # Kill the process group BEFORE closing the master: closing the master sends
    # SIGHUP to the foreground process group, so killing first leaves a clean
    # SIGKILL-interrupted state (and reaps it even when the pause is missed).
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, 0)
    if not closed_w:
        with contextlib.suppress(OSError):
            os.close(w_script)
    with contextlib.suppress(OSError):
        os.close(master)
    assert ready.exists(), (
        f"installer never reached pause point {pause_at} under a PTY")


# 1) Fresh/update/repeat journey on the real public payloads, every supported harness.
@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "pi",
                                     "hermes", "antigravity",
                                     "copilot", "gemini", "windsurf",
                                     "opencode", "kiro", "cline", "kilocode"])
def test_public_payload_install_update_and_repeat_all_clients(tmp_path, harness):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, harness)

    fresh = _run_piped(j, harness)
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    for name in SKILLS:
        live = skills / name / "SKILL.md"
        assert live.read_bytes() == ACTUAL_PAYLOADS[name].encode(), (
            f"{harness}: fresh {name} was not the public payload")
        assert stat.S_IMODE(live.stat().st_mode) == 0o644
        assert not (skills / name / "SKILL.md.bak").exists()
    _assert_receipt_matches(skills)
    assert not _leftovers(skills)
    if harness == "codex":
        assert (j["project"] / "AGENTS.md").exists()
    else:
        assert not (j["project"] / "AGENTS.md").exists()

    first = _snap(skills)
    repeat = _run_piped(j, harness)
    assert repeat.returncode == 0, repeat.stdout + repeat.stderr
    assert _snap(skills) == first, "unchanged repeat drifted"
    _assert_receipt_matches(skills)

    _serve_version(j["served"], "B")
    updated = _run_piped(j, harness)
    assert updated.returncode == 0, updated.stdout + updated.stderr
    for name in SKILLS:
        live = skills / name / "SKILL.md"
        assert f"FIXTURE-B-BODY-{name}" in live.read_text(encoding="utf-8")
        assert (skills / name / "SKILL.md.bak").read_bytes() == (
            ACTUAL_PAYLOADS[name].encode())
    _assert_receipt_matches(skills)
    after_b = _snap(skills)
    again = _run_piped(j, harness)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _snap(skills) == after_b, "B repeat drifted"
    assert not _leftovers(skills)


# 2) Shared Codex/Antigravity root, receipt metadata and separate Codex outcome.
def test_shared_root_receipt_and_separate_codex_instructions(tmp_path):
    j = _install_journey(tmp_path)
    skills = j["project"] / ".agents" / "skills"
    _serve_version(j["served"], "")
    res = _run_piped(j, "codex")
    assert res.returncode == 0, res.stdout + res.stderr
    receipt = (skills / ".tortoise-skills-version").read_text(encoding="utf-8")
    assert "harness=codex" in receipt
    assert "compatible_harnesses=antigravity codex" in receipt
    assert "skipped" not in receipt
    _assert_receipt_matches(skills)
    agents_after_codex = (j["project"] / "AGENTS.md").read_bytes()

    _serve_version(j["served"], "B")
    res = _run_piped(j, "antigravity")
    assert res.returncode == 0, res.stdout + res.stderr
    receipt = (skills / ".tortoise-skills-version").read_text(encoding="utf-8")
    assert "harness=antigravity" in receipt
    assert "compatible_harnesses=antigravity codex" in receipt
    assert (j["project"] / "AGENTS.md").read_bytes() == agents_after_codex
    _assert_receipt_matches(skills)
    for name in SKILLS:
        assert "FIXTURE-B-BODY-" in (skills / name / "SKILL.md").read_text()

    other = tmp_path / "other-project"
    other.mkdir()
    res = _run_piped(j, "antigravity", cwd=other)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (other / "AGENTS.md").exists()
    _assert_receipt_matches(other / ".agents" / "skills")

    # A Codex refusal still exits 3 after delivering the skills and leaves the
    # existing instructions unchanged.
    broken = tmp_path / "broken-project"
    broken.mkdir()
    agents = broken / "AGENTS.md"
    agents.write_bytes(b"\xef\xbb\xbf<!-- tortoise:start -->\nstale\n<!-- tortoise:end -->\n")
    before = agents.read_bytes()
    res = _run_piped(j, "codex", cwd=broken)
    assert res.returncode == 3, res.stdout + res.stderr
    assert agents.read_bytes() == before
    assert (broken / ".agents" / "skills" / ".tortoise-skills-version").exists()
    _assert_receipt_matches(broken / ".agents" / "skills")


# 3) Ownership checks stop before any download or change.
def test_ownership_guards_stop_before_download_or_change(tmp_path):
    def fresh(case: str) -> dict:
        return _install_journey(tmp_path / case)

    # Linked parent directory (project .agents -> elsewhere).
    j = fresh("parent-link")
    elsewhere = j["tmp_path"] / "elsewhere"
    elsewhere.mkdir()
    (j["project"] / ".agents").symlink_to(elsewhere)
    log = j["tmp_path"] / "requests.log"
    res = _run_piped(j, "codex", log=log)
    assert res.returncode != 0
    _assert_no_requests(log)
    assert not list(elsewhere.rglob("SKILL.md"))
    assert list(elsewhere.iterdir()) == [], (
        "a symlinked parent must fail BEFORE mkdir: nothing may be created inside it")
    assert "remedy:" in res.stderr and ".agents" in res.stderr

    # Linked individual destination file: clean failure, not an unbound variable.
    j = fresh("file-link")
    skills = j["home"] / ".pi" / "agent" / "skills"
    (skills / "tortoise-decide").mkdir(parents=True)
    victim = j["tmp_path"] / "victim.txt"
    victim.write_text("DO NOT TOUCH\n", encoding="utf-8")
    (skills / "tortoise-decide" / "SKILL.md").symlink_to(victim)
    log = j["tmp_path"] / "requests.log"
    res = _run_piped(j, "pi", log=log)
    assert res.returncode != 0
    assert "unbound variable" not in res.stderr
    assert victim.read_text(encoding="utf-8") == "DO NOT TOUCH\n"
    _assert_no_requests(log)
    assert "SKILL.md" in res.stderr and "remedy:" in res.stderr

    # Managed Pi profile marker stops before mkdir/curl.
    j = fresh("managed-pi")
    marker = j["home"] / ".pi" / "agent" / "skills-repos.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("managed: true\n", encoding="utf-8")
    before_home = _snap(j["home"])
    log = j["tmp_path"] / "requests.log"
    res = _run_piped(j, "pi", log=log)
    assert res.returncode != 0
    assert "managed Pi profile" in res.stderr
    assert "remedy:" in res.stderr
    assert _snap(j["home"]) == before_home
    _assert_no_requests(log)

    # Competing legacy + current Codex roots stop with both paths named.
    j = fresh("competing-roots")
    for root in (".codex/skills", ".agents/skills"):
        d = j["project"] / root / "tortoise-decide"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(ACTUAL_PAYLOADS["tortoise-decide"], encoding="utf-8")
    agents = j["project"] / "AGENTS.md"
    agents.write_text("# House\n", encoding="utf-8")
    before = _snap(j["project"])
    log = j["tmp_path"] / "requests.log"
    res = _run_piped(j, "codex", log=log)
    assert res.returncode != 0
    assert "competing skill locations" in res.stderr
    assert ".codex/skills" in res.stderr and ".agents/skills" in res.stderr
    assert _snap(j["project"]) == before
    _assert_no_requests(log)

    # Pi competing personal copy stops without creating/touching the other root.
    j = fresh("pi-competing")
    competitor = j["home"] / ".agents" / "skills" / "tortoise-decide"
    competitor.mkdir(parents=True)
    (competitor / "SKILL.md").write_text(ACTUAL_PAYLOADS["tortoise-decide"], encoding="utf-8")
    before = _snap(j["home"])
    log = j["tmp_path"] / "requests.log"
    res = _run_piped(j, "pi", log=log)
    assert res.returncode != 0
    assert "competing Tortoise skills copy" in res.stderr
    assert ".agents/skills" in res.stderr
    assert _snap(j["home"]) == before
    _assert_no_requests(log)


# 4) Legacy Codex/Antigravity copies are migrated through merge + access check.
@pytest.mark.parametrize("harness,legacy", [("codex", ".codex/skills"),
                                            ("antigravity", ".agent/skills")])
def test_legacy_copy_is_read_for_merge_and_access_comparison(tmp_path, harness, legacy):
    j = _install_journey(tmp_path)
    legacy_root = j["project"] / legacy
    for name in SKILLS:
        d = legacy_root / name
        d.mkdir(parents=True)
        text = ACTUAL_PAYLOADS[name]
        if name == "tortoise-decide":
            text = text.replace("name: tortoise-decide\n",
                                "name: tortoise-decide\nsubjects.team: legacy-team\n", 1)
            text = text.rstrip("\n") + "\n---\n> legacy trailer kept\n"
        if name == "how-to-use-tortoise":
            text = re.sub(r"^allowed-tools: .*$", "allowed-tools: read write",
                          text, count=1, flags=re.M)
        (d / "SKILL.md").write_text(text, encoding="utf-8")
    legacy_snapshot = _snap(legacy_root)
    legacy_originals = {name: (legacy_root / name / "SKILL.md").read_bytes()
                        for name in SKILLS}
    _serve_version(j["served"], "B")

    # New access in the public payload needs consent; no TTY defers before write.
    deferred = _run_piped(j, harness)
    assert deferred.returncode == 1, deferred.stdout + deferred.stderr
    assert "new tool access" in (deferred.stdout + deferred.stderr)
    assert "edit" in (deferred.stdout + deferred.stderr)
    skills = j["project"] / ".agents" / "skills"
    assert not list(skills.iterdir())
    assert not (j["project"] / "AGENTS.md").exists()
    assert _snap(legacy_root) == legacy_snapshot

    rc, out = _run_pty_piped(j, harness, "y\n")
    assert rc == 0, out
    assert _snap(legacy_root) == legacy_snapshot, "legacy original was not preserved"
    for name in SKILLS:
        assert (skills / name / "SKILL.md.bak").read_bytes() == legacy_originals[name]
    live = skills / "tortoise-decide" / "SKILL.md"
    merged = live.read_text(encoding="utf-8")
    assert "subjects.team: legacy-team" in merged
    assert "> legacy trailer kept" in merged
    assert merged.count("> legacy trailer kept") == 1
    assert "FIXTURE-B-BODY-tortoise-decide" in merged
    assert "allowed-tools: read write edit bash grep find" in (
        skills / "how-to-use-tortoise" / "SKILL.md").read_text(encoding="utf-8")
    _assert_receipt_matches(skills)
    assert "migrated from legacy copy" in out
    repeated = _run_piped(j, harness)
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert _snap(legacy_root) == legacy_snapshot
    _assert_receipt_matches(skills)


# 5) Access consent: decline, accept, manual restriction, edit during prompt,
#    accept-then-fail retry, and bounded timeout.
def test_access_consent_binds_to_unchanged_update_and_fresh_after_restriction(tmp_path):
    j = _install_journey(tmp_path)
    narrow = {"how-to-use-tortoise": "read write"}
    _serve_version(j["served"], "", tools=narrow)
    assert _run_piped(j, "pi").returncode == 0
    skills = j["home"] / ".pi" / "agent" / "skills"
    baseline = _snap(skills)

    _serve_version(j["served"], "C")  # full public declaration adds tools
    no_tty = _run_piped(j, "pi")
    assert no_tty.returncode == 1, no_tty.stdout + no_tty.stderr
    assert "new tool access" in (no_tty.stdout + no_tty.stderr)
    assert "editing files" in (no_tty.stdout + no_tty.stderr)
    assert _snap(skills) == baseline

    rc, out = _run_pty_piped(j, "pi", "n\n")
    assert rc == 1, out
    assert "declined" in out and "editing files" in out
    assert _snap(skills) == baseline

    rc, out = _run_pty_piped(j, "pi", "y\n")
    assert rc == 0, out
    accepted = _snap(skills)
    assert "allowed-tools: read write edit bash grep find" in (
        skills / "how-to-use-tortoise" / "SKILL.md").read_text()
    repeat = _run_piped(j, "pi")
    assert repeat.returncode == 0
    assert "[y/N]" not in (repeat.stdout + repeat.stderr)
    assert _snap(skills) == accepted

    # A later manual restriction changes the on-disk bytes, so consent is fresh.
    restricted = skills / "how-to-use-tortoise" / "SKILL.md"
    text = restricted.read_text(encoding="utf-8").replace(
        "allowed-tools: read write edit bash grep find",
        "allowed-tools: read write")
    restricted.write_text(text, encoding="utf-8")
    restricted_snap = _snap(skills)
    blocked = _run_piped(j, "pi")
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "new tool access" in (blocked.stdout + blocked.stderr)
    assert _snap(skills) == restricted_snap

    # A terminal that never answers times out and changes nothing.
    # deadline_s must exceed the 10s read -t window by a wide margin: a tight
    # bound SIGKILLed the pty before the read timed out, flaking the rc==1.
    rc, out = _run_pty_piped(j, "pi", None, deadline_s=30)
    assert rc == 1, out
    assert "timed out" in out
    assert _snap(skills) == restricted_snap

    # Edit between the question and yes: after-prompt recheck aborts without
    # overwriting the edit.
    def edit_during_prompt() -> None:
        extra = skills / "tortoise-decide" / "SKILL.md"
        extra.write_text(extra.read_text(encoding="utf-8") + "\nEDIT-DURING-PROMPT\n",
                         encoding="utf-8")
    rc, out = _run_pty_piped(j, "pi", "y\n", on_prompt=edit_during_prompt)
    assert rc != 0, out
    assert "changed during update" in out
    assert "EDIT-DURING-PROMPT" in (
        skills / "tortoise-decide" / "SKILL.md").read_text(encoding="utf-8")
    # No consent was recorded for the aborted attempt: still prompts next time.
    again = _run_piped(j, "pi")
    assert again.returncode == 1

    # Accept then fail during replacement: the accepted unchanged request is
    # remembered once the prior set is restored by recovery.
    once = j["tmp_path"] / "fail-new-once"
    fail_extra = {"STUB_FAIL_NEW_ONCE": str(once),
                  "STUB_FAIL_NEW_MATCH": "tortoise-decide/SKILL.md"}
    before_failed_accept = _snap(skills)
    rc, out = _run_pty_piped(j, "pi", "y\n", extra=fail_extra)
    assert rc != 0, out
    assert _snap(skills) == before_failed_accept
    retry = _run_piped(j, "pi")
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert "allowed-tools: read write edit bash grep find" in (
        skills / "how-to-use-tortoise" / "SKILL.md").read_text()


# 6) Failed preparation and malformed payloads leave the set and receipt intact.
def test_failed_preparation_and_malformed_payloads_leave_set_unchanged(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    bad = _run_piped(j, "pi", extra={"STUB_FAIL_SKILL": SKILLS[1]})
    assert bad.returncode == 1
    assert not list(skills.iterdir())
    assert not (skills / ".tortoise-skills-version").exists()

    assert _run_piped(j, "pi").returncode == 0
    before = _snap(skills)

    _serve_version(j["served"], "B")
    for env in ({"STUB_FAIL_SKILL": SKILLS[0]}, {"STUB_FAIL_SKILL": SKILLS[1]}):
        res = _run_piped(j, "pi", extra=env)
        assert res.returncode == 1, res.stdout + res.stderr
        assert _snap(skills) == before
    _serve_version(j["served"], "", tools=None)
    # prepared payloads that are truncated, empty, wrong-name or headerless
    for label, raw in {
        "bad-name": ACTUAL_PAYLOADS["tortoise-decide"].replace(
            "name: tortoise-decide", "name: wrong-name", 1),
        "empty-body": ("---\nname: tortoise-decide\ndescription: x\n"
                       "allowed-tools: read write bash grep\n---\n\n   \n"),
        "incomplete-header": ("---\nname: tortoise-decide\ndescription: x\n"
                              "allowed-tools: read write bash grep\n"),
        "name-in-body-only": "# name: tortoise-decide\nbody only\n",
    }.items():
        (j["served"] / "tortoise-decide" / "SKILL.md").write_text(raw, encoding="utf-8")
        res = _run_piped(j, "pi")
        assert res.returncode == 1, (label, res.stdout, res.stderr)
        assert _snap(skills) == before, f"{label} changed the installed set"
        assert not _leftovers(skills)

    # Ceiling rejection before write for a fresh set and for a missing sibling.
    # `fictional_tool` is injected on the sibling that is UNLINKED below, so the
    # ceiling is proven to hold for a fresh re-install of a missing sibling — not
    # just for a file that already exists.
    bad_tools = {"tortoise-decide": "read write bash grep fictional_tool"}
    fresh = _install_journey(tmp_path / "ceiling-fresh")
    _serve_version(fresh["served"], "", tools=bad_tools)
    res = _run_piped(fresh, "codex")
    assert res.returncode == 1
    assert "outside the reviewed public release tools" in res.stderr
    assert "fictional_tool" in res.stderr
    assert not list((fresh["project"] / ".agents" / "skills").iterdir())
    assert not (fresh["project"] / "AGENTS.md").exists()

    # The ceiling is also enforced when the offending sibling is MISSING from the
    # destination (a fresh re-install of it): the served payload is still vetted
    # before anything is written.
    _serve_version(j["served"], "", tools=bad_tools)
    (skills / "tortoise-decide" / "SKILL.md").unlink()
    snap = _snap(skills)
    res = _run_piped(j, "pi")
    assert res.returncode == 1
    assert "outside the reviewed public release tools" in res.stderr
    assert "fictional_tool" in res.stderr
    assert _snap(skills) == snap


# 7) Multi-paragraph foreign trailer, local edit recovery and bounded duplicates.
def test_trailer_and_edited_previous_copy_survive_later_updates(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    for name in SKILLS:
        d = skills / name
        d.mkdir(parents=True)
        text = ACTUAL_PAYLOADS[name]
        if name == "tortoise-decide":
            text = text.replace("name: tortoise-decide\n",
                                "name: tortoise-decide\nsubjects.team: custom\n", 1)
            text = text.rstrip("\n") + (
                "\n---\n> first paragraph line one\n> first paragraph line two\n\n"
                "> second paragraph line\n")
        elif name == "how-to-use-tortoise":
            text = text.rstrip("\n") + "\n\n> ordinary old body quotation\n---\n> single trailer\n"
        (d / "SKILL.md").write_text(text, encoding="utf-8")
    # An unrelated file in a skill directory must survive the update untouched.
    unrelated = skills / "tortoise-decide" / "NOTES.txt"
    unrelated.write_text("unrelated note\n", encoding="utf-8")
    originals = {name: (skills / name / "SKILL.md").read_bytes()
                 for name in SKILLS}

    _serve_version(j["served"], "B")
    for attempt in range(2):
        res = _run_piped(j, "pi")
        assert res.returncode == 0, res.stdout + res.stderr
        decide = (skills / "tortoise-decide" / "SKILL.md").read_text(encoding="utf-8")
        assert decide.count("> first paragraph line one") == 1
        assert decide.count("> second paragraph line") == 1
        assert "> first paragraph line two\n\n> second paragraph line" in decide
        assert "subjects.team: custom" in decide
        how_to = (skills / "how-to-use-tortoise" / "SKILL.md").read_text(encoding="utf-8")
        assert "> single trailer" in how_to
        assert "ordinary old body quotation" not in how_to
        _assert_receipt_matches(skills)
        if attempt == 0:
            first = _snap(skills)
        else:
            assert _snap(skills) == first

    # The first backup is the ORIGINAL pre-B bytes (including the foreign
    # trailer), not the merged B output, and the unrelated skill-dir file lives.
    for name in SKILLS:
        assert (skills / name / "SKILL.md.bak").read_bytes() == originals[name], (
            f"the first backup of {name} must be the original pre-B bytes")
    assert unrelated.read_text(encoding="utf-8") == "unrelated note\n", (
        "an unrelated file in a skill directory must survive the update")

    live = skills / "tortoise-decide" / "SKILL.md"
    edited_b = live.read_text(encoding="utf-8") + "\nLOCAL-EDIT-B-TO-KEEP\n"
    live.write_text(edited_b, encoding="utf-8")
    live.chmod(0o600)
    edited_b_bytes = live.read_bytes()

    _serve_version(j["served"], "C")
    res = _run_piped(j, "pi")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "edited locally" in res.stderr
    matches = re.findall(r"previous copy saved at (\S+)", res.stdout)
    assert matches, res.stdout
    recovery = Path(matches[0])
    assert recovery.exists()
    assert recovery.read_bytes() == edited_b_bytes
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o600
    assert (skills / "tortoise-decide" / "SKILL.md.bak").read_bytes() != edited_b_bytes
    assert "FIXTURE-C-BODY-tortoise-decide" in live.read_text(encoding="utf-8")
    assert "LOCAL-EDIT-B-TO-KEEP" not in live.read_text(encoding="utf-8")
    assert stat.S_IMODE(live.stat().st_mode) == 0o600
    _assert_receipt_matches(skills)

    # Another success keeps the edited B copy retrievable and does not multiply
    # recovery files.
    _serve_version(j["served"], "D")
    res = _run_piped(j, "pi")
    assert res.returncode == 0, res.stdout + res.stderr
    assert recovery.read_bytes() == edited_b_bytes
    rec_files = [p for p in (j["home"] / ".tortoise" / "skill-recovery").rglob("*")
                 if p.is_file()]
    # The edited-B copy is saved once and deduped by hash across later updates:
    # exactly one recovery file holds those bytes.
    assert sum(p.read_bytes() == edited_b_bytes for p in rec_files) == 1, rec_files
    newer = live.read_text(encoding="utf-8") + "\nNEWER-EDIT\n"
    live.write_text(newer, encoding="utf-8")
    failed = _run_piped(j, "pi", extra={"STUB_FAIL_ALL": "1"})
    assert failed.returncode == 1
    assert live.read_text(encoding="utf-8") == newer
    assert recovery.read_bytes() == edited_b_bytes
    outdir = tmp_path / "empty-recovery"
    outdir.mkdir()
    copied = outdir / "SKILL.md"
    shutil.copyfile(recovery, copied)
    assert copied.read_bytes() == edited_b_bytes


# 8) Interruption: overlap blocks, offline restore, conflict, wrong HOME, no SHA.
def test_interrupted_update_recovery_conflict_and_no_sha(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "antigravity")
    assert _run_piped(j, "antigravity").returncode == 0
    a_snapshot = _snap(skills)
    _serve_version(j["served"], "B")
    paused = _spawn_paused(j, "antigravity", "skill")
    proc = paused["proc"]
    marker = skills / ".tortoise-skills.pending"
    assert marker.exists()
    marker_text = marker.read_text(encoding="utf-8")
    assert "state=pending" in marker_text
    assert str(j["home"]) not in marker_text
    for name in SKILLS:
        assert name not in marker_text
    b_count = sum("FIXTURE-B-BODY-" in (skills / n / "SKILL.md").read_text()
                  for n in SKILLS)
    assert b_count == 1
    assert not (skills / ".tortoise-skills-version").exists()
    assert not _leftovers(skills)

    # A concurrent run is blocked by the live reservation with no requests.
    log = tmp_path / "overlap.log"
    overlap = _run_piped(j, "antigravity", log=log)
    assert overlap.returncode == 1
    assert "another skills update holds the reservation" in overlap.stderr
    _assert_no_requests(log)
    _kill_group(proc)

    # Wrong HOME has no verified pending record: stops before any request/change.
    mix = {k: v for k, v in _snap(skills).items()
           if k != ".tortoise-skills.pending"}
    wrong_home = tmp_path / "wrong-home"
    wrong_home.mkdir()
    wrong_log = tmp_path / "wrong.log"
    wrong = _run_piped(j, "antigravity", home=wrong_home, log=wrong_log)
    assert wrong.returncode == 1
    assert "no recovery record in this HOME" in wrong.stderr
    assert wrong_log.read_text(encoding="utf-8") == "" if wrong_log.exists() else True
    assert _snap(skills) == {**mix, ".tortoise-skills.pending": _snap(skills)[".tortoise-skills.pending"]}
    assert not (wrong_home / ".tortoise").exists()

    # Offline retry restores A and its receipt before any update can proceed.
    restored = _run_piped(j, "antigravity", extra={"STUB_FAIL_ALL": "1"})
    assert restored.returncode == 1
    assert _snap(skills) == a_snapshot
    assert not marker.exists()
    assert not _leftovers(skills)

    # Successful retry then repeat.
    ok = _run_piped(j, "antigravity")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    after_b = _snap(skills)
    assert _run_piped(j, "antigravity").returncode == 0
    assert _snap(skills) == after_b

    # Conflict: edit one replaced sibling after interruption; retry makes no
    # request, preserves the mix/edit and names the live file and original copy.
    case = tmp_path / "conflict"
    case.mkdir()
    jc = _install_journey(case)
    skills_c = _skills_dir(jc, "pi")
    assert _run_piped(jc, "pi").returncode == 0
    _serve_version(jc["served"], "B")
    paused = _spawn_paused(jc, "pi", "skill")
    _kill_group(paused["proc"])
    changed = next(n for n in SKILLS
                   if "FIXTURE-B-BODY-" in (skills_c / n / "SKILL.md").read_text())
    live = skills_c / changed / "SKILL.md"
    live.write_text(live.read_text(encoding="utf-8") + "\nLATER-EDIT-AFTER-KILL\n",
                    encoding="utf-8")
    log_c = case / "conflict.log"
    mix = {k: v for k, v in _snap(skills_c).items()
           if k != ".tortoise-skills.pending"}
    conflict = _run_piped(jc, "pi", extra={"STUB_FAIL_ALL": "1"}, log=log_c)
    assert conflict.returncode == 1
    assert log_c.read_text(encoding="utf-8") == "" if log_c.exists() else True
    assert {k: v for k, v in _snap(skills_c).items()
            if k != ".tortoise-skills.pending"} == mix
    assert "conflicting live file:" in conflict.stderr and str(live) in conflict.stderr
    assert "recoverable original:" in conflict.stderr
    orig = re.search(r"recoverable original: (\S+)", conflict.stderr)
    assert orig and Path(orig.group(1)).exists()

    # Corrupt the saved original (one byte): still a conflict, no requests.
    pdir = _pending_dir(jc)
    target = pdir / f"prior-{changed}.copy1"
    data = bytearray(target.read_bytes())
    data[len(data) // 2] = (data[len(data) // 2] + 1) % 256
    target.write_bytes(bytes(data))
    log_c.unlink(missing_ok=True)
    corrupt = _run_piped(jc, "pi", extra={"STUB_FAIL_ALL": "1"}, log=log_c)
    assert corrupt.returncode == 1
    assert "missing or damaged" in corrupt.stderr
    assert log_c.read_text(encoding="utf-8") == "" if log_c.exists() else True
    assert target.exists()

    # No SHA utility and no receipt: paired copies recover exact A absence.
    case2 = tmp_path / "no-sha"
    case2.mkdir()
    j2 = _install_journey(case2)
    skills2 = _skills_dir(j2, "pi")
    extra2 = _no_sha_extra(j2)
    assert _run_piped(j2, "pi", extra=extra2).returncode == 0
    (skills2 / ".tortoise-skills-version").unlink()
    a2 = _snap(skills2)
    _serve_version(j2["served"], "B")
    paused = _spawn_paused(j2, "pi", "skill", extra=extra2)
    _kill_group(paused["proc"])
    restored2 = _run_piped(j2, "pi", extra={**extra2, "STUB_FAIL_ALL": "1"})
    assert restored2.returncode == 1
    assert _snap(skills2) == a2
    assert not (skills2 / ".tortoise-skills-version").exists()
    ok2 = _run_piped(j2, "pi", extra=extra2)
    assert ok2.returncode == 0, ok2.stdout + ok2.stderr
    receipt2 = (skills2 / ".tortoise-skills-version").read_text(encoding="utf-8")
    assert "sha256." not in receipt2
    assert "no SHA-256 utility" in (ok2.stdout + ok2.stderr)


# 8b) A one-byte corruption of a saved recovery copy is a SINGLE fault — the
#     live files are untouched — so recovery must fail closed with "missing or
#     damaged" and make no requests, under SHA (integrity digest) and without
#     SHA (paired copy).
def test_corrupt_saved_copy_fails_closed_with_and_without_sha(tmp_path):
    for label, mk_extra in (("sha", None), ("no-sha", _no_sha_extra)):
        case = tmp_path / label
        case.mkdir()
        j = _install_journey(case)
        skills = _skills_dir(j, "pi")
        extra = mk_extra(j) if mk_extra is not None else {}
        assert _run_piped(j, "pi", extra=extra).returncode == 0
        _serve_version(j["served"], "B")
        paused = _spawn_paused(j, "pi", "skill", extra=extra)
        _kill_group(paused["proc"])
        changed = next(n for n in SKILLS
                       if "FIXTURE-B-BODY-" in (skills / n / "SKILL.md").read_text())
        target = _pending_dir(j) / f"prior-{changed}.copy1"
        data = bytearray(target.read_bytes())
        data[len(data) // 2] = (data[len(data) // 2] + 1) % 256
        target.write_bytes(bytes(data))
        log = case / "requests.log"
        corrupt = _run_piped(j, "pi", extra={**extra, "STUB_FAIL_ALL": "1"}, log=log)
        assert corrupt.returncode == 1, corrupt.stderr
        assert "missing or damaged" in corrupt.stderr
        _assert_no_requests(log)
        assert target.exists()
        # The live file the interrupted update touched is left as-is (B), never
        # silently "restored" from a damaged record.
        assert "FIXTURE-B-BODY-" in (skills / changed / "SKILL.md").read_text()


# 9) Interrupted undo resumes; completed update survives retry.
def test_interrupted_undo_resumes_and_completed_update_survives(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    assert _run_piped(j, "pi").returncode == 0
    a_snapshot = _snap(skills)
    _serve_version(j["served"], "B")
    paused = _spawn_paused(j, "pi", "skill")
    _kill_group(paused["proc"])
    mix = {k: v for k, v in _snap(skills).items()
           if k != ".tortoise-skills.pending"}

    once = tmp_path / "fail-restore-once"
    log = tmp_path / "restore-fail.log"
    failed = _run_piped(j, "pi", extra={"STUB_FAIL_RESTORE_ONCE": str(once)},
                        log=log)
    assert failed.returncode == 1
    _assert_no_requests(log)
    assert {k: v for k, v in _snap(skills).items()
            if k != ".tortoise-skills.pending"} == mix
    assert (skills / ".tortoise-skills.pending").exists()
    assert "conflicting live file:" in failed.stderr
    assert "recoverable original:" in failed.stderr

    resumed = _run_piped(j, "pi", extra={"STUB_FAIL_ALL": "1"})
    assert resumed.returncode == 1
    assert _snap(skills) == a_snapshot
    assert not (skills / ".tortoise-skills.pending").exists()
    assert not _leftovers(skills)

    # Interruption after completion meta is written keeps B and the receipt.
    assert _run_piped(j, "pi").returncode == 0
    _serve_version(j["served"], "C")
    paused = _spawn_paused(j, "pi", "completed")
    _kill_group(paused["proc"])
    for name in SKILLS:
        assert "FIXTURE-C-BODY-" in (skills / name / "SKILL.md").read_text()
    assert (skills / ".tortoise-skills-version").exists()
    assert (skills / ".tortoise-skills.pending").exists()
    closed = _run_piped(j, "pi", extra={"STUB_FAIL_ALL": "1"})
    assert closed.returncode == 1
    assert not (skills / ".tortoise-skills.pending").exists()
    for name in SKILLS:
        assert "FIXTURE-C-BODY-" in (skills / name / "SKILL.md").read_text()
    _assert_receipt_matches(skills)


# 10) CLI surface: --help exits 0; a bad/absent --harness exits 2.
def _run_raw(args: list[str], home: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-s", "--", *args],
        input=SCRIPT_BYTES.decode("utf-8"),
        cwd=str(home),
        env={**{k: v for k, v in os.environ.items() if not k.startswith("STUB_")},
             "HOME": str(home)},
        capture_output=True, text=True, timeout=60)


def test_help_and_bad_cli_args(tmp_path):
    j = _install_journey(tmp_path)
    home = j["home"]

    help_res = _run_raw(["--help"], home)
    assert help_res.returncode == 0, help_res.stdout + help_res.stderr
    assert "Usage:" in help_res.stdout

    unknown_harness = _run_raw(["--harness", "bogus"], home)
    assert unknown_harness.returncode == 2, unknown_harness.stdout + unknown_harness.stderr
    assert "Unknown harness" in unknown_harness.stderr

    missing_value = _run_raw(["--harness"], home)
    assert missing_value.returncode == 2, missing_value.stdout + missing_value.stderr

    no_args = _run_raw([], home)
    assert no_args.returncode == 2, no_args.stdout + no_args.stderr
    assert "Usage:" in no_args.stderr

    unknown_flag = _run_raw(["--bogus"], home)
    assert unknown_flag.returncode == 2, unknown_flag.stdout + unknown_flag.stderr
    assert "Unknown arg" in unknown_flag.stderr


# 11) A project-scoped harness re-run from $HOME itself must not reject its own
#     directory: DEST=".claude/skills" resolves to "$HOME/.claude/skills", so the
#     competing-root check compares PHYSICAL paths, not raw strings (#16312).
def test_project_re_run_from_home_does_not_reject_itself(tmp_path):
    j = _install_journey(tmp_path)
    home = j["home"]
    first = _run_piped(j, "claude", cwd=home)
    assert first.returncode == 0, first.stdout + first.stderr
    skills = home / ".claude" / "skills"
    assert (skills / "how-to-use-tortoise" / "SKILL.md").exists()

    second = _run_piped(j, "claude", cwd=home)
    assert second.returncode == 0, second.stdout + second.stderr
    assert (skills / "how-to-use-tortoise" / "SKILL.md").exists()


# 12) An interrupted legacy MIGRATION must recover before the competing-location
#     startup check fires: the migration parks the receipt (none exists on the
#     first migration), so both roots hold skills and TARGET_OWNED reads 0.
def test_interrupted_legacy_migration_recovers_before_competing_check(tmp_path):
    j = _install_journey(tmp_path)
    legacy_root = j["project"] / ".codex" / "skills"
    for name in SKILLS:
        d = legacy_root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(ACTUAL_PAYLOADS[name], encoding="utf-8")
    legacy_snapshot = _snap(legacy_root)
    skills = j["project"] / ".agents" / "skills"

    paused = _spawn_paused(j, "codex", "skill")
    _kill_group(paused["proc"])
    assert (skills / ".tortoise-skills.pending").exists()

    # The startup would previously refuse "competing skill locations" BEFORE
    # recover_pending ran; recovery restores the pre-migration state and the
    # legacy original is untouched.
    recovered = _run_piped(j, "codex", extra={"STUB_FAIL_ALL": "1"})
    assert recovered.returncode == 1, recovered.stdout + recovered.stderr
    assert "competing skill locations" not in recovered.stderr
    assert _snap(legacy_root) == legacy_snapshot, "legacy original was disturbed"
    assert not list(skills.iterdir()), "migrated files and their dirs were not rolled back"
    assert not (skills / ".tortoise-skills.pending").exists()
    assert not (j["project"] / "AGENTS.md").exists()

    ok = _run_piped(j, "codex")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert _snap(legacy_root) == legacy_snapshot
    for name in SKILLS:
        assert (skills / name / "SKILL.md").exists()
    _assert_receipt_matches(skills)


# 12b) A POST-migration interrupted upgrade (A -> B) parks the receipt, so on
#      recovery `read_ownership` must be re-read from the restored stamp —
#      otherwise the retry aborts at `competing skill locations` because
#      TARGET_OWNED reads 0 while both roots still hold skills.
@pytest.mark.parametrize("harness,legacy", [("codex", ".codex/skills"),
                                            ("antigravity", ".agent/skills")])
def test_interrupted_post_migration_upgrade_re_reads_ownership(tmp_path, harness, legacy):
    j = _install_journey(tmp_path)
    legacy_root = j["project"] / legacy
    for name in SKILLS:
        d = legacy_root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(ACTUAL_PAYLOADS[name], encoding="utf-8")
    legacy_snapshot = _snap(legacy_root)
    skills = j["project"] / ".agents" / "skills"

    # First run: migrate legacy -> .agents/skills (version A, receipt published).
    first = _run_piped(j, harness)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "migrated from legacy copy" in first.stdout
    _assert_receipt_matches(skills)

    # Interrupt the B upgrade (receipt parked, files mixed).
    _serve_version(j["served"], "B")
    paused = _spawn_paused(j, harness, "skill")
    _kill_group(paused["proc"])
    assert (skills / ".tortoise-skills.pending").exists()

    # Immediate ONLINE retry: recovery + read_ownership + the B install happen in
    # ONE invocation. A preceding STUB_FAIL_ALL=1 recovery would end before the
    # competing-location check, so it could not see a stale TARGET_OWNED=0 — and
    # reverting read_ownership at :1179 would then pass every test. This run
    # reaches the check, so a revert aborts with "competing skill locations".
    ok = _run_piped(j, harness)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "competing skill locations" not in ok.stdout + ok.stderr
    for name in SKILLS:
        assert "FIXTURE-B-BODY-" in (skills / name / "SKILL.md").read_text()
    _assert_receipt_matches(skills)
    assert _snap(legacy_root) == legacy_snapshot


# 13) codex PWD==$HOME migration and re-run must not self-reject: the
#     competing-root check compares PHYSICAL paths and exempts $LEGACY_DEST.
def test_codex_migration_and_rerun_from_home_does_not_reject_itself(tmp_path):
    j = _install_journey(tmp_path)
    home = j["home"]
    legacy_root = home / ".codex" / "skills"
    for name in SKILLS:
        d = legacy_root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(ACTUAL_PAYLOADS[name], encoding="utf-8")
    skills = home / ".agents" / "skills"

    first = _run_piped(j, "codex", cwd=home)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "competing skill locations" not in first.stdout + first.stderr
    for name in SKILLS:
        assert (skills / name / "SKILL.md").exists()
    _assert_receipt_matches(skills)

    second = _run_piped(j, "codex", cwd=home)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "competing skill locations" not in second.stdout + second.stderr
    assert (skills / "how-to-use-tortoise" / "SKILL.md").exists()


# 14) HERMES_HOME resolution: default ~/.hermes, an absolute value, a relative
#     value anchored at $HOME, and ~/ expansion.
@pytest.mark.parametrize("hh,expected", [
    (None, None),
    ("relcustom", "relcustom"),
    ("~/custom", "custom"),
])
def test_hermes_home_resolution(tmp_path, hh, expected):
    j = _install_journey(tmp_path)
    home = j["home"]
    extra = {"HERMES_HOME": hh} if hh is not None else None
    res = _run_piped(j, "hermes", extra=extra)
    assert res.returncode == 0, res.stdout + res.stderr
    skills = (home / ".hermes" / "skills" if expected is None
              else home / expected / "skills")
    assert (skills / "how-to-use-tortoise" / "SKILL.md").exists()


def test_hermes_home_resolves_absolute(tmp_path):
    j = _install_journey(tmp_path)
    abs_root = tmp_path / "abs-custom"
    res = _run_piped(j, "hermes", extra={"HERMES_HOME": str(abs_root)})
    assert res.returncode == 0, res.stdout + res.stderr
    skills = abs_root / "skills"
    assert (skills / "how-to-use-tortoise" / "SKILL.md").exists()


# 15) A closed stderr (2>&-) must not abort delivery_fail under set -e while
#     PENDING_ACTIVE=1 before the previous set is restored.
def test_closed_stderr_does_not_abort_recovery(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    assert _run_piped(j, "pi").returncode == 0
    a_snapshot = _snap(skills)
    _serve_version(j["served"], "B")
    once = tmp_path / "fail-new-once"

    def _close_stderr() -> None:
        with contextlib.suppress(OSError):
            os.close(2)

    res = subprocess.run(
        ["bash", "-s", "--", "--harness", "pi"],
        input=SCRIPT_BYTES.decode("utf-8"),
        cwd=str(j["project"]),
        env=_base_env(j, extra={
            "STUB_FAIL_NEW_ONCE": str(once),
            "STUB_FAIL_NEW_MATCH": "tortoise-decide/SKILL.md"}),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=60, start_new_session=True,
        preexec_fn=_close_stderr)
    assert res.returncode == 1
    assert once.exists()
    assert _snap(skills) == a_snapshot, "closed stderr aborted the rollback"
    assert not (skills / ".tortoise-skills.pending").exists()


# 16) A foreign `source=` receipt is refused (managed by another source).
def test_foreign_source_receipt_is_rejected(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    assert _run_piped(j, "pi").returncode == 0
    receipt = skills / ".tortoise-skills-version"
    receipt.write_text(
        receipt.read_text(encoding="utf-8").replace(
            "source=https://app.premiselabs.co/skills",
            "source=https://other.example/skills"),
        encoding="utf-8")
    before = _snap(skills)
    log = tmp_path / "requests.log"
    res = _run_piped(j, "pi", log=log)
    assert res.returncode == 1
    assert "managed by another source" in res.stderr
    _assert_no_requests(log)
    assert _snap(skills) == before


# 17) A hardlinked destination SKILL.md is refused.
def test_hardlinked_destination_is_rejected(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    assert _run_piped(j, "pi").returncode == 0
    live = skills / "tortoise-decide" / "SKILL.md"
    alias = skills / "tortoise-decide" / "alias-SKILL.md"
    alias.hardlink_to(live)
    log = tmp_path / "requests.log"
    res = _run_piped(j, "pi", log=log)
    assert res.returncode == 1
    assert "hardlinked destination file" in res.stderr
    _assert_no_requests(log)


# 18) A multiline / malformed `allowed-tools:` is ambiguous and must be refused,
#     not read as a partial declaration.
@pytest.mark.parametrize("tools", [
    "read write\n  bash\n  grep",    # indented continuation
    "read write\n\n- bash\n- grep",   # blank line + unindented `- item`
    "read write\n- bash\n- grep",    # unindented `- item` list
    "read read",                     # duplicate token
    "read;write",                    # invalid character
    "",                              # empty declaration
])
def test_multiline_allowed_tools_is_rejected(tmp_path, tools):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    bad = ACTUAL_PAYLOADS["tortoise-decide"].replace(
        "allowed-tools: read write bash grep",
        f"allowed-tools: {tools}", 1)
    (j["served"] / "tortoise-decide" / "SKILL.md").write_text(bad, encoding="utf-8")
    res = _run_piped(j, "pi")
    assert res.returncode == 1
    assert "ambiguous or malformed allowed-tools" in res.stderr
    assert not list(skills.iterdir())


# 19) A legacy copy that cannot be identified as its skill is refused.
def test_unidentifiable_legacy_copy_is_rejected(tmp_path):
    j = _install_journey(tmp_path)
    legacy_root = j["project"] / ".codex" / "skills"
    for name in SKILLS:
        d = legacy_root / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            "---\nname: some-other-skill\n---\nbody\n", encoding="utf-8")
    log = tmp_path / "requests.log"
    res = _run_piped(j, "codex", log=log)
    assert res.returncode == 1
    assert "not identifiable" in res.stderr
    _assert_no_requests(log)


# 20) The core fresh/update/repeat journey must behave identically under every
#     bash binary the box can run the installer with (PATH bash and, on macOS,
#     the system Bash 3.2 at /bin/bash).
@pytest.mark.parametrize("bash_bin", _bash_binaries())
def test_core_journey_under_available_bash_binaries(tmp_path, bash_bin):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    assert _run_piped(j, "pi", bash_bin=bash_bin).returncode == 0
    _assert_receipt_matches(skills)
    _serve_version(j["served"], "B")
    assert _run_piped(j, "pi", bash_bin=bash_bin).returncode == 0
    for name in SKILLS:
        assert "FIXTURE-B-BODY-" in (skills / name / "SKILL.md").read_text()
    _assert_receipt_matches(skills)
    assert _run_piped(j, "pi", bash_bin=bash_bin).returncode == 0


# 21) A CRLF foreign SKILL.md merges exactly like an LF one: the trailing \r is
#     stripped per line, so foreign frontmatter/banner/trailer survive and the
#     new payload body wins.
def test_crlf_merge_preserves_foreign_content(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    dest = skills / "tortoise-decide"
    dest.mkdir(parents=True)
    foreign = _foreign_skill("tortoise-decide", OLD_MARKER).replace("\n", "\r\n")
    (dest / "SKILL.md").write_bytes(foreign.encode("utf-8"))
    assert _run_piped(j, "pi").returncode == 0
    merged = (dest / "SKILL.md").read_text(encoding="utf-8")
    assert FOREIGN_KEY in merged
    assert BANNER in merged
    assert TRAILER in merged
    assert OLD_MARKER not in merged
    assert "\r" not in merged
    _assert_receipt_matches(skills)


# 22) A closed stderr (2>&-) on the advisory (stamp_ok=0) path must still exit 0.
def test_closed_stderr_on_advisory_stamp_exits_zero(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    # A directory at the stamp path makes stamp_ok=0 (advisory); a closed fd 2
    # must not abort the otherwise-successful report.
    (skills / ".tortoise-skills-version").mkdir(parents=True)

    def _close_stderr() -> None:
        with contextlib.suppress(OSError):
            os.close(2)

    res = subprocess.run(
        ["bash", "-s", "--", "--harness", "pi"],
        input=SCRIPT_BYTES.decode("utf-8"),
        cwd=str(j["project"]),
        env=_base_env(j),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=60, start_new_session=True,
        preexec_fn=_close_stderr)
    assert res.returncode == 0, res.stdout
    assert "could not write the version stamp" not in res.stdout
    for name in SKILLS:
        assert (skills / name / "SKILL.md").exists()

    # A closed stderr must also survive the AGENTS.md block rewrite (--harness
    # codex): a stale block surrounded by prose is replaced in place.
    agents = j["project"] / "AGENTS.md"
    agents.write_text(
        "House rules: keep this before.\n\n"
        "<!-- tortoise:start -->\n"
        "<!-- tortoise:block v0 -->\n"
        "stale block body\n"
        "<!-- tortoise:end -->\n\n"
        "House rules: keep this after.\n",
        encoding="utf-8")
    res_codex = subprocess.run(
        ["bash", "-s", "--", "--harness", "codex"],
        input=SCRIPT_BYTES.decode("utf-8"),
        cwd=str(j["project"]),
        env=_base_env(j),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=60, start_new_session=True,
        preexec_fn=_close_stderr)
    assert res_codex.returncode == 0, res_codex.stdout
    updated = agents.read_text(encoding="utf-8")
    assert "House rules: keep this before." in updated
    assert "House rules: keep this after." in updated
    assert "tortoise:block v0" not in updated
    assert "stale block body" not in updated
    assert "<!-- tortoise:block v5 -->" in updated
    assert updated.index("House rules: keep this before.") < updated.index("<!-- tortoise:start -->")
    assert updated.index("<!-- tortoise:end -->") < updated.index("House rules: keep this after.")

    # The split-guard aborts (`exit 9`/`10` in the awk cut, #16312) are only
    # reachable if `AGENTS.md` changes between the marker scan and the cut. A
    # one-shot `sed` shim mutates the file when the installer normalises the
    # `*/window` file, i.e. right before the split `awk`.
    REAL_SED = shutil.which("sed")
    assert REAL_SED
    shim_dir = tmp_path / "sed-shim"
    shim_dir.mkdir()
    shim = shim_dir / "sed"
    shim.write_text(
        "#!/bin/sh\n"
        "for a in \"$@\"; do\n"
        "  case \"$a\" in\n"
        "    */window)\n"
        "      if [ -f \"$MUTATE_MARKER\" ]; then\n"
        "        rm -f \"$MUTATE_MARKER\"\n"
        "        if [ \"$MUTATE_MODE\" = start ]; then\n"
        "          \"$REAL_SED\" 's/<!-- tortoise:start -->/<!-- moved:start -->/' \"$TARGET_AGENTS\" > \"$MUTATED_COPY\"\n"
        "        else\n"
        "          \"$REAL_SED\" 's/<!-- tortoise:end -->/<!-- moved:end -->/' \"$TARGET_AGENTS\" > \"$MUTATED_COPY\"\n"
        "        fi\n"
        "        cp \"$MUTATED_COPY\" \"$TARGET_AGENTS\"\n"
        "      fi\n"
        "      ;;\n"
        "  esac\n"
        "done\n"
        "exec \"$REAL_SED\" \"$@\"\n",
        encoding="utf-8")
    shim.chmod(0o755)
    stale_agents = (
        "House rules: keep this before.\n\n"
        "<!-- tortoise:start -->\n"
        "<!-- tortoise:block v0 -->\n"
        "stale block body\n"
        "<!-- tortoise:end -->\n\n"
        "House rules: keep this after.\n")
    marker = tmp_path / "mutate-marker"

    def _run_split_abort(mode: str, *, closed_stderr: bool) -> subprocess.CompletedProcess:
        agents.write_text(stale_agents, encoding="utf-8")
        mutated_copy = tmp_path / f"mutated-agents-{mode}-{'closed' if closed_stderr else 'open'}.md"
        marker.touch()
        env = _base_env(j, extra={
            "MUTATE_MARKER": str(marker),
            "MUTATE_MODE": mode,
            "TARGET_AGENTS": str(agents),
            "MUTATED_COPY": str(mutated_copy),
            "REAL_SED": REAL_SED,
        })
        env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
        kwargs = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "timeout": 60,
            "start_new_session": True,
        }
        if closed_stderr:
            kwargs["preexec_fn"] = _close_stderr
        else:
            kwargs["stderr"] = subprocess.PIPE
        res_split = subprocess.run(
            ["bash", "-s", "--", "--harness", "codex"],
            input=SCRIPT_BYTES.decode("utf-8"),
            cwd=str(j["project"]),
            env=env,
            **kwargs)
        assert not marker.exists(), "sed shim did not fire before the split awk"
        assert mutated_copy.exists(), "sed shim did not write the mutated copy"
        assert agents.read_text(encoding="utf-8") == mutated_copy.read_text(encoding="utf-8")
        return res_split

    # (a) start marker moved: exit 9 -> diagnostic names the start marker.
    res_start = _run_split_abort("start", closed_stderr=False)
    assert res_start.returncode == 3, res_start.stdout
    assert "the start marker moved while it was being rewritten" in res_start.stderr
    assert "could not split the file around the block" in res_start.stderr

    # (b) end marker moved: exit 10 -> diagnostic names the end marker only.
    res_end = _run_split_abort("end", closed_stderr=False)
    assert res_end.returncode == 3, res_end.stdout
    assert "the end marker moved while it was being rewritten" in res_end.stderr
    assert "could not split the file around the block" in res_end.stderr
    assert "the start marker moved" not in res_end.stderr

    # (c) closed stderr: the guard must still exit 3 without aborting on fd 2.
    res_closed = _run_split_abort("start", closed_stderr=True)
    assert res_closed.returncode == 3, res_closed.stdout


# 23) A Ctrl-C at the consent prompt exits 130 without caching the acceptance.
def test_pty_sigint_exits_130_without_caching_consent(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    narrow = {"how-to-use-tortoise": "read write"}
    _serve_version(j["served"], "", tools=narrow)
    assert _run_piped(j, "pi").returncode == 0
    baseline = _snap(skills)

    _serve_version(j["served"], "C")  # full declaration adds tools
    rc, out = _run_pty_piped(j, "pi", "\x03")
    assert rc == 130, (rc, out)
    assert _snap(skills) == baseline
    consent = list((j["home"] / ".tortoise" / "skill-recovery").glob("*/consent-*"))
    assert consent == [], f"SIGINT cached consent: {consent}"

    # #16312: even when release_reservation hits EACCES inside cleanup_on_abort
    # (0o500 destination during SIGINT), `set +e` keeps exit status at 130.
    if os.geteuid() != 0:
        try:
            rc_ro, out_ro = _run_pty_piped(
                j, "pi", "\x03", on_prompt=lambda: skills.chmod(0o500))
        finally:
            skills.chmod(0o700)
        assert rc_ro == 130, (rc_ro, out_ro)
        consent_ro = list((j["home"] / ".tortoise" / "skill-recovery").glob("*/consent-*"))
        assert consent_ro == [], f"SIGINT cached consent under EACCES: {consent_ro}"
        rc_ok, out_ok = _run_pty_piped(j, "pi", "y\n")
        assert rc_ok == 0, out_ok
        assert not (skills / ".tortoise-skills.pending").exists()
        assert not _leftovers(skills)


# 24) A pre-`mv` failure (the mv shim refuses before the real move) must leave
#     zero temp leftovers: `_any=0` on a fresh install, and a clean prior
#     restore when a later sibling's move fails.
def test_pre_mv_failure_cleans_leftovers(tmp_path):
    # Fresh install (`_any=0`): skill 1's pre-mv failure leaves nothing behind.
    j1 = _install_journey(tmp_path / "fresh")
    skills1 = _skills_dir(j1, "pi")
    once1 = tmp_path / "fresh" / "fail-new-once"
    res = _run_piped(j1, "pi", extra={
        "STUB_FAIL_NEW_ONCE": str(once1),
        "STUB_FAIL_NEW_MATCH": "how-to-use-tortoise/SKILL.md"})
    assert res.returncode == 1, res.stdout + res.stderr
    assert not list(skills1.iterdir())
    assert not _leftovers(skills1)

    # Update (skill 1 applied, skill 2 pre-mv fails): the set is restored to A
    # with skill 2 left `prior` and no temp leftovers.
    j2 = _install_journey(tmp_path / "update")
    skills2 = _skills_dir(j2, "pi")
    assert _run_piped(j2, "pi").returncode == 0
    a_snapshot = _snap(skills2)
    _serve_version(j2["served"], "B")
    once2 = tmp_path / "update" / "fail-new-once"
    res = _run_piped(j2, "pi", extra={
        "STUB_FAIL_NEW_ONCE": str(once2),
        "STUB_FAIL_NEW_MATCH": "tortoise-decide/SKILL.md"})
    assert res.returncode == 1, res.stdout + res.stderr
    assert _snap(skills2) == a_snapshot
    assert not _leftovers(skills2)
    _assert_receipt_matches(skills2)


# 25) An interrupted consent-expanding upgrade at `completed` drops the cached
#     consent on recovery, so reverting via `.bak` and re-expanding re-prompts.
def test_completed_consent_cache_cleanup_and_reprompt(tmp_path):
    j = _install_journey(tmp_path)
    skills = _skills_dir(j, "pi")
    narrow = {"how-to-use-tortoise": "read write"}
    _serve_version(j["served"], "", tools=narrow)
    assert _run_piped(j, "pi").returncode == 0

    _serve_version(j["served"], "C")  # full declaration adds tools
    # Accept, then interrupt at `completed` (applied, record written, but the
    # post-completion consent-cache drop has not run yet).
    _run_pty_paused(j, "pi", "completed", reply="y\n")
    assert (skills / ".tortoise-skills.pending").exists()
    bak = skills / "how-to-use-tortoise" / "SKILL.md.bak"
    assert bak.exists()
    assert "allowed-tools: read write\n" in bak.read_text(encoding="utf-8")
    # The accepted consent was cached at the interruption point (premise of the
    # cleanup below — a broken consent write would otherwise make this vacuous).
    consent_before = list((j["home"] / ".tortoise" / "skill-recovery").glob("*/consent-*"))
    assert consent_before != [], "consent was not cached before the interruption"

    # Recovery closes the completed record and drops the cached consent.
    closed = _run_piped(j, "pi", extra={"STUB_FAIL_ALL": "1"})
    assert closed.returncode == 1, closed.stdout + closed.stderr
    assert not (skills / ".tortoise-skills.pending").exists()
    consent = list((j["home"] / ".tortoise" / "skill-recovery").glob("*/consent-*"))
    assert consent == [], f"completed recovery kept consent cache: {consent}"

    # Revert the live file to narrowed via the first backup, then re-expand:
    # without the cached consent the interactive prompt must re-appear.
    live = skills / "how-to-use-tortoise" / "SKILL.md"
    live.write_bytes(bak.read_bytes())
    rc, out = _run_pty_piped(j, "pi", "y\n")
    assert rc == 0, out
    assert "[y/N]" in out, "consent did not re-prompt after cache cleanup"
    assert "allowed-tools: read write edit bash grep find" in live.read_text(encoding="utf-8")


# 26) #16386/#16312 follow-ups: zero-hole claim-chain reservation takeover,
#     and an update cannot drop an installed skill's `allowed-tools:` declaration.
def _marker_fields(marker: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in marker.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def test_stale_takeover_failure_and_omitted_allowed_tools_refusal(tmp_path):
    # (a) Failed takeover `mv -f` (e.g. concurrent error) keeps the existing
    #     `.tortoise-skills.pending` intact (zero hole) and cleans all claim/res temps.
    j1 = _install_journey(tmp_path / "stale")
    skills1 = _skills_dir(j1, "pi")
    assert _run_piped(j1, "pi").returncode == 0
    _serve_version(j1["served"], "B")
    paused = _spawn_paused(j1, "pi", "skill")
    _kill_group(paused["proc"])
    takeover_once = tmp_path / "stale" / "takeover-mv-once"
    res_race = _run_piped(j1, "pi", extra={
        "STUB_FAIL_TAKEOVER_MV_ONCE": str(takeover_once)})
    assert res_race.returncode == 1
    assert takeover_once.exists()
    assert "holds the reservation" in res_race.stderr
    assert (skills1 / ".tortoise-skills.pending").exists(), (
        "failed takeover mv left a reservation hole")
    assert not _leftovers(skills1)
    res_ok = _run_piped(j1, "pi")
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert "FIXTURE-B-BODY-" in (skills1 / "tortoise-decide" / "SKILL.md").read_text()

    # (b) An update whose served payload omits `allowed-tools:` when the
    #     installed skill declared it is refused without modifying disk state —
    #     even when the installed skill carries an extra/unapproved tool so
    #     omission runs before `tools_subset` on the merged copy.
    j2 = _install_journey(tmp_path / "omit-tools")
    skills2 = _skills_dir(j2, "pi")
    assert _run_piped(j2, "pi").returncode == 0
    a_snapshot = _snap(skills2)
    target_served = j2["served"] / "tortoise-decide" / "SKILL.md"
    stripped = re.sub(r"^allowed-tools: .*\n", "",
                      target_served.read_text(encoding="utf-8"),
                      count=1, flags=re.M)
    assert "allowed-tools:" not in stripped
    target_served.write_text(stripped, encoding="utf-8")
    res_omit = _run_piped(j2, "pi")
    assert res_omit.returncode == 1
    assert "omits allowed-tools declaration" in res_omit.stderr
    assert _snap(skills2) == a_snapshot
    _assert_receipt_matches(skills2)

    installed_decide = skills2 / "tortoise-decide" / "SKILL.md"
    installed_decide.write_text(
        re.sub(r"^allowed-tools: .*$",
               "allowed-tools: read write bash custom-local-tool",
               installed_decide.read_text(encoding="utf-8"),
               count=1, flags=re.M),
        encoding="utf-8")
    a_edited_snap = _snap(skills2)
    res_omit2 = _run_piped(j2, "pi")
    assert res_omit2.returncode == 1
    assert "omits allowed-tools declaration" in res_omit2.stderr
    assert "outside the reviewed public release tools" not in res_omit2.stderr
    assert _snap(skills2) == a_edited_snap

    # (c) Dead claimer cleanup (slot advance + cleanup), live takeover race
    #     protection, and live claimer protection.
    j3 = _install_journey(tmp_path / "dead-claim")
    skills3 = _skills_dir(j3, "pi")
    assert _run_piped(j3, "pi").returncode == 0
    snap3_a = _snap(skills3)
    _serve_version(j3["served"], "B")
    paused3 = _spawn_paused(j3, "pi", "skill")
    _kill_group(paused3["proc"])
    dead_proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
    dead_proc.wait()
    dead_pid = str(dead_proc.pid)
    mf3 = _marker_fields(skills3 / ".tortoise-skills.pending")
    ckey3 = mf3.get("rev") or f"{mf3['id']}-{mf3['pid']}"
    claim3 = skills3 / f".tortoise-skills.claim-{ckey3}.0"
    claim3.write_text(
        f"id={mf3['id']}\nhost={mf3['host']}\npid={dead_pid}\nstate=pending\nrev=deadclaim1\n",
        encoding="utf-8")
    claim3.chmod(0o600)
    res_dead_fail = _run_piped(j3, "pi", extra={"STUB_FAIL_ALL": "1"})
    assert res_dead_fail.returncode == 1
    assert _snap(skills3) == snap3_a
    assert not (skills3 / ".tortoise-skills.pending").exists()
    assert not _leftovers(skills3)
    paused3["ready"].unlink()
    paused3b = _spawn_paused(j3, "pi", "skill")
    _kill_group(paused3b["proc"])
    mf3b = _marker_fields(skills3 / ".tortoise-skills.pending")
    ckey3b = mf3b.get("rev") or f"{mf3b['id']}-{mf3b['pid']}"
    claim3b = skills3 / f".tortoise-skills.claim-{ckey3b}.0"
    claim3b.write_text(
        f"id={mf3b['id']}\nhost={mf3b['host']}\npid={dead_pid}\nstate=pending\nrev=deadclaim2\n",
        encoding="utf-8")
    claim3b.chmod(0o600)
    orphan_dead = skills3 / ".tortoise-skills.claim-oldgen.0"
    orphan_dead.write_text(
        f"id=oldgen\nhost={mf3['host']}\npid={dead_pid}\nstate=pending\nrev=oldgen\n",
        encoding="utf-8")
    orphan_dead.chmod(0o600)
    orphan_live = skills3 / ".tortoise-skills.claim-livegen.0"
    orphan_live.write_text(
        f"id=livegen\nhost={mf3['host']}\npid={os.getpid()}\nstate=pending\nrev=livegen\n",
        encoding="utf-8")
    orphan_live.chmod(0o600)
    res_dead_ok = _run_piped(j3, "pi")
    assert res_dead_ok.returncode == 0, (
        res_dead_ok.stdout + res_dead_ok.stderr)
    assert not orphan_dead.exists()
    assert orphan_live.exists()
    orphan_live.unlink()
    assert "FIXTURE-B-BODY-" in (skills3 / "tortoise-decide" / "SKILL.md").read_text()
    assert not (skills3 / ".tortoise-skills.pending").exists()
    assert not _leftovers(skills3)
    _assert_receipt_matches(skills3)

    j4 = _install_journey(tmp_path / "live-theft")
    skills4 = _skills_dir(j4, "pi")
    assert _run_piped(j4, "pi").returncode == 0
    _serve_version(j4["served"], "B")
    paused4 = _spawn_paused(j4, "pi", "skill")
    _kill_group(paused4["proc"])
    j4_skill_files = {k: v for k, v in _snap(skills4).items()
                      if k != ".tortoise-skills.pending"}
    rw_once = tmp_path / "live-theft" / "claim-replace-once"
    live_pid = str(os.getpid())
    res_theft = _run_piped(j4, "pi", extra={
        "STUB_CLAIM_REPLACE_PENDING_ONCE": str(rw_once),
        "STUB_CLAIM_REPLACE_PID": live_pid})
    assert res_theft.returncode == 1
    assert rw_once.exists()
    assert "holds the reservation" in res_theft.stderr
    assert f"pid={live_pid}" in res_theft.stderr
    assert {k: v for k, v in _snap(skills4).items()
            if k != ".tortoise-skills.pending"} == j4_skill_files
    pending4 = skills4 / ".tortoise-skills.pending"
    assert pending4.exists()
    pending4_text = pending4.read_text(encoding="utf-8")
    assert f"pid={live_pid}\n" in pending4_text
    assert "state=pending\n" in pending4_text
    assert "rev=live-race-rev\n" in pending4_text
    assert not _leftovers(skills4)

    j5 = _install_journey(tmp_path / "live-claim")
    skills5 = _skills_dir(j5, "pi")
    assert _run_piped(j5, "pi").returncode == 0
    _serve_version(j5["served"], "B")
    paused5 = _spawn_paused(j5, "pi", "skill")
    _kill_group(paused5["proc"])
    snap5_before = _snap(skills5)
    mf5 = _marker_fields(skills5 / ".tortoise-skills.pending")
    ckey5 = mf5.get("rev") or f"{mf5['id']}-{mf5['pid']}"
    claim5 = skills5 / f".tortoise-skills.claim-{ckey5}.0"
    claim5.write_text(
        f"id={mf5['id']}\nhost={mf5['host']}\npid={live_pid}\nstate=pending\nrev=liveclaim0\n",
        encoding="utf-8")
    claim5.chmod(0o600)
    res_live_claim = _run_piped(j5, "pi")
    assert res_live_claim.returncode == 1
    assert "holds the reservation" in res_live_claim.stderr
    assert f"pid={live_pid}" in res_live_claim.stderr
    assert claim5.exists()
    assert _snap(skills5, ignore={claim5.name}) == snap5_before
    assert f"pid={mf5['pid']}\n" in (skills5 / ".tortoise-skills.pending").read_text(
        encoding="utf-8")


def test_installer_refuses_aider(tmp_path):
    installer = _patched_installer(tmp_path, tmp_path.as_uri())
    project = tmp_path / "project"
    project.mkdir()
    result = subprocess.run(
        ["bash", str(installer), "--harness", "aider"],
        cwd=project, env={**os.environ, "HOME": str(tmp_path)},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 2
    assert "Unknown harness" in result.stderr + result.stdout
    assert not (project / ".aider").exists()
    assert not (tmp_path / ".aider").exists()
