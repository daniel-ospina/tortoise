"""#1999 (W3) shared seed-core unit tests — lane-agnostic.

The seed core (tortoise/onboarding/seed.py) must be importable WITHOUT
hosted_api (mirror of the state.py hygiene rule — the same module is the
reusable half of surface 15 that W12's self-hosted path consumes), own the
ontology vocabulary + normalization + collision semantics, and perform the
two-Subject seed against a duck-typed SDK surface (create_subject_anchor /
create_edge / query) so every lane (hosted REST, MCP, self-hosted) shares
identical ontology behavior.

These tests run in BOTH lanes (no graph required — in-memory fake SDK).
"""
from __future__ import annotations

import pytest

from tortoise.onboarding.seed import (
    ORG_ANCHOR_KIND,
    PERSON_ANCHOR_KIND,
    SubjectCollision,
    derive_display_name_from_email,
    find_subject_by_name,
    is_own_subject,
    normalize_person_kind,
    seed_onboarding_anchors,
)

# ── in-memory fake SDK (MERGE-by-name semantics mirror) ───────

class _FakeResult:
    def __init__(self, rows):
        self.result_set = rows


class _FakeSDK:
    """Duck-typed SDK: subjects store + edges list, MERGE-on-name ON MATCH
    kind/refs write (projection semantics), deterministic name-derived id."""

    def __init__(self):
        self.subjects: dict[str, dict] = {}
        self.edges: list[tuple] = []

    def query(self, cypher, **params):
        # #12120: `find_subject_by_name` asks the FOLDED UNION, so the spelling
        # arrives as `n0`/`n1`… (and alias arms as `an0`…) beside any `name`.
        # Answer over the same key space the real writer merges on — raw name,
        # `canonical_name`, `aliases`, and the folded spelling — or the fake
        # would report "free" where the graph is held.
        import re

        from tortoise.entity_resolver import normalize_entity_name

        merged = dict(params.get("params") or {})
        merged.update({k: v for k, v in params.items() if k != "params"})
        wanted = [v for k, v in merged.items()
                  if k == "name" or re.fullmatch(r"a?n\d+", k)]
        rows = []
        for stored in self.subjects.values():
            names = {stored.get("name"), stored.get("canonical_name")}
            names.update(stored.get("aliases") or [])
            names.discard(None)
            folded = {normalize_entity_name(n) for n in names}
            if any(w in names or normalize_entity_name(w) in folded
                   for w in wanted):
                rows.append([dict(stored)])
        return _FakeResult(rows)

    def _id_for(self, label, name):
        import hashlib
        digest = hashlib.sha256(f"{label}:{name}".encode()).hexdigest()[:26]
        return f"{label[:3].lower()}-{digest}"

    # ⛔ THE SEED SURFACE'S OWN DOOR NAMES, not the SDK's. `#13899`'s privatisation
    # sweep renamed this double's two doors to `_create_subject`/`_create_edge` because
    # it matched the ATTRIBUTE NAME, but this class stands in for the SEED SURFACE
    # (`_OrgSeedSurface` / `_SdkSeedSurface`), whose published API is
    # `create_subject_anchor`/`create_edge` — the private `_create_subject` spelling is
    # what the surface calls on the real SDK underneath, never what a surface exposes.
    # The door is NOT named `create_subject`: that is a RETIRED SDK name
    # (`tortoise/sdk_retired.py`) and the receiver-blind census cannot exempt a call
    # reached through a function parameter, so the collision was a red on a correct
    # call (#13971 review).
    # ⛔ `subjectKind=None` means ABSENT, never a fabricated `"other"`: both real
    # doors default to `None` and forward the argument absent (#9572), and a BLANK
    # kind is "not supplied" too (`kind_fallbacks.named_kind`). This double stands in
    # for the SURFACE, so it must not invent the value the surface never sent — a
    # fabricated default here CLOBBERS a stored kind through the ON MATCH arm below,
    # and it keeps a seed that STOPS passing `subjectKind` green in tests while
    # production forwards absent. The fold's ON CREATE `"other"` is the graph layer's
    # default, not a surface door's, and no seed path reads it
    # (`test_the_seed_double_does_not_fabricate_a_subject_kind`).
    def create_subject_anchor(self, name, subjectKind=None, **props):
        if subjectKind is not None:
            from tortoise.kind_fallbacks import named_kind
            subjectKind = named_kind(subjectKind)
        node = self.subjects.get(name)
        if node is None:
            node = {"id": self._id_for("Subject", name), "name": name,
                    "status": "live"}
            if subjectKind is not None:  # absent stays absent
                node["subjectKind"] = subjectKind
            node.update(props)
            self.subjects[name] = node
            return dict(node)
        # ON MATCH: canonical id wins; subjectKind=coalesce; props SET +=
        node["id"] = node.get("id") or self._id_for("Subject", name)
        if subjectKind is not None:
            node["subjectKind"] = subjectKind
        for k, v in props.items():
            node[k] = v
        return dict(node)

    def create_edge(self, relation, from_id, to_id):
        edge = (relation, from_id, to_id)
        created = edge not in self.edges
        if created:
            self.edges.append(edge)
        return {"edge": {"relation": relation, "from": from_id, "to": to_id},
                "created": created, "nudges": []}


