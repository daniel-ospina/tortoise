"""#7983 — the READ LEDGER: the instrument `f` (the hot fraction) never had.

`docs/architecture/STORAGE-ARCHITECTURE.md` §17.4 closes the two-store arithmetic
except for two magnitudes. `f` — *the share of a tenant's stock the cache actually
holds* — is the split's **entire** saving (`(1 − f) × cache`), and a census of
this tree found nothing that could measure it: FalkorDB exposes no per-node
access statistics, the residency declaration is a fact about the projection's
WRITE work, `read_status.hit_count` is in flight and per request, and the
retrieval meter counts how MANY reads an org made, never WHICH bytes.

These tests pin the instrument's load-bearing properties — that `f` is a
division, that the zero-read mass IS the claim, and that the denominator cannot
be quietly shrunk:

MUTATION PROOF — each guard has been shown to MOVE (revert → verbatim pytest
output is in the PR body):

* **Let a window shrink the denominator** — fold only stock written inside the
  window → ``test_a_window_bounds_reads_and_never_shrinks_the_denominator`` RED
  (f would rise as the window shortens: the denominator error §17.4.2 records).
* **Let an unknown byte count be a zero** — treat ``nbytes is None`` as ``0`` →
  ``test_a_key_without_bytes_does_not_enter_the_byte_fraction`` RED (a byte
  fraction over a pretend denominator is not a measurement).
* **Drop reads outside the stock** — ignore a read the ledger never registered →
  ``test_unregistered_reads_are_counted_not_dropped`` RED.
* **Collapse the coordinate** — key rows by ``key`` alone →
  ``test_label_is_part_of_the_coordinate`` RED (``Subject.name`` and
  ``Object.name`` become one row, the fail-open ``declared_key`` forbids).
* **Let the bound read as quiet** — stop appending at the cap without a ``capped``
  line → ``test_the_size_bound_stops_recording_and_says_so`` RED.
* **Let the ledger break the read path** — re-raise an append error →
  ``test_a_failed_append_never_raises_into_the_read_path`` RED.
* **Stop recording reads from the funnel** — drop the call in
  ``sdk._tortoise_fts_query`` → ``test_the_funnel_records_each_returned_key`` RED.
  ⚠️ The header used to say ``sdk.tortoise_fts_query``: that name does not resolve
  on the class (it is in ``REMOVED_SDK_METHODS``, and ``hasattr`` is False) — the
  hook is ``_read_ledger.record_rows(label, rows)`` inside ``_tortoise_fts_query``
  (the method starts at sdk.py:45555; the hook is at sdk.py:46481).
* **Record the tag POPULATION a door scanned instead of the page it served** — drop
  the ``_record_reads=False`` at the ``search_knowledge(mode="tag")`` call site →
  ``test_the_list_and_tag_row_paths_feed_the_ledger`` RED (``p11`` — and the
  tombstone ``p10`` — are scanned and never served, so counting the population
  moves them from 0 to 2 and inflates each SERVED row to 3; measured 1 failed /
  67 passed).
* **Record the tag scan BEFORE dropping tombstones** — move the ``_ledger_record``
  above the ``include_retracted`` filter → the same test RED (`p10` is a retracted
  row the caller is never served; measuring it as read biases `f` HIGH).
* **Record the HEAD of the scan, or a SHORTER slice, instead of the page** —
  ``_ledger_record("Point", page[:1], …)`` / ``page[:2]`` on the tag door →
  ``test_the_list_and_tag_row_paths_feed_the_ledger`` RED, which is why the served
  tag page is THREE rows starting at ``offset=1``: a one- or two-row page cannot
  tell a truncated record from a faithful one.
* **Gate a record on ``hasMore``** — either door → the same test RED, because BOTH
  doors take a SECOND, TAIL page: the last page is served too, and leaving it
  unrecorded is the served-but-uncounted mass `f` must not have (`q5`, `p13`).
* **Record the CLAIM pool instead of the page** — record what
  ``_paginated_query`` scanned rather than its ``results`` → the same test RED
  (`q1`/`q4` are in the pool and in no page), which is why the claim leg is driven
  as ``offset=1, limit=2`` of five and not as one whole-population page.
* **Report the page as the population** — replace the ``total``/``hasMore`` envelope
  with ``len(results)`` → the same test RED (total 2 where the population is 5).
* **Drop the ``WHERE`` from the ``count(n)``** — or delete the terminal-status
  exclusion that puts the tombstone clause in it, or the kind filter that puts the
  `pointKind` clause in it → the same test RED: a retracted row (`q6`) or a
  different-kind row (`q7`) the caller asked to exclude would be counted into
  `total`.
* **Scope the count to the page** — append ``SKIP``/``LIMIT`` to the ``count(n)``
  query → the same test RED (`total` would report a page, not the population).
* **Guess ``hasMore`` from ``len(page) == limit``** → the same test RED on EITHER
  door, because both tail pages are exactly ``limit`` long and still close the walk.
* **Stop the tag accessor's own default arm recording** — delete the
  ``if _record_reads:`` hook in ``_query_points_by_tag`` →
  ``test_the_tag_accessor_default_arm_records_the_caller_arm`` RED.
* **Count the internal accessor as a caller read** — hook ``_get_point`` →
  ``test_the_list_and_tag_row_paths_feed_the_ledger`` RED (a written-but-never-read
  node reads as read), which is why the write paths may keep calling it.

⚠️ **The three names this file used to drive are RETIRED** (``query``,
``paginated_query``, ``query_points_by_tag`` — ``#4282``, no alias layer). The hooks
outlived them on the accessors they reached (``_query``, ``_paginated_query``,
``_query_points_by_tag``, ``_get_point``), and the bodies now drive the CALLER-FACING
doors that dispatch there, so a door that skips its accessor fails a test instead of
silently losing the hook (#14143 reddened this file precisely because the door names
moved and the test kept the old ones).

They run on the embedded carve-out (``TORTOISE_TEST_CARVE_OUT=1``) or a
``TORTOISE_DB_URI`` (``tests/conftest.py`` session gate).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

import pytest

from tortoise import read_ledger
from tortoise import record_projection as rp
from tortoise.read_ledger import (
    KEY_FIELDS,
    LEDGER_FLAG_ENV,
    LEDGER_MAX_BYTES_ENV,
    LEDGER_PATH_ENV,
    fold,
    hot_fraction,
    record_read,
    record_stock,
    row_key,
)

ROOT = Path(__file__).resolve().parents[1]


def _no_embedder(monkeypatch):
    """The dense leg cannot run — the #2573/#2898 degrade class."""
    from tortoise.embeddings import EmbeddingModel

    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, load_timeout=None: None))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """An isolated ledger file per test — no test can read another's window."""
    path = tmp_path / "read_ledger.jsonl"
    monkeypatch.setenv(LEDGER_PATH_ENV, str(path))
    return path


# ── `f` is a DIVISION ───────────────────────────────────────────────────────


def test_f_is_a_division_with_its_zero_read_mass(ledger):
    """f, both denominators, and the mass the split is actually paid for."""
    for key, nbytes in (("p1", 1000), ("p2", 1000), ("p3", 1000), ("p4", 1000)):
        record_stock("Point", key, nbytes=nbytes)
    record_read("Point", "p1")

    f = hot_fraction(fold(ledger))
    assert f.stock_keys == 4 and f.read_keys == 1
    assert f.f_keys == pytest.approx(0.25)
    assert f.stock_bytes == 4000 and f.read_bytes == 1000
    assert f.f_bytes == pytest.approx(0.25)
    # THE CLAIM, stated as bytes: three quarters of the stock costs RAM and was
    # never read in the window.
    assert f.zero_read_keys == 3
    assert f.zero_read_bytes == 3000


def test_no_reads_at_all_is_f_zero_not_f_missing(ledger):
    """A ledger that observed nothing but reads has to say `0`, not `n/a`.

    That is the honest reading of "the stock exists and none of it was read
    inside the window"; the WINDOW is what the caller must state alongside it.
    """
    record_stock("Point", "p1", nbytes=10)
    f = hot_fraction(fold(ledger))
    assert f.f_keys == 0.0
    assert f.f_bytes == 0.0
    assert f.zero_read_bytes == 10


def test_an_empty_stock_has_no_fraction(ledger):
    f = hot_fraction(fold(ledger))
    assert f.stock_keys == 0
    assert f.f_keys is None and f.f_bytes is None


