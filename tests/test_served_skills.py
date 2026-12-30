"""#1652 — the priority-3 served skills: `research-domain` +
`analyse-for-contradictions`.

Two halves, because the issue's indicators are two different kinds of claim.

SURFACE (no DB). The two skills are served from the dashboard's public skill
tree — the tree the onboarding wizard's installer downloads from
(``https://app.premiselabs.co/skills/<name>/SKILL.md``) — their frontmatter is
lint-clean, and every ``tortoise_*`` name they tell an agent to call is a tool
the server actually advertises. That last assertion is the durable guard for the
defect class #1660's review found by hand ("tortoise-decide — use the real MCP
tool names"): a served skill that names a tool the client was never granted
cannot be executed, and nothing failed until a human read it.

WORKFLOW SMOKE (embedded). The graph reads the skills prescribe answer on a real
graph: UC2 gaps returns the load-bearing-but-unsupported claim the research loop
must research next, the contradictory-pair flag and the superseded-edge audit
fire for the contradiction analysis, and the structure check the skills gate on
is green. The skills are only executable if these reads are.
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
import yaml

from tests._legacy_mechanisms import legacy_nand_operator
from tortoise.mcp_auth import HTTP_ALLOWED
from tortoise.sdk import TortoiseSDK
from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
from tests._embedded import skip_if_no_falkor

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVED = os.path.join(REPO_ROOT, "website", "apps", "dashboard", "public", "skills")
INSTALLER = os.path.join(
    REPO_ROOT, "website", "apps", "dashboard", "public",
    "install-tortoise-skills.sh")
DECIDE = os.path.join(SERVED, "tortoise-decide", "SKILL.md")
WIZARD_DOC = os.path.join(REPO_ROOT, "docs", "onboarding.md")

# #1652: the two skills this issue ships.
NEW_SKILLS = ("research-domain", "analyse-for-contradictions")

# #4365: the installer's SHIPPED core set is exactly two reusable
# capabilities. #1652's own recommendation was to keep it there and treat the
# two new skills as the optional next set (non-installed), so this is a pin,
# not an accident: a third basename here is a shipped-surface change.
SHIPPED_CORE = ("how-to-use-tortoise", "tortoise-decide")

# Pre-existing served-skill names that are NOT advertised tools, pinned EXACTLY
# so the set can only shrink. All served skills — including the upstream mirrors
# and `tortoise-onboarding` — now name only live advertised MCP tools (#16653).
KNOWN_STALE_TOOL_NAMES: dict[str, set[str]] = {}

# Markdown underscores can flank a tool, but internal underscores separate
# name components. A wildcard or an infix in foo_tortoise_bar is not a call.
_TOOL_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(_*)(tortoise_[A-Za-z0-9_-]*[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*)"
)

# A hyphen in a server alias can look like a bare-name boundary. Exclude
# all namespaces from prose and grade only Tortoise grants. A single
# underscore can join server components, while a double one starts the tool.
# ⛔ THE SERVER ALIAS GRAMMAR IS SHARED BY BOTH PASSES. `_NAMESPACED_TOKEN`
# strips every `mcp__<server>__<name>` before the bare scan; only the names
# `_TORTOISE_SERVER` accepts are then graded as grants. If that grammar were
# narrower than the strip (it once was: lowercase `tortoise` only, no dot or
# attached suffix, no plugin capitalisation), a namespaced instruction naming
# a local-only or unknown tool would be stripped from bare mentions and
# invisible to the grant check — the same false pass the whole ratchet exists
# to catch. So the alias may be case-variant, carry a separator suffix
# (`-prod-us`, `_Prod`, `.prod`) or digits (`tortoise2`), and may sit in the
# plugin namespace (`plugin_<plugin>_tortoise`). Foreign servers
# (`mcp__github__…`, `mcp__other-tortoise_dev__…`) stay ungraded because their
# server segment does not start with a tortoise alias.
_GRANT_NAME = r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"
_NAMESPACED_TOKEN = re.compile(rf"mcp__[\w.-]+__{_GRANT_NAME}")
_TORTOISE_SERVER = r"(?:plugin_(?:(?!__)[A-Za-z0-9_.-])+_)?tortoise(?:(?!__)[A-Za-z0-9_.-])*"
_GRANT_TOKEN = re.compile(
    rf"(_*)mcp__{_TORTOISE_SERVER}__({_GRANT_NAME})",
    re.IGNORECASE,
)


def _trim_emphasis(leading: str, name: str) -> str:
    """Strip only as many trailing underscores as there were leading ones."""
    if not leading:
        return name
    trailing = len(name) - len(name.rstrip("_"))
    return name[: len(name) - min(len(leading), trailing)]


def _tool_mentions(text):
    # The orchestrator's submit_brief parameter is neither a call nor a grant.
    text = text.replace("`tortoise_decision_id=<decision_id>`", "")
    text = text.replace("passing `tortoise_decision_id`", "")
    text = _NAMESPACED_TOKEN.sub(" ", text)
    return [_trim_emphasis(leading, name) for leading, name in _TOOL_TOKEN.findall(text)]


def _grant_mentions(text: str) -> list[str]:
    return [_trim_emphasis(leading, name) for leading, name in _GRANT_TOKEN.findall(text)]


def test_submit_brief_parameter_does_not_hide_tool_calls():
    assert _tool_mentions(
        "passing `tortoise_decision_id` or `tortoise_decision_id=<decision_id>` "
        "then tortoise_decision_id() and tortoise_query()"
    ) == ["tortoise_decision_id", "tortoise_query"]


def _served_skill_dirs() -> list[str]:
    return sorted(
        e for e in os.listdir(SERVED)
        if os.path.isfile(os.path.join(SERVED, e, "SKILL.md")))


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _frontmatter(text: str) -> tuple[str, dict[str, str]]:
    """(raw yaml, top-level scalar keys) — enough for the lint's P0 rules.

    Deliberately not a YAML parse: the agent-infra skill lint's P0 set is
    structural (bounds, required keys, name==directory, duplicate keys), and a
    test that re-implemented a YAML parser would be a second thing to keep true.
    """
    assert text.startswith("---\n"), "frontmatter must open the file"
    end = text.index("\n---", 3)
    raw = text[4:end + 1]
    keys: dict[str, str] = {}
    for line in raw.splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+):\s*(.*)$", line)
        if m:
            keys[m.group(1)] = m.group(2).strip()
    return raw, keys


def _installer_skills() -> list[str]:
    m = re.search(r"^SKILLS=\(([^)]*)\)", _read(INSTALLER), re.M)
    assert m, "installer SKILLS=(...) array not found"
    return m.group(1).split()


# ── Surface ────────────────────────────────────────────────────────────────

def test_1652_the_two_skills_are_served():
    """Indicator 1 — both skills exist as first-party SKILL.md documents on the
    served surface (the tree the installer downloads from)."""
    served = _served_skill_dirs()
    for name in NEW_SKILLS:
        assert name in served, (
            f"{name} is not a served skill — the installer fetches "
            f"{SERVED}/<name>/SKILL.md")


@pytest.mark.parametrize("name", SHIPPED_CORE)
def test_reusable_skill_frontmatter_parses_in_both_distributions(name):
    for root in (SERVED, os.path.join(REPO_ROOT, "plugins", "tortoise", "skills")):
        raw, _ = _frontmatter(_read(os.path.join(root, name, "SKILL.md")))
        assert yaml.safe_load(raw)["name"] == name


def test_1652_served_frontmatter_is_lint_clean():
    """Indicator 1 — 0 skill-lint failures. Mirrors the agent-infra skill
    lint's P0 structural rules for the two files this issue adds: frontmatter
    bounds, `name` == directory, non-empty `description`, no duplicate key."""
    for name in NEW_SKILLS:
        text = _read(os.path.join(SERVED, name, "SKILL.md"))
        raw, keys = _frontmatter(text)
        assert "name" in keys and keys["name"] == name, (
            f"{name}: frontmatter name must equal the directory name")
        assert keys.get("description", "").strip(" \"'"), (
            f"{name}: description must be non-empty")
        seen = set()
        for line in raw.splitlines():
            m = re.match(r"^([A-Za-z0-9_.-]+):", line)
            if m:
                assert m.group(1) not in seen, (
                    f"{name}: duplicate frontmatter key {m.group(1)!r}")
                seen.add(m.group(1))


# Only a line-leading label immediately before a single bare tool can opt
# that occurrence into stdio. Headings, other calls and grants stay hosted.
# A label may be a list item, quote, table cell, or wrapped in markdown
# emphasis/backticks (`**stdio-only**:`, `_stdio-only_:`, `` `stdio-only` ``).
_LOCAL_CALL = re.compile(
    r"^[ \t]*(?:[>|][ \t]*)?(?:(?:[-*+]|\d+\.)[ \t]+)?[*_`]{0,3}"
    r"(?:stdio(?:/operator[- ]surface)?|operator[- ]surface|self-hosted)[- ]only"
    r"[*_`]{0,3}:[*_`]{0,3}[ \t]*(?:(?:call|use)[ \t]+)?`?" + _TOOL_TOKEN.pattern,
    re.IGNORECASE | re.MULTILINE,
)


def _unadvertised_tools(text: str, live: set[str]) -> set[str]:
    """#15832 — every name must exist, and hosted instructions require HTTP access."""
    grants = set(_grant_mentions(text))
    unknown = (set(_tool_mentions(text)) | grants) - live
    hosted = set(_tool_mentions(_LOCAL_CALL.sub("", text))) | grants
    return unknown | (hosted - HTTP_ALLOWED)


