"""The Claude Code plugin bundle (tortoise#15609): shape, parity, and the copy.

WHY THIS FILE EXISTS
--------------------
A Claude Code plugin bundles exactly what our three-step onboarding installs
separately — ``skills/<name>/SKILL.md``, ``.mcp.json`` (the MCP server), and
``hooks/hooks.json`` (the capture seam) — into one installable unit, and it is
distributed as a *copy* of artifacts that live elsewhere in this repo. That is
the #4643 drift class: the copy has no relationship to its source unless a guard
says so, and a plugin that ships a stale skill or a stale hook script is a false
claim ("the three served skills, unchanged") that no user can see failing.

So this file pins, as RENDERED/DECLARED VALUES and byte comparisons:

1. the manifest is valid where ``claude plugin validate`` reads it (required
   fields, kebab-case name, not one of Anthropic's reserved names);
2. ``.mcp.json`` declares the hosted server as a canonical OAuth resource URL —
   the same hosted connector URL the Hermes config uses, with no trailing slash
   (the #2864/#2849 mismatch class);
3. ``hooks/hooks.json`` is the shape Claude Code loads (a TOP-LEVEL ``"hooks"``
   wrapper around the event map), registers exactly the installer's three events
   with the installer's timeouts, and every command is
   ``"${CLAUDE_PLUGIN_ROOT}/scripts/<hook>.sh"`` — never an absolute path, which
   is unknown #3 in the issue: a plugin lives in a versioned cache directory, so
   the absolute paths `tortoise install claude` writes cannot be reused;
4. the bundled scripts are BYTE-IDENTICAL to their repo sources, and the bundled
   skills are the served documents with exactly SIX fence-language tags added
   (``SKILL_FENCE_TAG_SITES`` — the served mirror is generated from another repo
   and refuses hand edits, and the ``docs`` lint baseline may not grow);
5. the marketplace lists the plugin under the name its manifest declares, at the
   path that exists (the two "most failed installs" causes Anthropic names);
6. the dashboard's rendered connect prompt names the plugin route this bundle
   actually declares, BEFORE the three-step fallback — and still carries the
   fallback. That is the pair the issue requires us to keep: a user on an older
   CLI, or on a surface with no plugin installer, still needs the three steps.

⛔ WHAT THIS FILE DOES NOT CLAIM. It cannot prove that a plugin's hooks fire in a
Claude Code session, that the plugin's MCP tools surface under
``mcp__plugin_tortoise_tortoise__*`` rather than ``tortoise_*``, or that
``${CLAUDE_PLUGIN_ROOT}`` expands for these scripts at runtime. Those are the
issue's three unknowns; they need a live install, and the README states them as
open. A guard here that "proved" any of them from files could only be a false
green.
"""
from __future__ import annotations

import json
import re
import stat
from pathlib import Path

from tortoise import hermes_config
from tortoise.oauth import mcp_resource_url

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugins" / "tortoise"
MANIFEST = PLUGIN_DIR / ".claude-plugin" / "plugin.json"
MCP_CONFIG = PLUGIN_DIR / ".mcp.json"
HOOKS_CONFIG = PLUGIN_DIR / "hooks" / "hooks.json"
MARKETPLACE = REPO_ROOT / ".claude-plugin" / "marketplace.json"
README = PLUGIN_DIR / "README.md"
SKILLS_SOURCE = REPO_ROOT / "website" / "apps" / "dashboard" / "public" / "skills"
HOOKS_SOURCE = REPO_ROOT / "tortoise" / "claude-hooks"
PROMPTS_SNAPSHOT = (
    REPO_ROOT / "website" / "apps" / "dashboard" / "src"
    / "wizardPrompts.snapshot.json"
)

#: The three skills the plugin bundles: the served set, in reading order. The
#: plugin deliberately does NOT bundle `tortoise-onboarding` — onboarding is a
#: one-time setup FLOW delivered as instructions, never installed (#4365).
PLUGIN_SKILLS = ("how-to-use-tortoise", "tortoise-decide", "tortoise-file-finding")
#: hook script -> (event, timeout) — the installer's own contract
#: (`tortoise/hook_install.py::_claude_layout`). Timeouts are load-bearing:
#: SessionStart's default is 600 s, so an unbounded hung digest would stall a
#: session for ten minutes (#3754/#3803).
PLUGIN_HOOKS = {
    "session-start.sh": ("SessionStart", 60),
    "session-end.sh": ("SessionEnd", 60),
    "session-turn.sh": ("UserPromptSubmit", 30),
    "volunteer-turn.sh": ("UserPromptSubmit", 10),
}


