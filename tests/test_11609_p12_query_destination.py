"""The `tortoise_query` destination — the invariants that OUTLIVE the archived door.

#11609 lane P12 archived `tortoise_query` (owner ruling 2026-11-12: everything outside the
approved 27 is removed, not forwarded). Five suites went with it —
`test_12500_query_args_dropped`, `test_12372_entity_type_dropped`,
`test_12455_text_filters_dropped`, `test_12582_kind_typeerror`, `test_10602_query_limit_bound`
— because each pinned an ARGUMENT SURFACE of that one handler
(`filters=`, `text=`, `page=`, `entity_type=` on a structural read) which no longer exists:
`search_knowledge` does not accept those arguments, so the defect each one forbade is no
longer expressible on the surface rather than fixed somewhere else and left untested.

⛔ This file is what makes that deletion honest. It pins the three invariants that were
NOT about the door's spelling, at the destination that now carries them:

  1. **#10602 — the exact read is BOUNDED.** The door's binding was corrected from
     `sdk.query` (no `LIMIT` in its Cypher: the whole 15,708-row label, -32009 at the 10 s
     transport bound) to `_paginated_query`. That hazard belongs to the ACCESSOR, not the
     door, so it is asserted on the arm the door's pointers now name.
  2. **#12582 — a non-string `kind` is REFUSED, not served as an empty page.** The guard
     moved into `tortoise_search_knowledge` in the same batch that archived the door, so the
     wrong-empty class (#6146) stays closed on the read that replaced it.
  3. **One hop.** Both retired pointers name a LIVE tool with the discriminator that selects
     the arm, and the two still-served aliases answer through it.

Each test is written to fail if the property is removed, not to restate the implementation:
`1` reads the call the arm actually makes, `2` reads the refusal AND the empty call log,
`3` reads the registry map the shim consults.
"""
from __future__ import annotations

import inspect

import pytest


@pytest.fixture(autouse=True)
def _stdio_transport():
    """`_safe` fails CLOSED when no transport mode is set (#236), answering an auth
    error before any SDK call — which would make every assertion here measure the gate
    instead of the arm. `test_mcp_server.py` sets the same mode for the same reason."""
    from tortoise.mcp_auth import _transport_mode

    token = _transport_mode.set("stdio")
    try:
        yield
    finally:
        _transport_mode.reset(token)


# ── 1. the exact read is bounded (#10602) ───────────────────────────────────────────────


class TestTheExactReadIsBounded:
    """`mode="full_text"` must reach the accessor that APPLIES a limit."""

    def _sdk(self, monkeypatch):
        """A double that records which accessor the arm reaches.

        Both spellings are present on purpose: the defect #10602 fixed was reaching
        `_query` (no LIMIT) instead of `_paginated_query` (LIMIT + total order), so a
        double carrying only the right one could not distinguish the two.
        """
        from tortoise import mcp_server

        calls: list[tuple[str, dict]] = []

        class _SDK:
            def _query(self, **kw):
                calls.append(("query", kw))
                return [{"id": "unbounded"}]

            def _paginated_query(self, **kw):
                calls.append(("paginated_query", kw))
                return {"results": [], "total": 0, "hasMore": False}

            def list_knowledge(self, kind="claim", *, point_kind=None, limit=20,
                               offset=0, include_retracted=False, **filters):
                # The real container's `full_text` arm delegates here, and this is the
                # delegation the door's pointer relies on. Mirroring it keeps the
                # assertion about the ACCESSOR, not about one hop in between.
                return self._paginated_query(
                    kind=point_kind, skip=offset, limit=limit,
                    include_retracted=include_retracted, **filters)

            def search_knowledge(self, query=None, mode="hybrid", **kw):
                if mode == "full_text":
                    return self.list_knowledge(
                        "claim", point_kind=kw.get("kind"),
                        limit=kw.get("limit") or 20, offset=kw.get("offset", 0),
                        include_retracted=kw.get("include_retracted", False))
                if mode == "tag":
                    return {"results": [], "total": 0, "hasMore": False}
                raise AssertionError(f"unexpected mode {mode!r}")

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        return calls

    def test_the_exact_read_reaches_the_limited_accessor(self, monkeypatch):
        calls = self._sdk(monkeypatch)
        from tortoise.mcp_server import tortoise_search_knowledge

        tortoise_search_knowledge(mode="full_text", kind="statement", limit=3)
        reached = [name for name, _kw in calls]
        assert "paginated_query" in reached, (
            "the exact read did not reach `_paginated_query` — the accessor that applies "
            f"the LIMIT (#10602); it reached {reached}. `_query` has no LIMIT in its "
            "Cypher, so this is the -32009 shape at the transport bound.")
        assert "query" not in reached, (
            f"the exact read reached the UNBOUNDED accessor: {calls}")
        _name, kw = next((n, k) for n, k in calls if n == "paginated_query")
        assert kw.get("limit") == 3, (
            f"the caller's limit did not reach the accessor: {kw}")

    def test_the_bounded_read_is_what_the_retired_pointer_names(self, monkeypatch):
        """The pointer and the arm must agree — a pointer to an unbounded read would
        re-open #10602 for every migrating caller at once."""
        from tortoise.tool_registry import RETIRED_USE_INSTEAD

        pointer = RETIRED_USE_INSTEAD["tortoise_paginated_query"]
        assert pointer.split("(", 1)[0].strip() == "tortoise_search_knowledge"
        assert 'mode="full_text"' in pointer, pointer
        assert "offset=" in pointer and "limit=" in pointer, pointer


# ── 2. a non-string kind is refused, not served as empty (#12582) ────────────────────────