# ── the DENOMINATOR cannot be quietly shrunk ────────────────────────────────


def test_a_window_bounds_reads_and_never_shrinks_the_denominator(ledger):
    """An old read exits the NUMERATOR; the key never exits the DENOMINATOR.

    Otherwise f would rise as the window shortens — a cache would look hotter
    the less it was observed, which is the denominator error §17.4.2 records
    three times in this very document.
    """
    record_stock("Point", "old", nbytes=500, at="2026-01-01T00:00:00+00:00")
    record_stock("Point", "new", nbytes=500, at="2026-10-17T00:00:00+00:00")
    record_read("Point", "old", at="2026-01-02T00:00:00+00:00")
    record_read("Point", "new", at="2026-10-17T12:00:00+00:00")

    whole = hot_fraction(fold(ledger))
    assert (whole.stock_keys, whole.read_keys) == (2, 2)

    windowed = hot_fraction(fold(ledger, window_days=7, now=datetime(2026, 10, 17, 13, tzinfo=UTC)))
    assert windowed.stock_keys == 2, "the stock is everything that EXISTS"
    assert windowed.read_keys == 1, "only the in-window read counts"
    assert windowed.stock_bytes == 1000 and windowed.read_bytes == 500


def test_unregistered_reads_are_counted_not_dropped(ledger):
    """A read of a key outside the stock is a HOLE, and it is reported."""
    record_stock("Point", "known", nbytes=100)
    record_read("Point", "known")
    record_read("Point", "never-registered")

    f = hot_fraction(fold(ledger))
    assert f.stock_keys == 1 and f.read_keys == 1
    assert f.unregistered_reads == 1


def test_a_key_without_bytes_does_not_enter_the_byte_fraction(ledger):
    """`bytes=None` is NOT zero — the key fraction still counts it."""
    record_stock("Point", "sized", nbytes=900)
    record_stock("Point", "unsized")
    record_read("Point", "unsized")

    f = hot_fraction(fold(ledger))
    assert f.stock_keys == 2 and f.f_keys == pytest.approx(0.5)
    assert f.bytes_known_fraction == pytest.approx(0.5)
    assert f.stock_bytes == 900  # only the sized key
    assert f.read_bytes == 0  # the read key has no byte figure
    # `f_bytes` is 0.0 over its own sub-population — and it is NOT a reading of
    # the reads, because the one key that WAS read carries no bytes. The flag is
    # what stops that 0.0 being quoted as `f`.
    assert f.f_bytes == 0.0
    assert f.f_bytes_qualified is False

    # …and with NO sized key at all there is no byte fraction to quote — a
    # distinct ledger, because a byte fraction is a property of its own keys.
    other = ledger.with_name("no-bytes.jsonl")
    record_stock("Point", "another-unsized", path=other)
    f2 = hot_fraction(fold(other))
    assert f2.stock_keys == 1
    assert f2.f_bytes is None and f2.bytes_known_fraction == 0.0


# ── the coordinate ─────────────────────────────────────────────────────────


def test_a_read_recorded_before_its_stock_still_counts(ledger):
    """File order must not decide the answer.

    Reads accumulate from the moment the flag is set while a stock census is a
    separate, later step — so the natural order is read-first. A single-pass fold
    would drop that read and report the key as "never read", moving `f` in the
    FLATTERING direction (more zero-read mass = a bigger claimed saving).
    """
    record_read("Point", "p1", at="2026-10-17T00:00:01+00:00")
    record_stock("Point", "p1", nbytes=1000, at="2026-10-17T00:00:02+00:00")

    folded = fold(ledger)
    assert folded.rows[(None, "Point", "p1")].read_count == 1
    f = hot_fraction(folded)
    assert f.f_keys == 1.0 and f.zero_read_bytes == 0
    assert f.unregistered_reads == 0


def test_a_read_for_a_key_never_registered_still_reports_unregistered(ledger):
    """The join is per ident — an absent stock row stays a hole, not a pass."""
    record_read("Point", "ghost")
    record_stock("Point", "real", nbytes=10)
    folded = fold(ledger)
    assert folded.unregistered_reads == 1
    f = hot_fraction(folded)
    assert f.read_keys == 0 and f.zero_read_keys == 1


def test_a_subject_row_keyed_only_by_name_is_unresolved_not_mis_keyed(ledger):
    """`Subject`/`Object` are keyed by `id` in the record; a name-only row is a HOLE.

    The name is a MUTABLE natural key since #3590/#9881, so the record's
    coordinate is the stable `id`. Recording such a row under `name` would put it
    outside the stock coordinate and leave the real key at `read_count = 0` —
    silently inflating the zero-read mass for exactly the labels the label
    coordinate exists for, and the flattering direction is the wrong direction
    for a measurement. It is counted instead.
    """
    assert row_key("Subject", {"name": "acme", "content": "x"}) is None
    assert row_key("Subject", {"name": "acme", "id": "abc"}) == "abc"
    recorded = read_ledger.record_rows("Subject", [{"name": "acme", "content": "x"}])
    assert recorded == 0
    assert fold(ledger).unresolved_reads == 1


def test_the_fts_hit_shape_is_addressable_for_object_and_subject(ledger):
    """#9948 review P3 — this module said the OPPOSITE, and it was false.

    The comment carried across the #9881 key move read *"an FTS `Object` row
    carries neither its `id` nor its `name` in the hit shape"*, which told an
    operator that roughly the whole Subject/Object funnel is an unavoidable hole
    — and it is not, in either direction:

      * `search_engine.SearchResult.to_dict()` ALWAYS emits `id` and never emits
        `name` (measured: the dict's keys are content/eventId/id/match_source/
        point_kind/relationships/sessionId/similarity/snippet/sourcePath/
        summary/topics), and
      * `sdk`'s FTS leg records exactly those dicts (`out = [r.to_dict() …]` →
        `read_ledger.record_rows(label, rows)`), so under the pre-#9881
        `Object/Subject → name` contract EVERY such row was unresolved while
        under the id contract they all resolve.

    ⛔ #15702 slice 2 moved the unaddressable example one property over: every
    canonical label keys on `id` now, `Source` included, and a funnel hit
    carries one — so the label that is genuinely not addressable in this shape
    is a `:Source` row carrying only its `url` (the pre-slice-2 identity, which
    a door-written node still has but which no longer keys the record). That is
    a wiring gap (#8877), not a property of the labels.

    Non-vacuity: with the pre-fix map (`Object`/`Subject → name`) the two
    `row_key` assertions return `None` and the fold counts 2 unresolved — this
    test fails, which is the point.
    """
    from tortoise.search_engine import SearchResult

    def hit(node_id: str) -> dict:
        """The funnel's own row shape, built by the class the funnel builds."""
        return SearchResult(
            id=node_id, content="acme", point_kind="object",
            relationships=[], topics=[],
        ).to_dict()

    object_hit = hit("o1")
    assert "id" in object_hit and "name" not in object_hit, object_hit

    assert row_key("Object", object_hit) == "o1"
    assert row_key("Subject", hit("s1")) == "s1"
    assert read_ledger.record_rows("Object", [object_hit]) == 1
    assert fold(ledger).unresolved_reads == 0, (
        "an FTS Object/Subject hit was counted as UNRESOLVED — its contract key "
        "is the `id` the hit always carries"
    )

    # …and the label that genuinely is not addressable in this shape, so the
    # report's remaining warning keeps a true example.
    assert row_key("Source", hit("d1")) == "d1", (
        "a funnel hit's `id` IS the Source's contract key since #15702 slice 2")
    # …and the shape that is genuinely unaddressable: a Source row with only
    # the lookup property and no identity.
    assert row_key("Source", {"url": "https://x/y"}) is None


def test_the_ledger_file_is_created_unreadable_to_others(ledger):
    """It holds tenant identifiers — 0600 on create, not the umask's default."""
    record_stock("Subject", "acme", nbytes=10)
    assert (ledger.stat().st_mode & 0o777) == 0o600


def test_a_batch_is_one_append(ledger, monkeypatch):
    """The instrument may not slow the path it measures: ONE write per batch."""
    writes: list[bytes] = []
    real_write = read_ledger.os.write

    def counting(fd, blob):
        writes.append(blob)
        return real_write(fd, blob)

    monkeypatch.setattr(read_ledger.os, "write", counting)
    read_ledger.record_rows("Point", [{"id": f"p{i}"} for i in range(200)])
    assert len(writes) == 1
    # All 200 lines landed in that one write; none of the keys was ever
    # registered as stock, so every one is a reported hole.
    assert fold(ledger).unregistered_reads == 200