def _load(path: Path) -> dict:
    assert path.is_file(), f"{path} is missing — the plugin bundle is incomplete"
    return json.loads(path.read_text(encoding="utf-8"))


# ── 1. the manifest ───────────────────────────────────────────────────────

def test_manifest_declares_a_valid_name_and_metadata():
    manifest = _load(MANIFEST)

    assert manifest["name"] == "tortoise"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", manifest["name"]), (
        "the plugin name must be kebab-case — `claude plugin validate` warns on "
        "anything else, and the name is the namespace on every skill")
    # Anthropic's reserved-name rule (manifest reference): an ERROR for its own
    # plugin names and for a `claude-`/`anthropic-`/`cc-plugin-` prefix. Ours is
    # not one, and this assertion is what keeps a future rename honest.
    assert not re.match(r"(claude-|anthropic-|anthropics-|cc-plugin-)", manifest["name"])
    assert manifest["name"] not in {
        "claude", "anthropic", "anthropics", "claude-code", "claude-mods"}

    for key in ("version", "description", "homepage", "repository", "license"):
        assert manifest.get(key), f"plugin.json must declare {key!r}"
    assert manifest["author"]["name"], "author.name is required by the manifest schema"

    # The directory-listing fields (privacy/docs/support). MEASURED behaviour, because
    # it is version-dependent and a reader will hit both: on Claude Code v2.1.281+
    # `claude plugin validate` does NOT report them as unknown fields (measured on
    # 2.1.337: the only remaining warning is the missing icon), and on an earlier
    # CLI they are reported as "Unknown field" WARNINGS while validation still
    # passes (measured on 2.1.267). They are not cruft therefore: they are what
    # Anthropic's directory reads for the listing, and `plugin.json` is the only
    # place they are read from.
    assert manifest["privacyPolicyUrl"].startswith("https://")


def test_manifest_version_tracks_the_package_version():
    """One product, one version: a plugin pinned at a stale version never updates
    for its users (the manifest pins until it changes)."""
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert _load(MANIFEST)["version"] == pyproject["project"]["version"]


# ── 2. the MCP server ─────────────────────────────────────────────────────

def test_mcp_config_declares_the_hosted_server_as_a_canonical_oauth_resource():
    servers = _load(MCP_CONFIG)["mcpServers"]
    assert list(servers) == ["tortoise"], (
        "the plugin declares exactly one server, named `tortoise` — the name "
        "users see as `plugin:tortoise:tortoise` in /mcp")
    server = servers["tortoise"]
    assert server["type"] == "http", (
        "a `url` with no `type` is read as a STDIO server and the entry is "
        "dropped; `http` is the remote transport")
    url = server["url"]
    # No trailing slash: the value must equal the RFC 8707 resource indicator the
    # server advertises, byte for byte, or the connector's `resource` never
    # matches (#2864/#2849).
    assert url == mcp_resource_url(url[: -len("/mcp")])
    # …and it is the same hosted connector URL the Hermes config ships.
    assert url == hermes_config.MCP_URL


# ── 3. the capture hooks ──────────────────────────────────────────────────

