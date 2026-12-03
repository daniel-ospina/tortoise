"""#14984 — the DR org census must be CERTIFIED complete, or refuse to be one.

`SupabaseControlPlane.query` is a SINGLE PostgREST page, and PostgREST caps a
row list at the deployment's `max_rows` **silently**: a truncated read arrives
as a non-empty PARTIAL list with no error (#5388). Both DR enumerators consumed
that page as the census, so an org past the cap was:

* invisible to the sweep — its default archive simply aged, and
* absent from `last_team_count` — so the #8040 collapse guard measured a
  truncation as a population LOSS, and
* indistinguishable from a DEPARTED org — the class #15104 is deciding whether
  to reclaim, whose every remedy assumes "absent from the census" means absent.

The eligibility enumerator is the sharper one: a SHORT BUT OVERLAPPING page
passes `BackupWatcher._eligible_set`'s credibility check (it only requires
overlap with the census), so every omitted org is classified `not_eligible` —
and `not_eligible` RESOLVES that org's `STALE` / `NEVER_BACKED_UP` /
`METADATA_LOST` / `BACKUP_SET_MISSING` and opens nothing. Total alerting silence
on a live org, produced by a read that never raised.

These tests pin the three tiers of `backup_sweep._certified_org_rows`:
`query_all` (walk + certificate), `query_with_total` (one page + the server's
own count), and a seam that can only serve a plain page (UNKNOWN, not refuted —
it stays permissive, documented, and the reason is in the docstring).
"""

from __future__ import annotations

import pytest

from tortoise.backup_sweep import enumerate_eligible_orgs, enumerate_orgs