def test_rotation_restarts_recording(ledger, monkeypatch):
    """The cap is a warn-once latch on the FILE, never a permanent stop.

    The warning tells an operator to rotate the ledger. If the latch outlived
    the file, the rotated ledger would record nothing for the rest of the
    process and its first report would read `f = 0` — "nothing has been read
    since we started watching" misread as "nothing is read".
    """
    monkeypatch.setattr(read_ledger, "_max_bytes", lambda: 400)
    for i in range(50):
        read_ledger.record_stock("Point", f"p{i}", nbytes=10, path=ledger)
    assert fold(ledger).capped is True  # the cap fired and said so
    # ── rotate: the operator truncates/replaces the file ────────────────────
    ledger.write_text("")
    assert read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger) is True
    assert read_ledger.record_read("Point", "p1", path=ledger) is True
    assert fold(ledger).rows[(None, "Point", "p1")].read_count == 1


def test_an_existing_world_readable_ledger_is_tightened(ledger):
    """0600 on create cannot tighten an inode that already exists."""
    ledger.write_text("")  # created by the OS default mode here
    os.chmod(ledger, 0o644)
    read_ledger.record_stock("Subject", "acme", nbytes=10, path=ledger)
    assert (ledger.stat().st_mode & 0o777) == 0o600


def test_an_operator_is_recorded_as_a_point():
    """`operator` is a caller-facing alias, not a graph label.

    Operators are `:Point` nodes with `is_operator = true`. Recording them under
    `("Operator", id)` would be a coordinate the stock (registered as `Point`)
    can never join, so their reads would land in `unregistered` and the nodes
    would stay in the never-read mass — the flattering direction.
    """
    assert read_ledger.label_for_entity_type("operator") == "Point"
    assert read_ledger.label_for_entity_type("document") == "Source"
    # …and the aliases land on a label the key contract knows.
    assert "Point" in read_ledger.KEY_FIELDS
    assert "Source" in read_ledger.KEY_FIELDS
    # Every other caller-facing type is its own label.
    for et in ("point", "event", "subject", "object", "source"):
        assert read_ledger.label_for_entity_type(et) == et.capitalize()


@pytest.fixture
def hooked_sdk(ledger, monkeypatch):
    """An SDK whose store is a stub, with the ledger flag ON.

    The three structural read paths are ordinary SDK methods over
    `proj.g.query(...).result_set`, so a stub projection is enough to prove the
    HOOK fires — which is the part that rots silently if a path is refactored.

    ⚠️ THE STUB MODELS FOUR THINGS, AND NAMES THE REST AS NOT ITS JOB:
    `SKIP $skip`/`LIMIT $limit`, the `count(n)` population **after the same
    WHERE**, the terminal-status exclusion, and the kind filter
    (`n.pointKind = $kind`; the `IN [...]` form is the multi-spelling arm of the
    same clause and cannot be reached here — see the expansion note below) — each
    is a clause the
    production code builds into BOTH the count and the page query, so the
    envelope a paged read reports can disagree with the page it serves if either
    drops one. What it does NOT model is the kind EXPANSION:
    `_read_filter_kinds` is stubbed to the identity, so an expansion bug
    (descendants / equivalents / stored spellings) is a separate surface and
    out of scope here — this fixture pins the FILTER, not the expansion. Nor
    does it model property or operator-scope predicates. A stub cannot be a
    query engine; the boundary is stated so it is not mistaken for coverage.
    """
    from tortoise import sdk as sdk_module
    from tortoise.live import TERMINAL_EXCLUDED_STATUSES

    class _Res:
        def __init__(self, rows):
            self.result_set = rows

    class _Graph:
        rows: ClassVar[list] = []

        def query(self, cypher, params=None, **kwargs):
            params = params or {}
            rows = self.rows
            # THE CLAIM QUERY'S `WHERE` IS PART OF THE QUESTION. Production builds
            # it (kind filters + the terminal-status exclusion) and hands it to
            # BOTH the `count(n)` and the page query, so the stub models the one
            # clause this test can carry rows for. Without it, `count(n)` answers
            # "however many rows the stub holds" and the population a paged read
            # reports can never disagree with the page it serves — which is what
            # `total`/`hasMore` exist to prevent.
            if "n.status <> 'retracted'" in cypher:
                rows = [
                    r for r in rows
                    if r.get("status", "live") not in TERMINAL_EXCLUDED_STATUSES
                    and not r.get("outdated")
                ]
            if "n.pointKind = $kind" in cypher:
                rows = [r for r in rows if r.get("pointKind") == params.get("kind")]
            elif "n.pointKind IN" in cypher:
                wanted = {
                    v for k, v in params.items() if k == "kind" or k.startswith("kind_")
                }
                rows = [r for r in rows if r.get("pointKind") in wanted]
            # ⛔ THE COUNT IS SLICED HERE TOO — AFTER the WHERE, and through the
            # same `SKIP`/`LIMIT` the page query carries. A count answered before
            # the slice would report the whole population for a page-scoped count
            # query, which is the "page reported as the population" fault this
            # stub exists to make visible.
            if "SKIP $skip" in cypher:
                skip = int(params.get("skip") or 0)
                limit = params.get("limit")
                rows = rows[skip:(skip + int(limit)) if limit is not None else None]
            if "count(n)" in cypher:
                return _Res([[len(rows)]])
            return _Res([(dict(row),) for row in rows])

    class _Proj:
        g = _Graph()

    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    inst = sdk_module.TortoiseSDK.__new__(sdk_module.TortoiseSDK)
    monkeypatch.setattr(inst, "_get_proj", lambda: _Proj, raising=False)
    monkeypatch.setattr(inst, "_expand_kind", lambda kind: [kind], raising=False)
    # The kind EXPANSION is a separate surface (see this fixture's docstring);
    # the FILTER it feeds is what the paged read's assertions need intact.
    monkeypatch.setattr(inst, "_read_filter_kinds", lambda kind: [kind], raising=False)
    return inst, _Graph


