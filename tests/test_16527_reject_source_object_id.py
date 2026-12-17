"""#16527: reject server-managed `sourceObjectId` at every caller boundary.

`sourceObjectId` is a connector replay coordinate that wires
`(Source)-[:references]->(Object)` during the Event fold (and rides the journal,
so a forged edge survives `rebuild_all`). It must be unsettable by callers at
the SDK, MCP, and EventAPI boundaries — via plain keys, positional channels,
nested `event` maps, and `str`-subclass keys whose `__hash__`/`__eq__` disguise
them — while the internal GitHub indexer write path (`sdk._apply_and_journal`)
keeps working unchanged.
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import httpx
import pytest

from tests._github_mock import MockGitHubTransport, gh_issue
from tortoise import github_map
from tortoise.api import EventAPI
from tortoise.exceptions import BundleValidationError
from tortoise.indexer.github_indexer import GitHubIndexer
from tortoise.log import EventLog
from tortoise.mcp_server import _reject_server_managed_props
from tortoise.sdk import TortoiseSDK, _sanitize_props


class _SneakyKey(str):
    """`__hash__` differs from str's, so hash-membership guards miss it."""

    def __hash__(self):
        return 424242


class _EqKey(str):
    """`__eq__` always False, so equality guards miss it while JSON keeps text."""

    def __eq__(self, other):
        return False

    def __hash__(self):
        return str.__hash__(self)


class _AliasKey(str):
    """Innocent content, but hash/eq make dict lookup match `target`.

    JSON writes the content (`"safe"`), while the Event fold's
    `.get("sourceObjectId")` / `.get("event")` matches by hash/eq — the
    content-only guard misses it unless the guard checks both.
    """

    def __new__(cls, content, target):
        obj = super().__new__(cls, content)
        obj.target = target
        return obj

    def __hash__(self):
        return hash(self.target)

    def __eq__(self, other):
        if isinstance(other, str):
            return (str.__str__(other) == self.target
                    or str.__str__(self) == str.__str__(other))
        return NotImplemented

    def __str__(self):
        return str.__str__(self)


class _HiddenDict(dict):
    """A dict subclass that hides its entries from `iter`/`keys`/`items`.

    The underlying table still holds the keys, and `json.dumps`/the fold still
    read them; a guard that iterates the mapping via its overrides misses them.
    """

    def __iter__(self):
        return iter(())

    def keys(self):
        return []

    def items(self):
        return []

    def get(self, key, default=None):
        return default


class _HiddenPropsGetDict(dict):
    """A dict subclass whose `.get("props")` hides the real nested props map."""

    def get(self, key, default=None):
        if key == "props":
            return default
        return dict.get(self, key, default)


class _SynthItemsDict(dict):
    """A dict subclass that SYNTHESIZES extra keys via ``items()``.

    The synthesized keys are NOT in the underlying table, so ``json.dumps``
    and the fold never read them; a writer that iterates ``.items()`` sees
    them while a ``_raw_items`` guard does not.
    """

    def __init__(self, real, synth):
        super().__init__(real)
        self._synth = dict(synth)

    def items(self):
        yield from dict.items(self)
        yield from self._synth.items()


class _SynthKeysDict(dict):
    """A dict subclass that SYNTHESIZES extra keys via keys/iter/getitem."""

    def __init__(self, real, synth):
        super().__init__(real)
        self._synth = dict(synth)

    def __iter__(self):
        return iter(list(dict.keys(self)) + list(self._synth))

    def keys(self):
        return list(dict.keys(self)) + list(self._synth)

    def __getitem__(self, key):
        if key in self._synth and key not in self:
            return self._synth[key]
        return dict.__getitem__(self, key)


class _HiddenContainsDict(dict):
    """A dict subclass hiding entries from iter/keys/items AND `__contains__`.

    The entries are still in the underlying table, so ``json.dumps`` and the
    writer's raw normalization read them; a guard using ``in`` misses them.
    """

    def __iter__(self):
        return iter(())

    def keys(self):
        return []

    def items(self):
        return []

    def __contains__(self, key):
        return False