def test_15832_only_explicit_local_calls_can_use_stdio_tools():
    # MCP v2 currently has no stdio-only core tool. Model one without changing the registry.
    tool = "tortoise_local_example"
    live = {d.name for d in TOOL_REGISTRY} | {tool}
    note = f"> **stdio/operator-surface only:** Call `{tool}()`."

    for label in ("stdio-only", "operator surface only", "self-hosted only"):
        assert not _unadvertised_tools(f"{label}: use {tool}()", live)
        assert not _unadvertised_tools(f"{label}:\tcall {tool}()", live)
        assert not _unadvertised_tools(f"**{label}**: call {tool}()", live)
        assert not _unadvertised_tools(f"**{label}:** call {tool}()", live)
    for form in (
        f"*stdio-only:* call {tool}()",
        f"_stdio-only_: call {tool}()",
        f"`stdio-only`: call {tool}()",
        f"> - stdio-only: call {tool}()",
        f"1. stdio-only: call {tool}()",
        f"| stdio-only: call {tool}() |",
        f"stdio-only:{tool}()",
    ):
        assert not _unadvertised_tools(form, live), form
    assert not _unadvertised_tools(f"Instructions\n{note}", live)
    assert _unadvertised_tools("stdio-only: tortoise_unknown2()", live) == {"tortoise_unknown2"}

    for instruction in (
        f"Hosted: call {tool}()",
        f"allowed-tools: mcp__tortoise__{tool}",
        f"## Self-hosted only\nCall {tool}()",
        f"{note}\n> Hosted: call {tool}()",
        f"{note} Hosted: call {tool}()",
        f"Call {tool}() — stdio/operator-surface only",
    ):
        assert _unadvertised_tools(instruction, live) == {tool}, instruction