def _make_sdk(subjects=None):
    sdk = _FakeSDK()
    for name, props in (subjects or {}).items():
        sdk.subjects[name] = props
    return sdk


# ── module hygiene ────────────────────────────────────────────

class TestModuleHygiene:
    def test_no_hosted_api_import(self):
        import ast
        import inspect
        import sys
        before = set(sys.modules)
        import tortoise.onboarding.seed as m
        newly = set(sys.modules) - before
        assert "tortoise.hosted_api" not in newly
        src = inspect.getsource(m)
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.ImportFrom) and node.module and \
                    "hosted_api" in node.module:
                raise AssertionError(
                    f"seed.py imports hosted_api via {node.module!r}")
            if isinstance(node, ast.Import):
                for a in node.names:
                    if "hosted_api" in a.name:
                        raise AssertionError(
                            f"seed.py imports hosted_api via {a.name!r}")

    def test_anchor_kinds_are_subject_subclasses(self):
        # ontology §4.2/§5: organization + naturalPerson are Subject core
        # subclasses — never Object/Statement kinds (B1 regression guard).
        assert ORG_ANCHOR_KIND == "organization"
        assert PERSON_ANCHOR_KIND == "naturalPerson"


# ── kind normalization ────────────────────────────────────────

class TestNormalizePersonKind:
    def test_legacy_person_normalized(self):
        assert normalize_person_kind("person") == "naturalPerson"

    def test_already_canonical_unchanged(self):
        assert normalize_person_kind("naturalPerson") == "naturalPerson"

    def test_other_kinds_unchanged(self):
        assert normalize_person_kind("organization") == "organization"
        assert normalize_person_kind("team") == "team"
        assert normalize_person_kind("") == ""
        assert normalize_person_kind(None) is None


# ── email-prefix display-name derivation ─────────────────────

class TestDeriveDisplayName:
    def test_dotted_local_part_title_cased(self):
        assert derive_display_name_from_email(
            "alex.johnson@example.com") == "Alex Johnson"

    def test_separators(self):
        assert derive_display_name_from_email("alex_johnson@x.com") == "Alex Johnson"
        assert derive_display_name_from_email("alex-johnson@x.com") == "Alex Johnson"

    def test_plus_tag_dropped(self):
        # gmail-style +tag: subaddress of the base — the tag is NOT a name word
        assert derive_display_name_from_email("alex+work@x.com") == "Alex"

    def test_single_token(self):
        assert derive_display_name_from_email("john@x.com") == "John"

    def test_numeric_local_part_kept(self):
        assert derive_display_name_from_email("123@x.com") == "123"

    def test_no_at_sign_none(self):
        assert derive_display_name_from_email("not-an-email") is None

    def test_empty_and_missing(self):
        assert derive_display_name_from_email("") is None
        assert derive_display_name_from_email("@x.com") is None
        assert derive_display_name_from_email(None) is None


# ── identity / collision classification ──────────────────────