def test_hooks_file_is_the_shape_claude_code_loads():
    document = _load(HOOKS_CONFIG)
    assert list(document) == ["hooks"], (
        "a hooks FILE wraps its event map in a top-level `hooks` key; a file "
        "holding only the event map fails to load")
    events = document["hooks"]
    assert set(events) == {event for event, _ in PLUGIN_HOOKS.values()}

    seen: dict[str, tuple[str, int]] = {}
    for event, entries in events.items():
        assert isinstance(entries, list) and entries, f"{event}: no entries"
        for entry in entries:
            # The installer's Claude shape: a matcher group holding the command.
            assert entry.get("matcher") == "", (
                f"{event}: the capture seam fires on every prompt/start/end, so "
                "the matcher is the empty string — the installer's own entry")
            (inner,) = entry["hooks"]
            assert inner["type"] == "command"
            assert isinstance(inner["timeout"], int) and inner["timeout"] > 0
            match = re.fullmatch(
                r'"\$\{CLAUDE_PLUGIN_ROOT\}/scripts/([a-z-]+\.sh)"(?: claude)?', inner["command"])
            assert match, (
                f"{event}: the command must be the quoted ${{CLAUDE_PLUGIN_ROOT}} "
                f"path to a bundled script, got {inner['command']!r} — an absolute "
                "path (what `tortoise install claude` writes) cannot survive a "
                "plugin's versioned cache directory")
            script = match.group(1)
            assert script not in seen, f"{script} is registered twice"
            seen[script] = (event, inner["timeout"])

    assert seen == PLUGIN_HOOKS, (
        "the plugin must register exactly the installer's three scripts, on the "
        "installer's events and timeouts")


def test_hook_commands_never_carry_an_absolute_or_home_relative_path():
    text = HOOKS_CONFIG.read_text(encoding="utf-8")
    for forbidden in ('$HOME', '~/', '/home/', '/Users/', '${CLAUDE_PLUGIN_DATA}'):
        assert forbidden not in text, (
            f"{forbidden!r} in hooks.json — the capture command must resolve "
            "through ${CLAUDE_PLUGIN_ROOT} alone")


def test_bundled_hook_scripts_are_byte_identical_to_their_sources():
    for name in PLUGIN_HOOKS:
        bundled = PLUGIN_DIR / "scripts" / name
        source = HOOKS_SOURCE / name
        assert bundled.is_file(), f"{bundled} is missing"
        assert bundled.read_bytes() == source.read_bytes(), (
            f"{name} drifted from tortoise/claude-hooks/{name} — a plugin ships a "
            "COPY, so an edit on one side must be re-copied to the other")
        assert bundled.stat().st_mode & stat.S_IXUSR, (
            f"{name} must be executable — Claude Code runs the command as a shell "
            "word")
        # The generation marker is the install-contract version the drift
        # detector reads on an installed copy; the copy must declare the same one.
        marker = re.search(
            r"^# tortoise-hook-version: (\d+)$",
            bundled.read_text(encoding="utf-8"), re.M)
        assert marker, f"{name} must declare a tortoise-hook-version marker"


# ── 4. the skills ─────────────────────────────────────────────────────────

#: The six MD040 sites in the served documents (see the fence-tag test): the
#: bundled copy tags these OPENING fences `text` and changes nothing else. The
#: served mirror is generated from `daniel-ospina/tortoise-skills-and-integrations`
#: and its pin refuses hand edits, so the tag cannot be added at the source from
#: this repo — and the copies cannot ship the finding either, because the required
#: `docs` check charges a finding at a NEW path as new (the baseline is a ceiling,
#: not an amnesty). Pinned by hand and compared line-by-line below, so the
#: divergence can never be anything but these six lines.
#: Re-measured after #15872's served re-cut (#15852, on top of #15821): the served mirror was
#: realigned with the live MCP surface and every site below moved, in the served documents AND
#: in the bundled copies, which #15872 re-cut together. The count is still SIX — the number the
#: sentence above states.
#: ⛔ EQUALITY, NOT MEMBERSHIP (#15867). The assertion below used to accept `()` as a
#: second legal answer for EVERY document ("a re-sync after the tag was fixed upstream
#: makes the copy byte-identical"). That is only true for a document with nothing to tag:
#: MEASURED with the bundles finally in sync, dropping `text` from `tortoise-decide`'s ONE
#: site left `changed == ()` and the test went GREEN — so for a single-site document the
#: tag was unenforced by this pin. A byte-identical copy is now legal only where this tuple
#: is ALREADY empty; when the tag is fixed upstream, re-pin it to the REMAINING sites — or
#: to `()` when it is fixed at EVERY site of that document — in the same commit.
#: ⚠️ The `docs` check is a real second line behind this one, not a reason to skip it: it
#: charges a finding at a path carrying no baseline entry, and this file records ZERO
#: entries under `plugins/`, so a dropped tag WOULD red the required `docs` job
#: (`config/docs-lint-baseline.json`: 356 MD040 rows, none at a plugin path). The pin is
#: the FAIL-FAST arm — it names the exact site in a 4-second unit test instead of spending
#: the docs job's render+lint to rediscover it — and that is the whole claim made here.
SKILL_FENCE_TAG_SITES = {
    "how-to-use-tortoise": (119, 151, 206, 473, 479),
    "tortoise-decide": (201,),
    "tortoise-file-finding": (),
}