def test_the_list_and_tag_row_paths_feed_the_ledger(hooked_sdk):
    """A hook that is not exercised is a hook that will be lost in a refactor.

    ⛔ THESE ARE THE ARMS THIS BODY DRIVES — `list_knowledge(kind="claim")`,
    `search_knowledge(mode="tag")` and `_get_point`'s INTERNAL arm — and NOT the
    whole caller-facing set. `_ledger_record` is called from twelve sites in
    `tortoise/sdk.py`, and the paragraph below names the hooked reads left
    unexercised, so a title claiming "the caller-facing row paths" would claim that
    complete set; this one names the arms instead (#14073 review, P3). It used to
    drive `query()`, `paginated_query()` and `query_points_by_tag()`, and all
    three were RETIRED outright by `#4282` (`sdk_retired.py`: no alias layer, the
    old names do not resolve) — which is what reddened this file on main. The
    hooks outlived the names: they sit on the accessors those methods reached,
    and the surviving public doors dispatch to them.

    * `list_knowledge(kind="claim")` → `_paginated_query` → ONE read event per
      returned key — no fewer (a missed record inflates the never-read mass,
      which flatters the split) and no more (a double record overstates how many
      reads a key gets, the same class of wrong as a lost one). Driven as a REAL
      PAGE over a bigger population (`offset=1, limit=2` of five), plus a TAIL
      call where `hasMore` is False, so a record that captures the pool the page
      was sliced from — or is gated on `hasMore`, leaving the last page uncounted
      — is visible (`sdk.py:30462`, envelope at `:30464`);
    * `search_knowledge(mode="tag")` → `_query_points_by_tag(_record_reads=False)`
      → ONE event for the page it SERVES: never the tag population it sliced it
      from (#7983: recording the population biases `f` HIGH, the direction that
      removes the split's saving), never a TOMBSTONE it dropped before serving
      (sdk.py:30905-30906 filters `status != "retracted"` BEFORE the slice), and
      never the HEAD of the scan — or a shorter slice — standing in for it;
    * `_get_point` records NOTHING **on its internal arm** (`served_out is None`,
      `sdk.py:30557`) — the accessor the write paths use, so counting it would
      mark a written-but-never-read node as read. ⚠️ Its OTHER arm
      (`served_out` given — the opt-in caller-facing read, `#12941`) is not
      driven here, so this test pins the internal arm only.
      (Its public spelling `get_point` is not on the class at all: it is in
      `sdk_retired.REMOVED_SDK_METHODS`, a DIFFERENT registry from the
      `RETIRED_SDK_METHODS` map the other three are in — which is exactly why
      `retirement_hint` answers for them and returns `None` for this one, leaving
      the caller only the interpreter's "Did you mean: '_get_point'".)

    The other hooked SDK paths in §17.4.6 are not exercised here, and neither are
    the two NON-SDK hooks (the session-start read, and the MCP tag tool's served
    page): deleting any of those calls leaves this file green, no test drives
    them, and §17.4.6 names the set. The former name
    (`test_every_row_returning_read_path_feeds_the_ledger`) promised coverage it
    did not have, so the claim is narrowed to what the body drives rather than
    the guard being trusted on its title.
    """
    inst, graph = hooked_sdk
    # The keys must exist as STOCK first, or every read is (correctly) reported
    # as `unregistered` and there is no row to count on.
    for key in (
        "q1", "q2", "q3", "q4", "q5", "q6", "q7",
        "p7", "p8", "p9", "p10", "p11", "p12", "p13",
    ):
        record_stock("Point", key, nbytes=100)

    # THE CLAIM LIST IS THE OTHER PAGED DOOR, so it is driven as a REAL PAGE over
    # a bigger population. `q1` is skipped by `offset`, `q4` is never in a page,
    # `q6` is RETRACTED (in the stub's table, NOT in the population — the
    # terminal exclusion is part of the count's `WHERE`) and `q7` is a DIFFERENT
    # KIND (also in the table, also not in the population — the kind filter is the
    # other half of the same `WHERE`). Both tail pages are exactly `limit` long,
    # so `hasMore` cannot be guessed from `len(page) == limit`.
    graph.rows = [
        {"id": "q1", "pointKind": "claim"},
        {"id": "q2", "pointKind": "claim"},
        {"id": "q3", "pointKind": "claim"},
        {"id": "q4", "pointKind": "claim"},
        {"id": "q5", "pointKind": "claim"},
        {"id": "q6", "pointKind": "claim", "status": "retracted"},
        {"id": "q7", "pointKind": "observation"},
    ]
    mid = inst.list_knowledge("claim", point_kind="claim", offset=1, limit=2)
    assert [r["id"] for r in mid["results"]] == ["q2", "q3"]
    assert mid["total"] == 5 and mid["hasMore"] is True
    tail = inst.list_knowledge("claim", point_kind="claim", offset=4, limit=1)
    assert [r["id"] for r in tail["results"]] == ["q5"]
    assert tail["total"] == 5 and tail["hasMore"] is False

    # THE TAG SCAN CARRIES EVERY HAZARD ON PURPOSE:
    #   * `p10` is a TOMBSTONE, ahead of the page in scan order — a door that
    #     records before applying `include_retracted` shows up as `p10: 1`;
    #   * `p11` is scanned and never served (the `offset=1` page starts after
    #     it) — recording the POPULATION shows up as `p11: 1`;
    #   * the served page is THREE rows in the MIDDLE of the scan, so it is
    #     neither the whole scan nor its head: `page[:1]` leaves `p12`/`p9` at
    #     0, and `page[:2]` leaves `p9` at 0 (a one- or two-row page cannot tell
    #     a truncated record from a faithful one);
    #   * and a SECOND call takes the TAIL page, where `hasMore` is False — a
    #     record gated on `hasMore` would leave the last page served and
    #     unrecorded, which is the served-but-uncounted mass `f` must not have.
    #     `p13` is that witness.
    graph.rows = [
        {"id": "p10", "status": "retracted"},
        {"id": "p11"},
        {"id": "p8"},
        {"id": "p12"},
        {"id": "p9"},
        {"id": "p13"},
    ]
    served = inst.search_knowledge(mode="tag", tag="t", offset=1, limit=3)
    assert served["results"] == [{"id": "p8"}, {"id": "p12"}, {"id": "p9"}]
    assert served["hasMore"] is True
    # `total` describes the population the caller ASKED for: the tombstone is
    # dropped BEFORE the slice (sdk.py:30905-30907), so 5, not 6.
    assert served["total"] == 5

    tail = inst.search_knowledge(mode="tag", tag="t", offset=4, limit=1)
    assert tail["results"] == [{"id": "p13"}]
    assert tail["hasMore"] is False, "the tail page is SERVED, so it must be recorded"

    graph.rows = [{"id": "p7"}]
    assert inst._get_point("p7") == {"id": "p7"}

    folded = fold()
    counts = {k[2]: row.read_count for k, row in folded.rows.items()}
    # `p7` stays at ZERO: `_get_point` is the internal accessor the write paths
    # use, so it must record NOTHING — if it ever starts recording, a
    # written-but-never-read node looks read and `f` is biased HIGH. `q1`, `q4`,
    # `p10` and `p11` stay at ZERO for the opposite reason — they were scanned
    # and NOT served (a skipped row, a row outside every page, a tombstone, and
    # the tag row the first page skipped). `q5` and `p13` are 1 even though
    # their pages closed the walk (`hasMore == False`): the TAIL PAGE IS SERVED.
    assert counts == {
        "q1": 0, "q2": 1, "q3": 1, "q4": 0, "q5": 1, "q6": 0, "q7": 0,
        "p7": 0, "p8": 1, "p9": 1,
        "p10": 0, "p11": 0, "p12": 1, "p13": 1,
    }
    assert folded.unresolved_reads == 0


def test_the_tag_accessor_default_arm_records_the_caller_arm(hooked_sdk):
    """The accessor's OWN default still records — the flag is what protects `f`.

    `_query_points_by_tag` declares ``_record_reads: bool = True`` and its
    docstring says recording is right for the SDK caller and wrong for the
    paginated caller that receives one page. ⚠️ No in-repo PRODUCTION caller takes
    the default today — both of those pass ``_record_reads=False``
    (``search_knowledge``'s tag arm at sdk.py:30893, and
    ``mcp_server``'s at ``tortoise/mcp_server.py:5135``) — so this pins the
    ACCESSOR'S CONTRACT rather than a live path, which is exactly the contract
    its docstring states and the one a future caller relies on when it decides
    it must pass the flag.
    """
    inst, graph = hooked_sdk
    record_stock("Point", "p8", nbytes=100)
    record_stock("Point", "p9", nbytes=100)

    graph.rows = [{"id": "p8"}, {"id": "p9"}]
    assert [r["id"] for r in inst._query_points_by_tag("t")] == ["p8", "p9"]
    counts = {k[2]: row.read_count for k, row in fold().rows.items()}
    assert counts == {"p8": 1, "p9": 1}, (
        "the default arm records the population it RETURNS; only the paginated "
        "caller suppresses it with the flag"
    )


def test_the_ledger_module_is_not_imported_when_the_flag_is_off():
    """ "Off by default" must mean NOT IMPORTED, not "imported and idle".

    Checked in a subprocess because any earlier test may have imported it: the
    claim is about a deployment that never sets the flag, not about this process.
    """
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, tortoise.sdk; print('tortoise.read_ledger' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "TORTOISE_READ_LEDGER": ""},
        cwd=str(ROOT),
        check=True,
    )
    assert out.stdout.strip() == "False", out.stderr


def test_label_is_part_of_the_coordinate(ledger):
    """One name, two labels, two rows — the `declared_key` rule, for `f`."""
    record_stock("Subject", "acme", nbytes=10)
    record_stock("Object", "acme", nbytes=10)
    record_read("Subject", "acme")

    f = hot_fraction(fold(ledger))
    assert f.stock_keys == 2 and f.read_keys == 1
    assert f.f_keys == pytest.approx(0.5)


def test_key_fields_match_the_record_identity_contract():
    """The ledger's key map is the RECORD's `node_identity.key_property`.

    One home beats a copy: if the record's contract changes, this test fails
    rather than the ledger silently recording a key nobody can join on.
    """
    # ⚠️ Through `key_properties()`, which walks the WHOLE migration chain and
    # takes the LAST declaration — a single-file parse (what this test used to
    # do) reported the pre-move contract after #9881 re-declared Object/Subject
    # as `id` in a FORWARD migration, so the ledger and its pin agreed on a key
    # the database no longer held.
    assert rp.key_properties() == KEY_FIELDS


