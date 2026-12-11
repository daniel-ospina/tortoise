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

from tests._legacy_mechanisms import legacy_nand_operator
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
ONBOARD = os.path.join(REPO_ROOT, "tortoise", "onboarding", "SKILL.md")

# #1652: the two skills this issue ships.
NEW_SKILLS = ("research-domain", "analyse-for-contradictions")

# #4365: the installer's SHIPPED core set is exactly three reusable
# capabilities. #1652's own recommendation was to keep it there and treat the
# two new skills as the optional next set (non-installed), so this is a pin,
# not an accident: a fourth basename here is a shipped-surface change.
SHIPPED_CORE = ("how-to-use-tortoise", "tortoise-decide", "tortoise-file-finding")

# Pre-existing served-skill names that are NOT advertised tools, pinned EXACTLY
# so the set can only shrink. A fix REDs this test (shrink the map — that is the
# ratchet working); a new stale name REDs it too. `tortoise_health` is tracked
# by #5439; the other SIX are the #1652 follow-up filing, and the canonical
# source for the three MIRRORS is `daniel-ospina/tortoise-skills-and-
# integrations` (the MIT author repo `config/served-skills-upstream.yml` pins and
# `tools/served_skills_parity.py` syncs) — the two #1652 skills are authored
# HERE, so their rows can only shrink by an edit in this repo.
KNOWN_STALE_TOOL_NAMES = {
    "analyse-for-contradictions": {
        # #4282 — THREE of the six served skills are MIRRORS of
        # `daniel-ospina/tortoise-skills-and-integrations`, whose canonical text this repo
        # does not own; all three are sha-pinned in `config/served-skills-upstream.yml`
        # (how-to-use-tortoise, tortoise-decide, tortoise-file-finding).
        # ⛔ THIS NOTE USED TO SAY FIVE — that `analyse-for-contradictions` and
        # `research-domain` were "equally upstream-authored though unpinned". MEASURED
        # FALSE 2026-11-18: the pinned MIT repo's `skills/` tree contains exactly three
        # entries (how-to-use-tortoise, tortoise-decide, tortoise-file-finding — `gh api
        # repos/daniel-ospina/tortoise-skills-and-integrations/contents/skills`), and
        # `docs/license-notes.md` §7.1's ownership table lists the same three plus
        # `tortoise-onboarding` and the installer, NOT the #1652 pair. So FIVE skills are
        # authored HERE and only three are mirrors — which is why the pair's references
        # were RE-POINTED in this batch rather than ratcheted: there is no upstream copy
        # to re-cut, so a ratchet row for them could never shrink. The remaining names
        # mostly still RESOLVE through the #3883 warning shim and each warning names the
        # container, so an agent following a MIRROR is redirected rather than broken —
        # EXCEPT the archived doors (`tortoise_query`, `tortoise_ingest`) and
        # `tortoise_fts_query`, which resolve nowhere and were BROKEN.
        # Re-cutting those three mirrors from upstream SHRINKS this map; the ratchet must
        # never grow for any other reason. ⛔ THE ROWS THAT SAID SO ARE GONE: the `#15762`
        # re-cut shrank the `how-to-use-tortoise` entry (which carried the archived-door
        # rows for `tortoise_query`, `tortoise_ingest` and `tortoise_fts_query`) out of
        # this map entirely, so NO served skill names those doors any more — the note
        # above is the history of why they were once here, not a pointer to rows below.
        "tortoise_audit",           # #4282 → tortoise_graph_overview(section="audit")
        # #11609 Phase 2 retired these three into containers; the mirror still
        # names them and they still RESOLVE through the #3883 warning shim, which
        # names the container — the same documented state as the row above, entered
        # here because the retirement is what made them non-advertised.
        "tortoise_belief_timeline",      # → tortoise_check_confidence(topic=...)
        "tortoise_get_confidence",       # → tortoise_check_confidence(claim_id=...)
        "tortoise_review_connections",   # → tortoise_review_link_candidates(kind="connections")
    },
    # #15762: all three upstream MIT skills (`how-to-use-tortoise`, `tortoise-decide`,
    # `tortoise-file-finding`) were re-cut in `daniel-ospina/tortoise-skills-and-integrations#17`
    # and synced via `tools/served_skills_parity.py --sync` to use only live advertised
    # MCP tools — all three entries shrink out of this stale-tool ratchet completely.
    "research-domain": {
        # #4282 → tortoise_graph_overview(section=...) — see the note above.
        "tortoise_audit",
        "tortoise_review_connections",
    },
    # #4282: `tortoise/onboarding/SKILL.md` is authored in THIS repo. `tortoise_health`
    # remains solely in its ChatGPT retirement disclosure (explaining why ChatGPT cannot
    # call the retired name).
    "tortoise-onboarding": {"tortoise_health"},
}