@pytest.mark.parametrize(
    "instruction",
    [
        "Hosted: call _tortoise_search()_",
        "Hosted: call _tortoise_search_",
        "Hosted: call ___tortoise_search()___",
        "Hosted: call ___tortoise_search___",
        "Use tortoise_search.",
        "allowed-tools: mcp__tortoise__tortoise_search",
        "Use mcp__tortoise__tortoise_search.",
        "allowed-tools: mcp__plugin_premise-labs_tortoise__tortoise_search",
        "allowed-tools: mcp__tortoise-prod-us__tortoise_search",
        "allowed-tools: mcp__Tortoise__tortoise_search",
        "allowed-tools: mcp__tortoise2__tortoise_search",
        "allowed-tools: mcp__tortoise.prod__tortoise_search",
        "allowed-tools: mcp__tortoise_Prod__tortoise_search",
        "allowed-tools: mcp__plugin_Premise-Labs_tortoise__tortoise_search",
        "Use _mcp__tortoise__tortoise_search_",
    ],
)
def test_15832_hosted_mentions_follow_http_policy(monkeypatch, instruction):
    live = {"tortoise_search"}
    monkeypatch.setattr(sys.modules[__name__], "HTTP_ALLOWED", live)
    assert not _unadvertised_tools(instruction, live)
    monkeypatch.setattr(sys.modules[__name__], "HTTP_ALLOWED", set())
    assert _unadvertised_tools(instruction, live) == live


@pytest.mark.parametrize("marker", ["_", "___"])
def test_15832_emphasis_preserves_local_scope(marker):
    live = {"tortoise_local_example"}
    local = f"stdio-only: call {marker}tortoise_local_example(){marker}"
    hosted = "Hosted: call __tortoise_local_example()__"
    assert not _unadvertised_tools(local, live)
    assert _unadvertised_tools(hosted, live) == live
    assert _unadvertised_tools(f"{local} {hosted}", live) == live
    assert _unadvertised_tools(f"stdio-only: call {marker}tortoise_unknown2(){marker}", live) == {
        "tortoise_unknown2"
    }