def test_row_key_resolves_each_label_and_reports_the_unaddressable():
    assert row_key("Point", {"id": "p1"}) == "p1"
    assert row_key("Event", {"id": "e1", "eventId": "e1"}) == "e1"
    # #9881: a Subject's contract key is its id, not its (mutable) name.
    assert row_key("Subject", {"id": "s1", "name": "acme"}) == "s1"
    # #15702 slice 2: a Source's contract key is its immutable `id`; `url` is
    # the mutable lookup property, so a url-only row is NOT addressable.
    assert row_key("Source", {"id": "src_1", "url": "https://x/y"}) == "src_1"
    assert row_key("Source", {"url": "https://x/y"}) is None
    # A row carrying no key at all is not silently dropped: it is `None`, which
    # the fold counts as unresolved rather than as a read of nothing.
    assert row_key("Point", {"content": "no key here"}) is None


# ── failure directions ─────────────────────────────────────────────────────


def test_the_size_bound_stops_recording_and_says_so(ledger, monkeypatch):
    """A capped ledger is TRUNCATED, never quiet."""
    monkeypatch.setenv(LEDGER_MAX_BYTES_ENV, "300")
    for i in range(40):
        record_stock("Point", f"p{i}", nbytes=1)
        record_read("Point", f"p{i}")
    assert ledger.exists()
    lines = [json.loads(line) for line in ledger.read_text().splitlines() if line]
    assert any(line["event"] == read_ledger.EVENT_CAPPED for line in lines)
    assert ledger.stat().st_size < 2000, "the bound held"
    assert fold(ledger).capped is True


def test_a_failed_append_never_raises_into_the_read_path(tmp_path):
    """A measurement may not break the thing it measures."""
    # A directory is not appendable — the write fails, the caller does not.
    d = tmp_path / "not-a-file"
    d.mkdir()
    assert read_ledger.record_read("Point", "p1", path=d) is False
    assert read_ledger.record_rows("Point", [{"id": "p1"}], path=d) == 0


def test_a_row_with_no_key_is_counted_as_unresolved_not_dropped(ledger):
    """A read the ledger cannot ADDRESS is a hole, and it is published as one.

    Dropping it silently would let the report claim a completeness it never had:
    the row was returned by a read, it simply has no coordinate to record.
    """
    recorded = read_ledger.record_rows("Point", [{"id": "p1"}, {"content": "no key on this row"}])
    assert recorded == 1
    folded = fold(ledger)
    assert folded.stock_keys == 0  # nothing was registered as stock
    assert folded.unresolved_reads == 1
    assert folded.unregistered_reads == 1  # the resolvable read, not registered
    kinds = {json.loads(line)["event"] for line in ledger.read_text().splitlines()}
    assert read_ledger.EVENT_UNRESOLVED in kinds


def test_a_torn_line_is_skipped_and_counted(ledger):
    record_stock("Point", "p1", nbytes=10)
    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    folded = fold(ledger)
    assert folded.lines_skipped == 1
    assert folded.stock_keys == 1


# ── the funnel that feeds it ───────────────────────────────────────────────


class TestTheReadFunnel:
    def test_the_funnel_records_each_returned_key(self, sdk_factory, ledger, monkeypatch):
        monkeypatch.setenv(LEDGER_FLAG_ENV, "1")
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            created = sdk._create_point("statement", "alpha beta gamma waves")
            read_ledger.record_stock("Point", created["id"], nbytes=1672)
            rows = sdk._tortoise_fts_query("alpha", limit=5)
            assert rows
            folded = fold(ledger)
            assert folded.stock_keys == 1
            assert folded.rows[(None, "Point", created["id"])].read_count >= 1
            f = hot_fraction(folded)
            assert f.f_keys == 1.0 and f.f_bytes == 1.0
        finally:
            sdk.close()

    def test_the_ledger_writes_nothing_with_the_flag_off(self, sdk_factory, ledger, monkeypatch):
        monkeypatch.delenv(LEDGER_FLAG_ENV, raising=False)
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            rows = sdk._tortoise_fts_query("alpha", limit=5)
            assert rows
            assert not ledger.exists(), "off means off — not one line is written"
        finally:
            sdk.close()

    def test_the_answer_is_byte_identical_with_the_ledger_on(
        self, sdk_factory, ledger, monkeypatch
    ):
        """The instrument may not change what it measures."""
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            monkeypatch.delenv(LEDGER_FLAG_ENV, raising=False)
            off = sdk._tortoise_fts_query("alpha", limit=5)
            monkeypatch.setenv(LEDGER_FLAG_ENV, "1")
            on = sdk._tortoise_fts_query("alpha", limit=5)
            # The WHOLE row, not two fields: a hook that added, dropped or
            # mutated any key would still pass an id/content comparison, and the
            # claim this test names is byte-identity.
            assert json.dumps(off, sort_keys=True, default=str) == json.dumps(
                on, sort_keys=True, default=str
            )
        finally:
            sdk.close()


def test_the_cli_reports_f_with_its_window(ledger, capsys):
    record_stock("Point", "p1", nbytes=100)
    record_stock("Point", "p2", nbytes=100)
    record_read("Point", "p1")
    rc = read_ledger._main(["--ledger", str(ledger), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["f_keys"] == pytest.approx(0.5)
    assert payload["zero_read_bytes"] == 100
    assert payload["window_started"] is None


def test_a_missing_ledger_is_not_an_empty_reading(tmp_path, capsys):
    """`stock 0 keys` from a path typo reads exactly like "nothing registered"."""
    rc = read_ledger._main(["--ledger", str(tmp_path / "absent.jsonl")])
    assert rc == 2
    out = capsys.readouterr().out
    assert "no ledger at" in out
    assert "stock" not in out


def test_a_torn_line_is_counted_and_reported(ledger, capsys):
    """A half-written line is a LOST EVENT, not a quiet one."""
    record_stock("Point", "p1", nbytes=100)
    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write('{"at": "2026-10-17T00:00:00+00:00", "event": "st')  # torn
    rc = read_ledger._main(["--ledger", str(ledger)])
    assert rc == 0
    assert "1 unreadable line(s) skipped" in capsys.readouterr().out


def test_a_second_cap_on_a_rotated_ledger_still_says_so(ledger, monkeypatch):
    """Rotation must not silence the marker: the SECOND cap has to report too.

    Otherwise a rotated ledger that fills again stops recording with
    `capped: false` — a truncated window reported as a quiet one.
    """
    monkeypatch.setattr(read_ledger, "_max_bytes", lambda: 400)
    for i in range(50):
        read_ledger.record_stock("Point", f"p{i}", nbytes=10, path=ledger)
    assert fold(ledger).capped is True
    ledger.write_text("")  # rotate
    for i in range(50):
        read_ledger.record_stock("Point", f"q{i}", nbytes=10, path=ledger)
    assert fold(ledger).capped is True, "the second cap must write its own marker"


def test_a_corrupt_bytes_value_is_a_skipped_line_not_a_crash(ledger):
    """A hand-edited field must not take the report down.

    The module's contract is that a bad line is COUNTED (`lines_skipped`) and the
    window declared incomplete — not that one non-numeric `bytes` raises out of
    `fold()` and out of the CLI.
    """
    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger)
    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write(
            '{"at":"2026-01-01T00:00:00+00:00","event":"stock","label":"Point","key":"p2","bytes":"lots"}\n'
        )
    folded = fold(ledger)
    assert folded.stock_keys == 2, "the EVENT is not lost: both keys are registered"
    assert folded.rows[(None, "Point", "p2")].nbytes is None, "unknown width, not a zero"
    assert folded.lines_skipped == 0, "the line itself was readable"
    assert hot_fraction(folded).bytes_known_stock_keys == 1, (
        "the byte denominator reports its own coverage rather than absorbing the field"
    )


def test_each_store_target_gets_its_own_default_ledger(tmp_path, monkeypatch):
    """Two stores on one host must not share a default ledger.

    `resolve_db_path()` has no local file for a server URI and falls through to
    the embedded default, so a path derived from run name alone would pool every
    graph into one file with `tenant = None` — and `fold` would union their stocks
    and read sets, biasing `f` DOWN (the flattering direction).
    """
    monkeypatch.delenv("TORTOISE_READ_LEDGER_PATH", raising=False)
    import tortoise.config as config

    monkeypatch.setattr(config, "resolve_db_path", lambda *a, **k: tmp_path / "graph.db")
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:@localhost:6379/one")
    first = read_ledger.ledger_path()
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:@localhost:6379/two")
    second = read_ledger.ledger_path()
    assert first != second, "two targets, two files"
    assert first.parent == second.parent == tmp_path
    # A shared SERVER holds many graphs and `graph_name=` never reaches
    # `resolve_db_path()`, so the env names the graph when a deployment states it.
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:@localhost:6379/one")
    monkeypatch.setenv("TORTOISE_GRAPH_NAME", "graph-a")
    graph_a = read_ledger.ledger_path()
    monkeypatch.setenv("TORTOISE_GRAPH_NAME", "graph-b")
    assert read_ledger.ledger_path() != graph_a, "two graphs on one server, two files"
    monkeypatch.delenv("TORTOISE_GRAPH_NAME", raising=False)

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    embedded = read_ledger.ledger_path()
    assert embedded != first, "the embedded store is its own target"
    assert read_ledger.ledger_path() == embedded, "and it is STABLE across calls"


def test_f_is_folded_per_tenant(ledger):
    """`f` is a PER-TENANT ratio: `(1 − f) × cache` is one tenant's saving.

    A ledger that unions tenants answers a question nobody asked, and no field
    said which tenant the number described.
    """
    for tenant in ("a", "b"):
        for i in range(4):
            read_ledger.record_stock(
                "Point", f"{tenant}{i}", nbytes=10, tenant_id=tenant, path=ledger
            )
    read_ledger.record_rows("Point", [{"id": "a0"}, {"id": "a1"}], tenant_id="a", path=ledger)
    read_ledger.record_rows("Point", [{"id": "b0"}], tenant_id="b", path=ledger)

    a = hot_fraction(fold(ledger, tenant="a"))
    b = hot_fraction(fold(ledger, tenant="b"))
    assert (a.stock_keys, a.read_keys) == (4, 2)
    assert (b.stock_keys, b.read_keys) == (4, 1)
    assert a.f_keys == 0.5 and b.f_keys == 0.25
    both = hot_fraction(fold(ledger))
    assert both.stock_keys == 8, "no filter still folds the whole file"


def test_the_report_names_the_files_own_start(ledger, capsys):
    """A rotated ledger must not read as a long, quiet window.

    Rotation restarts the file, and the only evidence of the earlier window left
    behind is that the earliest event is recent. The report has to say so.
    """
    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger)
    first = fold(ledger).first_event_at
    assert first is not None
    assert read_ledger._main(["--ledger", str(ledger)]) == 0
    out = capsys.readouterr().out
    assert "file spans from" in out and first in out