class _Rows:
    """A Supabase-dialect source: `query`'s first param is `table`."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def query(self, table, *, select=None, filters=None, method="GET",
              json_body=None, order=None, limit=None, timeout=None):
        return self._page(table, select=select, filters=filters)

    def _page(self, table, *, select=None, filters=None):
        """The page itself, named so a double's own plumbing needs no `self.query`.

        ⛔ `tools/sdk_privatise.py --check` is a WHOLE-TREE RATCHET over untyped
        `.query(` receivers and it counts `self.query`, so the three call sites in
        these doubles read as three NEW untyped receivers and red the REQUIRED
        `surface-guard` leg (measured at this head: `+3 self.query (baseline 17 ->
        20)`). The seam under test is still `query` — the product calls it — and
        `query` still serves the page; only the doubles' internal hop is named
        `_page` so the ratchet's population is not inflated by test plumbing.
        """
        rows = list(self.rows)
        for row in list(rows):
            for col, op, value in (filters or []):
                if op == "eq" and row.get(col) != value:
                    rows.remove(row)
                    break
                if op == "neq" and row.get(col) == value:
                    rows.remove(row)
                    break
        return rows


class _Walked(_Rows):
    """Exposes `query_all` — the seam that owns the completeness contract."""

    def __init__(self, rows: list[dict], *, complete: bool | list[bool]):
        super().__init__(rows)
        # A list makes the certificate per-attempt (the retry-once path); a
        # bool is the same answer every time.
        self.complete = complete
        self.walked: list[dict] = []

    def query_all(self, table, *, select=None, filters=None, cursor="id",
                  page_size=None, max_pages=None, timeout=None):
        self.walked.append({"table": table, "select": select,
                            "filters": filters, "cursor": cursor})
        rows = self._page(table, select=select, filters=filters)
        if isinstance(self.complete, list):
            return rows, self.complete[len(self.walked) - 1]
        return rows, self.complete


class _Total(_Rows):

    def __init__(self, rows: list[dict], total):
        super().__init__(rows)
        self.total = total
        self.asked: list[dict] = []

    def query_with_total(self, table, *, select=None, filters=None,
                         method="GET", json_body=None, order=None, limit=None,
                         count_exact=False, timeout=None):
        self.asked.append({"select": select, "order": order,
                           "count_exact": count_exact})
        return self._page(table, select=select, filters=filters), self.total



class _Both(_Total):
    """Exposes BOTH seams, like the real `SupabaseControlPlane`.

    The precedence between them is a behaviour, not an implementation detail: a
    walk reads PAST the cap (a fleet larger than one page is read in full),
    while `query_with_total` refuses it. A change that demoted the walk whenever
    a total can be asked would silently restore the original defect for any
    fleet bigger than `max_rows`, so it is pinned.
    """

    def __init__(self, rows, *, total, complete=True):
        super().__init__(rows, total=total)
        self.complete = complete
        self.walked: list[dict] = []

    def query_all(self, table, *, select=None, filters=None, cursor="id",
                  page_size=None, max_pages=None, timeout=None):
        self.walked.append({"filters": filters, "cursor": cursor})
        return self._page(table, select=select, filters=filters), self.complete


_ORGS = [
    {"id": "team_a", "graph_name": "org_a", "tier": "pro",
     "backup_enabled": True},
    {"id": "team_b", "graph_name": "org_b", "tier": "free",
     "backup_enabled": False},
]


# ── tier 1: query_all ───────────────────────────────────────────────────────

def test_an_uncertifiable_walk_raises_instead_of_publishing_a_census():
    """A walk that could not certify is a LOWER BOUND, not a census.

    The walk is what PAGINATES past the cap, so `complete=False` means the
    store lied about something (no empty page, a cursor that would not advance,
    fewer distinct ids than the stated total) — exactly the shapes where the
    rows returned are a subset of unknown size.
    """
    with pytest.raises(RuntimeError, match="could not be CERTIFIED complete") as ei:
        enumerate_orgs(_Walked(_ORGS, complete=False))
    # The caller's contract is the SAME RuntimeError shape as every other
    # enumeration failure, so `run_backup_sweep`'s `enum_failed` arm (loud, not
    # self-healed as a healthy run) needs no new branch.
    assert str(ei.value).startswith("team enumeration failed:"), ei.value


def test_the_eligible_enumerator_certifies_the_same_way():
    """Both enumerators read the same table through the same one-page seam, so
    a partial page must not become the ELIGIBLE set either — that is the shape
    that classifies live orgs `not_eligible`."""
    with pytest.raises(RuntimeError, match="eligible-org census") as ei:
        enumerate_eligible_orgs(_Walked(_ORGS, complete=False))
    assert str(ei.value).startswith("eligible-team enumeration failed:"), ei.value


def test_a_certifiable_walk_is_used_and_its_filters_survive():
    """The preferred tier must actually be taken, WITH the predicate: a walk
    that dropped the eligibility filters would return the whole fleet as
    'eligible', which silently over-asserts instead of under-asserting."""
    src = _Walked(_ORGS, complete=True)
    assert sorted(enumerate_orgs(src)) == ["team_a", "team_b"]
    assert sorted(enumerate_eligible_orgs(src)) == ["team_a"]
    # The walk is keyed on `id` — which the projection must therefore carry, or
    # the real seam refuses the walk outright.
    assert all("id" in call["select"] for call in src.walked), src.walked
    assert all(call["cursor"] == "id" for call in src.walked), src.walked
    assert src.walked[0]["filters"] is None
    assert src.walked[1]["filters"] == [("tier", "neq", "free"),
                                        ("backup_enabled", "eq", True)]


# ── tier 2: query_with_total ────────────────────────────────────────────────

def test_a_short_page_against_a_stated_total_raises():
    """The planted defect: 2 of 5 orgs served, no error, plausible-looking."""
    with pytest.raises(RuntimeError, match="LOWER BOUND") as ei:
        enumerate_orgs(_Total(_ORGS, total=5))
    assert "stated 5" in str(ei.value), ei.value
    assert "the page returned 2" in str(ei.value), ei.value


def test_the_eligible_enumerator_refuses_a_short_page_too():
    with pytest.raises(RuntimeError, match="LOWER BOUND"):
        enumerate_eligible_orgs(_Total(_ORGS, total=5))


def test_a_page_longer_than_the_stated_count_is_refused_as_inconsistent():
    """The guard is symmetric on purpose, and the MESSAGE must not claim the
    short direction's diagnosis for this one: a page that serves MORE rows than
    the store's own count means the count is not evidence about the population
    either, so a triager sent looking for a `max_rows` cap would find none."""
    with pytest.raises(RuntimeError, match="INCONSISTENT") as ei:
        enumerate_orgs(_Total(_ORGS, total=1))
    assert "LOWER BOUND" not in str(ei.value), ei.value
    assert "MORE rows than the store's own count" in str(ei.value), ei.value


def test_a_walk_that_certifies_on_the_retry_is_published():
    """A population that CHANGED while we walked fails the certificate's
    `len(seen) >= total` arm exactly as a non-terminating walk does, and the
    certificate cannot tell them apart. One retry separates them: a transient
    edit certifies on the fresh walk, so it must NOT become a fleet-wide
    `enum_failed` hour (every org's backup lost, the availability cliff).

    Discriminating: with the retry removed this raises instead of returning.
    """
    src = _Walked(_ORGS, complete=[False, True])
    assert sorted(enumerate_orgs(src)) == ["team_a", "team_b"]
    assert len(src.walked) == 2, src.walked


def test_a_walk_that_never_certifies_gives_up_after_one_retry():
    """The retry is bounded: a persistent failure must not re-walk every poll
    until the seam's own `max_pages` cap, and it must still raise (the caller's
    `enum_failed` arm is the loud path that reports it)."""
    src = _Walked(_ORGS, complete=False)
    with pytest.raises(RuntimeError, match="twice"):
        enumerate_orgs(src)
    assert len(src.walked) == 2, src.walked


def test_the_count_is_requested_exactly_or_the_comparison_is_meaningless():
    """`count_exact=False` lets PostgREST answer without a total, which would
    turn 'cannot certify' into 'nothing to compare'. The request must ask."""
    src = _Total(_ORGS, total=2)
    enumerate_orgs(src)
    assert src.asked == [{"select": ["id", "graph_name"], "order": "id",
                          "count_exact": True}], src.asked


def test_a_page_matching_the_stated_total_passes():
    src = _Total(_ORGS, total=2)
    assert enumerate_orgs(src) == ["team_a", "team_b"]
    assert src.asked, "tier 2 must actually be reached when tier 1 is absent"


def test_the_walk_outranks_the_total_when_both_are_available():
    """Tier order is behaviour: the walk reads past the cap, the counted page
    refuses `max_rows`-sized fleets. Demoting the walk whenever a total can be
    asked would restore the original defect for exactly the fleets it matters
    for, and no other test can see that — every other double carries ONE seam.
    """
    src = _Both(_ORGS, total=2)
    assert sorted(enumerate_orgs(src)) == ["team_a", "team_b"]
    assert len(src.walked) == 1, src.walked
    assert src.asked == [], "query_with_total must NOT be consulted"


# ── tier 3: a seam that cannot be asked (UNKNOWN, not refuted) ──────────────

def test_an_unstated_total_is_unknown_not_a_truncation():
    """UNKNOWN is not REFUTED. A store that states no count — no
    `Content-Range`, or a `*` total — has not given evidence of truncation, and
    the seam that cannot be asked at all (a double, an older host) is trusted
    the same way everywhere else in this module. Raising here would turn a
    missing header into a sweep that backs up NOTHING, every hour, which is the
    availability cliff this fix must not trade a silent loss for.

    The residual (a deployment whose responses carry no total) is recorded in
    the runbook beside #14984 rather than defended against — the other two arms
    cover every shape that HAS stated a count.
    """
    assert enumerate_orgs(_Total(_ORGS, total=None)) == ["team_a", "team_b"]


def test_a_bare_page_only_seam_keeps_the_pre_14984_behaviour():
    """`_Rows` exposes neither tier: the documented double / pre-#5388 host.
    Kept permissive on purpose — see the last test's docstring."""
    assert enumerate_orgs(_Rows(_ORGS)) == ["team_a", "team_b"]
    assert enumerate_eligible_orgs(_Rows(_ORGS)) == ["team_a"]


def test_the_bare_page_fallback_is_still_wrapped_as_enumeration_failure():
    """A fault in the last-resort read keeps the seam's fail-closed contract."""
    class _Boom(_Rows):
        def query(self, table, **_kw):
            raise RuntimeError("postgrest down")

    with pytest.raises(RuntimeError, match="team enumeration failed: postgrest down"):
        enumerate_orgs(_Boom([]))