@pytest.mark.parametrize(
    ("instruction", "unknown"),
    [
        ("Hosted: call `tortoise_search__unknown()`", "tortoise_search__unknown"),
        ("Hosted: call `tortoise_search_`", "tortoise_search_"),
        ("Hosted: call _tortoise_search___", "tortoise_search__"),
        ("tortoise_searchV2()", "tortoise_searchV2"),
        ("tortoise_search-old()", "tortoise_search-old"),
        ("tortoise_search.v2()", "tortoise_search.v2"),
        ("_tortoise_searchV2_", "tortoise_searchV2"),
        ("__tortoise_search-old__", "tortoise_search-old"),
        ("___tortoise_search.v2___", "tortoise_search.v2"),
        ("mcp__tortoise__tortoise_search-old", "tortoise_search-old"),
        ("mcp__tortoise__tortoise_searchV2", "tortoise_searchV2"),
        ("mcp__tortoise__tortoise_search.v2", "tortoise_search.v2"),
        ("mcp__tortoise__tortoise_search.tortoise_other", "tortoise_search.tortoise_other"),
        (
            "allowed-tools: mcp__tortoise__tortoise_unknown__tortoise_search",
            "tortoise_unknown__tortoise_search",
        ),
        (
            "allowed-tools: mcp__plugin_premise-labs_tortoise__tortoise_unknown__tortoise_search",
            "tortoise_unknown__tortoise_search",
        ),
        (
            "allowed-tools: mcp__tortoise-prod-us__tortoise_unknown__tortoise_search",
            "tortoise_unknown__tortoise_search",
        ),
        ("allowed-tools: mcp__Tortoise__tortoise_unknown", "tortoise_unknown"),
        ("allowed-tools: mcp__tortoise2__tortoise_unknown", "tortoise_unknown"),
        ("allowed-tools: mcp__tortoise.prod__tortoise_unknown", "tortoise_unknown"),
        (
            "allowed-tools: mcp__plugin_Premise-Labs_tortoise__tortoise_unknown",
            "tortoise_unknown",
        ),
    ],
)
def test_15832_unknown_names_are_checked_in_full(monkeypatch, instruction, unknown):
    live = {"tortoise_search"}
    monkeypatch.setattr(sys.modules[__name__], "HTTP_ALLOWED", live)
    assert _unadvertised_tools(instruction, live) == {unknown}


def test_15832_bare_mentions_and_grants_stay_separate():
    assert _tool_mentions(
        "foo_tortoise_bar tortoise_* _*tortoise_a*_ *tortoise_b* `tortoise_c`"
    ) == [
        "tortoise_a",
        "tortoise_b",
        "tortoise_c",
    ]
    grants = (
        "mcp__github__create_issue mcp__other-tortoise_dev__tortoise_foreign "
        "mcp__plugin_foo__tortoise_bar__tortoise_search "
        "mcp__tortoise-prod-us__tortoise_a mcp__tortoise-eu-west__tortoise_b"
    )
    assert not _tool_mentions(grants)
    assert _unadvertised_tools(grants, set()) == {"tortoise_a", "tortoise_b"}


def test_1652_served_skills_name_only_advertised_tools():
    """The durable half of indicator 1: every `tortoise_*` tool a served skill
    tells an agent to call must be in the ADVERTISED surface. A client invokes
    only what its granted tool list contains, so a retired (or invented) name is
    an instruction that cannot be executed — the class found by hand in #1660.

    The known-stale map is an exact ratchet (see KNOWN_STALE_TOOL_NAMES), not an
    allowlist that can quietly grow."""
    live = {d.name for d in TOOL_REGISTRY}
    retired = {d.name for d in RETIRED_TOOL_REGISTRY}
    stale: dict[str, set[str]] = {}
    for name in _served_skill_dirs():
        text = _read(os.path.join(SERVED, name, "SKILL.md"))
        found = _unadvertised_tools(text, live)
        if found:
            stale[name] = found
    assert stale == KNOWN_STALE_TOOL_NAMES, (
        "the served skills' non-advertised tool names changed.\n"
        f"  found: {stale}\n"
        f"  pinned: {KNOWN_STALE_TOOL_NAMES}\n"
        f"  HTTP: {len(HTTP_ALLOWED)}, registered: {len(live)} tools, retired: {sorted(retired)}\n"
        "A stdio-only tool may be named only behind a line-leading label immediately "
        "before that single call (e.g. `stdio-only: call tortoise_foo()`); headings, "
        "trailing notes and grants stay hosted.\n"
        "A fix (or an added stale name) must update KNOWN_STALE_TOOL_NAMES — "
        "the map shrinks by default, so a row is never added for this repo's own "
        "text; the ONE declared exception is a sha-pinned external mirror, whose "
        "row must name the file, the destination and the upstream issue carrying "
        "the fix (see `config/served-skills-upstream.yml` for the mirror set — the rows "
        "this map once carried for them were the `#15762` re-cut's to shrink out)."
    )


# ── #15852: the ingest door, and the provenance door that does not exist ────