def test_bundled_skills_match_the_served_set_except_the_six_fence_tags():
    bundled = sorted(p.name for p in (PLUGIN_DIR / "skills").iterdir() if p.is_dir())
    assert bundled == sorted(PLUGIN_SKILLS)
    for name in PLUGIN_SKILLS:
        shipped = (PLUGIN_DIR / "skills" / name / "SKILL.md").read_text(
            encoding="utf-8").splitlines()
        served = (SKILLS_SOURCE / name / "SKILL.md").read_text(
            encoding="utf-8").splitlines()
        # A line may be REWRITTEN, never added or removed: the documents must stay
        # the same document, so the diff is one line per site and nothing else.
        assert len(shipped) == len(served), (
            f"{name}/SKILL.md: the bundled copy must not add or drop a line — the "
            f"plugin ships the served document ({len(served)} lines), not a fork")
        changed = []
        for number, (before, after) in enumerate(zip(served, shipped, strict=True), start=1):
            if before == after:
                continue
            assert (before, after) == ("```", "```text"), (
                f"{name}/SKILL.md:{number}: the only permitted difference from the "
                f"served document is an opening fence gaining the `text` tag — got "
                f"{before!r} -> {after!r}. Any other edit is drift the plugin claims "
                "it does not have.")
            changed.append(number)
        assert tuple(changed) == SKILL_FENCE_TAG_SITES[name], (
            f"{name}/SKILL.md: the difference from the served document must be EXACTLY "
            f"the pinned fence-tag sites — a longer set is drift, a shorter one is the "
            f"plugin having DROPPED a tag it needs. The required `docs` check is the "
            f"second line (no `plugins/` path carries a baseline entry, so the finding "
            f"would be charged as NEW); this pin is the fast arm that names the site. "
            f"If the tag was fixed upstream, re-pin to the REMAINING sites — or to () "
            f"when it is fixed at EVERY site of this document — in the same commit. "
            f"Expected {SKILL_FENCE_TAG_SITES[name]}, found {tuple(changed)}")


# ── 5. the marketplace ────────────────────────────────────────────────────

def test_marketplace_lists_the_plugin_under_its_manifest_name():
    marketplace = _load(MARKETPLACE)
    assert marketplace["name"] and marketplace["owner"]["name"]
    (entry,) = marketplace["plugins"]
    assert entry["name"] == _load(MANIFEST)["name"], (
        "the entry name and the manifest name must MATCH: the entry name is the "
        "install id, the manifest name is the prefix on every skill, and a "
        "mismatch makes `plugin install` by the manifest name fail")
    source = entry["source"]
    assert source.startswith("./") and ".." not in source, (
        "a relative source is written from the marketplace root and may not "
        "contain '..'")
    assert (REPO_ROOT / source).resolve() == PLUGIN_DIR.resolve(), (
        f"{source} must resolve to the plugin directory inside this repo")
    assert entry.get("description"), "the description is the line shown in /plugin"


# ── 6. the onboarding copy names THIS bundle, before the legacy fallback ──