class TestIsOwnSubject:
    def test_org_match_by_org_id(self):
        assert is_own_subject({"org_id": "t1"}, org_id="t1") is True

    def test_org_mismatch(self):
        assert is_own_subject({"org_id": "t2"}, org_id="t1") is False

    def test_org_ref_absent_never_claimed(self):
        # no org_id prop on the existing subject → identity unprovable →
        # NOT ours (never claim a ref-less same-name node)
        assert is_own_subject({"name": "Acme"}, org_id="t1") is False

    def test_person_match_by_user_id(self):
        assert is_own_subject({"user_id": "u1"}, user_id="u1") is True

    def test_person_user_id_mismatch_wins_over_email(self):
        # different user_id → different identity even with same email
        assert is_own_subject({"user_id": "u2", "email": "a@x.com"},
                              user_id="u1", email="a@x.com") is False

    def test_person_email_match_when_existing_user_ref_absent(self):
        assert is_own_subject({"email": "a@x.com"},
                              email="a@x.com") is True

    def test_person_email_mismatch(self):
        assert is_own_subject({"email": "b@x.com"}, email="a@x.com") is False

    def test_person_no_refs_never_claimed(self):
        assert is_own_subject({"name": "Alex"}, user_id=None, email=None) is False

    def test_org_anchor_not_person(self):
        # org_id ref does not make a subject "ours" for the person anchor
        assert is_own_subject({"org_id": "t1"}, user_id="u1") is False


class TestFindSubjectByName:
    def test_found(self):
        sdk = _make_sdk({"Acme": {"id": "sub-1", "name": "Acme",
                                  "subjectKind": "organization"}})
        props = find_subject_by_name(sdk, "Acme")
        assert props["id"] == "sub-1"

    def test_not_found(self):
        assert find_subject_by_name(_make_sdk(), "Acme") is None


# ── two-Subject seed ──────────────────────────────────────────