# Every served skill that TELLS an agent how to put a document into the graph
# must name the live door for it. `tortoise_ingest(text=...)` is what
# makes a README/roadmap/memo one call instead of N hand-transcribed claims, and
# it is advertised (asserted above), so it is executable by any granted client.
# #17423: tortoise-onboarding is no longer a served skill (consolidated onto
# website/setup.md), so only the two live served skills remain here.
INGEST_DOC_SKILLS = (
    os.path.join(SERVED, "how-to-use-tortoise", "SKILL.md"),     # upstream mirror
    os.path.join(SERVED, "tortoise-decide", "SKILL.md"),        # upstream mirror
)

#: The door AS THE AGENTS IN SCOPE ARE TAUGHT TO CALL IT: the name followed by its
#: `text=` arm. ⛔ The ARM is half the property, not decoration: `text=` is a common
#: token in these files and mostly NOT near the door, so asserting the two
#: separately passes on a skill that names the door and shows only
#: `conversation=`/`items=` — the #15852 defect in a new spelling.
#: ⚠️ MEASURED, and stated so this does not claim more than it enforces: at this
#: head the arm sits on the door's OWN line in all three files (the `\s*`
#: between `(` and `text` matches nothing there). It is TOLERANCE for a wrap —
#: how-to-use-tortoise wraps its later arguments, not this arm — so a re-derived
#: mirror that wraps the arm keeps passing rather than red-ing on layout.
INGEST_DOC_CALL = re.compile(r"tortoise_ingest\(\s*text\s*=")


def test_15852_the_document_ingest_door_is_named_where_a_document_is_filed():
    """#15852 — a served skill must name `tortoise_ingest(text=...)`.

    The defect class is an instruction that leaves the agent the only route it
    was told about (create one claim at a time), so a whole-document ingest is
    done by hand or not at all. The door is live on both transports, so a served
    skill that omits it is an instruction missing a capability, not a choice.
    """
    for path in INGEST_DOC_SKILLS:
        text = _read(path)
        assert INGEST_DOC_CALL.search(text), (
            f"{os.path.relpath(path, REPO_ROOT)} must name the document ingest "
            "door `tortoise_ingest(text=...)` — agents file documents "
            "by hand otherwise")


# Keep checking legacy and SDK calls alongside the nested MCP v2 arguments.
_LINK_RELATION_DOORS = ("tortoise_link_entities", "sdk.link_entities", "tortoise_write_tool")
_LINK_RELATION_ARG = re.compile(r"""(?:\brelation\s*=|["']relation["']\s*:)\s*["']extractedFrom["']""")
_LINK_NAME = re.compile(r"""\bname\s*=\s*["']link_entities["']""")
_LINK_RELATION_POSITIONAL = re.compile(
    r"(?:\bsdk\.link_entities|\btortoise_link_entities)\s*\(\s*[\"']extractedFrom[\"']")


def _call_spans(text: str, doors: tuple[str, ...]) -> list[tuple[int, int]]:
    """Every `<door>(` occurrence paired with the index just past its BALANCED `)`.

    Depth-counted so a call nested in the arguments does not end the span early.

    ⛔ THE SPAN IS ALSO THE `REFUSED` EXEMPTION WINDOW, so an unterminated call must NOT
    span to the end of the text: that lets a `REFUSED` anywhere later in the file exempt a
    teaching call written above it, and the same text is then caught when its `)` is closed
    and exempt when it is not (`#15872` review, P2 — measured). An unterminated call is
    still a call an agent reads, so it is graded rather than skipped, but clamped at the
    first blank line: the Markdown paragraph it was written in.
    """
    spans: list[tuple[int, int]] = []
    for door in doors:
        for m in re.finditer(re.escape(door) + r"\s*\(", text):
            depth = 0
            for j in range(m.end() - 1, len(text)):
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                    if depth == 0:
                        spans.append((m.start(), j + 1))
                        break
            else:
                para_end = text.find("\n\n", m.end())
                spans.append((m.start(), len(text) if para_end == -1 else para_end))
    return spans


def _invalid_link_spans(text: str) -> list[tuple[int, int]]:
    hits = [m.span() for m in _LINK_RELATION_POSITIONAL.finditer(text)]
    for start, end in _call_spans(text, _LINK_RELATION_DOORS):
        call = text[start:end]
        if call.startswith("tortoise_write_tool") and not _LINK_NAME.search(call):
            continue
        if _LINK_RELATION_ARG.search(call):
            hits.append((start, end))
    return hits