def test_a_capped_file_still_says_so_when_one_tenant_is_folded(ledger, monkeypatch):
    """The `capped` marker is a FILE fact and carries no tenant.

    Filtering it out with everything else would report a truncated ledger as a
    quiet one on exactly the per-tenant path `--tenant` added.
    """
    monkeypatch.setattr(read_ledger, "_max_bytes", lambda: 300)
    for i in range(40):
        read_ledger.record_stock("Point", f"p{i}", nbytes=10, tenant_id="t1", path=ledger)
    assert fold(ledger).capped is True
    assert fold(ledger, tenant="t1").capped is True, "the truncation is file-level"
    assert fold(ledger, tenant="someone-else").capped is True


def test_an_internal_population_scan_is_not_recorded_as_a_read(hooked_sdk):
    """`recall_gaps` / `issue_insight` / the FTS fallback scan the WHOLE stock.

    They fetch that pool from `_query(_record_reads=False)` — the accessor the
    retired `query()` reached (#4282 removed the public name; the keyword
    outlived it). Recording such a scan would mark every Point read after one
    `recall_gaps()` call — `f` → ~1, the exact contamination excluding
    `_get_point` prevented, and it would silently invalidate the one-directional
    "the gaps bias `f` LOW" caveat the docs rest on.

    The flag is the whole protection: the accessor's DEFAULT records, which is
    pinned by `test_the_tag_accessor_default_arm_records_the_caller_arm`, so the
    only way this regresses is a caller dropping the keyword at its own call
    site — and those are named and greppable (`sdk.py:45169`, `:47358`,
    `:50681`, and `tortoise/session_continuity.py:24`). ⚠️ NOT the
    `_tortoise_fts_query(… _record_reads=False)` sites (`sdk.py:38428`, `:44893`,
    `:45112`, `:50199`, `:50216`, `:50655`, `:50790`, `:58101`,
    `tortoise/extractor_v2.py:2913`, and the probe scripts under `tools/`): that
    is a different accessor with its own pool-versus-served rule.
    """
    inst, graph = hooked_sdk
    record_stock("Point", "p1", nbytes=100)
    record_stock("Point", "p2", nbytes=100)

    graph.rows = [{"id": "p1"}, {"id": "p2"}]
    assert [r["id"] for r in inst._query(_record_reads=False)] == ["p1", "p2"]
    assert {row.read_count for row in fold().rows.values()} == {0}, (
        "an internal scan must record NOTHING"
    )

    graph.rows = [{"id": "p1"}]
    inst._query()
    counts = {k[2]: row.read_count for k, row in fold().rows.items()}
    assert counts == {"p1": 1, "p2": 0}, "the default arm still records"


def test_the_mode_tightening_skips_a_directory(tmp_path, monkeypatch):
    """Pointing the env var at a DIRECTORY must not rewrite that directory's mode.

    `chmod 0600` on a directory removes group/other traverse — an unrelated,
    destructive side effect of a best-effort measurement.
    """
    victim = tmp_path / "not-a-ledger"
    victim.mkdir()
    victim.chmod(0o755)
    assert read_ledger.record_stock("Point", "p1", nbytes=10, path=victim) is False
    assert victim.stat().st_mode & 0o777 == 0o755, "someone else's directory, untouched"


def test_a_json_line_that_is_not_an_object_is_skipped_not_fatal(ledger, capsys):
    """`null`, `[1,2]` and `7` are valid JSON and not EVENTS.

    A merged or hand-edited file can leave one; `.get` on it would raise straight
    out of a read-only report (and, in the tail probe, out of the APPEND path).
    """
    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger)
    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write("null\n[1,2,3]\n7\n")
    folded = fold(ledger)
    assert folded.stock_keys == 1
    assert folded.lines_skipped == 3
    assert read_ledger._main(["--ledger", str(ledger)]) == 0
    assert "unreadable line(s) skipped" in capsys.readouterr().out


def test_an_unknown_tenant_is_not_an_empty_reading(ledger, capsys):
    """A typo'd `--tenant` must not report "0 keys, f n/a" over someone's events."""
    read_ledger.record_stock("Point", "p1", nbytes=10, tenant_id="real", path=ledger)
    read_ledger.record_rows("Point", [{"id": "p1"}], tenant_id="real", path=ledger)
    assert read_ledger._main(["--ledger", str(ledger), "--tenant", "typo"]) == 2
    out = capsys.readouterr().out
    assert "no events for tenant 'typo'" in out
    assert "other tenant(s)" in out


def test_a_short_write_reports_only_the_whole_lines(ledger, monkeypatch):
    """A partial `os.write` must not be reported as a full batch.

    The module's failure story is "a truncated window is never reported as
    quiet": returning `len(lines)` for a batch whose tail never reached the file
    is exactly that lie.
    """
    real_write = os.write
    calls = {"n": 0}

    def half_write(fd, data):  # write at most 20 B per call, then "fail"
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError(28, "No space left on device")
        return real_write(fd, data[:20])

    monkeypatch.setattr(read_ledger.os, "write", half_write)
    written = read_ledger.record_rows("Point", [{"id": f"p{i}"} for i in range(10)], path=ledger)
    assert written == 0, "20 B is a torn first line — no whole event was recorded"


def test_short_writes_are_looped_so_nothing_is_lost(ledger, monkeypatch):
    """A filesystem that accepts 7 B at a time must still get the whole batch."""
    real_write = os.write

    def dribble(fd, data):
        return real_write(fd, data[:7])

    monkeypatch.setattr(read_ledger.os, "write", dribble)
    assert read_ledger.record_rows("Point", [{"id": f"p{i}"} for i in range(5)], path=ledger) == 5
    folded = fold(ledger)
    assert folded.lines_read == 5, "every line reached the file"
    assert folded.unregistered_reads == 5, "and all five are READ events (no stock here)"


