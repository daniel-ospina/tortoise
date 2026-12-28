"""#12295 — the comparison-side key set and multi-key blocking, pinned.

What this file protects, and why each pin exists
------------------------------------------------
`#11901` measured the defect this module answers: **0 of 419 real surface
variants of an existing name attach, at every window width, in both retrieval
modes**, while 62 % of them are inside the window. The fix is a comparison-side
key (`name` is never rewritten — `#3584`/`#3590`) and a blocker that unions
several keys instead of one.

The tests below are hermetic (no graph, no model, no network): the key set, the
entropy gate, the index, the ambiguity discipline, and the two metrics. The
behavioural measurement on the corpus lives in `tools/candidate_recall_11901.py`
and its artifacts.

Run (a plain `pytest` is refused by the repo's DB seam, epic #1647 P4)::

    TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_12295_entity_blocking.py -q
    uv run python tools/test_lane.py run -- tests/test_12295_entity_blocking.py -q
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tortoise.entity_blocking import (
    AMBIGUOUS_KEYS,
    BASENAME,
    EXACT,
    MAX_BLOCK_SIZE,
    PREFIX,
    SHINGLE,
    TOKEN,
    BlockIndex,
    attach_keys,
    attach_matches,
    block_keys,
    is_path_shaped,
    key_of,
    low_entropy,
    lsh_bands,
    minhash_signature,
    pair_completeness,
    reduction_ratio,
    shingles,
)
from tortoise.entity_resolver import normalize_entity_name

# ── the key: derived, never the stored name ───────────────────────────────


def test_key_is_the_stored_canonical_fold_not_a_second_fold():
    """One fold, one source of truth — `#12047` already stores this key.

    A second fold is the "two sources of truth for one value" defect `#2730` §6.7
    refuses, and it would drift from `canonical_name` on the live graph.
    """
    for name in ["The Plan Doc", "the plan-doc", "the  plan doc", "THE PLAN DOC"]:
        assert key_of(name) == normalize_entity_name(name) == "plan doc"


def test_key_folds_every_measured_variant_class_that_is_injective():
    """case / article / separator / unicode NFKC all collapse to one key."""
    assert key_of("The Plan Doc") == key_of("the plan doc") == "plan doc"
    assert key_of("a plan_doc") == key_of("plan-doc")
    assert key_of("café") == key_of("cafe\u0301")       # NFKC composes the accent
    assert key_of("  Release-Notes  ") == "release notes"


def test_key_does_NOT_bind_a_different_noun():
    """Precision, stated as a pin: no similarity, so a near-miss cannot attach.

    This is the property that makes the fold safe without a threshold — the
    reason no second similarity constant is introduced (`#2730` §6.7).
    """
    assert key_of("the plan doc") != key_of("the play doc")
    assert key_of("the owner") != key_of("owner manual")


def test_key_of_never_returns_empty_for_punctuation_only_names():
    """An empty key would match EVERY entity — the fold must stay non-empty."""
    assert key_of("...") != ""
    assert key_of("!!!") != ""
    assert key_of(None) == ""


# ── the non-injective keys are marked, and only attach when unique ────────


def test_basename_key_is_declared_non_injective_and_is_symmetric():
    assert BASENAME in AMBIGUOUS_KEYS
    assert EXACT not in AMBIGUOUS_KEYS
    assert f"{BASENAME}:config py" in attach_keys("src/core/config.py")
    # Symmetric on purpose: a path and its basename must MEET on one key.
    assert f"{BASENAME}:config py" in attach_keys("config.py")
    assert is_path_shaped("src/core/config.py") and not is_path_shaped("config.py")


def test_hash_dropped_class_is_bound_by_the_fold_itself_no_second_key():
    """`normalize_entity_name` drops a LEADING `#` before a word, so `#12295` IS `12295`.

    A separate `#`-dropped namespace would be dead weight — and `#11901` measured
    that class at 0 % only because its harness fold scrubbed `[-_./]` and left
    the `#` behind.
    """
    assert key_of("#12295") == key_of("12295") == "12295"
    # The leading article is stripped before the leading-hash test (#17487).
    assert key_of("the #12295") == key_of("The #12295") == "12295"
    # A bare/symbol-only hash is NOT a numeric reference: it keeps its symbol and
    # never folds to the empty key (#17487).
    for name in ("#", "###", "#!!!"):
        assert key_of(name), f"{name!r} folded to an empty key"
    assert key_of("#!!!") != key_of("!!!")
    got = attach_matches("12295", [{"id": "o1", "name": "#12295"}])
    assert [m["id"] for m in got] == ["o1"]


def test_the_basename_gate_is_TWO_SIDED_and_each_side_alone_can_open_it():
    """Pins `mention_path or is_path_shaped(cand_name)` as a DISJUNCTION.

    ⛔ MEASURED, and this test is the reason it exists: no pre-existing fixture
    discriminates the two operands. The fixtures the gate DECIDES on (the two
    `config.py` pairs below) have BOTH sides path-shaped, so `and` and `or` agree on
    them; the rest of the suite short-circuits earlier or fails the gate on both
    readings alike. Reverting the `or` to the `and` that `attach_keys`' docstring
    used to describe therefore left the entity suite green, and so did dropping
    EITHER operand alone — so the docstring fix that corrected that wording was
    unpinned, in a PR whose subject is pins. ⛔ No COUNT is quoted for that: the
    suite grows, and a number here outlives the run that produced it.

    The two cases below are one-operand each, so a per-OPERAND mutation reds one
    specific case:

    * mention is a BARE basename, candidate is a path   -> only the CANDIDATE side
      can open the gate (measured: dropping the candidate operand gives `1 failed`
      at THIS assertion, `assert [] == ['o1']`);
    * mention is a path, candidate is a BARE basename   -> only the MENTION side
      can open it, so dropping the mention operand mutant reds the SECOND assertion
      with `assert [] == ['o2']` while the first stays green (measured).

    ⛔ `or` -> `and` closes the gate on BOTH cases, not one: both assertions would
    red, and pytest reports the FIRST because execution stops there (measured). The
    per-operand mutants above are what discriminate the two cases; the `and` mutant
    is the disease the disjunction prevents, not a per-case witness.
    """
    #: bare mention, path-shaped candidate — the mention operand is FALSE here
    got = attach_matches("config.py",
                         [{"id": "o1", "name": "src/core/config.py"}],
                         complete=True)
    assert [m["id"] for m in got] == ["o1"], (
        "a bare-basename mention no longer reaches a path-shaped candidate — the "
        f"candidate operand of the disjunction was dropped (got {got!r})")
    assert got[0]["basename_only"] is True, got[0]

    #: path-shaped mention, bare candidate — the CANDIDATE operand is FALSE here
    got = attach_matches("src/core/config.py",
                         [{"id": "o2", "name": "config.py"}],
                         complete=True)
    assert [m["id"] for m in got] == ["o2"], (
        "a path-shaped mention no longer reaches a bare-basename candidate — the "
        f"mention operand of the disjunction was dropped (got {got!r})")
    assert got[0]["basename_only"] is True, got[0]


def test_one_basename_carrier_attaches_on_a_COMPLETE_population():
    """`#11901`'s path class moves ONLY when exactly one carrier holds it.

    Attaching on a shared basename would link `lib/config.py` to
    `server/config.py` — a false merge, which `#2730` §6.7 records as invisible
    and hard to undo.
    """
    cands = [{"id": "o1", "name": "src/core/config.py", "kind": "core:other"}]
    got = attach_matches("api/config.py", cands, complete=True)
    assert [m["id"] for m in got] == ["o1"]
    assert got[0]["basename_only"] is True

    two = [*cands, {"id": "o2", "name": "server/config.py", "kind": "core:other"}]
    assert attach_matches("api/config.py", two, complete=True) == [], (
        "two basename carriers must BOTH be refused, never one silently picked")


def test_basename_never_attaches_on_a_capture_window():
    """A 3-row window is not the population — one hit there proves nothing.

    The capture prior passes `complete=False`, so a basename hit is a CANDIDATE
    for the adjudicator, never an auto-attach: the window happened to contain one
    `config.py`, and the graph may hold five.
    """
    cands = [{"id": "o1", "name": "src/core/config.py"}]
    assert attach_matches("api/config.py", cands, complete=False) == []


def test_injective_key_wins_over_a_non_injective_one():
    """If one candidate matches on the fold and another only on the basename,
    the fold decides — the ambiguity rule must not degrade a certain match.

    ⛔ THE FIXTURE IS LOAD-BEARING and the previous one proved nothing: it used
    `plan-doc.md` as the weak candidate, which folds to `plan doc md` and so shares
    NO key with the mention — it never entered `out` at all, so both assertions
    stayed green with the precedence block deleted. MEASURED with the
    `if strong_hits: return strong_hits` return removed, on THIS fixture: `[]`
    instead of `[(o1, False)]` — the weak-only path then runs with `complete=False`
    and returns nothing, so a CERTAIN fold match is silently DROPPED (not merely
    degraded), which is the failure this pin exists to catch. `o2` must therefore be
    a real basename carrier of the mention's own basename. The rule is load-bearing
    on a `complete=True` caller too: with the precedence gone,
    `extractor_v2._find_by_folded_key` hands the adjudicator a strong hit plus a weak
    one, `same_kind` reaches length 2, and a certain match degrades to `ambiguous`
    (a HOLD).
    """
    cands = [
        {"id": "o1", "name": "lib config py", "kind": "core:other"},
        {"id": "o2", "name": "src/config.py", "kind": "core:other"},
    ]
    got = attach_matches("lib/config.py", cands)
    assert [(m["id"], m["basename_only"]) for m in got] == [("o1", False)], (
        f"the basename carrier was not suppressed by the fold hit: "
        f"{[(m['id'], m['basename_only']) for m in got]!r}")


def test_attach_matches_prefers_the_stored_fold_over_a_re_fold_of_the_name():
    """Pins `stored = cand.get("folded") or cand.get("canonical_name")`.

    `#12047` stores the folded key on the row (`canonical_name`; `folded` from the
    dedupe scan), and `attach_keys` takes it as an override so ONE value blocks and
    attaches — re-folding `name` instead would key the same row two ways. MEASURED
    before this test: forcing `stored = None` in `attach_matches` left every test in
    this file green, because production `search_graph` rows carry only
    `{id, name, kind}` and no test supplied a stored fold.

    The fixture is chosen so the two folds DISAGREE: `name` is `a b`, whose own fold
    drops the leading article (`key_of("a b") == "b"`), while the stored
    `canonical_name` is `ab`. The mention is `ab`, so the pair binds on the stored
    fold and on nothing else.
    """
    stored = {"id": "o1", "name": "a b", "canonical_name": "ab"}
    got = attach_matches("ab", [stored])
    assert [m["id"] for m in got] == ["o1"], (
        f"the STORED fold was not preferred over a re-fold of `name`: {got!r} — "
        "deleting `stored = cand.get('folded') or cand.get('canonical_name')` must "
        "red this test")
    # …and the same row WITHOUT the stored fold must NOT bind: that is the
    # direction that fails if the preference is dropped rather than honoured.
    re_folded = {"id": "o1", "name": "a b"}
    assert attach_matches("ab", [re_folded]) == [], (
        "a row with no stored fold bound anyway, so this fixture does not "
        "discriminate the stored-fold preference (key_of('a b') is 'b', not 'ab')")


# ── the entropy gate: Zep's shape, blocking-side ──────────────────────────


def test_entropy_gate_refuses_short_and_repetitive_keys_only():
    """Zep's `_has_high_entropy`: short AND thin, or below the entropy floor.

    The gate guards the SHINGLE key generator; it must never suppress the exact
    key (Zep's own note: exact matching runs for all names regardless).
    """
    assert low_entropy("aa") is True                 # short and thin
    assert low_entropy("ababab") is True             # low entropy
    assert low_entropy("") is True
    assert low_entropy("plan doc") is False
    # …and a low-entropy name still blocks on its exact/prefix/token keys:
    keys = block_keys("aa")
    assert f"{EXACT}:aa" in keys
    assert not any(k.startswith("S:") for k in keys)


# ── the blocker ──────────────────────────────────────────────────────────


def test_shingles_and_bands_are_deterministic_across_processes():
    """`blake2b`, never Python's salted `hash()` — pinned by LITERAL digits.

    Two calls in one process agree under a salted `hash()` too, so comparing two
    calls pins nothing about the property that matters: the band keys must be the
    same in a rebuilt process (PYTHONHASHSEED varies per process), or a persisted
    index could never be trusted and two runs could not be compared. The literal
    digest below is that cross-process witness — it was produced by an earlier
    process and is re-derived here in a different one.
    """
    from tortoise.entity_blocking import _hash_shingle

    assert _hash_shingle("abc", 0) == 7705568351334315143
    assert _hash_shingle("abc", 7) == 9497276989126298643
    assert minhash_signature("the plan doc")[:3] == (
        2235370570471054300, 532509505977748825, 647817455438147115)
    sig = minhash_signature("the plan doc")
    assert len(sig) == 32
    assert len(lsh_bands(sig)) == 8                  # 32 permutations / band 4
    assert shingles("ab") == frozenset({"ab"})       # shorter than SHINGLE_SIZE


def test_every_key_namespace_in_the_union_is_pinned_by_a_pair_that_REQUIRES_it():
    """One witness per generator — `P`, `T`, `S` — each pair REQUIRING that key.

    ⛔ MEASURED before this test: deleting the `P:` append from `block_keys` left
    all 59 tests green, and deleting the whole shingle block left all 59 green too.
    The union is the candidate generator, so a deleted generator is a silent recall
    loss that nothing else in this file observes: `attach_matches` decides on `E`,
    and the tests that block on multiple keys never assert WHICH key met.

    ⛔ `entity_resolver.py`'s module docstring says
    `test_the_scan_finds_a_transposition_the_single_prefix_key_could_not` "pins"
    the `T` key. It does not: those two names share `T` *and* `S`, so either one
    survives the other's deletion.

    ⛔ AND "SHARES THAT KEY ALONE" WOULD BE FALSE OF TWO OF THESE THREE WITNESSES,
    which is the same shape this docstring just criticised above. MEASURED on this
    head — `set(block_keys(a)) & set(block_keys(b))` per pair:

      * `("ab cd", "ab gh")`                     -> `{P}`              — `P` alone
      * `("project alpha", "alpha project")`      -> `{T, S}`           — `T` *and* `S`
      * `("configuration guide", "configuration guidse")` -> `{P, T, S}` — all three

    So what each arm actually proves is what it ASSERTS, not what the word "alone"
    would suggest: (a) all three namespaces exist for one name, (b) the `P` witness
    requires `P:`, (c) the `T` witness requires `T:` in the intersection (it also
    holds `S:`, which is fine — arm (d) pins `S` independently, on `S`-only sets),
    and (d) the `S` witness requires `S`. Each arm reds when its own namespace is
    deleted, which is the discriminating property a witness needs.
    """
    # (a) all three namespaces are present in ONE ordinary high-entropy name.
    for ns in (PREFIX, TOKEN, SHINGLE):
        assert any(k.startswith(f"{ns}:") for k in block_keys("the project alpha")), (
            f"no `{ns}:` key for `the project alpha` — the `{ns}` generator was "
            "deleted from `block_keys`, and nothing else in this file reds")

    # (b) `P` ALONE, by set equality: both names fold to a 2-token key under 6
    # chars, so neither has a `T:` key, and their 3-gram shingle sets do not
    # intersect (VERIFIED on this head: the intersection below is exactly the one
    # prefix key). `MIN_BLOCK_CHARS == 3`, so the prefix is `"ab "` — with the
    # space, because the prefix is taken over the FOLDED key, not over a word.
    left, right = "ab cd", "ab gh"
    shared = set(block_keys(left)) & set(block_keys(right))
    assert shared == {"P:ab "}, (
        f"the `P` witness pair ({left!r}, {right!r}) no longer shares exactly one "
        f"`P:` key: {sorted(shared)!r}. This test pins `P` ALONE, so either the `P` "
        "generator was deleted (the assertion above already reds) or a second "
        "namespace now intersects here and the witness must be re-picked")

    # (c) `T` ALONE for the word-order class: the two orderings share their token
    # prefixes and NOT their prefix key, so deleting `T` cannot be masked by `P`.
    transposed = set(block_keys("project alpha")) & set(block_keys("alpha project"))
    assert any(k.startswith("T:") for k in transposed), (
        "a word-order change shares no `T:` key — the `T` generator was deleted "
        "from `block_keys`, and nothing else in this file reds")
    assert not any(k.startswith("P:") for k in transposed), (
        f"the transposition witness now shares a `P:` key too ({sorted(transposed)!r}), "
        "so it can no longer pin `T` on its own — `P` would survive a `T` deletion")

    # (d) `S` on a HIGH-ENTROPY name, and two shingle-near names must meet on at
    # least one band. The intersection is COMPUTED: a hardcoded digest would pin
    # one permutation seed as if it were the property.
    cfg_bands = {k for k in block_keys("configuration") if k.startswith("S:")}
    assert cfg_bands, (
        "`configuration` is high-entropy and got no `S:` band — the shingle "
        "generator was deleted from `block_keys`, and nothing else in this reds")
    near_a = {k for k in block_keys("configuration guide") if k.startswith("S:")}
    near_b = {k for k in block_keys("configuration guidse") if k.startswith("S:")}
    assert near_a & near_b, (
        "two shingle-near names share no `S:` band, so the LSH generator no longer "
        f"produces candidates ({len(near_a)} and {len(near_b)} bands, no overlap)")


def test_multikey_blocking_finds_what_the_single_prefix_key_cannot():
    """The measured gap: a word-order change shares no 3-char prefix.

    `#12047`'s single key is `folded[:3]`; these two names are one entity said
    two ways and share no prefix, so the old blocker never compared them.
    """
    index = BlockIndex()
    index.add("a", "the project alpha", label="Object")
    index.add("b", "alpha project", label="Object")
    assert set(index.candidates("alpha project", label="Object")) == {"a", "b"}
    # …the old key, for contrast, keeps them apart:
    assert key_of("the project alpha")[:3] != key_of("alpha project")[:3]


def test_blocking_is_per_label_object_and_subject_never_cross():
    index = BlockIndex()
    index.add("obj", "the owner", label="Object")
    index.add("sub", "the owner", label="Subject")
    assert index.candidates("the owner", label="Object") == ["obj"]
    assert index.candidates("the owner", label="Subject") == ["sub"]
    # …and the union both-labels read sees both, which is what a caller that did
    # not name a label asked for.
    assert set(index.candidates("the owner")) == {"obj", "sub"}


def test_oversized_block_is_skipped_by_a_QUERY_and_REPORTED():
    """A dropped block must never read as "nothing shares this key".

    This pins the QUERY path (`candidates`) only. The SCAN path deliberately has
    no cap — see :func:`test_the_scan_reports_its_largest_block_and_caps_NOTHING`,
    because a cap there would drop pairs a smaller graph showed.
    """
    index = BlockIndex()
    for i in range(MAX_BLOCK_SIZE + 1):
        index.add(f"m{i}", "shared token here", label="Object")
    assert index.candidates("shared token here", label="Object") == []
    stats = index.stats()
    assert stats["oversized_skipped"], (
        "an oversized block was skipped without being reported — a caller would "
        "read that as a false negative about the data")
    # …and the scan still sees every block, so no pair is lost there.
    assert max(len(m) for m in index.blocks()) == MAX_BLOCK_SIZE + 1


def test_index_never_pairs_a_member_with_itself():
    index = BlockIndex()
    index.add("a", "the plan doc", label="Object")
    assert index.candidates("the plan doc", label="Object", exclude="a") == []


def test_a_from_rows_index_answers_its_own_candidates():
    """`from_rows` rows carry no label, so `candidates()` must not assume one.

    ⛔ MEASURED before the fix: `from_rows([{id,name},…]).candidates(name)` was
    `[]` while `.blocks()` held the members — the index stored label `""` (the
    row shape has no label) but `candidates(label=None)` iterated the
    :data:`ENTITY_LABELS` constant, so every lookup missed. An empty list is
    indistinguishable from "nothing shares this key", which is exactly the false
    negative `test_oversized_block_is_skipped_by_a_QUERY_and_REPORTED` exists to
    prevent — and `from_rows` is the constructor the measurement tool uses.
    """
    index = BlockIndex.from_rows([{"id": "o1", "name": "the plan doc"},
                                  {"id": "o2", "name": "the plan doc"},
                                  {"id": "o3", "name": "another name"}])
    found = index.candidates("the plan doc")
    #: ⛔ THIS is the assertion the label fallback is pinned by: restoring
    #: `labels = list(ENTITY_LABELS)` reds here (`a from_rows index answered []`).
    assert sorted(found) == ["o1", "o2"], (
        f"a from_rows index answered {found!r}; its own blocks() hold "
        f"{index.blocks()!r}")
    #: The stored fold is what the index blocks on, so a re-fold of the mention
    #: must still find them. (Do NOT assert that an unrelated name finds nothing:
    #: the SHINGLE bands deliberately surface fuzzy candidates, so blocking is not
    #: an exact-key lookup and that assertion would pin the wrong contract.)
    assert sorted(index.candidates("The Plan-Doc")) == ["o1", "o2"]
    #: An explicit label still SCOPES the query — this pins the scoping contract,
    #: NOT the fallback (the fallback's own pin is the assertion above).
    assert index.candidates("the plan doc", label="Object") == [], (
        "an explicit label must still scope the query to that label's blocks")


def test_candidate_union_is_deduplicated_and_order_stable():
    index = BlockIndex()
    index.add("a", "the plan doc", label="Object")
    index.add("b", "the plan-doc", label="Object")      # same fold -> many keys
    first = index.candidates("the plan doc", label="Object")
    assert len(first) == len(set(first)) == 2
    assert first == index.candidates("the plan doc", label="Object")


# ── the metrics: both, or the number flatters ────────────────────────────


def test_pair_completeness_is_none_for_an_empty_population():
    """Never 1.0 — an empty fixture is not a perfect blocker."""
    assert pair_completeness([], []) is None
    assert pair_completeness([("a", "b")], [frozenset({"a", "b"})]) == 1.0
    assert pair_completeness([("a", "b"), ("c", "d")],
                             [frozenset({"a", "b"})]) == 0.5


def test_reduction_ratio_is_reported_beside_completeness():
    """Comparing everything reaches PC=1.0 and reduction 1.0 — not a gain."""
    assert reduction_ratio([], 0) is None
    assert reduction_ratio([frozenset({"a", "b"})], 2) == 1.0
    assert reduction_ratio([frozenset({"a", "b"})], 3) == 1 / 3


# ── the LIVE consumer: `entity_resolver.entity_candidates` ────────────────
# ⛔ These exist because the module's own tests are not coverage of the scan: a
# wider block set is MONOTONE, so every pre-existing `entity_candidates` test
# stayed green when the hunk landed. The four tests below each red without the
# hunk they name — verified by reverting it, not asserted:
#   * the transposition  → 0 rows / 0 `similarity` calls under the single key
#   * the pair dedupe    → the shared pair reported once per block, not once
#   * the stored fold    → 0 rows when the index re-folds `name`
#   * the size cap       → 0 rows when a `<= MAX_BLOCK_SIZE` filter is restored
# `test_the_scan_still_reports_the_pair_a_prefix_shared_name_makes_exact` is the
# baseline those four are read against: it pins the rung itself (which the
# wider block set must NOT change), and it shares `P:pla` under BOTH old and new
# keys — so it is deliberately NOT a regression witness for the union.


def _stub_scan(monkeypatch, entities):
    """Point `entity_candidates` at a fixed population (no graph, no model)."""
    from tortoise import entity_resolver

    monkeypatch.setattr(entity_resolver, "scan_entities",
                        lambda graph, labels=None: list(entities))
    return entity_resolver


def _entity(mid, name, *, kind=None, created="2026-01-01T00:00:00Z",
            canonical=None, label="Object"):
    from tortoise.entity_resolver import _stored_or_name_fold

    row = {"id": mid, "label": label, "name": name,
           "canonical_name": canonical, "kind": kind, "createdAt": created,
           "dedup_reviewed": "", "dedup_target_id": None,
           "dedup_rejected_targets": None,
           "folded": _stored_or_name_fold(name, canonical)}
    return row


def test_the_scan_finds_a_transposition_the_single_prefix_key_could_not(monkeypatch):
    """`the project alpha` / `alpha project`: one noun, no shared 3-char prefix.

    `#12047`'s single key was `folded[:3]` (`pro` vs `alp`), so the pair never
    reached `similarity` at all — the claim is about the BLOCKER reaching the
    comparison, not about the verdict (`difflib` may still score a transposition
    under the review floor, and that is the fuzzy rung's business, not blocking's).
    This reds if the multi-key union is reverted to `block_key(ent["folded"])`.
    """
    from tortoise import entity_resolver

    compared: list[tuple[str, str]] = []
    real = entity_resolver.similarity

    def _spy(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(entity_resolver, "similarity", _spy)
    er = _stub_scan(monkeypatch, [
        _entity("o1", "the project alpha", kind="core:other"),
        _entity("o2", "alpha project", kind="core:other", created="2026-01-02T00:00:00Z"),
    ])
    assert "pro" != "alp"
    er.entity_candidates(None, include_semantic=False)
    assert ("project alpha", "alpha project") in compared, (
        "the pair never reached the comparison — the block set is the old single "
        "3-char prefix key")


def test_the_scan_still_reports_the_pair_a_prefix_shared_name_makes_exact(monkeypatch):
    """The rung itself is unchanged: an exact folded pair is still `exact`."""
    er = _stub_scan(monkeypatch, [
        _entity("o1", "the plan doc", kind="core:other"),
        _entity("o2", "plan doc", kind="core:other", created="2026-01-02T00:00:00Z"),
    ])
    rows = er.entity_candidates(None, include_semantic=False)
    assert len(rows) == 1 and rows[0]["method"] == "exact"
    assert rows[0]["similarity"] == 1.0


def test_the_scan_COMPARES_each_pair_once_across_the_blocks_it_shares(monkeypatch):
    """The dedupe must skip the COMPARISON, not just the append.

    A union of keys puts one pair in several blocks. Checking the dedupe after
    ``similarity`` saved the dict append and left the repeated comparison the
    comment promised to avoid: measured 6 ``similarity`` calls for one pair in
    six blocks, and 3 for a pair that is never emitted at all (`#12295` round-2
    B4). Both are pinned here — the transposition case is the one a
    "record it when emitted" dedupe cannot cover, because it emits nothing.
    """
    import collections

    from tortoise import entity_resolver

    ents = [
        _entity("o1", "the project alpha", kind="core:other"),
        _entity("o2", "alpha project", kind="core:other",
                created="2026-01-02T00:00:00Z"),
        _entity("o3", "the plan doc", kind="core:other"),
        _entity("o4", "the plan-docs", kind="core:other",
                created="2026-01-02T00:00:00Z"),
    ]
    calls: collections.Counter = collections.Counter()
    real = entity_resolver.similarity

    def spy(a, b):
        calls[(min(a, b), max(a, b))] += 1
        return real(a, b)

    _stub_scan(monkeypatch, ents)
    monkeypatch.setattr(entity_resolver, "similarity", spy)
    entity_resolver.entity_candidates(None, include_semantic=False, limit=None)
    assert calls, "no comparison ran at all — the fixture reaches no block"
    for pair, n in calls.items():
        assert n == 1, (
            f"{pair} was compared {n}x — the pair dedupe runs after the work it "
            "exists to skip")


def test_the_scan_blocks_on_the_STORED_fold_not_on_a_re_fold_of_the_name(monkeypatch):
    """One value, one key: block on what the scan SCORES.

    `scan_entities` scores ``normalize_entity_name(canonical or name)`` (cited by
    SYMBOL rather than by line, so an insertion in `entity_resolver.py` cannot rot
    it), and a caller-supplied `canonical_name` is legal
    (`api.py:2671`) — as is a pre-`#12047` row whose fold differs from its name.
    Indexing such a row by ``key_of(name)`` blocks on one value and scores on
    another, so an `exact` 1.0 pair silently leaves the queue.
    """
    er = _stub_scan(monkeypatch, [
        # pre-#12047 shape: the stored key is `ab`, the name folds to `a b`
        _entity("o1", "a-b", kind="core:other", canonical="ab"),
        _entity("o2", "ab", kind="core:other", created="2026-01-02T00:00:00Z"),
    ])
    rows = er.entity_candidates(None, include_semantic=False)
    assert rows, ("the pair vanished: the index blocked on key_of(name) while the "
                  "scan scored canonical_name")
    assert rows[0]["method"] == "exact"


def test_the_scan_reports_its_largest_block_and_caps_NOTHING(monkeypatch):
    """A cap on the scan's pair set would be a behaviour change, not a bound.

    ⛔ The population is ``MAX_BLOCK_SIZE + 1`` **on purpose**: with fewer
    entities no cap could fire, and this test would stay green under exactly the
    defect it exists to catch (a `len(block) <= MAX_BLOCK_SIZE` filter on the
    scan restored it and 6 entities passed — #12295 round-2 B1). Every name
    here folds to one key, so the block IS the population.

    The row count is the witness: a capped scan drops the whole block and
    reports 0 rows, while an uncapped one reports one row per duplicate — so
    this asserts EXACTLY `n - 1` rows, i.e. `MAX_BLOCK_SIZE` duplicates read
    against the single survivor. The count comes from the FIXTURE, not from the
    survivor/tie rules: every name here folds to one key and the block IS the
    population, so an uncapped scan cannot report any fewer than `n - 1`.
    """
    from tortoise.entity_blocking import MAX_BLOCK_SIZE, BlockIndex

    n = MAX_BLOCK_SIZE + 1
    ents = [_entity(f"o{i:04d}", "the shared token here", kind="core:other",
                    created=f"2026-01-{(i % 28) + 1:02d}T{(i % 24):02d}:00:00Z")
            for i in range(n)]
    er = _stub_scan(monkeypatch, ents)
    rows = er.entity_candidates(None, include_semantic=False, limit=None)
    assert len(rows) == n - 1, (
        f"the scan compared {len(rows)} of {n - 1} duplicates — a size cap on the "
        "scan path dropped pairs a smaller graph would have reported")

    #: ⛔ DO NOT assert `not stats.get("oversized_skipped")` here. That key is
    #: written only by `candidates()` — a QUERY — and the index below never answers
    #: one, so the assertion could never fail and would pin nothing. MEASURED:
    #: restoring the `<= MAX_BLOCK_SIZE` filter in `blocks()` leaves it green while
    #: the row-count assertion above fires (200 rows -> 0). The discriminating
    #: assertion is the row count; this one pins only that the size is REPORTED
    #: rather than truncated at index time.
    stats = BlockIndex.from_rows([dict(e) for e in ents]).stats()
    assert stats["max_block_size"] == n      # reported, not capped


def test_sibling_spellings_of_ONE_entity_resolve_to_one_canonical_survivor(monkeypatch):
    """#16607: 3+ benign spellings of ONE entity resolve to one canonical survivor.

    Per-block ``settled`` stays in place so genuinely distinct carriers that
    tie on one folded name (e.g. conflicting declared kinds — ``C++``/``C#``/``C``
    no longer collide as of #17487, see the sibling test) remain visible as
    ``ambiguous`` / ``tied_with``. When the tied
    survivors are *mutually equivalent spelling variants* of ONE entity
    (``the plan doc`` / ``plan doc`` / ``plan_doc`` / ``plan-doc``), the ``best``
    reduction collapses them onto the oldest canonical survivor (``createdAt``,
    then ``id``) so ``entity_pair_for`` and ``approve_merge`` do not lock out.
    """
    from tortoise import entity_resolver

    # Oldest entity intentionally has the lexicographically largest id (`o9`)
    # so this pins `(createdAt, id)` canonical survivor ordering, not id order.
    ents = [
        _entity("o9", "the plan doc", kind="core:other",
                created="2026-01-01T00:00:00Z"),
        _entity("o2", "plan doc", kind="core:other",
                created="2026-01-02T00:00:00Z"),
        _entity("o3", "plan_doc", kind="core:other",
                created="2026-01-03T00:00:00Z"),
        _entity("o4", "plan-doc", kind="core:other",
                created="2026-01-04T00:00:00Z"),
    ]
    assert {e["folded"] for e in ents} == {"plan doc"}, (
        "the four spellings no longer share one fold — this fixture is not measuring "
        "the sibling-duplicate class")
    _stub_scan(monkeypatch, ents)
    rows = entity_resolver.entity_candidates(None, include_semantic=False, limit=None)
    by_id = {r["id"]: r for r in rows}

    assert set(by_id) == {"o2", "o3", "o4"}, by_id
    for cid in ("o2", "o3", "o4"):
        row = by_id[cid]
        assert row["ambiguous"] is False, row
        assert "tied_with" not in row, row
        assert row["existing_id"] == "o9", row
        pair = entity_resolver.entity_pair_for(None, cid)
        assert pair is not None and pair["survivor_id"] == "o9", pair


def test_the_per_block_settle_is_what_keeps_a_TWO_CARRIER_tie_VISIBLE(monkeypatch):
    """The tie must survive across BLOCKS, or a two-carrier tie becomes a merge.

    ``#17487`` tightened the ``E`` fold so ``C++`` / ``C#`` / ``C`` no longer
    collide — the fixture is therefore the residual class where two DISTINCT
    carriers still share one folded key: the same folded name declared under two
    conflicting kinds (a wrong kind is part of the measured damage, and
    ``_mutually_equivalent_spellings`` refuses to collapse a kind conflict).

    They land in more than one block, and ``settled`` is re-initialised per block,
    so ``o3`` is compared against BOTH carriers and comes out ``ambiguous`` —
    ``entity_pair_for`` refuses, which is the only safe answer.

    ⛔ MEASURED, and this is why hoisting ``settled`` out of the block loop is
    still refused under `#16607`: scan-scope ``settled`` collapses ``o3`` against
    the first carrier it meets, letting ``approve_merge`` fold ``o3`` into the
    first carrier while the conflicting-kind carrier exists. Collapsing only
    *mutually equivalent spelling variants* in the ``best`` reduction keeps those
    two carriers visible as a refused tie while unblocking benign 3+ spelling
    clusters (``test_sibling_spellings_of_ONE_entity_resolve_to_one_canonical_survivor``).
    """
    from tortoise import entity_resolver

    ents = [
        _entity("o1", "Acme", kind="core:organization"),
        _entity("o2", "Acme", kind="core:software",
                created="2026-01-02T00:00:00Z"),
        _entity("o3", "acme", kind="core:other",
                created="2026-01-03T00:00:00Z"),
    ]
    assert {e["folded"] for e in ents} == {"acme"}, (
        "the fixture no longer shares one folded key — it cannot exercise the tie")
    #: The collision is only VISIBLE across blocks: with a single block the
    #: per-block settle inside one block would hide it too. Asserted so a future
    #: single-key blocker cannot quietly turn this fixture into a tautology.
    assert len(BlockIndex.from_rows(ents).blocks()) > 1, (
        "this fixture must span more than one block, or it cannot distinguish the "
        "per-block settle from a scan-scope one")
    _stub_scan(monkeypatch, ents)
    rows = entity_resolver.entity_candidates(None, include_semantic=False, limit=None)
    by_id = {r["id"]: r for r in rows}

    assert by_id["o3"]["ambiguous"] is True, (
        f"`o3` is no longer a tie against BOTH carriers: {by_id['o3']} — a hoisted "
        "`settled` would let approve_merge fold `o3` into the first carrier")
    assert by_id["o3"]["tied_with"] == ["o2"], by_id["o3"]
    try:
        entity_resolver.entity_pair_for(None, "o3")
    except ValueError as exc:
        assert "refusing to guess" in str(exc), exc
    else:  # pragma: no cover - the false merge this pin exists for
        raise AssertionError(
            "`o3` resolved to ONE survivor while a conflicting-kind carrier is a "
            "different entity — the per-block settle tie just became a false merge")


def test_the_fold_preserves_identity_bearing_punctuation():
    """``#17487``: the fold no longer collapses ``C++`` / ``C#`` / ``C``.

    The pre-#17487 fold replaced every non-word run with a space, so ``C++``,
    ``C#`` and ``C`` all folded to ``c`` (likewise ``.NET``/``NET``,
    ``50%``/``50``, ``A-``/``A``) and a capture window holding ONE collider bound
    the other through the ``folded`` rung — the declared residual this test used
    to pin in reverse. The fold now keeps identity-bearing punctuation while still
    folding benign spelling variance; ``entity_blocking.py`` invariant 3 records
    the closure.
    """
    from tortoise.extractor_v2 import _find_existing_entity

    keys = {name: key_of(name) for name in
            ("C++", "C#", "C", ".NET", "NET", "50%", "50", "A-", "A", "S3")}
    assert len({keys["C++"], keys["C#"], keys["C"]}) == 3, keys
    assert keys[".NET"] != keys["NET"], keys
    assert keys["50%"] != keys["50"], keys
    assert keys["A-"] != keys["A"], keys
    assert keys["S3"] == "s3", keys
    # Benign spelling variance still folds together (the #11901 variant classes).
    assert key_of("the plan doc") == key_of("plan-doc") == key_of("plan_doc") == "plan doc"
    assert key_of("daniel-ospina/agent-infra") == "daniel ospina agent infra"
    assert key_of("#12295") == key_of("12295") == "12295"

    existing = [{"id": "obj-csharp", "name": "C#", "kind": "core:other"}]
    node, method = _find_existing_entity(existing, "C++", "core:other")
    assert node is None and method == "none", (
        f"`C++` still bound a lone `C#` candidate (got {(node, method)!r}) — the "
        "identity-bearing punctuation was folded away again")

    exact = [{"id": "obj-cpp", "name": "the C++", "kind": "core:other"}]
    node, method = _find_existing_entity(exact, "C++", "core:other")
    assert (node["id"], method) == ("obj-cpp", "folded"), (node, method)


def test_a_legacy_old_fold_canonical_name_is_read_with_the_current_fold(monkeypatch):
    """A row written before #17487 stored `C++`'s key as `c`; reading it repairs.

    Re-folding the stale stored value cannot recover punctuation the old fold
    destroyed, so `_stored_or_name_fold` uses the name's current fold when the
    stored value IS the pre-#17487 fold of the name — while a caller-supplied key
    that is not that legacy value is kept.
    """
    from tortoise import entity_resolver
    from tortoise.entity_resolver import _stored_or_name_fold, normalize_entity_name

    assert normalize_entity_name("C++") == "c++"
    assert _stored_or_name_fold("C++", "c") == "c++"
    assert _stored_or_name_fold("C#", "c") == "c#"
    assert _stored_or_name_fold(".NET", "net") == ".net"
    assert _stored_or_name_fold("C++", "my own key") == "my own key"
    assert _stored_or_name_fold("a-b", "ab") == "ab"  # pre-#12047 shape kept
    assert _stored_or_name_fold("Acme Inc", "acme inc") == "acme inc"
    # The fold is not idempotent for article+separator names: a stored key that
    # already IS the current fold must be returned unchanged, not re-folded.
    assert _stored_or_name_fold("a-b", "a b") == "a b"
    assert _stored_or_name_fold("the-plan", "the plan") == "the plan"
    assert _stored_or_name_fold("-#a", "#a") == "#a"

    ents = [
        _entity("lang-cpp", "C++", kind="core:other", canonical="c"),
        _entity("lang-c", "C", kind="core:other",
                created="2026-01-02T00:00:00Z"),
    ]
    assert {e["folded"] for e in ents} == {"c++", "c"}
    _stub_scan(monkeypatch, ents)
    rows = entity_resolver.entity_candidates(None, include_semantic=False, limit=None)
    assert not rows, (
        f"a legacy `C++` (stored key `c`) still paired with `C`: {rows!r}")


def test_a_whitespace_only_fold_is_never_indexed():
    """Pins the empty-fold guard, whose justification this branch rewrote.

    ⛔ MEASURED before this test: deleting `if not folded: return` from
    `BlockIndex.add` left all 25 tests green, and two unrelated whitespace-only
    names then landed in ONE `E:` block and paired as `exact` — the mass-merge the
    guard exists to prevent, unpinned. `"   "` is reachable: a reader admits any
    truthy `name`, so the class is real even though punctuation-only names are NOT
    in it (they fold to themselves, `key_of("!!!") == "!!!"`).
    """
    index = BlockIndex()
    index.add("a", "   ", label="Object")
    index.add("b", "\t", label="Object")
    assert index.stats()["members"] == 0, (
        "a whitespace-only fold was indexed — two unrelated names now share one "
        f"`E:` block: {index.blocks()!r}")
    #: ⛔ Asserted on the INDEX's own structure, not on a fake member tuple: the
    #: previous line here was `b[1].startswith("E:")` over `index.blocks()`, whose
    #: elements are LISTS OF MEMBER IDS — `b[1]` is an id, never a key, so the
    #: assertion was vacuous while the guard held and would have raised
    #: `IndexError` on any non-empty one-member block.
    assert index.blocks() == [], (
        f"a block was created for an empty fold: {index.blocks()!r}")
    #: A punctuation-only name is NOT this class: it folds to itself and is indexed.
    index.add("c", "!!!", label="Object")
    assert index.stats()["members"] == 1, (
        "a punctuation-only name was dropped as if its fold were empty — `key_of` "
        "falls back to the stripped fold, so `!!!` keys as `!!!`")


def test_the_folded_bare_arm_attaches_only_when_the_bare_kind_carrier_is_UNIQUE():
    """Pins `folded_bare` — a REACHABLE rung of the `#12295` fold that had no test.

    ⛔ MEASURED before this test: `grep -rn folded_bare --include=*.py .` returned
    only the three `extractor_v2.py` sites (the docstring line, the `return`, the
    summary line) — every arm of `_find_by_folded_key` was pinned by some test
    EXCEPT this one, so the rung could be made unreachable, or have its uniqueness
    condition dropped, with all suites green. It is not a dead branch: at this head
    `_find_existing_entity([{"id": "o1", "name": "the plan doc", "kind": "other"}],
    "plan doc", "core:other")` returns mode `folded_bare`, because `the plan doc`
    folds to the mention's key `plan doc` while its kind does NOT match the
    mention's folded kind — so `folded` misses and the bare-kind arm is the one
    that binds it.

    The contract this asserts is the SAME one the two exact arms make, and it is
    the reason the rung can attach at all: **one** carrier resolves, **two or more**
    is `ambiguous` and attaches nothing. That is what keeps the fold from guessing
    which of two colliding carriers was meant (`entity_blocking.py` invariant 3;
    §4.4 I1 — an unresolved identity is never asserted `new`, `#11653`). Both
    carriers here share one folded key, which is exactly the non-injective class.
    """
    from tortoise.extractor_v2 import _find_existing_entity

    #: (a) ONE bare-kind carrier: the arm attaches, and it is `folded_bare` — not
    #: `folded`, which is the same-kind arm and must miss on a kind mismatch.
    lone = [{"id": "o1", "name": "the plan doc", "kind": "other"}]
    assert key_of(lone[0]["name"]) == key_of("plan doc"), (
        "this test's premise is gone: `the plan doc` no longer folds to the "
        "mention's key, so the folded arms cannot be reached at all")
    node, method = _find_existing_entity(lone, "plan doc", "core:other")
    assert (node["id"], method) == ("o1", "folded_bare"), (
        f"`plan doc` no longer binds a lone bare-kind `the plan doc` carrier through "
        f"the folded_bare rung (got {(node['id'] if node else None, method)!r}) — the "
        "rung is either unreachable or the wrong arm answered")

    #: The arm is distinguished from `folded`: a SAME-kind carrier answers `folded`.
    #: Without this, an arm collapse (both rungs returning `folded`) would pass (a).
    same_kind = [{"id": "o1", "name": "the plan doc", "kind": "core:other"}]
    node, method = _find_existing_entity(same_kind, "plan doc", "core:other")
    assert (node["id"], method) == ("o1", "folded"), (
        f"a SAME-kind carrier no longer answers `folded` (got {(node['id'], method)!r}) "
        "— the two folded arms are no longer distinct, so (a) proves nothing")

    #: (b) TWO bare-kind carriers on one folded key: `ambiguous`, and NOTHING
    #: attaches. This is the uniqueness condition — drop it and the rung returns
    #: the first carrier, silently picking a winner between two colliders.
    colliders = [
        {"id": "o1", "name": "the plan doc", "kind": "other"},
        {"id": "o2", "name": "the plan doc", "kind": "other"},
    ]
    assert key_of(colliders[0]["name"]) == key_of(colliders[1]["name"]), (
        "this test's premise is gone: the two carriers no longer share one folded "
        "key, so they cannot collide on this rung")
    node, method = _find_existing_entity(colliders, "plan doc", "core:other")
    assert node is None, (
        f"two colliding bare-kind carriers attached {node['id']!r} through "
        "folded_bare — the rung is guessing which carrier was meant instead of "
        "holding it `ambiguous` (entity_blocking.py invariant 3, §4.4 I1 #11653)")
    assert method == "ambiguous", (
        f"two colliding bare-kind carriers reported {method!r}, not `ambiguous` — the "
        "uniqueness condition on the folded_bare arm is gone")


def test_the_capture_path_cannot_attach_on_a_bare_basename():
    """Pins refusal #3 AT THE CALL SITE — a basename never decides at capture time.

    ⛔ MEASURED before this test: `entity_blocking.attach_matches` documents that
    "no production caller passes ``complete=True`` today", and
    `_find_existing_entity` relies on exactly that — its `attach_matches(name,
    entities)` call omits the flag, so a basename carrier is never attached. NO
    test asserted it. Adding `complete=True` at that one call site left
    `tests/test_12295_entity_blocking.py tests/test_candidate_recall_11901.py` at
    71 passed, and `tests/test_extractor_v2.py tests/test_12047_entity_resolution.py`
    at 471 passed / 1 xfailed — zero reds — while `lib/config.py` then attached to
    a lone `server/config.py` carrier. The only related pin called the HELPER with
    an explicit `complete=False`, which cannot see a caller's default.

    A capture window is not the live population (`#2730` §6.7): one basename hit in
    a handful of rows proves nothing, and the false merge it would make is
    invisible and hard to undo. Both halves are asserted below — the shipped
    refusal, AND the fact that the helper still attaches when the caller certifies
    a complete population — so the first assertion cannot go vacuous by the helper
    silently refusing basenames altogether.
    """
    from tortoise.extractor_v2 import _find_existing_entity

    lone = [{"id": "o1", "name": "server/config.py", "kind": "core:other"}]
    node, method = _find_existing_entity(lone, "lib/config.py", "core:other")
    assert (node, method) == (None, "none"), (
        f"the capture path attached on a shared BASENAME (got {(node, method)!r}) — a "
        "capture window is not the complete population, so a lone carrier must never "
        "decide (entity_blocking.py invariant 3, #2730 §6.7)")

    #: The discriminator. Without it, a helper that had stopped attaching basenames
    #: at all would satisfy the assertion above and the refusal would be unpinned
    #: again from the other side — the cost invariant 3 deliberately pays.
    certified = attach_matches("lib/config.py", lone, complete=True)
    assert [(r["id"], r["basename_only"]) for r in certified] == [("o1", True)], (
        f"a COMPLETE population no longer attaches the shared basename (got {certified!r}) "
        "— refusal #3 then costs nothing, and the pin above proves nothing")