class TestSeedOnboardingAnchors:
    def test_files_exactly_two_subjects_member_of(self):
        sdk = _make_sdk()
        rep = seed_onboarding_anchors(
            sdk, org_name="Acme Labs", person_name="Alex Johnson",
            org_id="team-1", user_id="user-1", person_email="alex.johnson@x.com")
        assert rep["org_created"] is True
        assert rep["person_created"] is True
        org = rep["org_subject"]
        person = rep["user_subject"]
        assert org["subjectKind"] == "organization"
        assert person["subjectKind"] == "naturalPerson"
        assert org["org_id"] == "team-1"
        assert person["user_id"] == "user-1"
        assert person["email"] == "alex.johnson@x.com"
        # exactly 2 Subject nodes; memberOf person → org
        assert set(sdk.subjects) == {"Acme Labs", "Alex Johnson"}
        assert ("memberOf", person["id"], org["id"]) in sdk.edges
        assert rep["member_of"]["created"] is True
        # never Object/Statement (no such nodes exist in the fake store)
        assert all(s["subjectKind"] in ("organization", "naturalPerson")
                   for s in sdk.subjects.values())

    def test_person_anchor_uses_correct_kind_not_other(self):
        sdk = _make_sdk()
        rep = seed_onboarding_anchors(
            sdk, org_name="Acme", person_name="Alex", org_id="t1")
        assert rep["user_subject"]["subjectKind"] == "naturalPerson"

    def test_replay_idempotent_reuses_canonical(self):
        sdk = _make_sdk()
        rep1 = seed_onboarding_anchors(
            sdk, org_name="Acme", person_name="Alex", org_id="t1",
            user_id="u1", person_email="alex@x.com")
        rep2 = seed_onboarding_anchors(
            sdk, org_name="Acme", person_name="Alex", org_id="t1",
            user_id="u1", person_email="alex@x.com")
        assert rep2["org_created"] is False
        assert rep2["person_created"] is False
        assert rep2["org_subject"]["id"] == rep1["org_subject"]["id"]
        assert rep2["user_subject"]["id"] == rep1["user_subject"]["id"]
        assert len(sdk.subjects) == 2
        assert len([e for e in sdk.edges if e[0] == "memberOf"]) == 1

    def test_same_name_distinct_org_collision_never_silent_merge(self):
        # existing org Subject for a DIFFERENT org_id — the seed must raise,
        # never attach our org_id ref to the distinct identity.
        sdk = _make_sdk({"Acme": {"id": "sub-other", "name": "Acme",
                                  "subjectKind": "organization",
                                  "org_id": "team-other"}})
        with pytest.raises(SubjectCollision) as ei:
            seed_onboarding_anchors(
                sdk, org_name="Acme", person_name="Alex", org_id="team-1")
        assert ei.value.existing_id == "sub-other"
        # the distinct subject is untouched (no ref merge)
        assert sdk.subjects["Acme"]["org_id"] == "team-other"
        assert "Alex" not in sdk.subjects

    def test_same_name_distinct_person_collision(self):
        sdk = _make_sdk({"Alex": {"id": "sub-alex2", "name": "Alex",
                                  "subjectKind": "naturalPerson",
                                  "user_id": "user-2"}})
        with pytest.raises(SubjectCollision):
            seed_onboarding_anchors(
                sdk, org_name="Acme", person_name="Alex", org_id="t1",
                user_id="user-1", person_email="alex@x.com")
        assert sdk.subjects["Alex"]["user_id"] == "user-2"

    def test_ref_less_same_name_person_collision(self):
        # same-name person with NO refs → identity unprovable → collision
        # (never silently claim a legacy node)
        sdk = _make_sdk({"Alex": {"id": "sub-legacy", "name": "Alex",
                                  "subjectKind": "naturalPerson"}})
        with pytest.raises(SubjectCollision):
            seed_onboarding_anchors(
                sdk, org_name="Acme", person_name="Alex", org_id="t1",
                user_id="user-1", person_email="alex@x.com")

    def test_legacy_person_normalized_on_match(self):
        # existing 'person'-kind subject with OUR email + no user ref →
        # reused AND normalized to naturalPerson (DM-3: normalize, don't
        # validate-block)
        sdk = _make_sdk({"Alex": {"id": "sub-alex", "name": "Alex",
                                  "subjectKind": "person",
                                  "email": "alex@x.com"}})
        rep = seed_onboarding_anchors(
            sdk, org_name="Acme", person_name="Alex", org_id="t1",
            person_email="alex@x.com")
        assert rep["user_subject"]["id"] == "sub-alex"
        assert rep["user_subject"]["subjectKind"] == "naturalPerson"
        assert rep["person_kind_normalized"] is True
        assert sdk.subjects["Alex"]["subjectKind"] == "naturalPerson"

    def test_person_name_required_when_included(self):
        with pytest.raises(ValueError):
            seed_onboarding_anchors(
                _make_sdk(), org_name="Acme", person_name="   ",
                org_id="t1")

    def test_org_name_required(self):
        with pytest.raises(ValueError):
            seed_onboarding_anchors(
                _make_sdk(), org_name="", person_name="Alex", org_id="t1")


# ── the surface contract the seed depends on (#13971 review) ──────────