def test_a_torn_batch_reports_no_provable_key(ledger, monkeypatch):
    """A write that STOPS (0 bytes, no exception) must not be reported as recorded.

    The caller cannot attribute whole lines to keys, so the honest answer is 0 —
    and the flip back to the intended count is what this pins.
    """
    real_write = os.write
    state = {"n": 0}

    def stop_after_one(fd, data):
        state["n"] += 1
        return real_write(fd, data[:9]) if state["n"] == 1 else 0

    monkeypatch.setattr(read_ledger.os, "write", stop_after_one)
    assert read_ledger.record_rows("Point", [{"id": f"p{i}"} for i in range(5)], path=ledger) == 0


def test_an_unresolvable_home_in_the_env_never_breaks_the_read_path(monkeypatch):
    """`~nosuchuser` must be a swallowed warning, not a `RuntimeError` in a read."""
    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", "~nosuchuser-7983/ledger.jsonl")
    assert read_ledger.record_rows("Point", [{"id": "p1"}]) == 0


def test_an_over_long_line_is_dropped_loudly_and_not_counted(ledger):
    """MAX_LINE_BYTES is a torn-record bound; a dropped line is not a written one."""
    assert read_ledger.record_rows("Point", [{"id": "x" * 5000}], path=ledger) == 0
    assert fold(ledger).stock_keys == 0


def test_the_funnel_does_not_import_the_ledger_unless_the_flag_is_set():
    """The BEHAVIOURAL half of "off means not imported": flag read first.

    A source census cannot see a pool site that omits the flag; this pins the
    ordering the module promises (one env lookup, then a guarded import).
    """
    src = (Path(__file__).resolve().parents[1] / "tortoise" / "sdk.py").read_text()
    # rindex: the helper BEFORE the funnel has its own flag check, so `index`
    # resolved to that one and the assertion held whatever the funnel did.
    flag_at = src.rindex('is_truthy(os.environ.get("TORTOISE_READ_LEDGER"))')
    import_at = src.rindex("from . import read_ledger as _read_ledger")
    assert flag_at < import_at, "the flag must be read before the import"
    assert "_read_ledger_enabled:" in src, "the import is guarded by the flag"
    assert flag_at < import_at


def test_the_internal_readers_pass_record_reads_false():
    """A CENSUS, not an invariant: the call sites are not driven by fixtures.

    Deleting one of these arguments leaves every behavioural test green — the
    sites are population scans and candidate pools — so their presence is pinned
    here. The count is a FLOOR on purpose: a new pool reader should add a site,
    not turn this red.
    """
    root = Path(__file__).resolve().parents[1] / "tortoise"
    src = (root / "sdk.py").read_text()
    sites = [ln for ln in src.splitlines() if ln.strip().startswith("_record_reads=False")]
    assert len(sites) >= 10, sites
    # The three functions that accept the flag (query, the FTS funnel, the tag
    # accessor): a new one is fine, losing one is not.
    assert src.count("_record_reads: bool = True") >= 3, "query / funnel / tag accessor"
    assert (
        "session_continuity.py"
        and "_record_reads=False" in (root / "session_continuity.py").read_text()
    )
    # The extractor's link-before-create prior is a write-path self-read.
    assert "_record_reads=False" in (root / "extractor_v2.py").read_text()


def test_an_unknown_tenant_with_the_env_path_does_not_crash(tmp_path, monkeypatch, capsys):
    """The guard must run on the RESOLVED path — `--ledger` is optional.

    Round 9 passed `a.ledger` (None by default) to `Path()` and crashed on the
    DEFAULT invocation, i.e. on exactly the case the guard exists for.
    """
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv(LEDGER_PATH_ENV, str(path))
    read_ledger.record_stock("Point", "p1", nbytes=10, tenant_id="real", path=path)
    assert read_ledger._main(["--tenant", "typo"]) == 2
    assert "no events for tenant 'typo'" in capsys.readouterr().out


def test_a_torn_batch_reports_the_whole_lines_that_landed(ledger, monkeypatch):
    """A PREFIX that lands must be counted — not rounded to zero, not to the batch.

    The earlier test's write RAISED on the second call, which short-circuits to
    the `except` and returns 0 without ever exercising the prefix arithmetic
    (`blob[:written].count(b"\\n")`). Here the second write returns 0, which is
    the real short-write shape.
    """
    real_write = os.write
    state = {"n": 0}

    def two_lines_then_stop(fd, data):
        state["n"] += 1
        if state["n"] == 1:
            second_nl = data.index(b"\n", data.index(b"\n") + 1) + 1
            return real_write(fd, data[:second_nl])
        return 0

    monkeypatch.setattr(read_ledger.os, "write", two_lines_then_stop)
    torn = read_ledger.record_rows("Point", [{"id": f"q{i}"} for i in range(4)], path=ledger)
    monkeypatch.setattr(read_ledger.os, "write", real_write)
    assert torn == 2, "two whole read lines landed; the other two did not"
    # Both landed lines are readable — the count is not a guess about the batch.
    assert fold(ledger).lines_read == 2


def test_a_numeric_key_is_stored_as_its_string(ledger):
    """`row_key` coerces with `str()`, so the stock writer must too.

    A raw number would make `fold` skip the stock line while every read of that
    key resolved to a string — an EMPTY denominator and all reads `unregistered`.
    """
    read_ledger.record_stock("Point", 12345, nbytes=10, path=ledger)
    read_ledger.record_rows("Point", [{"id": "12345"}], path=ledger)
    folded = fold(ledger)
    assert folded.stock_keys == 1 and folded.lines_skipped == 0
    assert hot_fraction(folded).read_keys == 1


def test_a_rotated_ledger_is_tightened_again(ledger):
    """0600 must survive a rotation: the latch is per process, the inode is new."""
    import stat as _stat

    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger)
    # ROTATE: truncate and loosen the mode, as an operator's rotation may.
    ledger.write_text("")
    ledger.chmod(0o644)
    read_ledger.record_stock("Point", "p2", nbytes=10, path=ledger)
    assert _stat.S_IMODE(ledger.stat().st_mode) == 0o600


def test_a_torn_tail_is_repaired_before_the_next_batch(ledger):
    """A crash leaves a fragment with no newline; the NEXT batch must survive it.

    Without the repair the batch's first line is concatenated onto the fragment,
    so that record is destroyed while the return value counts it (the newline it
    wrote is the batch's own) — the module's "a torn write damages at most one
    record" guarantee failing in the recovery case it exists for, and the lost
    read biasing `f` LOW.
    """
    ledger.write_bytes(b'{"at":"t","event":"read","label":"Point","key":"torn"')
    got = read_ledger.record_rows("Point", [{"id": "p2"}, {"id": "p3"}], path=ledger)
    assert got == 2
    folded = fold(ledger)
    # Both served keys are readable (no stock registered, so they fold as
    # unregistered reads — the point is that they are READ, not lost).
    assert folded.unregistered_reads == 2, folded
    assert folded.lines_skipped == 1, "the fragment is one damaged line, not three"


def test_a_non_utc_stamp_is_compared_as_a_time_not_a_string(ledger):
    """`at=` is public, and lexical order is chronological only on ONE offset.

    With `now` = 2026-10-18T18:00Z the 7-day cutoff is 2026-10-11T18:00Z, so
    `2026-10-11T23:00:00+09:00` (= 14:00Z) is OUTSIDE even though its string sorts
    after every UTC stamp of that day, and `2026-10-12T03:00:00+09:00` (= 18:00Z)
    is exactly ON the cutoff even though its string sorts after it.
    `2026-10-17T23:00:00+09:00` (= 14:00Z) is EARLIER than
    `2026-10-17T15:00:00+00:00`, so the "last read" must be the latter — a string
    compare picks the former.
    """
    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger, at="2026-10-01T00:00:00+00:00")
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-11T12:00:00+00:00")  # before
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-11T23:00:00+09:00")  # 14:00Z
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-12T03:00:00+09:00")  # 18:00Z
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-17T23:00:00+09:00")  # 14:00Z
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-17T15:00:00+00:00")  # latest
    ref = datetime.fromisoformat("2026-10-18T18:00:00+00:00")
    folded = fold(ledger, window_days=7, now=ref)
    row = next(iter(folded.rows.values()))
    assert row.read_count == 3, "only the three at/after the cutoff"
    assert row.last_read_at == "2026-10-17T15:00:00+00:00", row.last_read_at