def test_15852_no_served_skill_teaches_extractedFrom_as_a_link_relation():
    """#15852 — `extractedFrom` is a props field, NEVER a link relation.

    A skill may show an invalid link only when the same call's lines explain
    that it is REFUSED. Check literal relations in MCP v2 link_entities
    arguments and in legacy and SDK calls, including positional ones.
    A warning glyph alone also appears on positive instructions.
    """
    offenders: dict[str, list[str]] = {}
    for name in _served_skill_dirs():
        path = os.path.join(SERVED, name, "SKILL.md")
        text = _read(path)
        lines = text.splitlines()
        # ⛔ NOT a per-line loop: `splitlines()` would make the span walk dead code and
        # admit the wrapped call, which is the form this corpus actually uses (the
        # siblings above wrap their arguments).
        hits = _invalid_link_spans(text)
        for start, end in sorted(set(hits)):
            first = text.count("\n", 0, start)
            last = text.count("\n", 0, end)
            if "REFUSED" in "\n".join(lines[first:last + 1]):
                continue
            offenders.setdefault(name, []).append(f"{name}/SKILL.md:{first + 1}")
    assert not offenders, (
        "these served skills teach `extractedFrom` as a link relation, which the "
        "server REFUSES — attach it as a props field in the create call instead "
        f"(`props={{\"extractedFrom\": ...}}`): {offenders}")


def test_15852_the_extractedFrom_guard_catches_the_spellings_it_claims():
    """The positive control for the arm above — it has gone NARROW four times.

    Each of those was the same shape: the matcher caught the spelling the corpus
    happened to contain and silently missed a sibling an author may equally type
    (the `⛔` glyph as a marker, a per-physical-line scan, the byte string, and
    then argument ORDER). ⛔ The last one was found only by hand-probing — the
    corpus is `relation`-first everywhere, so NOTHING in it would notice if this
    arm stopped rejecting, which is the one failure a guard must not have. This
    asserts the DISCRIMINATION directly instead of hoping the corpus exercises it:
    every spelling below is the same unexecutable instruction, and the two
    legitimate forms must stay un-flagged.
    """
    def flagged(text: str) -> bool:
        return bool(_invalid_link_spans(text))

    for spelling in (
        'tortoise_write_tool(name="link_entities", arguments={"relation": "extractedFrom"})',
        "tortoise_write_tool(arguments={'from_id': x, 'relation': 'extractedFrom'},\n name='link_entities')",
        'tortoise_link_entities(relation="extractedFrom", from_id=x)',
        'tortoise_link_entities(from_id=x, relation="extractedFrom")',
        'tortoise_link_entities(from_id=x,\n  target_ids=[y],\n  relation="extractedFrom")',
        "tortoise_link_entities(relation='extractedFrom', from_id=x)",
        'tortoise_link_entities("extractedFrom", src, claim)',
        'tortoise_link_entities ("extractedFrom", src, claim)',
        'sdk.link_entities(from_id=x, relation="extractedFrom")',
        'sdk.link_entities("extractedFrom", src, claim)',
    ):
        assert flagged(f"`{spelling}`"), (
            f"the guard misses a spelling it claims: {spelling!r} — this is the "
            "whole instruction `extractedFrom` as a link relation, which the server "
            "REFUSES")

    for legitimate in (
        'tortoise_write_tool(name="link_entities", arguments={"relation": "references"})',
        'tortoise_write_tool(name="create_entity", arguments={"props": {"relation": "extractedFrom"}})',
        'tortoise_link_entities(relation="selectedIn", from_id=x, to_id=y)',
        'tortoise_link_entities("IMPL", src, target_ids=[targets])',
        'tortoise_create_entity(type="point", props={"extractedFrom": url})',
    ):
        assert not flagged(f"`{legitimate}`"), (
            f"the guard flags legitimate guidance: {legitimate!r} — a false red "
            "here forces the corpus to delete correct text")

    # An unterminated call is graded, but its span is the EXEMPTION window, so it must
    # stop at its own paragraph: spanning to end-of-text let a `REFUSED` far below
    # exempt a teaching call above it (measured — the same text is caught with its `)`
    # closed and was exempt without it).
    truncated = ('`tortoise_link_entities(relation="extractedFrom", from_id=x`\n\n'
                 + "filler\n" * 20 + "This call is REFUSED.\n")
    assert flagged(truncated), "an unterminated teaching call must still be graded"
    assert all("REFUSED" not in truncated[s:e] for s, e in _invalid_link_spans(truncated)), (
        "an unterminated call's span reached a later REFUSED and swallowed it")


# `tortoise/onboarding/SKILL.md` is authored HERE (not an upstream mirror) and
# `tests/test_onboarding_variants.py` already pins its served mirror byte-identical
# (`assert_copies_parity(LIVE_SKILL, MIRROR_SKILL)`), so this module does not
# duplicate that check — it only grades the INSTRUCTIONS themselves.