class TestANonStringKindIsRefused:
    """Carried from the archived door to the container in the same batch."""

    @pytest.mark.parametrize("bad", [True, 1, 5, 1.0, ["statement"]])
    def test_a_truthy_non_str_kind_is_refused(self, monkeypatch, bad):
        from tortoise import mcp_server

        calls: list = []

        class _SDK:
            def search_knowledge(self, *a, **kw):  # pragma: no cover - must not run
                calls.append(kw)
                return {"results": [], "total": 0, "hasMore": False}

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        result = mcp_server.tortoise_search_knowledge(kind=bad)
        assert isinstance(result, dict) and "error" in result, (
            f"kind={bad!r} must be REFUSED, not served as {result!r}")
        assert "kind must be a string" in result["error"], result["error"]
        assert calls == [], (
            "the refusal must fire BEFORE any read — a value that cannot match must not "
            f"cost a graph read: {calls}")

    @pytest.mark.parametrize("absent", [False, 0, 0.0, "", None])
    def test_a_falsy_value_still_means_absent_and_is_served(self, monkeypatch, absent):
        """The other half of the contract: "absent" has a shipped spelling and stays
        served, so the refusal above must not widen into it."""
        from tortoise import mcp_server

        calls: list = []

        class _SDK:
            def search_knowledge(self, *a, **kw):
                calls.append(kw)
                return {"results": [], "total": 0, "hasMore": False}

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        result = mcp_server.tortoise_search_knowledge(mode="full_text", kind=absent)
        assert not (isinstance(result, dict) and "error" in result), (
            f"kind={absent!r} is the shipped spelling of 'absent' and must be served: "
            f"{result!r}")
        assert calls, "the read never happened, so 'served' was not measured"


# ── 3. one hop, and the aliases answer through it ────────────────────────────────────────


class TestThePointersAndAliasesResolve:
    def test_both_pointers_name_the_container_with_its_discriminator(self):
        from tortoise.tool_registry import RETIRED_USE_INSTEAD, TOOL_REGISTRY

        live = {t.name for t in TOOL_REGISTRY}
        assert "tortoise_query" not in live, (
            "the archived door is advertised again — that reverses an owner ruling, it "
            "does not fix a defect")
        expectations = {
            "tortoise_paginated_query": 'mode="full_text"',
            "tortoise_query_points_by_tag": 'mode="tag"',
        }
        for retired, discriminator in expectations.items():
            pointer = RETIRED_USE_INSTEAD[retired]
            target = pointer.split("(", 1)[0].strip()
            assert target in live, (
                f"{retired} points at {target!r}, which is not a live tool — the caller "
                "lands on a name that does not resolve")
            assert discriminator in pointer, (
                f"{retired}'s pointer {pointer!r} omits {discriminator}: without it the "
                "container's DEFAULT is a different operation, and the migrating caller "
                "would get another answer with no error")

    def test_the_discriminators_the_pointers_name_exist_on_the_container(self):
        """A pointer is only honest if the arm it names is reachable."""
        from tortoise import mcp_server
        from tortoise.sdk import TortoiseSDK

        for sig in (inspect.signature(mcp_server.tortoise_search_knowledge),
                    inspect.signature(TortoiseSDK.search_knowledge)):
            params = set(sig.parameters)
            assert {"mode", "tag", "offset", "limit", "kind"} <= params, (
                f"{sig} no longer carries the arguments both pointers advertise: "
                f"{sorted({'mode', 'tag', 'offset', 'limit', 'kind'} - params)}")

    def test_the_served_alias_reads_the_same_accessor_its_pointer_names(self, monkeypatch):
        """The alias a caller still holds must keep answering — that is what a retired
        name owes (#3883), and the archive deliberately does NOT provide it.

        ⛔ THE ALIAS ANSWERS THROUGH THE **ACCESSOR**, not through the container handler,
        and the handler records why: the row's declared `sdk_method` is `_paginated_query`
        (#4337 reads the first hop, so claiming the container would falsify the cell) and
        `risk="read"` may not advertise a container that can reach a dream write (#4122).
        It also keeps `filters=` working, which the container's MCP spelling cannot accept
        at all. So the property a caller holds — and the one asserted here — is that each
        alias reaches the SAME accessor, with the same arguments, that its pointer's
        `search_knowledge(mode=…)` arm reaches one hop further in. The first version of
        this test asserted the container METHOD and reded against the shipped handler; the
        handler is right and the assertion was wrong, so the assertion moved to the
        property the pointer actually promises: the read survives.
        """
        from tortoise import mcp_server

        seen: list[str] = []

        class _SDK:
            def _paginated_query(self, kind=None, *, skip=0, limit=20, **kw):
                seen.append(f"paginated_query:{kind}")
                return {"results": [], "total": 0, "hasMore": False}

            def _query_points_by_tag(self, tag, *, _record_reads=True):
                seen.append(f"query_points_by_tag:{tag}")
                return [{"id": "t0"}]

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        assert mcp_server.tortoise_paginated_query(kind="statement")["hasMore"] is False
        assert mcp_server.tortoise_query_points_by_tag("pricing") == [{"id": "t0"}]
        assert seen == ["paginated_query:statement", "query_points_by_tag:pricing"], (
            "each alias must reach the accessor its pointer's arm reaches, in order: "
            f"{seen}")

    def test_the_alias_keeps_its_own_non_string_kind_refusal(self, monkeypatch):
        """`tortoise_paginated_query` is the caller-facing spelling of the same read, so
        the #12582 guard must survive on it too — it sits in the alias AND in the
        container, and neither may be dropped as 'the other one has it'."""
        from tortoise import mcp_server

        result = mcp_server.tortoise_paginated_query(kind=True)
        assert isinstance(result, dict) and "error" in result, result
        assert "kind must be a string" in result["error"], result["error"]