class _GetTypeSpoofDict(dict):
    """A dict subclass whose `.get("type")` lies about the raw table's type."""

    def get(self, key, default=None):
        if key == "type":
            return "document"
        return dict.get(self, key, default)


class _GetSpoofDict(dict):
    """A dict subclass whose `.get` forges the connector coordinates (#16610).

    The underlying table holds only benign `str` keys, but
    `.get("sourceObjectId")` / `.get("targetObjectId")` synthesize a forged
    id. Every raw-item guard (`_raw_items` / `dict.items`) sees a clean table;
    the Event fold reads the coordinate through the VIRTUAL `.get` and wires
    the forged edge. Materializing to an exact `dict` at the boundary drops the
    forged value.
    """

    def __init__(self, real, forge):
        super().__init__(real)
        self._forge = dict(forge)

    def get(self, key, default=None):
        if key in self._forge:
            return self._forge[key]
        return dict.get(self, key, default)


class _CoordKey:
    """A NON-`str` key whose hash/eq make Python's dict lookup match a name."""

    def __init__(self, name):
        self.name = name

    def __hash__(self):
        return hash(self.name)

    def __eq__(self, other):
        return other == self.name

    def __repr__(self):
        return f"<_CoordKey {self.name!r}>"

    def __str__(self):
        return f"<_CoordKey {self.name!r}>"


def _indexer(transport: MockGitHubTransport) -> GitHubIndexer:
    return GitHubIndexer("fake-token", httpx_client=httpx.AsyncClient(transport=transport))


def _run_indexer(indexer: GitHubIndexer, sdk, repo: str = "acme/repo1") -> dict:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(indexer.index_repo(sdk, repo))
    finally:
        loop.close()


def _mcp_error(result) -> str:
    assert isinstance(result, dict), result
    assert result.get("error"), result
    return str(result["error"])