def test_rendered_connect_prompt_names_the_plugin_route_before_the_fallback():
    marketplace = _load(MARKETPLACE)
    manifest = _load(MANIFEST)
    prompt = _load(PROMPTS_SNAPSHOT)["prompts"]["claude/1"]

    # Both the install id and the marketplace source are DERIVED from the
    # declared artifacts, never re-typed, so the copy cannot name a marketplace,
    # plugin id or repo that the bundle does not have.
    github_slug = manifest["repository"].removeprefix("https://github.com/")
    assert github_slug != manifest["repository"], (
        "the manifest's repository must be a GitHub URL, so the marketplace "
        "source the copy names is derivable from it")
    assert f"claude plugin marketplace add {github_slug}" in prompt, (
        "the rendered connect prompt must name the marketplace source "
        f"`{github_slug}` that ships `.claude-plugin/marketplace.json`")
    install_id = f"{manifest['name']}@{marketplace['name']}"
    assert f"claude plugin install {install_id}" in prompt, (
        "the rendered connect prompt must name the install id "
        f"`{install_id}`, which is what the marketplace actually declares")

    # The three-step fallback is KEPT, and it FOLLOWS the plugin route: the
    # plugin is the primary path on a current CLI, the fallback is what an older
    # CLI or a plugin-less surface still uses.
    fallback = "connect the long way instead"
    assert fallback in prompt, (
        "the three-step flow must stay in the same prompt for users whose Claude "
        "Code cannot install plugins")
    assert prompt.index(f"claude plugin install {install_id}") < prompt.index(fallback)
    assert "install the Tortoise skills (" in prompt, (
        "the fallback must still install the skills the old way")
    assert "api.premiselabs.co/mcp" in prompt, (
        "the fallback must still add the MCP server the old way")

    # The namespacing question (#15609 unknown 2) is stated, so an agent that
    # sees the prefixed form is not blocked by the canonical names the skills use.
    assert "mcp__plugin_tortoise_tortoise__" in prompt, (
        "the prompt must name the plugin-prefixed tool form as the same server — "
        "otherwise an agent shown the prefixed names reads them as a different "
        "server")

    # #3615/#3661: capture is fail-closed on an explicit per-machine consent flag.
    # This route is a capture surface, so it must name the flag AND the line to run —
    # the same duty `captureInstallNote` states for the other seams, and the same
    # defect class the #3661 guard exists for (a seam that tells users capture
    # happens, or names only the credential). Without this, a user follows the
    # plugin route, sees "session-capture hooks" delivered, and files nothing.
    assert "TORTOISE_CAPTURE=1" in prompt, (
        "the plugin route must state the per-machine consent opt-in — the seam is "
        "fail-closed on TORTOISE_CAPTURE=1 and a credential alone never enables it")
    assert "credential alone never enables capture" in prompt, (
        "the route must say a credential alone does not enable capture: the plugin "
        "hands out no credential, so silence here reads as 'nothing else needed'")


def test_readme_states_the_capture_preconditions_and_the_three_unknowns():
    # Whitespace-normalized: the README is hard-wrapped prose, so a sentence can
    # span a line break — the assertion is about the SENTENCE being present, not
    # about where the wrap fell.
    text = re.sub(r"\s+", " ", README.read_text(encoding="utf-8"))
    for precondition in (
        "uv tool install tortoise-graph",
        "a Tortoise credential for that CLI",
        "export TORTOISE_CAPTURE=1",
        "a credential alone never enables capture",
    ):
        assert precondition in text, (
            f"the README must state {precondition!r} — capture needs all three "
            "preconditions, and naming only the CLI is the #3615/#3661 defect "
            "(the user is told the hooks now file, and nothing is filed)")

    # The three missing-precondition states are DIFFERENT observable behaviours,
    # and the #3615 defect class is copy that claims a consequence its precondition
    # does not produce: `install-inert` is written only when no CLI resolved, and
    # the SessionEnd closed-gate notice only when a credential exists. Pin the
    # distinction so a future edit cannot collapse them back into one sentence.
    for state in (
        "No `tortoise` CLI resolved",
        "CLI present, no credential",
        "`TORTOISE_CAPTURE=1` unset",
        "capture-consent-notice",
    ):
        assert state in text, (
            f"the README must keep the {state!r} state distinct — collapsing the "
            "states makes the copy claim a breadcrumb/notice that state never "
            "produces")

    for question in (
        "Do plugin hooks fire for Claude Code sessions?",
        "How are the plugin's MCP tools named?",
        "Does `${CLAUDE_PLUGIN_ROOT}` work for these hook scripts in practice?",
    ):
        assert question in text, (
            f"the README must keep the open question {question!r} marked — no "
            "live install exercised it, and dropping it would present an "
            "unverified behaviour as shipped")
    assert "Not proven yet" in text
    assert "tortoise` CLI" in text, (
        "the README must state that the bundled hooks need the local CLI — the "
        "scripts resolve it, they do not carry it")
