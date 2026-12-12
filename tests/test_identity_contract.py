"""#7955 — Interface E: the canonical id contract + the stable-name replay keys.

Pins the two halves of interface E so a regression fails CI rather than a
rebuild (``docs/epics/2026-10-10-7879-postgres-record/02-identity-and-placement.md``
§1):

* the canonical id FORMAT (``ulid()``, the accepted Crockford form, the
  ``label[:3]-<sha256[:26]>`` entity handle) and its determinism;
* the replay keys (``stub_key`` + ``STRUCTURAL_REL_LABELS``). Two families, and
  the split is the decision: the NAME-KEYED rels (Subject/Object/Event/Point)
  resolve their sibling by ``name`` and **never** ``target.id``; the
  SOURCE-KEYED rels (``aboutDocument``/``extractedFrom``) are ID-ADDRESSED since
  ``#15735`` — a ``:Source``'s identity is its immutable canonical ``id``, so the
  descriptor carries that, with the ``url`` LOOKUP property as the fallback for
  a descriptor written before the slice. Neither family keys on a
  ``coalesce(title, name)`` spelling (retired by ``#2489``), and neither may
  carry a non-identity value.

These are pure functions — no graph connection is needed, so the pin runs in
the embedded carve-out lane too. The pgTAP + integration halves of surface S6
belong to ``#7968`` (the Postgres schema) once it exists; this file pins the
unit/format half that every downstream unit is written against.
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tortoise.ids import ulid
from tortoise.projection.edges import (
    DERIVABLE_STRUCTURAL_RELS,
    STRUCTURAL_REL_LABELS,
    stub_key,
)
from tortoise.sdk import (
    _CANONICAL_ENTITY_ID_RE,
    _ENTITY_ID_RE,
    _ULID_RE,
    _is_canonical_entity_id,
    _is_entity_id,
    _is_ulid,
)

CANONICAL_ID_RE = re.compile(r"^[0-9a-f]+-[0-9a-f]{12}$")
ENTITY_HANDLE_RE = re.compile(r"^[a-z]{2,3}-[0-9a-f]{26}$")


# ── the canonical mint format ───────────────────────────────────────────────

def test_ulid_shape_and_sortability():
    a = ulid()
    assert CANONICAL_ID_RE.match(a), a
    assert _ULID_RE.match(a)
    assert _is_ulid(a)
    # time-sortable: the hex millisecond timestamp prefix is non-decreasing.
    b = ulid()
    assert int(a.split("-")[0], 16) <= int(b.split("-")[0], 16)


def test_ulid_and_crockford_accepted_junk_rejected():
    assert _is_ulid("1a121bfbe39-5a056891dd27")          # canonical
    assert _is_ulid("01H8XYZABCDEFGHJKMNPQRSTVW")        # Crockford base32, 26
    for junk in (
        "",
        "p-0000438",                # legacy sweep id — opaque, not a minted shape
        "not-an-id",
        "1A121BFBE39-5A056891DD27X",
        "1a121bfbe39_5a056891dd27",
        "1a121bfbe39-5a056891dd2",  # 11-hex uuid half, one short
    ):
        assert not _is_ulid(junk), junk


def test_the_legacy_entity_handle_is_recognised_but_never_minted():
    """The handle spelling survives ONLY as a legacy id (#3590 retired it).

    #3590 item 6 retired `obj-<sha26(name)>` as an ENTITY id: identity is an
    opaque ULID minted at creation, so nothing in `tortoise/` derives an id from
    a name (the only survivor is `legacy_ids._derived_legacy_handle`, reachable
    from no write path). The RECOGNISERS must still accept the handle, because
    an existing journal and a `legacy_ids` plan both carry it — so this pins the
    two identity spaces rather than the retired derivation: the handle is a
    recognised `_is_canonical_entity_id` value and is NOT the minted shape.

    The derivation itself is frozen as a literal in
    `tests/test_8607_legacy_id_normaliser.py::test_the_target_is_the_existing_
    canonical_minter`; a test cannot recompute it without re-implementing it.
    """
    handle = "obj-c64daa148b39390702266ea93d"     # a legacy (retired) handle
    assert ENTITY_HANDLE_RE.match(handle), handle
    assert handle.startswith("obj-")
    assert _CANONICAL_ENTITY_ID_RE.match(handle)
    assert _ENTITY_ID_RE.match(handle)
    assert _is_canonical_entity_id(handle)
    assert _is_entity_id(handle)
    # … and it is a DIFFERENT identity space from the minted one: a create
    # produces this shape, never the handle above.
    assert not _is_ulid(handle), handle
    assert _is_ulid(ulid())
    assert not ENTITY_HANDLE_RE.match(ulid())


# ── the stable-name replay keys ─────────────────────────────────────────────
# rel -> (target label, key property). This is the map the contract pins; a
# change here is a change to the interface the rebuild depends on.

EXPECTED_REL_LABELS = {
    "aboutSubject": "Subject",
    "aboutObject": "Object",
    "aboutEvent": "Event",
    "aboutPoint": "Point",
    "aboutDocument": "Source",
    "extractedFrom": "Source",
}
EXPECTED_KEY_PROP = {
    "aboutSubject": "name",
    "aboutObject": "name",
    "aboutEvent": "name",
    "aboutPoint": "name",
    # ⛔ #15735 (`#15702` slice 2) — a `:Source` is ID-ADDRESSED. Its `url` is
    # the mutable LOOKUP property (a rename moves it and nothing else), so a
    # descriptor keyed on it names a value that may no longer address the node;
    # the canonical `id` is minted once, recorded in the journal, and reproduced
    # by a replay.
    "aboutDocument": "id",
    "extractedFrom": "id",
}


def test_structural_rel_labels_is_the_pinned_map():
    assert frozenset(EXPECTED_REL_LABELS) == DERIVABLE_STRUCTURAL_RELS
    # every derivable rel MUST carry a target label — a rel with no label
    # resolves by accident and silently mis-points the rebuilt edge.
    assert set(DERIVABLE_STRUCTURAL_RELS) <= set(STRUCTURAL_REL_LABELS)
    assert STRUCTURAL_REL_LABELS == EXPECTED_REL_LABELS


def test_the_name_keyed_family_resolves_by_name_never_id():
    """The load-bearing pin for the NAME-KEYED family: the key is the stable
    name, NEVER ``target.id``.

    A resolver that preferred ``id`` would return an OPAQUE per-store id here —
    a value the journal never recorded — and resolve to nothing at rebuild
    (#2489 / #5086). Those labels mint their id at creation, so the id is not
    the stable thing a descriptor may carry; the name is.

    ⛔ The SOURCE-KEYED family is the opposite case since ``#15735`` and is
    pinned by its own test below: a ``:Source``'s canonical id IS the recorded,
    replay-reproducible identity, and its url is the value that MOVES.
    """
    opaque = "1a121bfbe39-5a056891dd27"
    for rel, label, key in (
        ("aboutSubject", "Subject", "acme"),
        ("aboutObject", "Object", "acme"),
        ("aboutEvent", "Event", "deploy"),
        ("aboutPoint", "Point", "claim-1"),
    ):
        target = {"id": opaque, "name": key, "url": "wrong"}
        assert stub_key(rel, target) == (label, key), rel
        assert stub_key(rel, target)[1] != opaque
        assert EXPECTED_KEY_PROP[rel] == "name"


def test_the_source_keyed_family_resolves_by_its_canonical_id():
    """``#15735``: a ``:Source``'s identity is its IMMUTABLE canonical ``id``,
    and ``url`` is the mutable lookup property — the reverse of the name-keyed
    family, because the id is minted once and journalled while the url is
    exactly what a rename moves.

    Both halves matter: preferring the id is what keeps a renamed source
    addressable, and falling back to the url is what keeps a descriptor written
    BEFORE the slice replayable (``id == url`` for every pre-slice-2 node).
    """
    canonical = "src_1a121bfbe39-5a056891dd27"
    for rel, label in (("aboutDocument", "Source"),
                       ("extractedFrom", "Source")):
        # the id is the key, even when a DIFFERENT url is also on the target
        assert stub_key(rel, {"id": canonical,
                              "url": "https://x.test/a"}) == (label, canonical), rel
        # a pre-#15735 descriptor names the url only — the same node, still
        # addressable, so it must NOT be dropped
        assert stub_key(rel, {"url": "https://x.test/a"}) == (
            label, "https://x.test/a"), rel
        # neither id nor url: un-replayable → skip, never a mis-point
        assert stub_key(rel, {"title": "T", "name": "T"}) is None, rel
        assert EXPECTED_KEY_PROP[rel] == "id"


def test_stub_key_id_only_target_is_unresolvable():
    # an id-targeted edge (create_about_edge by id) has no stable name: the
    # caller MUST SKIP emission — a null-key descriptor is un-replayable.
    assert stub_key("aboutSubject", {"id": "abc"}) is None
    assert stub_key("aboutSubject", {"id": "abc", "name": ""}) is None
    assert stub_key("aboutSubject", {"id": "abc", "name": 42}) is None


def test_about_document_key_is_url_not_coalesce_title():
    # D10 / #2489: a document is a :Source, resolved by url. The pre-D10
    # coalesce(title, name) key is NOT a key today — a title-only target
    # resolves to NOTHING (and the rebuild must skip it, not mis-point it).
    assert stub_key(
        "aboutDocument", {"url": "https://x.test/a", "title": "T"}
    ) == ("Source", "https://x.test/a")
    assert stub_key("aboutDocument", {"title": "T", "name": "T"}) is None
    assert stub_key("extractedFrom", {"title": "T", "name": "T"}) is None
    # a rel outside the derivable set gets no descriptor at all.
    assert stub_key("aboutSource", {"url": "https://x.test/a"}) is None


def test_every_derivable_rel_is_keyed_by_its_pinned_property():
    for rel in DERIVABLE_STRUCTURAL_RELS:
        label = EXPECTED_REL_LABELS[rel]
        prop = EXPECTED_KEY_PROP[rel]
        if prop == "id":
            # the ID-ADDRESSED (Source) family: the target's own canonical id
            # is the key, and a `name`/`url` beside it must not shadow it.
            target = {"id": f"k-{rel}", "url": "url-of-another-spelling"}
            assert stub_key(rel, target) == (label, f"k-{rel}"), rel
            # with no id, the url lookup is the (pre-#15735) arm — never `name`
            assert stub_key(rel, {"url": "u-1", "name": "wrong"}) == (
                label, "u-1"), rel
            assert stub_key(rel, {"name": "wrong"}) is None, rel
            continue
        target = {"id": "opaque", prop: f"k-{rel}"}
        assert stub_key(rel, target) == (label, f"k-{rel}"), rel
        # the OTHER name/url spelling must not be consulted for this rel
        other = "url" if prop == "name" else "name"
        assert stub_key(rel, {"id": "opaque", other: "wrong"}) is None, rel