def test_source_object_id_is_rejected_at_caller_boundaries_and_internal_writer_works(
    tmp_path, monkeypatch,
):
    """Coarse behavioral pin: all caller doors refuse `sourceObjectId`; the
    internal indexer write path still wires `(Source)-[:references]->(Object)`.
    """
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)

    # ── SDK boundary: plain, str-subclass (hash + equality), nested event map ──
    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props({"sourceObjectId": "github-issue-acme/repo1-7"})
    for spoof in (_SneakyKey, _EqKey):
        with pytest.raises(ValueError, match="sourceObjectId"):
            _sanitize_props({spoof("sourceObjectId"): "github-issue-acme/repo1-7"})
    for nested_key in ("event", _SneakyKey("event"), _EqKey("event")):
        for coord in ("sourceObjectId", "targetObjectId"):
            for coord_key in (coord, _SneakyKey(coord), _EqKey(coord)):
                with pytest.raises(ValueError, match=coord):
                    _sanitize_props({nested_key: {
                        coord_key: "github-issue-acme/repo1-7"}})

    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props({_AliasKey("safe", "sourceObjectId"):
                         "github-issue-acme/repo1-7"})
    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props({_AliasKey("harmless", "event"): {
            "sourceObjectId": "github-issue-acme/repo1-7"}})
    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props({_AliasKey("harmless", "event"): {
            _AliasKey("safe", "sourceObjectId"):
                "github-issue-acme/repo1-7"}})

    # ── MCP boundary: set membership + str-subclass spoofing + write doors ──
    assert _reject_server_managed_props(
        {"sourceObjectId": "github-issue-acme/repo1-7"})
    for spoof in (_SneakyKey, _EqKey):
        assert _reject_server_managed_props(
            {spoof("sourceObjectId"): "github-issue-acme/repo1-7"})
    for nested_key in ("event", _SneakyKey("event"), _EqKey("event")):
        for coord in ("sourceObjectId", "targetObjectId"):
            for coord_key in (coord, _SneakyKey(coord), _EqKey(coord)):
                assert _reject_server_managed_props(
                    {nested_key: {coord_key: "github-issue-acme/repo1-7"}})
    assert _reject_server_managed_props(
        {_AliasKey("safe", "sourceObjectId"):
         "github-issue-acme/repo1-7"})
    assert _reject_server_managed_props(
        {_AliasKey("harmless", "event"): {
            _AliasKey("safe", "sourceObjectId"):
                "github-issue-acme/repo1-7"}})
    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props(_HiddenDict({"sourceObjectId":
                                     "github-issue-acme/repo1-7"}))
    with pytest.raises(ValueError, match="sourceObjectId"):
        _sanitize_props({"event": _HiddenDict({
            "sourceObjectId": "github-issue-acme/repo1-7"})})
    assert _reject_server_managed_props(
        _HiddenDict({"sourceObjectId": "github-issue-acme/repo1-7"}))
    assert _reject_server_managed_props({"event": _HiddenDict({
        "sourceObjectId": "github-issue-acme/repo1-7"})})

    from tortoise import mcp_server as mcp
    for result in (
        mcp.tortoise_create_point(
            "statement", "probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_event(
            "probe", "github.issue.closed",
            props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_event(
            "probe", "github.issue.closed",
            props={_SneakyKey("event"): {
                "sourceObjectId": "github-issue-x-1"}}),
        mcp.tortoise_create_event(
            "probe", "github.issue.closed",
            props={_AliasKey("harmless", "event"): {
                _AliasKey("safe", "sourceObjectId"):
                    "github-issue-x-1"}}),
        mcp.tortoise_create_event(
            "probe", "github.issue.closed",
            props={"event": _HiddenDict({
                "sourceObjectId": "github-issue-x-1"})}),
        mcp.tortoise_create_object(
            "probe", "pm:issue", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_subject(
            "probe", "person", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_create_entity(
            "event", "probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update_point(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update_entity(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_update_knowledge(
            id="ev-probe", props={"sourceObjectId": "github-issue-x-1"}),
        mcp.tortoise_register_source(
            "https://example.test/source", "document",
            props={"sourceObjectId": "github-issue-x-1"}),
    ):
        assert "sourceObjectId" in _mcp_error(result), result

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "16527.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        refs_cypher = (
            "MATCH (s:Source)-[:references]->(o:Object {id:$id}) "
            "RETURN count(s)")
        victim = "victim-16527"
        sdk._apply_and_journal(
            proj, {"type": "ObjectRegistered", "id": victim,
                   "name": "Victim Object"}, journal=False)

        # SDK create_event (the consolidated entity door) refuses through intake,
        # including a nested `event` map reached via a spoofed/aliased key.
        attack_events = (
            {"eventKind": "github.issue.closed",
             "sourceObjectId": victim},
            {"eventKind": "github.issue.closed",
             "event": {"sourceObjectId": victim}},
            {"eventKind": "github.issue.closed",
             _SneakyKey("event"): {"sourceObjectId": victim}},
            {"eventKind": "github.issue.closed",
             "sourceKind": "github_issue",
             "sourceUrl": "https://github.com/acme/repo1/issues/99",
             _AliasKey("safe", "sourceObjectId"): victim},
            {"eventKind": "github.issue.closed",
             "sourceKind": "github_issue",
             "sourceUrl": "https://github.com/acme/repo1/issues/99",
             _AliasKey("harmless", "event"): {
                 "id": "forge-sdk-event-alias",
                 "eventKind": "github.issue.closed",
                 "sourceKind": "github_issue",
                 "sourceUrl": "https://github.com/acme/repo1/issues/99",
                 "sourceObjectId": victim}},
            {"eventKind": "github.issue.closed",
             "event": _HiddenDict({
                 "id": "forge-sdk-event-hidden",
                 "eventKind": "github.issue.closed",
                 "sourceKind": "github_issue",
                 "sourceUrl": "https://github.com/acme/repo1/issues/99",
                 "sourceObjectId": victim})},
        )
        for i, attack in enumerate(attack_events):
            with pytest.raises(ValueError, match="sourceObjectId"):
                sdk.create_entity("event", f"forge-sdk-event-{i}", **attack)

        # The one SDK props door that bypasses _sanitize_props (`_create_source`)
        # and the ingest bundle Phase-1 validator both refuse it too.
        with pytest.raises(ValueError, match="sourceObjectId"):
            sdk.register_source(
                "https://example.test/source", "document",
                sourceObjectId=victim)
        for spoof in (_SneakyKey, _EqKey):
            with pytest.raises(ValueError, match="sourceObjectId"):
                sdk.register_source(
                    "https://example.test/source", "document",
                    **{spoof("sourceObjectId"): victim})
        with pytest.raises(ValueError, match="sourceObjectId"):
            sdk.register_source(
                "https://example.test/source", "document",
                **{_AliasKey("safe", "sourceObjectId"): victim})
        for coord in ("sourceObjectId", "targetObjectId"):
            with pytest.raises(ValueError, match=coord):
                sdk.register_source(
                    "https://example.test/source", "document",
                    event={coord: victim})
            with pytest.raises(ValueError, match=coord):
                sdk.register_source(
                    "https://example.test/source", "document",
                    **{_AliasKey("harmless", "event"): {coord: victim}})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"points": [{
                "content": "forged bundle point",
                "sourceObjectId": victim,
            }]})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                "event": {"id": "e", "sourceObjectId": victim},
            }]})
        with pytest.raises(BundleValidationError, match="targetObjectId"):
            sdk._ingest({"points": [{"content": "ok"}], "entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                "event": {"id": "e", "targetObjectId": victim},
            }]})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                _AliasKey("safe", "sourceObjectId"): victim,
            }]})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                _AliasKey("harmless", "event"): {
                    "id": "e",
                    _AliasKey("safe", "sourceObjectId"): victim},
            }]})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({"entities": [{
                "type": "event", "name": "E", "eventKind": "x",
                "event": _HiddenDict({
                    "id": "e", "sourceObjectId": victim}),
            }]})
        leading_content = "leading point before refused bundle"
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({
                "points": [{"content": leading_content}],
                "entities": [_HiddenPropsGetDict({
                    "type": "event", "name": "E", "eventKind": "x",
                    "props": {"sourceObjectId": victim},
                })],
            })
        assert proj.g.ro_query(
            "MATCH (p:Point) WHERE p.content = $c RETURN count(p)",
            params={"c": leading_content},
        ).result_set[0][0] == 0, (
            "the hidden-props bundle was refused AFTER committing an earlier "
            "bundle item")

        # #16527 review P2: TWO distinct keys that both render as `event` both
        # survive `_coerce_props` (`dict.update` merges by raw key identity), so
        # Phase 1 must inspect EVERY one — a benign `event`-matching key must
        # not shadow a malicious one and let the bundle abort mid-write after
        # the leading point already committed.
        for label, entity_item in (
            ("shadowed-event-key", {
                "type": "event", "name": "E", "eventKind": "x",
                "event": {"id": "e", "sourceObjectId": victim},
                _SneakyKey("event"): {"payload": "benign"},
            }),
            ("shadowed-event-key-nested-props", {
                "type": "event", "name": "E", "eventKind": "x",
                _SneakyKey("event"): {"payload": "benign"},
                "props": {"event": {"id": "e", "sourceObjectId": victim}},
            }),
            ("shadowed-event-key-alias-bridge", {
                "type": "event", "name": "E", "eventKind": "x",
                "event": {"id": "e", "sourceObjectId": victim},
                _EqKey("event"): {"payload": "benign"},
                "props": {_AliasKey("harmless", "event"):
                          {"payload": "benign"}},
            }),
            ("shadowed-event-key-popped-ref", {
                "type": "event", "name": "E", "eventKind": "x",
                "ref": "e1",
                "props": {_AliasKey("event", "ref"):
                          {"id": "e", "sourceObjectId": victim}},
            }),
        ):
            leading_content = f"leading point before {label} bundle"
            with pytest.raises(BundleValidationError, match="sourceObjectId"):
                sdk._ingest({
                    "points": [{"content": leading_content}],
                    "entities": [entity_item],
                })
            assert proj.g.ro_query(
                "MATCH (p:Point) WHERE p.content = $c RETURN count(p)",
                params={"c": leading_content},
            ).result_set[0][0] == 0, (
                f"the {label} bundle was refused AFTER committing an earlier "
                "bundle item")

        # #16527 review (synthesizing-mapping class): a dict subclass that
        # SYNTHESIZES keys through the overridable mapping protocol must not
        # make the writer raise mid-bundle. ``json.dumps`` and the fold read
        # only the underlying table, so the writer and Phase 1 must read the
        # SAME view — the synthesized coordinate is silently dropped, never a
        # partial-mutation abort and never a forged reference edge.
        for label, entity_item in (
            ("synth-items-props", {
                "type": "subject", "name": "S-poison",
                "props": _SynthItemsDict(
                    {"harmless": 1},
                    {"event": {"sourceObjectId": victim}}),
            }),
            ("synth-keys-item", _SynthKeysDict(
                {"type": "subject", "name": "S"},
                {"event": {"sourceObjectId": victim}})),
        ):
            leading_content = f"leading point before {label} bundle"
            sdk._ingest({
                "points": [{"content": leading_content}],
                "entities": [entity_item],
            })
            assert proj.g.ro_query(
                "MATCH (p:Point) WHERE p.content = $c RETURN count(p)",
                params={"c": leading_content},
            ).result_set[0][0] == 1, (
                f"the {label} bundle was wrongly refused mid-write")
            assert proj.g.ro_query(
                refs_cypher, params={"id": victim}).result_set[0][0] == 0, (
                f"the {label} synthesized coordinate forged a reference edge")

        # #16527 review (hiding-mapping + __contains__): entries hidden from
        # ``__contains__``/``__iter__`` must still be refused at Phase 1,
        # because the writer's raw normalization and ``json.dumps`` both read
        # them — otherwise a server-managed key is splat-bound live (or the
        # bundle aborts mid-write after the leading point committed).
        for label, bundle, leading in (
            ("hidden-server-id", {
                "entities": [_HiddenContainsDict({
                    "type": "event", "name": "E", "eventKind": "x",
                    "_server_id": "forged-event-id"})]}, None),
            ("hidden-raw-state", {
                "sources": [_HiddenContainsDict({
                    "url": "https://example.test/x", "sourceKind": "document",
                    "raw_state": "deleted"})]}, None),
            ("hidden-dedup", {
                "points": [
                    {"content": "leading point before hidden-dedup"},
                    _HiddenContainsDict({"content": "p2", "dedup": False}),
                ]}, "leading point before hidden-dedup"),
        ):
            with pytest.raises(BundleValidationError):
                sdk._ingest(bundle)
            if leading is not None:
                assert proj.g.ro_query(
                    "MATCH (p:Point) WHERE p.content = $c RETURN count(p)",
                    params={"c": leading},
                ).result_set[0][0] == 0, (
                    f"the {label} bundle was refused AFTER committing the "
                    "leading point")

        # #16527 review (depth-spoof): a dict subclass whose `.get("type")`
        # lies about the raw table's type must not mislead Phase 1 into the
        # wrong fold depth. The writer reads the raw `type` (depth 2 for
        # event), so Phase 1 must too — otherwise a coordinate at the
        # `props.props` level passes Phase 1 and the writer raises mid-bundle.
        for label, item in (
            ("depth-spoof-top", _GetTypeSpoofDict({
                "type": "event", "name": "E", "eventKind": "x",
                "documentKind": "note",
                "props": {"props": {"sourceObjectId": victim}}})),
            ("depth-spoof-nested", _GetTypeSpoofDict({
                "type": "event", "name": "E", "eventKind": "x",
                "documentKind": "note",
                "props": {"props": {"event": {"sourceObjectId": victim}}}})),
        ):
            leading_content = f"leading point before {label} bundle"
            with pytest.raises(BundleValidationError, match="sourceObjectId"):
                sdk._ingest({
                    "points": [{"content": leading_content}],
                    "entities": [item],
                })
            assert proj.g.ro_query(
                "MATCH (p:Point) WHERE p.content = $c RETURN count(p)",
                params={"c": leading_content},
            ).result_set[0][0] == 0, (
                f"the {label} bundle was refused AFTER committing the "
                "leading point")

        # #16527 review (non-str key): a hashable non-`str` key whose hash/eq
        # collide with a coordinate name is read AS that name by the fold's
        # dict lookup, so every guard must match it too — otherwise it forges
        # the connector edge live while str-only guards skip it.
        for coord in ("sourceObjectId", "targetObjectId"):
            with pytest.raises(ValueError, match=coord):
                _sanitize_props({_CoordKey(coord): "github-issue-acme/repo1-7"})
            with pytest.raises(ValueError, match=coord):
                _sanitize_props({_CoordKey("event"): {_CoordKey(coord):
                                                       "github-issue-acme/repo1-7"}})
        with pytest.raises(BundleValidationError, match="sourceObjectId"):
            sdk._ingest({
                "points": [{"content": "leading point before non-str-key"}],
                "entities": [{"type": "event", "name": "E", "eventKind": "x",
                              "props": {_CoordKey("sourceObjectId"): victim}}],
            })
        assert proj.g.ro_query(
            "MATCH (p:Point) WHERE p.content = $c RETURN count(p)",
            params={"c": "leading point before non-str-key"},
        ).result_set[0][0] == 0, (
            "the non-str-key bundle was refused AFTER committing the leading point")

        # ── EventAPI boundary: add_event / add_object / emit_belief + nested ──
        api = EventAPI(
            EventLog(str(tmp_path / "api-events.jsonl")),
            initiated_by="user", projection=proj)
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.add_event(
                "ev-forge-source", "github.issue.closed",
                subject="issue:repo#1", object_name="repo#1",
                sourceObjectId=victim)
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.add_object(
                "Forge Object", "pm:issue", sourceObjectId=victim)
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.emit_belief(
                "EventRecorded", id="ev-forge-source-belief",
                eventKind="github.issue.closed", subject="issue:x#1",
                object="decoy#1", sourceObjectId=victim)
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.emit_belief(
                "EventRecorded", event={
                    "id": "ev-forge-source-nested",
                    "eventKind": "github.issue.closed",
                    "subject": "issue:x#1", "object": "decoy#1",
                    "sourceObjectId": victim})
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.add_event(
                "ev-forge-source-hidden", "github.issue.closed",
                subject="issue:repo#1", object_name="repo#1",
                event=_HiddenDict({
                    "id": "ev-forge-source-hidden",
                    "eventKind": "github.issue.closed",
                    "sourceKind": "github_issue",
                    "sourceUrl": "https://github.com/acme/repo1/issues/99",
                    "sourceObjectId": victim}))
        with pytest.raises(ValueError, match="sourceObjectId"):
            api.emit_belief(
                "EventRecorded", event=_HiddenDict({
                    "id": "ev-forge-source-hidden-belief",
                    "eventKind": "github.issue.closed",
                    "subject": "issue:x#1", "object": "decoy#1",
                    "sourceObjectId": victim}))

        # None of the refused caller attempts produced a forged reference edge.
        assert proj.g.ro_query(
            refs_cypher, params={"id": victim}).result_set[0][0] == 0, (
            "a refused caller sourceObjectId attempt still forged a "
            "(Source)-[:references]->(Object) edge")

        # A spoofed/aliased `event` key with a BENIGN map is stripped too —
        # reverting the event-door strip to `props.pop("event")` would let it
        # shadow the EventRecorded payload (#8398).
        benign_ids = []
        for key, label in ((_SneakyKey("event"), "sneaky"),
                           (_AliasKey("harmless", "event"), "alias")):
            node = sdk.create_entity(
                "event", f"benign-event-{label}", eventKind="meeting",
                **{key: {"payload": "must be stripped"}})["node"]
            eid = node.get("eventId") or node.get("id")
            assert eid, (label, node)
            benign_ids.append(eid)
        journal_records = EventLog(str(events / "events.jsonl")).read_all()
        for eid in benign_ids:
            rec = next(r for r in journal_records
                       if r.get("type") == "EventRecorded"
                       and eid in (r.get("id"), r.get("eventId")))
            assert not any(isinstance(k, str) and str.__str__(k) == "event"
                           for k in rec), (
                f"a caller `event` key survived the event-door strip: {rec!r}")
            assert proj.g.ro_query(
                "MATCH (e:Event) WHERE e.eventId = $eid OR e.id = $eid "
                "RETURN count(e)", params={"eid": eid},
            ).result_set[0][0] == 1

        # ── Legitimate internal writer: indexer still wires Source -> Object ──
        stats = _run_indexer(
            _indexer(MockGitHubTransport(
                issues=[gh_issue(7, title="Fix login")])),
            sdk)
        assert stats["processed"] == 1
        oid = "github-issue-acme/repo1-7"
        assert proj.g.ro_query(refs_cypher, params={"id": oid}).result_set[0][0] == 1, (
            "the internal GitHub indexer write path lost its Source -> Object "
            "reference after the caller-boundary refusal was added")

        # Direct `_apply_and_journal` with sourceObjectId works unchanged too.
        oid8 = "github-issue-acme/repo1-8"
        issue8 = gh_issue(8, title="Fix parser")
        sdk._apply_and_journal(
            proj, github_map.issue_to_object(issue8, "acme/repo1"), journal=True)
        sdk._apply_and_journal(
            proj, github_map.issue_to_event(issue8, "acme/repo1"), journal=True)
        assert proj.g.ro_query(refs_cypher, params={"id": oid8}).result_set[0][0] == 1

        # The internal edge survives a journal replay (rebuild_all).
        proj.rebuild_all(str(events), confirm_destructive=True)
        for target in (oid, oid8):
            assert proj.g.ro_query(
                refs_cypher, params={"id": target}).result_set[0][0] == 1, (
                f"the internal Source -> Object edge for {target} did not "
                "survive rebuild_all")
        for eid in benign_ids:
            assert proj.g.ro_query(
                "MATCH (e:Event) WHERE e.eventId = $eid OR e.id = $eid "
                "RETURN count(e)", params={"eid": eid},
            ).result_set[0][0] == 1, (
                f"the benign event {eid} whose spoofed `event` key was stripped "
                "did not survive rebuild_all")
    finally:
        sdk.close()