def test_every_door_the_seed_calls_is_published_by_both_real_surfaces():
    """⛔ THE `#13899` REGRESSION WAS A RENAMED DOOR, AND ONLY A DOUBLE CAUGHT IT.

    `seed_onboarding_anchors` is handed a duck-typed SURFACE, not the SDK
    (`hosted_api._OrgSeedSurface` for the org-hosted lane, `onboarding.selfhost._SdkSeedSurface`
    for the self-hosted one). Both publish `query` / `create_subject_anchor` / `create_edge` and
    delegate to the SDK's PRIVATE `_create_subject` / `_create_edge` underneath — so a seed
    that calls the private spelling raises `AttributeError` on every run, while a test whose
    double was renamed in lockstep stays green. That is exactly how it shipped.

    This pins the CONTRACT instead of the wording: every `surface.<name>` the module calls
    must exist on BOTH real surfaces. Renaming a door on either side reds here.
    """
    import inspect
    import re

    from tortoise import hosted_api
    from tortoise.onboarding import seed as seed_module
    from tortoise.onboarding import selfhost

    used = set(re.findall(r"\bsurface\.(\w+)",
                          inspect.getsource(seed_module)))
    assert {"create_subject_anchor", "create_edge"} <= used, (
        f"the seed no longer calls the doors this pin exists for: {sorted(used)}")
    # ⛔ THE READ DOOR IS CALLED THROUGH A HELPER, so the `surface.<name>` scan cannot see it:
    # `find_subject_by_name(surface, …)` → `_run(handle, …)` → `handle.query(…)`, and the
    # module's own header lists `query` as part of the required handle surface. Name it here
    # rather than trusting the scan, or dropping `query` from a surface reds nothing.
    required = used | {"query"}

    for surface_cls in (hosted_api._OrgSeedSurface, selfhost._SdkSeedSurface):
        missing = sorted(name for name in required if not hasattr(surface_cls, name))
        assert not missing, (
            f"{surface_cls.__name__} does not publish {missing}. The seed's handle surface "
            "requires them — the write doors directly (`surface.create_subject_anchor(...)`) and "
            "`query` through `_run(handle, ...)` from `find_subject_by_name(surface, ...)` — "
            "so a seed on this lane raises AttributeError, and a double renamed in lockstep "
            "keeps the suite green. Do not narrow this set: `query` is the door whose "
            "indirection is why the scan alone was not enough.")


def test_the_org_seed_surface_delegates_the_seed_doors_to_the_sdk():
    """The org-hosted surface is the one no end-to-end pin reaches; bind it here.

    It must forward `create_subject_anchor` to the SDK's own door with the caller's props intact
    (and no fabricated kind — `#9572`), so the seed's write path is the SDK's write path.

    `create_edge` is checked on BOTH real surfaces, because that door takes no qualifier parameter:
    the seed only ever passes `memberOf` today, but the door accepts ANY predicate, and a bare
    `access` must be refused there too (`pack_registry.bare_edge_refusal` — #15737 review P2-2). A
    surface that forwards it into the private mint is a generic door outside "every generic door".
    The refusal rides THIS test's single `surface.create_edge` call site on purpose: the
    `sdk_privatise` count is a ratchet over untyped `.create_edge(` receivers, so a second call site
    would red CI for coverage the loop already gives.
    """
    from tortoise import hosted_api
    from tortoise.onboarding import selfhost

    for surface_cls in (hosted_api._OrgSeedSurface, selfhost._SdkSeedSurface):
        class _Sdk:
            def __init__(self):
                self.seen: list[tuple] = []

            def _get_proj(self):
                return None  # this test drives the write doors, not the read

            def _create_subject(self, name, **props):
                self.seen.append(("subject", name, dict(props)))
                return {"id": f"sub-{name}", **props}

            def _create_edge(self, relation, from_id, to_id):
                self.seen.append(("edge", relation, from_id, to_id))
                return {"relation": relation}

        sdk = _Sdk()
        surface = surface_cls(sdk)
        created = surface.create_subject_anchor("Acme", subjectKind="organization",
                                                entityType="Organization")
        assert created["id"] == "sub-Acme"
        assert sdk.seen[-1][0] == "subject"
        assert sdk.seen[-1][2]["subjectKind"] == "organization"
        assert sdk.seen[-1][2]["entityType"] == "Organization", (
            "the surface dropped a caller prop on its way to the SDK door")

        for relation, refusal in (("WORKS_AT", None), ("access", "QUALIFIER")):
            try:
                surface.create_edge(relation, "sub-Acme", "sub-Alex")
            except ValueError as exc:
                assert refusal is not None, (surface_cls.__name__, relation, exc)
                assert refusal in str(exc), exc
                assert sdk.seen[-1] != ("edge", relation, "sub-Acme", "sub-Alex"), (
                    f"{surface_cls.__name__} reached the private mint with a bare "
                    f"`access` before refusing it: {sdk.seen[-1]}")
            else:
                assert refusal is None, (
                    f"{surface_cls.__name__} wrote {relation!r} bare — "
                    "`pack_registry.bare_edge_refusal` says it must refuse")
                assert sdk.seen[-1] == ("edge", relation, "sub-Acme", "sub-Alex")
        # and it never advertises the SDK's private spelling, which is what the seed must not call
        assert not hasattr(surface_cls, "_create_subject")