# A `tortoise_` token followed by at least one name character. The bare
# `tortoise_*` wildcard used in prose does not match (the `*` is not a name
# character), which is what keeps the sweep from flagging the wildcard itself.
_TOOL_TOKEN = re.compile(r"\btortoise_[a-z_]+")

# ⛔ THE `allowed-tools:` FRONTMATTER GRANT IS A SECOND SPELLING, AND THE TOKEN
# PATTERN ABOVE CANNOT SEE IT. Formally the grant is a namespaced name
# (`mcp__<server>__<tool>`), and `\btortoise_` does not match at either boundary:
# every `tortoise` in `mcp__tortoise__tortoise_query` is preceded by `_`, which is
# a WORD character, so `\b` never fires. Measured: `_TOOL_TOKEN.findall(
# "mcp__tortoise__tortoise_query")` returns `[]` while the bare name returns
# `['tortoise_query']` — so before this second pattern existed, restoring a
# retired grant to a served skill's frontmatter left the whole suite green (the
# removed `tortoise-file-finding` ratchet row said the frontmatter was "the worse
# half of the row", and it was the half nothing graded).
# ⛔ THE SERVER SEGMENT IS BOUND TO `tortoise`, NOT TO ANY `mcp__…__…` NAME. A
# served skill may legitimately grant another server's tool (say
# `mcp__github__create_issue`), and a pattern that captured any namespaced tail
# would feed `create_issue` to a ratchet whose `live` set holds only tortoise tool
# names — a FALSE RED with no legal repair, since the map must never grow for
# this repo's own text. So only grants addressed to the tortoise MCP server feed
# the ratchet, in every namespace form the harnesses actually emit:
# `mcp__tortoise__<tool>`, `mcp__tortoise-<suffix>__<tool>` and
# `mcp__plugin_<plugin>_tortoise__<tool>` (the plugin and server segments may be
# KEBAB-case — this repo publishes `tortoise-graph` and `premise-labs` — so `-` is
# in both char classes; a rename to a kebab plugin id must not put a retired name
# out of the graded position).
_GRANT_TOKEN = re.compile(r"mcp__(?:plugin_[a-z0-9_-]+_)?tortoise(?:[-_][a-z0-9_]+)?__([a-z0-9_]+)")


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
        found = {t for t in _TOOL_TOKEN.findall(text) if t not in live}
        # The `allowed-tools:` grants are a DIFFERENT spelling of the same claim
        # (`mcp__<server>__<tool>`) and the bare pattern above cannot see them —
        # see `_GRANT_TOKEN`. Both halves feed the same exact ratchet, so a
        # retired name re-appearing in either form reds this test.
        found |= {t for t in _GRANT_TOKEN.findall(text) if t not in live}
        if found:
            stale[name] = found
    assert stale == KNOWN_STALE_TOOL_NAMES, (
        "the served skills' non-advertised tool names changed.\n"
        f"  found: {stale}\n"
        f"  pinned: {KNOWN_STALE_TOOL_NAMES}\n"
        f"  advertised: {len(live)} tools, retired: {sorted(retired)}\n"
        "A fix (or an added stale name) must update KNOWN_STALE_TOOL_NAMES — "
        "the map shrinks by default, so a row is never added for this repo's own "
        "text; the ONE declared exception is a sha-pinned external mirror, whose "
        "row must name the file, the destination and the upstream issue carrying "
        "the fix (see `config/served-skills-upstream.yml` for the mirror set — the rows "
        "this map once carried for them were the `#15762` re-cut's to shrink out).")


# ── #15852: the ingest door, and the provenance door that does not exist ────