def test_get_spoof_dict_cannot_forge_connector_edges(tmp_path, monkeypatch):
    """#16610: a dict subclass whose virtual `.get` forges the connector
    coordinates must not wire `references`/`produces` edges — live or after
    `rebuild_all`.

    The Event fold reads `inner.get("sourceObjectId")` and
    `inner.get("targetObjectId")`. `_GetSpoofDict` holds a clean raw table
    while its `.get` synthesizes the forged ids, so every raw-item guard
    passes; only the virtual `.get` the fold calls returns the forged value.
    The boundary must materialize the mapping to an exact `dict` built from
    ``dict.items`` before fold/journal, so the forged value — which exists only
    in the override — is dropped and no edge is wired.
    """
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "16610.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        proj = sdk._get_proj()
        refs_cypher = (
            "MATCH (s:Source)-[:references]->(o:Object {id:$id}) "
            "RETURN count(s)")
        produces_cypher = (
            "MATCH (e:Event)-[:produces]->(o:Object {id:$id}) "
            "RETURN count(e)")
        ref_victim = "victim-16610-ref"
        prod_victim = "victim-16610-prod"
        # The victims are journaled so the post-rebuild assertion is against a
        # graph that actually re-created them (a forged edge to an absent node
        # would be trivially zero).
        for vid, name in ((ref_victim, "Ref Victim"),
                          (prod_victim, "Prod Victim")):
            sdk._apply_and_journal(
                proj, {"type": "ObjectRegistered", "id": vid,
                       "name": name}, journal=True)

        api = EventAPI(
            EventLog(str(tmp_path / "api-events.jsonl")),
            initiated_by="user", projection=proj)

        def _spoof(event_id):
            return _GetSpoofDict(
                {"id": event_id,
                 "eventKind": "github.issue.closed",
                 "subject": "issue:acme/repo1#9",
                 "object": "acme/repo1",
                 "sourceKind": "github_issue",
                 "sourceUrl": "https://github.com/acme/repo1/issues/9"},
                {"sourceObjectId": ref_victim,
                 "targetObjectId": prod_victim})

        # EventAPI.emit_belief carries `event` straight to the fold, which
        # unwraps `event.get("event", event)` and reads the forged coordinates.
        api.emit_belief("EventRecorded", event=_spoof("ev-forge-belief"))
        assert proj.g.ro_query(
            refs_cypher, params={"id": ref_victim}).result_set[0][0] == 0, (
            "emit_belief forged a (Source)-[:references]->(Object) edge via a "
            "virtual .get")
        assert proj.g.ro_query(
            produces_cypher, params={"id": prod_victim}).result_set[0][0] == 0, (
            "emit_belief forged an (Event)-[:produces]->(Object) edge via a "
            "virtual .get")

        # EventAPI.add_event passes `event` through `**extra` to the same fold.
        api.add_event("ev-forge-add", "github.issue.closed",
                      subject="issue:acme/repo1#9", object_name="acme/repo1",
                      event=_spoof("ev-forge-add"))
        assert proj.g.ro_query(
            refs_cypher, params={"id": ref_victim}).result_set[0][0] == 0, (
            "add_event forged a (Source)-[:references]->(Object) edge via a "
            "virtual .get")
        assert proj.g.ro_query(
            produces_cypher, params={"id": prod_victim}).result_set[0][0] == 0, (
            "add_event forged an (Event)-[:produces]->(Object) edge via a "
            "virtual .get")

        # sdk._ingest: the boundary materializes each bundle item from its RAW
        # table into a fresh exact dict, so a `_GetSpoofDict` ITEM whose `.get`
        # forges the coordinates is dropped (never read by the fold) AND the
        # caller's own bundle item is never mutated by the write's key pops.
        # (The entity-event door ALSO strips a caller `event` key before the
        # fold — #8398 — so a nested `event` spoof never reaches `_upsert_event`;
        # the top-level item is the vector the ingest materialization covers.)
        ingest_item = _GetSpoofDict(
            {"type": "event", "name": "E-ingest",
             "eventKind": "github.issue.closed",
             "sourceKind": "github_issue",
             "sourceUrl": "https://github.com/acme/repo1/issues/9"},
            {"sourceObjectId": ref_victim, "targetObjectId": prod_victim})
        sdk._ingest({"entities": [ingest_item]})
        assert proj.g.ro_query(
            refs_cypher, params={"id": ref_victim}).result_set[0][0] == 0, (
            "_ingest forged a (Source)-[:references]->(Object) edge via a "
            "virtual .get")
        assert proj.g.ro_query(
            produces_cypher, params={"id": prod_victim}).result_set[0][0] == 0, (
            "_ingest forged an (Event)-[:produces]->(Object) edge via a "
            "virtual .get")
        # The write must read a COPY, never pop the caller's own bundle item.
        assert dict.get(ingest_item, "type") == "event", (
            "_ingest mutated the caller's bundle item (popped 'type')")
        assert dict.get(ingest_item, "name") == "E-ingest", (
            "_ingest mutated the caller's bundle item (popped 'name')")
        assert dict.get(ingest_item, "sourceUrl") == (
            "https://github.com/acme/repo1/issues/9"), (
            "_ingest mutated the caller's bundle item (popped 'sourceUrl')")

        # Rebuild: the journal never carried the forged coordinate (it exists
        # only in the `.get` override, not the raw table), so replay must also
        # wire nothing.
        proj.rebuild_all(str(events), confirm_destructive=True)
        for cypher, vid in ((refs_cypher, ref_victim),
                            (produces_cypher, prod_victim)):
            assert proj.g.ro_query(
                cypher, params={"id": vid}).result_set[0][0] == 0, (
                f"a forged connector edge for {vid} survived rebuild_all")
    finally:
        sdk.close()