def test_a_union_of_tenants_is_flagged_in_the_report(ledger, capsys):
    """Forgetting `--tenant` pools tenants and biases `f` DOWN — say so."""
    read_ledger.record_stock("Point", "a", nbytes=1, path=ledger, tenant_id="t1")
    read_ledger.record_stock("Point", "b", nbytes=1, path=ledger, tenant_id="t2")
    assert read_ledger._main(["--ledger", str(ledger)]) == 0
    out = capsys.readouterr().out
    assert "UNION" in out and "2 tenants" in out
    assert read_ledger._main(["--ledger", str(ledger), "--tenant", "t1"]) == 0
    assert "UNION" not in capsys.readouterr().out


def test_the_capped_first_batch_still_creates_a_0600_file(tmp_path, monkeypatch):
    """`open(mode="ab")` would create it at the umask's mode on this path."""
    import stat as _stat

    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv(LEDGER_MAX_BYTES_ENV, "10")
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(path))
    ledger_path = read_ledger.ledger_path()
    assert ledger_path == path
    read_ledger.record_rows("Point", [{"id": f"p{i}"} for i in range(5)], path=path)
    assert path.exists()
    assert _stat.S_IMODE(path.stat().st_mode) == 0o600
    assert read_ledger.fold(path).capped is True


def test_the_tenant_coordinate_is_reachable_from_the_request_context(monkeypatch):
    """Nothing sets the env var per request, so `None` would pool every org.

    A hosted process serves many tenants from ONE process; if the ledger could
    only be partitioned by an env var, its per-tenant `f` would be unreachable in
    the shape the product actually produces — and the union would bias `f` DOWN
    with nothing to notice.
    """
    from tortoise import mcp_auth

    monkeypatch.delenv(read_ledger.LEDGER_TENANT_ENV, raising=False)
    # The REAL ContextVar, set/reset — not a lambda. `_current_org_id` is a
    # ContextVar in production, so mocking it as a callable pins a shape the
    # callee never has (and would pass over a `.get()` that is missing).
    token = mcp_auth._current_org_id.set("org-42")
    try:
        assert read_ledger.tenant() == "org-42"
    finally:
        mcp_auth._current_org_id.reset(token)
    monkeypatch.setenv(read_ledger.LEDGER_TENANT_ENV, "explicit")
    assert read_ledger.tenant() == "explicit", "the env override still wins"


def test_an_undated_read_under_a_window_is_counted_not_dropped(ledger):
    """Every other loss is counted; a silent one makes the report read complete."""
    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger, at="2026-10-01T00:00:00+00:00")
    read_ledger.record_read("Point", "p1", path=ledger, at="not-a-date")
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-17T00:00:00+00:00")
    folded = fold(ledger, window_days=7, now=datetime.fromisoformat("2026-10-18T18:00:00+00:00"))
    assert folded.reads_undated == 1
    assert next(iter(folded.rows.values())).read_count == 1


def test_an_unpartitioned_reading_says_so(ledger, capsys):
    """`tenant=None` everywhere is one namespace — and MAY be a union."""
    read_ledger.record_stock("Point", "a", nbytes=1, path=ledger)
    assert read_ledger._main(["--ledger", str(ledger)]) == 0
    assert "NOT PARTITIONED" in capsys.readouterr().out


def test_a_mixed_null_and_named_tenant_file_is_flagged(ledger, capsys):
    """`None` + ONE named tenant is a union, and it is the production shape.

    A context-free write lands on `tenant=None` while a request-scoped one lands
    on an org, so a file holding both is normal — and counting only the NAMED
    tenants reported "1 tenant" and flagged nothing over a pooled reading.
    """
    read_ledger.record_stock("Point", "a", nbytes=1, path=ledger)
    read_ledger.record_stock("Point", "b", nbytes=1, path=ledger, tenant_id="t1")
    assert read_ledger._main(["--ledger", str(ledger)]) == 0
    out = capsys.readouterr().out
    assert "MIXED" in out, out


def test_first_event_at_is_the_earliest_instant_not_the_earliest_string(ledger):
    """`2026-10-11T01:00:00+09:00` is 2026-10-10T16:00Z, EARLIER than 20:00Z.

    A string compare picks `2026-10-10T20:00:00+00:00` (its date sorts first), so
    the report would name an event four hours after the file's true start.
    """
    read_ledger.record_stock("Point", "a", nbytes=1, path=ledger, at="2026-10-11T01:00:00+09:00")
    read_ledger.record_stock("Point", "b", nbytes=1, path=ledger, at="2026-10-10T20:00:00+00:00")
    folded = fold(ledger)
    assert folded.first_event_at == "2026-10-11T01:00:00+09:00", folded.first_event_at


def test_a_falsy_filters_value_still_means_no_filters():
    """`0`, `False`, `""`, `[]` were "no filters" before the private-key drop."""
    from tortoise.mcp_server import _public_filters

    for value in (None, 0, False, "", [], {}):
        assert _public_filters(value) == {}, value
    assert _public_filters({"_record_reads": False, "status": "live"}) == {"status": "live"}
    # A tenant property may START with an underscore (validate_filter_key allows
    # it), so only the known switches are dropped.
    assert _public_filters({"_foo": 1}) == {"_foo": 1}
    import pytest

    with pytest.raises(TypeError):
        _public_filters("true")


def test_an_undated_unresolved_event_is_counted_not_dropped(ledger):
    """The coverage-hole counter may not be the one thing that vanishes."""
    read_ledger.record_rows("Subject", [{"name": "no-id-key"}], path=ledger, at="not-a-date")
    folded = fold(ledger, window_days=7, now=datetime.fromisoformat("2026-10-18T18:00:00+00:00"))
    assert folded.unresolved_reads == 1


def test_enabled_matches_the_funnels_own_flag_read(monkeypatch):
    """`enabled()` and the funnel must agree, or the two gates can drift."""
    from tortoise.sdk import is_truthy

    for value in (None, "0", "1", "true"):
        if value is None:
            monkeypatch.delenv(read_ledger.LEDGER_FLAG_ENV, raising=False)
        else:
            monkeypatch.setenv(read_ledger.LEDGER_FLAG_ENV, value)
        assert read_ledger.enabled() is is_truthy(value)


def test_a_naive_now_is_read_as_utc_not_a_crash(ledger):
    """`_stamp` reads a naive stamp as UTC, so `now` must follow the same rule."""
    read_ledger.record_stock("Point", "p1", nbytes=10, path=ledger, at="2026-10-17T12:00:00+00:00")
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-17T12:00:00+00:00")
    folded = fold(ledger, window_days=7, now=datetime(2026, 10, 17, 13))  # naive
    assert next(iter(folded.rows.values())).read_count == 1


def test_tenants_in_file_counts_the_file_even_with_tenant_given(ledger):
    """It is a fact about the FILE — a `--tenant` run must not report 0."""
    read_ledger.record_stock("Point", "a", nbytes=1, path=ledger, tenant_id="t1")
    read_ledger.record_stock("Point", "b", nbytes=1, path=ledger, tenant_id="t2")
    read_ledger.record_stock("Point", "c", nbytes=1, path=ledger)
    import io
    import json as _json
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert read_ledger._main(["--ledger", str(ledger), "--tenant", "t1", "--json"]) == 0
    payload = _json.loads(buf.getvalue())
    assert payload["tenants_in_file"] == 3, payload["tenants_in_file"]


def test_an_infinite_bytes_value_does_not_brick_the_report(ledger):
    """`record_stock(nbytes=float("inf"))` is writable through the public API."""
    read_ledger.record_stock("Point", "p1", nbytes=float("inf"), path=ledger)
    read_ledger.record_read("Point", "p1", path=ledger, at="2026-10-17T00:00:00+00:00")
    folded = fold(ledger)  # must not raise OverflowError
    row = next(iter(folded.rows.values()))
    assert row.nbytes is None, "unknown width, not a pretend number"
    assert row.read_count == 1


def test_a_non_string_at_does_not_raise_out_of_the_fold(ledger):
    """A merged/torn file may carry an epoch integer under `at`."""
    ledger.write_text(
        '{"at":1697000000,"event":"stock","key":"p1","label":"Point","tenant":null}\n'
        '{"at":["x"],"event":"stock","key":"p2","label":"Point","tenant":null}\n'
    )
    folded = fold(ledger)
    assert folded.stock_keys == 2