# Every served skill that TELLS an agent how to put a document into the graph
# must name the live door for it. `tortoise_ingest_knowledge(text=...)` is what
# makes a README/roadmap/memo one call instead of N hand-transcribed claims, and
# it is advertised (asserted above), so it is executable by any granted client.
INGEST_DOC_SKILLS = (
    ONBOARD,                                                    # authored here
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
INGEST_DOC_CALL = re.compile(r"tortoise_ingest_knowledge\(\s*text\s*=")


def test_15852_the_document_ingest_door_is_named_where_a_document_is_filed():
    """#15852 — a served skill must name `tortoise_ingest_knowledge(text=...)`.

    The defect class is an instruction that leaves the agent the only route it
    was told about (create one claim at a time), so a whole-document ingest is
    done by hand or not at all. The door is live on both transports, so a served
    skill that omits it is an instruction missing a capability, not a choice.
    """
    for path in INGEST_DOC_SKILLS:
        text = _read(path)
        assert INGEST_DOC_CALL.search(text), (
            f"{os.path.relpath(path, REPO_ROOT)} must name the document ingest "
            "door `tortoise_ingest_knowledge(text=...)` — agents file documents "
            "by hand otherwise")


#: The CALL in any spelling an author may type: the relation argument is matched
#: ANYWHERE inside the call's span, because the byte string
#: `relation="extractedFrom"` is one spelling of the defect and
#: `relation='extractedFrom'` / `relation = "extractedFrom"` / a different ARGUMENT
#: ORDER are the same instruction to the model that reads it (the `#15852` review
#: measured both passing the byte-string matcher). Every LIVE occurrence today is the
#: double-quoted, unspaced, `relation`-first form, so this widens what is REJECTED
#: without moving what is exempted.
#:
#: ⛔ ARGUMENT ORDER IS NOT PART OF THE DEFECT, and anchoring `relation` to the opening
#: paren made it part of the matcher: `tortoise_link_entities(from_id=…,
#: relation="extractedFrom")` passed the previous regex, which is the rejected call in
#: a different order (`#15872` review, P2). So the argument is searched over the WHOLE
#: balanced call span, and BOTH doors are scanned — `sdk.link_entities` is the SDK arm
#: of the same door and its signature is POSITIONAL
#: (`link_entities(self, relation, from_id, to_id, ...)`), so its relation can be the
#: first argument with no `relation=` to match at all.
_LINK_RELATION_DOORS = ("tortoise_link_entities", "sdk.link_entities")

#: The relation argument, matched anywhere inside a call span — order-independent.
_LINK_RELATION_ARG = re.compile(r"relation\s*=\s*[\"']extractedFrom[\"']")

#: A POSITIONAL relation — the first argument, with no `relation=` in the call at all.
#: ⛔ BOTH doors take it, not just the SDK arm (`#15872` review, P2): the served corpus
#: writes the MCP door positionally itself (`research-domain/SKILL.md:77`,
#: `tortoise_link_entities("IMPL", src, target_ids=[...])`), and `tortoise_link_entities`
#: declares `relation` as its FIRST parameter (`tortoise/mcp_server.py:7952`), so
#: `tortoise_link_entities("extractedFrom", <source>, <claim>)` is the same defect in
#: the positional style this corpus already uses. An optional space before the paren is
#: tolerated because this is prose, not a parsed call.
_LINK_RELATION_POSITIONAL = re.compile(
    r"(?:\bsdk\.link_entities|\btortoise_link_entities)\s*\(\s*[\"']extractedFrom[\"']")


def _link_call_spans(text: str) -> list[tuple[int, int]]:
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
    for door in _LINK_RELATION_DOORS:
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


def test_15852_no_served_skill_teaches_extractedFrom_as_a_link_relation():
    """#15852 — `extractedFrom` is a props field, NEVER a link relation.

    `tortoise_link_entities(relation="extractedFrom", ...)` is REFUSED by the
    server (`Unknown predicate: extractedFrom`), so any served skill that shows
    it as the way to attach provenance hands the agent an unexecutable call.

    The negative occurrences are the CORRECT guidance and must stay: three
    mirrors and this repo's onboarding document the refusal explicitly (`… is
    REFUSED`), and deleting those would re-open the defect for the next reader.
    So the rule is per CALL SITE — the call may appear only where the word
    REFUSED sits on a line the call SPANS, because these skills wrap a call
    across lines and a per-physical-line test is blind to the wrapped form (the
    `#15852` review's second P1: a two-line teaching call passed).

    ⛔ `⛔` IS NOT A REFUSAL MARKER, and accepting it here was a false PASS (the
    `#15852` review's P1): the glyph is this corpus's generic EMPHASIS, used on
    positive instructions in the very files this test grades (`tortoise-decide`:
    "⛔ **Read this skill in full before running a decision comparison.**"), so an
    emphatic line TEACHING the refused relation was exempt — the defect admitted
    by the one guard written to reject it. Measured: appending
    "⛔ To attach provenance to a Point, call
    `tortoise_link_entities(relation=\"extractedFrom\", …)` after the create" to the
    decide mirror passed this arm and fails it once the marker is the word
    alone. Every LIVE occurrence of the call already carries REFUSED, so the
    tightening costs nothing the corpus needs.

    SCOPE, stated rather than implied: the argument NAME `relation` is matched
    ANYWHERE inside the call — any argument order, either quote style, on any line
    the call spans — over BOTH doors, in BOTH the keyword and the POSITIONAL
    spelling: `tortoise_link_entities("extractedFrom", <source>, <claim>)` as well as
    `sdk.link_entities("extractedFrom", …)`, because `relation` is the first parameter
    of both and this corpus already writes the MCP door positionally. An unterminated
    call is clamped at its own Markdown paragraph, never to end-of-file, so its span
    cannot swallow a later `REFUSED`. A relation smuggled through
    `**{"relation": ...}` or through a variable is NOT matched — that is a different
    class (a programmatic construction, where the server's `Unknown predicate`
    refusal is the guard), and saying so here stops this arm being read as a promise
    it does not make.
    """
    offenders: dict[str, list[str]] = {}
    for name in _served_skill_dirs():
        path = os.path.join(SERVED, name, "SKILL.md")
        text = _read(path)
        lines = text.splitlines()
        # ⛔ NOT a per-line loop: `splitlines()` would make the span walk dead code and
        # admit the wrapped call, which is the form this corpus actually uses (the
        # siblings above wrap their arguments).
        hits = [s for s in _link_call_spans(text)
                if _LINK_RELATION_ARG.search(text[s[0]:s[1]])]
        hits += [m.span() for m in _LINK_RELATION_POSITIONAL.finditer(text)]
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
        hits = [s for s in _link_call_spans(text)
                if _LINK_RELATION_ARG.search(text[s[0]:s[1]])]
        hits += [m.span() for m in _LINK_RELATION_POSITIONAL.finditer(text)]
        return bool(hits)

    for spelling in (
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
    assert all("REFUSED" not in truncated[s:e] for s, e in _link_call_spans(truncated)), (
        "an unterminated call's span reached a later REFUSED and swallowed it")


# `tortoise/onboarding/SKILL.md` is authored HERE (not an upstream mirror) and
# `tests/test_onboarding_variants.py` already pins its served mirror byte-identical
# (`assert_copies_parity(LIVE_SKILL, MIRROR_SKILL)`), so this module does not
# duplicate that check — it only grades the INSTRUCTIONS themselves.


def test_1652_tortoise_decide_names_the_research_domain_loop():
    """Indicator 2 — tortoise-decide explicitly names the graph UC2 weak-spot
    loop that `research-domain` implements, and names the skill."""
    decide = _read(DECIDE)
    assert "research-domain" in decide, (
        "tortoise-decide must reference the research-domain skill")
    assert 'mode="gaps"' in decide, (
        "tortoise-decide must name the UC2 gaps query that drives the loop")
    assert "load / (1 + support)" in decide, (
        "tortoise-decide must state the UC2 load/support score it steers on")
    assert "under-supported" in decide, (
        "tortoise-decide must describe what UC2 returns")

    # …and the skill it names exists, so the reference is not a dangling one.
    research = _read(os.path.join(SERVED, "research-domain", "SKILL.md"))
    assert 'mode="gaps"' in research and (
        "tortoise_check_confidence(recall=True" in research
    ), (
        "research-domain must itself document the UC2 gaps recall — through the "
        "live container name, since #11609 P2 retired `tortoise_recall`")


def test_1652_installer_core_set_unchanged_and_new_skills_are_documented():
    """Indicator 3 — the two skills are NOT promoted into the installer's core
    set (#4365 pins it at three), and the optional set is documented instead."""
    assert _installer_skills() == list(SHIPPED_CORE), (
        "#1652 keeps the installer's shipped set at three; a promotion is a "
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
_ONBOARDING_SKILL = os.path.join(SERVED, "tortoise-onboarding", "SKILL.md")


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
    assert f"`tortoise/onboarding/SKILL.md` §{decide_n}" in mcp, (
        "mcp_server.py cites the decide protocol's home by a stale section "
        "number — renumber it with the section (#3513)")
    assert f"tortoise/onboarding/SKILL.md §{contract_n}" in api, (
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