def _teaches_gap_read(text: str) -> bool:
    return any(
        re.search(r"""\bname\s*=\s*["']find_knowledge_gaps["']""", text[start:end])
        for start, end in _call_spans(text, ("tortoise_read_tool",))
    )


def test_gap_read_requires_the_mcp_call():
    assert not _teaches_gap_read('sdk.find_knowledge_gaps(...) and tortoise_read_tool(name="other")')


def test_1652_tortoise_decide_names_the_research_domain_loop():
    """Indicator 2 — tortoise-decide explicitly names the graph UC2 weak-spot
    loop that `research-domain` implements, and names the skill."""
    decide = _read(DECIDE)
    assert "research-domain" in decide, (
        "tortoise-decide must reference the research-domain skill")
    assert _teaches_gap_read(decide), (
        "tortoise-decide must name the UC2 gaps query that drives the loop")
    assert "load / (1 + support)" in decide, (
        "tortoise-decide must state the UC2 load/support score it steers on")
    assert "under-supported" in decide, (
        "tortoise-decide must describe what UC2 returns")

    # …and the skill it names exists, so the reference is not a dangling one.
    research = _read(os.path.join(SERVED, "research-domain", "SKILL.md"))
    assert _teaches_gap_read(research), (
        "research-domain must itself document the UC2 gaps read via MCP v2")


def test_1652_installer_core_set_unchanged_and_new_skills_are_documented():
    """Indicator 3 — the two skills are NOT promoted into the installer's core
    set (#4365 pins it at two), and the optional set is documented instead."""
    assert _installer_skills() == list(SHIPPED_CORE), (
        "#1652 keeps the installer's shipped set at two; a promotion is a "
        "#4365 surface decision, not a side effect of this issue")
    for name in NEW_SKILLS:
        assert name not in _installer_skills()
        assert name in _read(WIZARD_DOC), (
            f"{name} is optional (not installed) — it must be documented as "
            "the next available set in docs/onboarding.md")


# ── #8066: the served-skill relay ratchet lives in its own static file ─────
#
# The ratchet's SUBJECT is every `tests/**/*.py`, so it cannot live here: this
# file is registered under `onboarding` alone, and a `core`-owned test file's
# diff (the sharp case being `tests/test_ingest_conformance.py`, the very file
# #8499 retargeted off the relay) does not select `onboarding`. It moved to
# `tests/test_8066_served_skill_relay_ratchet.py`, registered on `core` AND
# `onboarding`, and that file pins the registration property by enumerating
# every in-scope file (the #1349/#2938 silent-drop class).


# ── #3513: the renumbered SKILL sections must stay findable BY NUMBER ──────
# The onboarding SKILL.md's sections are cited by NUMBER from outside the file
# (mcp_server.py, hosted_api.py, tests, and a live research routing pointer).
# #3513 inserted a new §6 and renumbered the rest, sweeping only the
# in-document self-references — every external pointer then aimed at the wrong
# section and nothing failed, because no test pinned a section NUMBER. These
# derive the number from the heading and assert the referrers cite it, so the
# next insertion cannot re-stale them silently.
_ONBOARDING_SKILL = os.path.join(
    REPO_ROOT, "tortoise", "onboarding", "archive", "SKILL.md"
)


def _skill_section_number(title: str) -> str:
    text = _read(_ONBOARDING_SKILL)
    m = re.search(rf"^## (\d+)\.\s+{re.escape(title)}", text, re.M)
    assert m, f"the served SKILL.md has no `## <n>. {title}` section"
    return m.group(1)


def test_3513_the_renumbered_skill_sections_are_cited_by_their_real_numbers():
    decide_n = _skill_section_number("Next steps")
    contract_n = _skill_section_number("Capture-announcement COPY CONTRACT")
    assert decide_n != contract_n, "the two cited sections must be distinct"
    mcp = _read(os.path.join(REPO_ROOT, "tortoise", "mcp_server.py"))
    api = _read(os.path.join(REPO_ROOT, "tortoise", "hosted_api.py"))
    assert f"`tortoise/onboarding/archive/SKILL.md` §{decide_n}" in mcp, (
        "mcp_server.py cites the decide protocol's home by a stale section "
        "number — renumber it with the section (#3513)")
    assert f"tortoise/onboarding/archive/SKILL.md §{contract_n}" in api, (
        "hosted_api.py cites the capture-announcement copy contract by a stale "
        "section number — renumber it with the section (#3513)")
    for rel, token in (
        ("tests/test_onboarding_auto_complete.py", f"SKILL.md` §{decide_n}"),
        ("tests/test_capture_disclosure_template.py", f"SKILL.md §{contract_n}"),
        ("docs/research/1714-solution-converge.md", f"§{contract_n} (the announcement)"),
    ):
        assert token in _read(os.path.join(REPO_ROOT, rel)), (
            f"{rel} cites a SKILL.md section by a stale number (#3513)")


