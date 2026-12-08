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
# by #5439; the other four are the #1652 follow-up filing (agent-infra is the
# canonical source for these three skills, so the fix lands there first).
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
        # `tortoise_fts_query`, which resolve nowhere and are BROKEN (their rows below say
        # so, and each names the destination it needs).
        # Re-cutting those three mirrors from upstream SHRINKS this map; the ratchet must
        # never grow for any other reason.
        "tortoise_audit",           # #4282 → tortoise_graph_overview(section="audit")
        # #11609 Phase 2 retired these three into containers; the mirror still
        # names them and they still RESOLVE through the #3883 warning shim, which
        # names the container — the same documented state as the row above, entered
        # here because the retirement is what made them non-advertised.
        "tortoise_belief_timeline",      # → tortoise_check_confidence(topic=...)
        "tortoise_get_confidence",       # → tortoise_check_confidence(claim_id=...)
        "tortoise_review_connections",   # → tortoise_review_link_candidates(kind="connections")
    },
    "how-to-use-tortoise": {
        # #11609's CREATE-ARMS wave retired `tortoise_create_point` into
        # `tortoise_create_entity(type="point", ...)`. These three mirrors are the
        # upstream-pinned ones (`config/served-skills-upstream.yml`), so the name is
        # RATCHETED here rather than re-pointed: editing them here is exactly what
        # `served_skills_parity.py --check-upstream` exists to catch and what the next
        # `--sync` would revert. `research-domain` and `tortoise-onboarding` ARE authored
        # here and were re-pointed in the same change.
        "tortoise_create_point",    # → tortoise_create_entity(type="point", ...)
        "tortoise_fts_query",      # an SDK method name, never a tool
        # #4282 → tortoise_graph_overview(section="structure") — see the note above.
        "tortoise_summarize_structure",
        "tortoise_list_pointkinds",  # retired #3883 → tortoise_graph_overview
        "tortoise_list_sources",     # retired #3883 → tortoise_graph_overview
        "tortoise_status",           # retired #3883 → tortoise_graph_overview
        # #4282 Phase 2 (#11609): the write/mutate doors below were ABSORBED into
        # containers, so this mirror's references became stale in one step. The
        # entry grows for exactly the reason the note above allows — the text is
        # NOT owned here: `how-to-use-tortoise` is one of the three sha-pinned
        # mirrors in `config/served-skills-upstream.yml`, so re-pointing it here
        # would break `tools/served_skills_parity.py --check-upstream` and the
        # next `--sync` would overwrite the fix. Every name still resolves
        # through the #3883 warning shim and each warning names the container;
        # re-cutting the mirror upstream SHRINKS this entry back out.
        "tortoise_annotate_operator",   # → tortoise_adjust_relationship(id, bias=…, precision=…, consistency=…, directness=…)
        "tortoise_invalidate",          # → tortoise_supersede_knowledge(id, corrected_by_id, transfer_edges=False)
        "tortoise_mitigate_operator",   # → tortoise_adjust_relationship(id, reason=…, strength=…, credibility=…)
        "tortoise_set_point_baseline",  # → tortoise_refresh_confidence(scope="baseline", point_id=…)
        "tortoise_supersede",           # → tortoise_supersede_knowledge(old_id, new_id, …)
        "tortoise_update_point",        # → tortoise_update_knowledge(id, props=…)
        # #11609 P2 strengthened the confidence container: `compute_confidence` is its
        # `recompute=True` arm now. Upstream-authored mirror, still resolves via the
        # #3883 shim (see the note at the top of the map).
        "tortoise_compute_confidence",  # → tortoise_check_confidence(recompute=True, ...)
        # #11609 lane P7 retired the operator door FORWARD into `tortoise_link_entities`
        # (row 19) by REGISTERING it — the mirror's invocation map still shows
        # `tortoise_create_operator(...)`. RATCHETED for the reason stated at the top of
        # this map: `how-to-use-tortoise` is sha-pinned in `config/served-skills-upstream.yml`,
        # so an edit here drifts the mirror (`--check-local` -> DRIFT) and the next `--sync`
        # reverts it. The name still resolves through the #3883 shim, whose warning names
        # `tortoise_link_entities(target_ids=...)`; re-cutting the mirror upstream shrinks
        # this row out. `research-domain` and `tortoise-onboarding` ARE authored here and
        # were re-pointed in this same change.
        "tortoise_create_operator",     # → tortoise_link_entities(relation, from_id, target_ids=...)
        # `#11609`'s delete arm: the mirror's invocation map still prints a bare
        # `tortoise_delete_point` row, which retired FORWARD into `tortoise_delete`
        # (`docs/product/canonical-mcp-tools.md:423` — a preview, then the confirmation
        # token). RATCHETED, not re-pointed, for the reason stated at the top of this
        # map: `how-to-use-tortoise` is sha-pinned in
        # `config/served-skills-upstream.yml`, so an edit here DRIFTS the mirror
        # (`tools/served_skills_parity.py --check-local` -> DRIFT) and the next
        # `--sync` reverts it, and it also stales the shipped `.skill` archive. The
        # name still resolves through the #3883 warning shim, whose warning names
        # `tortoise_delete`; re-cutting the mirror upstream SHRINKS this row out —
        # tracked in #13764 (which carries the three steps and names this row as
        # the expiry), rather than fixed in a red-clearing change.
        "tortoise_delete_point",  # → tortoise_delete(dry_run=True) then tortoise_delete(confirmation=...)
        # #11609 lane P11 (the nine envelope doors) retired these THREE forward. The
        # mirror's invocation map and prose still name them, and the map is sha-pinned,
        # so they are RATCHETED for the reason stated above: an edit here DRIFTS the
        # mirror and the next `--sync` reverts it. Each name still resolves through the
        # #3883 warning shim, whose warning names the container; re-cutting the mirror
        # upstream SHRINKS these rows out (`analyse-for-contradictions`, `research-domain`
        # and `tortoise-onboarding` ARE authored here and were re-pointed in this change).
        "tortoise_search",              # → tortoise_search_knowledge(query=...)
        "tortoise_check_structure",     # → tortoise_graph_overview(section="structure_check")
        # #15578: upstream removed `tortoise_suggest_entry_points` from the mirror's
        # tool table (it is `tortoise_search_knowledge(mode="entry_points")` now), so
        # the entry-points row is GONE from this map — the ratchet shrinks, as its own
        # header requires. Do not re-add it without a re-cut that puts the name back.
        # ⛔ #11609 lane P12 ARCHIVED `tortoise_query` — and an archive is NOT a forward
        # retirement: the name resolves NOWHERE (no `RETIRED_USE_INSTEAD` pointer, no #3883
        # shim), so the mirror's FOUR uses of it (SKILL.md:338, 348, 379, 690) are BROKEN
        # rather than redirected — unlike the redirect rows in this map (the `tortoise_ingest`
        # row below is the SECOND archive of this shape — also shim-less, so also BROKEN).
        # RATCHETED anyway, and
        # for the reason the map exists: `how-to-use-tortoise` is sha-pinned in
        # `config/served-skills-upstream.yml`, so re-pointing it HERE drifts the mirror
        # (`tools/served_skills_parity.py --check-local` -> DRIFT) and the next `--sync`
        # reverts the fix. The destinations its broken lines need are the archived door's
        # own retired pointers' (`tortoise_search_knowledge(mode="full_text"|"tag")`);
        # re-cutting the mirror upstream shrinks this row out. ⚠️ THE PROSE IS THE LIVE HALF
        # (a reader is told to call a name `tools/list` does not carry); the FRONTMATTER half
        # is its sibling's — this skill's own `allowed-tools:` grants no MCP name at all,
        # while `tortoise-file-finding`'s grants `mcp__tortoise__tortoise_query` — tracked
        # upstream in `daniel-ospina/tortoise-skills-and-integrations#10` (this skill) and
        # `#9` (the sibling), measured 2026-12-02.
        "tortoise_query",              # → tortoise_search_knowledge(mode="full_text", kind=...)
        # #15164 (issue #14919) ARCHIVED `tortoise_ingest` — the last off-target MCP door,
        # replaced by the REST ingest route — and the mirror's "Ingest Workflow" block
        # still opens with "`tortoise_ingest` / `sdk.ingest` takes ONE heterogeneous
        # bundle…", at line 581 of BOTH copies: the in-repo mirror
        # `website/apps/dashboard/public/skills/how-to-use-tortoise/SKILL.md` and its
        # upstream source `skills/how-to-use-tortoise/SKILL.md` in the authoring repo
        # (`upstream_path` in `config/served-skills-upstream.yml`, repo-relative to
        # `daniel-ospina/tortoise-skills-and-integrations`; the repo-root `skills` entry is
        # a TRACKED symlink — mode 120000 — to a machine path under `agent-infra/`, so
        # resolving the upstream spelling there names a DIFFERENT repo's copy of the same
        # skill name, never this pin's file, whether or not it happens to resolve).
        # BOTH names are dead, aged 14 days apart: `sdk.ingest` went on 2026-11-20 with
        # `127294cc` (#12901, the 105 → 39 SDK retirement) and `tortoise_ingest` on
        # 2026-12-04 with `6524b41a` (#15164, issue #14919, the archive of the last
        # off-target MCP door). One section carries both because upstream authored it
        # before either retirement and has not re-cut it since — NOT because of where the
        # pin lands: `36a06bc` (2026-12-04T01:22Z) is upstream's `main` HEAD as measured
        # 2026-12-04, so a pin taken now would take the identical bytes and still name both.
        # Measured at this head: `tortoise_ingest` is in NEITHER
        # `TOOL_REGISTRY` (27 live) NOR `RETIRED_TOOL_REGISTRY`, so — like the
        # `tortoise_query` rows above — the reference is BROKEN rather than redirected
        # (no `RETIRED_USE_INSTEAD` pointer, no #3883 shim), and `sdk.ingest` is not a
        # public `TortoiseSDK` member (`grep -nE '^\s*def ingest' tortoise/sdk.py` → none).
        # RATCHETED rather than re-pointed for the reason
        # stated at the top of this map: the file is a sha-pinned MIRROR
        # (`config/served-skills-upstream.yml`), so an edit here DRIFTS it
        # (`tools/served_skills_parity.py --check-local` → DRIFT) and the next `--sync`
        # reverts the fix. The destinations its two dead names need are
        # `POST /v1/graphs/{graph_id}/ingest` (`tortoise/hosted_api.py:35453`, the door's
        # named destination) and `sdk.write_knowledge_batch(bundle, granularity=...)`
        # (`tortoise/sdk.py:36210`); re-cutting the mirror upstream SHRINKS this row out.
        # Tracked upstream in `daniel-ospina/tortoise-skills-and-integrations#12`,
        # measured 2026-12-04 — the sibling of the `#10` block, a different section.
        # The tortoise-side root is #15268 (the post-merge review of #15164), which
        # already carries this class for `mcp_server.py` and the vacuous
        # `test_wait_bound_write_ack` cases; the served mirror is the third site.
        "tortoise_ingest",             # → POST /v1/graphs/{graph_id}/ingest · sdk.write_knowledge_batch
    },
    "research-domain": {
        # #4282 → tortoise_graph_overview(section=...) — see the note above.
        "tortoise_audit",
        # ⛔ `tortoise_overview` LEFT this map with #11609 lane P11: the G4 sentence that
        # named it (`tortoise_overview(section="structure_check")`) was re-pointed to
        # `tortoise_graph_overview(section="structure_check")`, so the name is gone from
        # the file and the ratchet shrinks by one. `tortoise_audit` stays — no section
        # spelling for it is part of this change.
        # #11609 Phase 2 → tortoise_review_link_candidates(kind="connections"); the
        # mirror is upstream-authored (see the note above), and the retired name
        # still resolves through the #3883 warning shim.
        "tortoise_review_connections",
        # #11609 P2 → tortoise_check_confidence(recall=True, mode="gaps", query=...).
        # ⛔ NOT ratcheted: `research-domain` is authored IN THIS REPO (see the ownership
        # note above — the MIT repo has no such skill), so its four `tortoise_recall`
        # references were re-pointed in this batch, exactly as `tortoise-onboarding`'s
        # were. A ratchet row here could never shrink.
    },
    # `tortoise-decide` is one of the three sha-pinned mirrors
    # (`config/served-skills-upstream.yml`), so its references are NOT re-pointed here:
    # those retirements are upstream's to fix. Both remaining #11609 P2 names still
    # resolve through the #3883 shim, whose warning names the arm.
    #
    # ⛔ #15147 S5 SHRANK this row by one, and the ratchet is behaving as designed
    # ("the map shrinks by default"): the skill was re-cut from upstream
    # (`tortoise-skills-and-integrations@f81bd97`) to stop teaching
    # `option`/`criterion`/`evidence` as Point kinds — options are entities and
    # criteria/findings are `statement` Points — and the rewritten text no longer
    # names an operator verb at all, so `tortoise_create_operator` left the file,
    # and `tortoise_create_point` went with it when the create steps were
    # re-pointed at the advertised container. That is a CONSEQUENCE of the
    # rewrite, not a #8080 fix — and naming a retired verb in NEW text would be
    # ADDING a stale row, which this ratchet forbids. The surviving retired
    # names below (`compute_confidence`, `recall`, `check_structure`) were
    # deliberately LEFT STALE: re-pointing them is #8080's scope, and this lane
    # must not fork the mirror. (`calibrate_summary` is gone from this row for a
    # different reason — see its note inside.)
    "tortoise-decide": {
        "tortoise_compute_confidence",  # → tortoise_check_confidence(recompute=True, ...)
        "tortoise_recall",              # → tortoise_check_confidence(recall=True, ...)
        # #15147 S5 SHRANK this set by one more: the credibility paragraph no
        # longer says the starting belief is "visible in `tortoise_calibrate_summary`"
        # (that sentence was describing a provision a `statement` does not get —
        # the fail-closed correction is upstream, commit 36a06bc), so the name
        # left the TEXT and the row leaves the map with it. Removing a name from
        # the text is not a #8080 fix and claims nothing about the alias.
        "tortoise_check_structure",     # → tortoise_graph_overview(section="structure_check")
    },
    "tortoise-file-finding": {
        # → tortoise_create_entity(type="point", ...); see the note above.
        "tortoise_create_point",
        "tortoise_list_sources",
        # #11609 lane P12 ARCHIVED `tortoise_query`, so the reference here is BROKEN, not
        # redirected (an archive resolves nowhere). Sha-pinned mirror, so RATCHETED for the
        # reason stated at the top of this map; the destination is
        # `tortoise_search_knowledge(mode="full_text", kind="statement")`. This one is in
        # the skill's `allowed-tools:` frontmatter as well as its prose, which is the
        # worse half of the row — see the note on the mirror above.
        "tortoise_query",
    },
    # #4282: `tortoise/onboarding/SKILL.md` is the ONE served skill authored in THIS repo
    # (not the external mirror), so its `check_structure`/`overview` references were
    # re-pointed at the container in the same change. This entry is unchanged by that
    # re-pointing — `tortoise_health` predates this batch and still resolves via the shim.
    # #11609 P2 re-pointed its `tortoise_compute_confidence` references the same way (to
    # `tortoise_check_confidence(recompute=True)`), so that name does NOT appear here.
    "tortoise-onboarding": {"tortoise_health"},
}

# A `tortoise_` token followed by at least one name character. The bare
# `tortoise_*` wildcard used in prose does not match (the `*` is not a name
# character), which is what keeps the sweep from flagging the wildcard itself.
_TOOL_TOKEN = re.compile(r"\btortoise_[a-z_]+")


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
        "the fix (see the `tortoise_query` rows for #9/#10).")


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