def test_the_seed_double_does_not_fabricate_a_subject_kind():
    """`#9572`: the doors take `subjectKind=None` — absent, NEVER a fabricated `"other"`.

    The double stands in for the seed SURFACE, so it must publish the surface's own contract
    (both real doors take `subjectKind=None` and forward the argument absent). A double that
    invents a kind diverges in the one direction that hurts: a seed which STOPS passing
    `subjectKind` stays green here while production forwards absent, its ON MATCH arm clobbers
    the stored kind with the invented value, and re-seeding a user erases the user-authored kind
    (`#9572`). The real doors' own `test_org_seed_surface_does_not_fabricate_a_kind` /
    `test_selfhost_seed_surface_does_not_fabricate_a_kind` pins exist for the same reason; this
    one keeps the DOUBLE from drifting back.
    """
    import inspect

    from tortoise import hosted_api
    from tortoise.onboarding import selfhost

    for door in (_FakeSDK.create_subject_anchor,
                 hosted_api._OrgSeedSurface.create_subject_anchor,
                 selfhost._SdkSeedSurface.create_subject_anchor):
        default = inspect.signature(door).parameters["subjectKind"].default
        assert default is None, (
            f"{door.__qualname__} fabricates subjectKind={default!r}. Both real doors and this "
            "double must default to None (absent, #9572) — a fabricated default is forwarded as "
            "if the caller had sent it, and the ON MATCH coalesce then clobbers a stored kind.")

    sdk = _FakeSDK()
    # a bare create forwards absence: no invented kind on the node
    assert sdk.create_subject_anchor("Acme").get("subjectKind") is None
    # a BLANK kind is "not supplied" too — `kind_fallbacks.named_kind`, exactly as the doors rule
    assert sdk.create_subject_anchor("Acme", subjectKind="   ").get("subjectKind") is None
    # an explicitly supplied kind still lands
    assert (sdk.create_subject_anchor("Acme", subjectKind="organization")["subjectKind"]
            == "organization")
    # and a bare RE-create must not clobber it (the #9572 clobber, at the double)
    sdk.create_subject_anchor("Acme")
    assert sdk.subjects["Acme"]["subjectKind"] == "organization", (
        "a bare re-create clobbered the stored kind — the double fabricated one")


def test_the_seed_header_documents_only_doors_that_actually_exist():
    """The module header is the ONLY statement of the duck-typed handle contract.

    `#13899` shipped because a door was renamed on the surfaces and the code was updated in
    lockstep — but the header still declared the old spelling. A lane that implements this
    header (the header names the lanes it serves) then defines a door the seed never calls,
    and the seed raises `AttributeError` on every run of both lanes, while a double renamed
    in lockstep keeps the suite green. So pin the HEADER, not just the call sites: parse the
    door bullets it documents and require each one to be published by both real surfaces.

    ⛔ Only the bullet lines are parsed, deliberately: prose elsewhere in this module names the
    RETIRED spelling (`create_subject`) to explain why it must not be used, and a substring
    scan would read that warning as a violation.
    """
    import re

    from tortoise import hosted_api
    from tortoise.onboarding import seed as seed_module
    from tortoise.onboarding import selfhost

    documented = set(re.findall(r"^- ``(\w+)\(", seed_module.__doc__ or "", re.MULTILINE))
    assert {"create_subject_anchor", "create_edge", "query"} <= documented, (
        f"the header's door list no longer declares the contract: {sorted(documented)}")

    for surface_cls in (hosted_api._OrgSeedSurface, selfhost._SdkSeedSurface):
        missing = sorted(name for name in documented if not hasattr(surface_cls, name))
        assert not missing, (
            f"{surface_cls.__name__} does not publish {missing}, which the header of "
            "tortoise/onboarding/seed.py declares as the REQUIRED handle surface — a lane "
            "implementing that header raises AttributeError on every run (#13899), and the "
            "call-site scan in `test_every_door_the_seed_calls_is_published_by_both_real_"
            "surfaces` cannot see a stale header.")