# ── Workflow smoke (embedded) ──────────────────────────────────────────────

@pytest.fixture
def sdk(tmp_path, force_sparse_tfidf):
    """Embedded SDK with the embedder pinned OFF.

    These tests assert graph STRUCTURE (load/support counts, edge flags,
    audit checks) and never a vector ranking, and `recall_gaps(kind=...)` is a
    population scan, so the vector leg contributes nothing. Pinning it off is
    what makes the file both deterministic — CI runs with the bge cache present
    or absent — and quick: an unpinned cold `EmbeddingModel.get()` blocks on the
    HF egress the hermetic guard blocks, retrying for ~2 minutes per run.
    """
    if skip_if_no_falkor():
        pytest.skip("embedded FalkorDBLite unavailable")
    return TortoiseSDK(db_path=str(tmp_path / "t.db"))


def _link_source(sdk: TortoiseSDK, pid: str, url: str) -> None:
    sdk.register_source(url, "T1")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}), (s:Source {url:$u}) "
        "CREATE (n)-[:extractedFrom]->(s)",
        params={"id": pid, "u": url})


def test_1652_research_domain_uc2_step_answers(sdk):
    """`research-domain` step 4 tells the agent to ask the graph where the
    reasoning is load-bearing but under-supported. That question must answer:
    the unsupported claim the next research round should target is returned,
    the well-supported claim is not — otherwise the loop has no control signal
    and silently degrades into ordinary research."""
    ev = [sdk._create_point("evidence", f"battery survey {i}") for i in range(3)]
    gap = sdk._create_point("statement", "solid-state cycle life holds at 2000 cycles")
    target = sdk._create_point("statement", "solid-state cells ship in 2027 vehicles")
    well = sdk._create_point("statement", "solid-state density exceeds 400 Wh/kg")
    for e in ev:
        sdk._create_operator("IMPL", e["id"], [well["id"]])
    sdk._create_operator("IMPL", gap["id"], [target["id"]])
    _link_source(sdk, well["id"], "https://example.com/solid-state")

    ids = {r["id"] for r in sdk._recall_gaps(kind="statement")}
    assert gap["id"] in ids, "the load-bearing unsupported claim is the gap"
    assert well["id"] not in ids, "a well-supported claim is not a gap"
    # The breakdown the skill tells the agent to read.
    rr = next(r for r in sdk._recall_gaps(kind="statement")
              if r["id"] == gap["id"])["gaps_ranking"]
    assert rr["load"] == 1 and rr["support"] == 0
    # G4 — the skills gate on a structurally sound graph.
    assert sdk._check_structure() == []


def test_1652_contradiction_reads_answer(sdk):
    """`analyse-for-contradictions` step 3 claims three detections. Each must
    answer on a real graph: a contradictory pair (both IMPL and NAND), a live
    edge into a superseded point, and the structure gate the skill requires."""
    left = sdk._create_point("statement", "we keep the shared connection pool")
    right = sdk._create_point("statement", "each tenant gets a dedicated pool")
    # Edge-level: the same pair is BOTH implied and mutually excluded. #12067
    # closes the mechanism set, so this shape is written RAW — it exists in every
    # graph written before the closure, and `review_connections` does no backfill
    # by ruling, so the detection step must still answer (see
    # tests/_legacy_mechanisms.py).
    sdk._create_operator("IMPL", left["id"], [right["id"]])
    legacy_nand_operator(sdk, left["id"], right["id"], label="opposes")
    flags = sdk._review_connections(mode="prune")
    contradictory = [f for f in flags["prune"] if f["issue"] == "contradictory"]
    assert contradictory, (
        "review_connections(mode='prune') must flag the contradictory pair — "
        "it is the edge-level detection the skill prescribes")
    assert {contradictory[0]["from"], contradictory[0]["to"]} == {
        left["id"], right["id"]}

    # Lifecycle-level: a live edge into a superseded point (audit's own check).
    old = sdk._create_point("statement", "single-writer ingest queue")
    new = sdk._create_point("statement", "single-flight ingest queue")
    sdk._supersede_point(old["id"], new["id"])
    live = sdk._create_point("statement", "the ingest path is single-writer")
    sdk._create_operator("IMPL", live["id"], [old["id"]])
    report = sdk._audit__svc()
    check = next((c for c in report["checks"]
                  if c["id"] == "superseded_active_edges"), None)
    assert check is not None and check["count"] >= 1, (
        "audit() must flag the live edge into the superseded point")

    # Both skills gate on this; the skills must not be built on a broken graph.
    assert sdk._check_structure() == []
