"""#18052 — Trello connector: auth, pagination, WorkItem mirror, incremental sync.

Covers the issue's named behaviours at the coarsest useful level:

* authentication/token validation (authorize URL + GET /members/me failure);
* board/card pagination (``limit`` + ``before`` paging, loop guard);
* card → ``core:WorkItem`` mapping (title, description, list/status, labels,
  due date, comments, checklist state, canonical card URL) with a stable
  content digest;
* initial + incremental sync through the real embedded SDK and the #2639/#7881
  durable worker: 0 duplicate WorkItems on repeated syncs, card move/edit
  updates the same Object in place (preserving provenance and an existing
  Goal/Decision edge), archival/deletion reflected without duplicating nodes;
* registration: event worker adapter, manifest entry, hosted enable path.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
try:
    from cryptography.fernet import Fernet as _Fernet

    os.environ.setdefault("TORTOISE_ENCRYPTION_KEY",
                          _Fernet.generate_key().decode())
except Exception:  # pragma: no cover
    pass

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._embedded import _wipe_or  # noqa: E402
from tests.fake_control_plane import FakeControlPlane  # noqa: E402
from tortoise.connectors.event_feed import build_connector_event_worker  # noqa: E402
from tortoise.connectors.sync_worker import (  # noqa: E402
    ConnectorSyncWorker,
    SyncPermanentError,
    SyncRetryableError,
)
from tortoise.connectors.trello import (  # noqa: E402
    TrelloAPIError,
    TrelloConnector,
    build_authorize_url,
    card_record_state,
)

T0 = datetime(2026, 1, 5, 12, 0, 0, tzinfo=UTC)
ORG = "org-trello"
CONN = "11111111-0000-0000-0000-0000000000f1"
BOARD_ID = "b1"
LIST_TODO = "l1"
LIST_DOING = "l2"


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr(
        "tortoise.embeddings.compute_embedding", lambda *a, **k: None)


@pytest.fixture(scope="module")
def sdk(tmp_path_factory):
    from tortoise.sdk import TortoiseSDK

    store = TortoiseSDK(str(tmp_path_factory.mktemp("trello_conn") / "tr.db"))
    yield store
    store.close()


@pytest.fixture(autouse=True)
def _clean_graph(sdk):
    _wipe_or(sdk._get_proj())


# ── fake Trello upstream ────────────────────────────────────────────────────


class FakeTrello:
    """In-memory Trello REST stand-in with real pagination semantics.

    ``calls`` records (path, params) so pagination and auth are observable.
    Request params include key+token; assertions strip them before comparing.
    """

    def __init__(self, *, boards=None, lists=None, labels=None, cards=None,
                 comments=None, member=None, ignore_before=False):
        self.boards = list(boards if boards is not None else [{
            "id": BOARD_ID, "name": "Roadmap",
            "url": f"https://trello.com/b/{BOARD_ID}", "closed": False,
        }])
        self.lists = dict(lists if lists is not None else {
            LIST_TODO: {"id": LIST_TODO, "name": "To Do", "closed": False},
            LIST_DOING: {"id": LIST_DOING, "name": "Doing", "closed": False},
        })
        self.labels = dict(labels if labels is not None else {
            "lab1": {"name": "bug", "color": "red"},
            "lab2": {"name": "", "color": "green"},
        })
        self.cards = list(cards or [])
        self.comments = list(comments or [])
        self.member = member or {"id": "m1", "username": "alice",
                                 "fullName": "Alice"}
        self.ignore_before = ignore_before
        # Cards that exist upstream but are NOT on the polled board(s) — what
        # `GET /cards/{id}` returns for a card moved to an unselected board.
        self.upstream_cards: dict[str, dict] = {}
        # Fault injection for GET /cards/{id}: a raised API error or a raw
        # (possibly malformed) 200 payload.
        self.probe_errors: dict[str, Exception] = {}
        self.probe_raw: dict[str, object] = {}
        # Fault injection for token validation on /members/me.
        self.member_error: Exception | None = None
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, method, path, params):
        self.calls.append((path, dict(params)))
        if params.get("token") == "bad-token":
            raise TrelloAPIError("trello_auth_failed", status=401,
                                 permanent=True)
        if path == "/members/me":
            if self.member_error is not None:
                raise self.member_error
            return dict(self.member)
        if path == "/members/me/boards":
            return [dict(b) for b in self.boards]
        parts = [p for p in path.split("/") if p]
        if len(parts) == 2 and parts[0] == "boards":
            for board in self.boards:
                if board["id"] == parts[1]:
                    return dict(board)
            raise TrelloAPIError("trello_not_found", status=404,
                                 permanent=True)
        if len(parts) == 2 and parts[0] == "cards":
            if parts[1] in self.probe_errors:
                raise self.probe_errors[parts[1]]
            if parts[1] in self.probe_raw:
                return self.probe_raw[parts[1]]
            for card in self.cards:
                if str(card.get("id")) == parts[1]:
                    return dict(card)
            alive = self.upstream_cards.get(parts[1])
            if alive is not None:
                return dict(alive)
            raise TrelloAPIError("trello_not_found", status=404,
                                 permanent=True)
        if len(parts) == 3 and parts[0] == "boards":
            resource = parts[2]
            if resource == "lists":
                return [dict(v) for v in self.lists.values()]
            if resource == "labels":
                return [{"id": k, **v} for k, v in self.labels.items()]
            if resource == "cards":
                return _page(self.cards, params, self.ignore_before)
            if resource == "actions":
                return _page(self.comments, params, self.ignore_before)
        raise AssertionError(f"unexpected Trello path: {path}")


def _page(rows, params, ignore_before):
    limit = int(params.get("limit") or 1000)
    before = params.get("before")
    ordered = sorted(rows, key=lambda r: str(r.get("id") or ""), reverse=True)
    start = 0
    if before and not ignore_before:
        ids = [str(r.get("id")) for r in ordered]
        if before in ids:
            start = ids.index(before) + 1
    return [dict(r) for r in ordered[start:start + limit]]


def _card(card_id="card1", *, name="Write onboarding doc", list_id=LIST_TODO,
          desc="Explain the setup flow.", closed=False,
          labels=("lab1",), due="2026-02-01T00:00:00.000Z",
          updated="2026-01-02T10:00:00.000Z", checklists=None):
    return {
        "id": card_id,
        "idBoard": BOARD_ID,
        "idList": list_id,
        "name": name,
        "desc": desc,
        "url": f"https://trello.com/c/{card_id}/1-write-onboarding-doc",
        "shortUrl": f"https://trello.com/c/{card_id}",
        "shortLink": card_id,
        "closed": closed,
        "dateLastActivity": updated,
        "due": due,
        "dueComplete": False,
        "idLabels": list(labels),
        "checklists": checklists if checklists is not None else [{
            "id": "cl1", "name": "Steps", "checkItems": [
                {"id": "ci1", "name": "Draft", "state": "complete"},
                {"id": "ci2", "name": "Review", "state": "incomplete"},
            ],
        }],
    }


def _comment(action_id, card_id="card1", text="Looks good", date="",
             author="Bob"):
    return {
        "id": action_id,
        "date": date or "2026-01-02T11:00:00.000Z",
        "data": {"card": {"id": card_id}, "text": text},
        "memberCreator": {"id": "m2", "username": "bob", "fullName": author},
    }


def _connector_cp(*, config=None, credential_enc=None):
    from tortoise.crypto import encrypt_token

    if credential_enc is None:
        credential_enc = encrypt_token(
            json.dumps({"api_key": "key-1", "token": "tok-1"}),
            org_id=ORG, table="connectors", column="credential_enc")
    return FakeControlPlane(tables={
        "organizations": [
            {"id": ORG, "name": "Org", "graph_name": "org_trello"},
        ],
        "connectors": [
            {"id": CONN, "org_id": ORG, "source_type": "trello",
             "config": config if config is not None else {
                 "board_ids": [BOARD_ID],
             },
             "sync_status": "idle", "sync_cursor": None,
             "credential_enc": credential_enc, "config_generation": 1,
             "graph_id": "graph-trello", "created_at": T0.isoformat()},
        ],
        "connector_sync_jobs": [],
    })


def _node_counts(proj):
    return {
        label: proj.g.query(
            f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
        for label in ("Object", "Event", "Source")
    }


# ── authentication / validation ─────────────────────────────────────────────


def test_authorize_url_and_token_validation() -> None:
    url = build_authorize_url("app-key")
    assert url.startswith("https://trello.com/1/authorize?")
    assert "key=app-key" in url
    assert "scope=read" in url
    assert "expiration=never" in url
    assert "response_type=token" in url

    redirect = build_authorize_url("app-key",
                                   return_url="https://app.example/settings")
    assert "callback_method=fragment" in redirect
    assert "return_url=https%3A%2F%2Fapp.example%2Fsettings" in redirect
    assert "response_type=token" not in redirect
    with pytest.raises(ValueError):
        build_authorize_url("")
    with pytest.raises(ValueError):
        build_authorize_url("k", expiration="forever")

    fake = FakeTrello()
    conn = TrelloConnector(config={"api_key": "app-key"},
                           transport=fake, clock=lambda: T0)
    member = conn.validate_token(token="good-token")
    assert member == {"id": "m1", "username": "alice", "fullName": "Alice"}
    assert fake.calls[-1][1]["token"] == "good-token"
    assert fake.calls[-1][1]["token"] != "bad-token"

    with pytest.raises(TrelloAPIError) as err:
        conn.validate_token(token="bad-token")
    assert err.value.code == "trello_auth_failed"
    assert err.value.permanent is True


def test_poll_events_auth_failure_maps_to_permanent_error() -> None:
    fake = FakeTrello()
    conn = TrelloConnector(config={"api_key": "app-key"},
                           transport=fake, clock=lambda: T0)
    with pytest.raises(SyncPermanentError) as err:
        conn.poll_events(connector={"config": {}}, cursor=None,
                         credential="bad-token")
    assert "trello_auth_failed" in str(err.value)


# ── mapping + pagination ────────────────────────────────────────────────────


def test_card_state_maps_workitem_fields_and_digest_is_stable() -> None:
    board = {"id": BOARD_ID, "name": "Roadmap"}
    lists = {LIST_TODO: {"id": LIST_TODO, "name": "To Do"}}
    labels = {"lab1": {"name": "bug", "color": "red"},
              "lab2": {"name": "", "color": "green"}}
    card = _card(labels=("lab1", "lab2"))
    # Normalized rows — the shape _fetch_board_comments hands card_record_state.
    comments = [
        {"id": "a1", "author": "Bob", "text": "Looks good",
         "date": "2026-01-02T11:00:00.000Z"},
        {"id": "a2", "author": "Bob", "text": "Ship it",
         "date": "2026-01-02T12:00:00.000Z"},
    ]
    state = card_record_state(
        card, board=board, list_by_id=lists, label_by_id=labels,
        comments=comments, now="2026-01-03T00:00:00Z")
    assert state["name"] == "Write onboarding doc"
    assert state["description"] == "Explain the setup flow."
    assert state["listId"] == LIST_TODO and state["listName"] == "To Do"
    assert state["labels"] == ["bug", "green"]
    assert state["due"] == "2026-02-01T00:00:00.000Z"
    assert state["url"] == "https://trello.com/c/card1"
    assert state["commentCount"] == 2
    assert state["comments"] == ["Bob: Looks good", "Bob: Ship it"]
    assert state["checklistTotal"] == 2 and state["checklistDone"] == 1
    assert state["checklists"] == ["Steps (1/2)"]

    # Mere input reordering (labels / comments order) keeps the digest.
    reordered = _card(labels=("lab2", "lab1"))
    same = card_record_state(
        reordered, board=board, list_by_id=lists, label_by_id=labels,
        comments=list(reversed(comments)), now="2026-01-03T00:00:00Z")
    assert same["digest"] == state["digest"]

    # An edit changes the digest; a move changes the list + digest.
    edited = _card(desc="New description.")
    assert card_record_state(
        edited, board=board, list_by_id=lists, label_by_id=labels,
        comments=comments, now="2026-01-03T00:00:00Z")["digest"] != state["digest"]
    moved = card_record_state(
        _card(list_id=LIST_DOING), board=board,
        list_by_id={**lists, LIST_DOING: {"id": LIST_DOING, "name": "Doing"}},
        label_by_id=labels, comments=comments,
        now="2026-01-03T00:00:00Z")
    assert moved["listName"] == "Doing"
    assert moved["digest"] != state["digest"]


def test_board_card_pagination_walks_pages_and_has_a_loop_guard() -> None:
    cards = [_card(f"card{i}") for i in range(3)]
    fake = FakeTrello(cards=cards)
    conn = TrelloConnector(
        config={"api_key": "app-key", "token": "tok-1",
                "board_ids": [BOARD_ID], "limit": 2, "max_pages": 5},
        transport=fake, clock=lambda: T0)
    fetched = conn._fetch_cards(BOARD_ID, api_key="k", token="t")
    assert [c["id"] for c in fetched] == ["card2", "card1", "card0"]
    card_calls = [(p, q) for p, q in fake.calls if p.endswith("/cards")]
    assert len(card_calls) == 2
    assert "before" not in card_calls[0][1]
    assert card_calls[1][1]["before"] == "card1"
    assert card_calls[0][1]["limit"] == 2
    # `before` is a creation-time filter, so the walk must ask for reverse-id
    # order (Trello's only documented sort on this endpoint, default `none`).
    # Under the default the page can skip cards past the limit and still look
    # complete to the deletion diff.
    assert {call[1]["sort"] for call in card_calls} == {"-id"}

    # An upstream that ignores `before` must not loop forever.
    looping = FakeTrello(cards=cards, ignore_before=True)
    conn2 = TrelloConnector(
        config={"api_key": "app-key", "token": "tok-1",
                "board_ids": [BOARD_ID], "limit": 2, "max_pages": 5},
        transport=looping, clock=lambda: T0)
    again = conn2._fetch_cards(BOARD_ID, api_key="k", token="t")
    assert [c["id"] for c in again] == ["card2", "card1"]
    assert len([p for p, _ in looping.calls if p.endswith("/cards")]) == 2


# ── sync worker integration (real embedded SDK) ─────────────────────────────


def _run_trello_worker(cp, sdk, fake, *, clock=None):
    clock = clock or (lambda: T0)
    adapter = TrelloConnector(
        config={"api_key": "unused", "token": "unused"},
        transport=fake, clock=clock)
    return ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-trello",
        adapters={"trello": adapter}, clock=clock,
    )


def test_initial_and_incremental_sync_mirror_workitems_idempotently(sdk) -> None:
    fake = FakeTrello(
        cards=[_card()],
        comments=[_comment("a1")],
    )
    cp = _connector_cp()
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()

    # ── initial sync ──────────────────────────────────────────────────
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done", first
    assert first.events_created == 1
    counts = _node_counts(proj)
    assert counts == {"Object": 1, "Event": 1, "Source": 1}, counts

    obj_row = proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.objectKind, "
        "o.title, o.url, o.trelloListName, o.trelloLabels, o.trelloDue, "
        "o.trelloCommentCount, o.trelloChecklistDone, o.trelloChecklistTotal, "
        "o.trelloClosed, o.trelloDeleted").result_set[0]
    assert obj_row[0] == "core:WorkItem"
    assert obj_row[1] == "Write onboarding doc"
    assert obj_row[2] == "https://trello.com/c/card1"
    assert obj_row[3] == "To Do"
    assert obj_row[4] == ["bug"]
    assert obj_row[5] == "2026-02-01T00:00:00.000Z"
    assert obj_row[6] == 1
    assert (obj_row[7], obj_row[8]) == (1, 2)
    assert (obj_row[9], obj_row[10]) == (False, False)

    ev_kind = proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.sourceKind").result_set[0]
    assert list(ev_kind) == ["trello.card.created", "trello_card"]
    # Provenance: one Source at the canonical card URL referencing the item.
    src_rows = proj.g.query(
        "MATCH (s:Source)-[:references]->(e:Event "
        "{eventId:'trello-card-card1'}) RETURN s.url, s.sourceKind").result_set
    assert src_rows == [["https://trello.com/c/card1", "trello_card"]]
    ref_obj = proj.g.query(
        "MATCH (s:Source {url:'https://trello.com/c/card1'})"
        "-[:references]->(o:Object {id:'trello-card-card1'}) "
        "RETURN count(*)").result_set[0][0]
    assert ref_obj == 1

    # An agent links the WorkItem to a governing Goal; later syncs keep it.
    proj.g.query(
        "CREATE (g:Object {id:'goal-1', name:'Onboarding goal'}) "
        "WITH g MATCH (o:Object {id:'trello-card-card1'}) "
        "MERGE (o)-[:addresses]->(g)")
    counts = _node_counts(proj)

    # ── repeated sync: unchanged board emits nothing, 0 new nodes ─────
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    repeat = worker.run_one(T0)
    assert repeat is not None and repeat.status == "done"
    assert repeat.events_created == 0 and repeat.events_admitted == 0
    assert _node_counts(proj) == counts

    # A cursor-less replay (e.g. lost cursor) also creates no duplicates.
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    replay = worker.run_one(T0)
    assert replay is not None and replay.status == "done"
    assert _node_counts(proj) == counts
    assert replay.events_created == 0

    # ── move across lists + edit title/description/comment ───────────
    fake.cards = [_card(
        name="Write onboarding guide", list_id=LIST_DOING,
        desc="Updated steps.")]
    fake.comments = [_comment("a1"), _comment(
        "a2", text="Moved to Doing", date="2026-01-03T09:00:00.000Z")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    moved = worker.run_one(T0)
    assert moved is not None and moved.status == "done"
    assert moved.events_created == 0  # same Event node updated in place
    assert _node_counts(proj) == counts
    updated = proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.title, "
        "o.trelloListName, o.trelloDescription, o.trelloCommentCount, "
        "o.url").result_set[0]
    assert updated[0] == "Write onboarding guide"
    assert updated[1] == "Doing"
    assert updated[2] == "Updated steps."
    assert updated[3] == 2
    assert updated[4] == "https://trello.com/c/card1"
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind").result_set[0][0] == "trello.card.moved"
    goal_edges = proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'})-[:addresses]->"
        "(g:Object {id:'goal-1'}) RETURN count(*)").result_set[0][0]
    assert goal_edges == 1

    # A cursor-less replay (reconnect / credential rotation) re-offers every
    # card with no predecessor, but it must not relabel the live Event back to
    # `created` — the Object payload is current state, the Event keeps the
    # transition it already recorded.
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    after_move_replay = worker.run_one(T0)
    assert after_move_replay is not None
    assert after_move_replay.status == "done"
    assert _node_counts(proj) == counts
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind").result_set[0][0] == "trello.card.moved"

    # ── archive then delete ───────────────────────────────────────────
    fake.cards = [_card(
        name="Write onboarding guide", list_id=LIST_DOING, closed=True)]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    archived = worker.run_one(T0)
    assert archived is not None and archived.status == "done"
    assert _node_counts(proj) == counts
    arch_row = proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloClosed, "
        "o.trelloDeleted").result_set[0]
    assert (arch_row[0], arch_row[1]) == (True, False)
    assert list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt IS NOT NULL").result_set[0]) == [
            "trello.card.archived", True]
    # Same replay after archival: kind AND the archived endedAt survive.
    archived_ended_at = proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.endedAt").result_set[0][0]
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    after_archive_replay = worker.run_one(T0)
    assert after_archive_replay is not None
    assert after_archive_replay.status == "done"
    assert _node_counts(proj) == counts
    assert list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0]) == [
            "trello.card.archived", archived_ended_at]

    # Restore (un-archive) the same card: same node updates back to open.
    fake.cards = [_card(
        name="Write onboarding guide", list_id=LIST_DOING, closed=False)]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    restored = worker.run_one(T0)
    assert restored is not None and restored.status == "done"
    assert _node_counts(proj) == counts
    restore_row = proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloClosed, "
        "o.trelloDeleted").result_set[0]
    assert (restore_row[0], restore_row[1]) == (False, False)
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt IS NULL").result_set[0] == [
            "trello.card.restored", True]
    # A cursor-less replay while the card is OPEN must not carry the stale
    # archived kind/endedAt back onto the live Event.
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    after_restore_replay = worker.run_one(T0)
    assert after_restore_replay is not None
    assert after_restore_replay.status == "done"
    assert _node_counts(proj) == counts
    assert list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt IS NULL").result_set[0]) == [
            "trello.card.restored", True]

    fake.cards = []
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    deleted = worker.run_one(T0)
    assert deleted is not None and deleted.status == "done"
    assert _node_counts(proj) == counts
    del_row = proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloClosed, "
        "o.trelloDeleted").result_set[0]
    assert (del_row[0], del_row[1]) == (True, True)
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind").result_set[0][0] == "trello.card.deleted"
    # Deletion carries only opaque cursor fields: the Event keeps its title
    # (object) and start instant instead of overwriting them with the id/blank.
    assert list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.startedAt, e.object").result_set[0]) == [
            "2026-01-02T10:00:00.000Z", "Write onboarding guide"]
    assert proj.g.query(
        "MATCH (s:Source {url:'https://trello.com/c/card1'}) "
        "RETURN count(*)").result_set[0][0] == 1

    # A tombstoned card the API returns again after a cursor reset must not
    # leave the Event saying `deleted` while the Object says it exists.
    cp.tables["connectors"][0]["sync_cursor"] = None
    fake.cards = [_card(name="Write onboarding guide", list_id=LIST_DOING,
                        closed=True)]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    closed_replay = worker.run_one(T0)
    assert closed_replay is not None and closed_replay.status == "done"
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is False
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind").result_set[0][0] == "trello.card.archived"

    cp.tables["connectors"][0]["sync_cursor"] = None
    fake.cards = [_card(name="Write onboarding guide", list_id=LIST_DOING,
                        closed=False)]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    live_replay = worker.run_one(T0)
    assert live_replay is not None and live_replay.status == "done"
    assert list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt IS NULL").result_set[0]) == [
            "trello.card.restored", True]


def test_vanished_board_is_skipped_not_fatal(sdk) -> None:
    """A board that 404s between the board read and its sub-resources must
    skip that board — not dead-letter the tenant's whole connector — and must
    not tombstone its cards (an unpolled board is never a deletion)."""

    class _BoardScopedFake(FakeTrello):
        def __init__(self, boards, cards_by_board):
            super().__init__(boards=boards, cards=[])
            self.cards_by_board = cards_by_board
            self.vanish: set[str] = set()
            self.reject: set[str] = set()
            self.denied: set[str] = set()
            # Metadata succeeds, but a sub-resource read fails for this board.
            self.sub_fail: dict[str, TrelloAPIError] = {}

        def __call__(self, method, path, params):
            parts = [p for p in path.split("/") if p]
            if len(parts) == 2 and parts[0] == "boards":
                board_id = parts[1]
                self.calls.append((path, dict(params)))
                if board_id in self.vanish:
                    raise TrelloAPIError("trello_not_found", status=404,
                                         permanent=True)
                if board_id in self.reject:
                    raise TrelloAPIError("trello_request_failed", status=400,
                                         permanent=True)
                if board_id in self.denied:
                    raise TrelloAPIError("trello_auth_failed", status=401,
                                         permanent=True)
                for board in self.boards:
                    if board["id"] == board_id:
                        return dict(board)
                raise TrelloAPIError("trello_not_found", status=404,
                                     permanent=True)
            if len(parts) == 3 and parts[0] == "boards":
                board_id, resource = parts[1], parts[2]
                self.calls.append((path, dict(params)))
                if board_id in self.sub_fail:
                    raise self.sub_fail[board_id]
                if board_id in self.vanish:
                    raise TrelloAPIError("trello_not_found", status=404,
                                         permanent=True)
                if board_id in self.reject:
                    raise TrelloAPIError("trello_request_failed", status=400,
                                         permanent=True)
                if board_id in self.denied:
                    raise TrelloAPIError("trello_auth_failed", status=401,
                                         permanent=True)
                if resource == "lists":
                    return [dict(v) for v in self.lists.values()]
                if resource == "labels":
                    return [{"id": k, **v} for k, v in self.labels.items()]
                if resource == "cards":
                    return _page(self.cards_by_board.get(board_id, []),
                                 params, self.ignore_before)
                if resource == "actions":
                    return []
            return super().__call__(method, path, params)

    fake = _BoardScopedFake(
        boards=[{"id": "b1", "name": "B1", "closed": False,
                 "url": "https://trello.com/b/b1"},
                {"id": "b2", "name": "B2", "closed": False,
                 "url": "https://trello.com/b/b2"}],
        cards_by_board={"b1": [_card("card1")],
                        "b2": [dict(_card("card2"), idBoard="b2")]})
    cp = _connector_cp(config={"board_ids": ["b1", "b2"]})
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done", first

    fake.vanish.add("b1")
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    second = worker.run_one(T0)
    assert second is not None and second.status == "done", second
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) "
        "RETURN o.trelloDeleted, o.title").result_set[0] == [
            False, "Write onboarding doc"]
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card2'}) RETURN o.title"
    ).result_set[0][0] == "Write onboarding doc"
    assert "t_card1" in (cp.tables["connectors"][0]["sync_cursor"]
                          .get("cards") or {})

    # The same for a board Trello REJECTS (400, e.g. a malformed configured
    # id): one bad board must not dead-letter the connector either.
    fake.vanish.discard("b1")
    fake.reject.add("b1")
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    third = worker.run_one(T0)
    assert third is not None and third.status == "done", third
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is False
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card2'}) RETURN o.title"
    ).result_set[0][0] == "Write onboarding doc"

    # And a board whose access was revoked while the TOKEN is still valid: the
    # credential is confirmed before deciding the failure is fatal.
    fake.reject.discard("b1")
    fake.denied.add("b1")
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    fourth = worker.run_one(T0)
    assert fourth is not None and fourth.status == "done", fourth
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card2'}) RETURN o.title"
    ).result_set[0][0] == "Write onboarding doc"

    # Metadata reads, but a sub-resource fails mid-scan: still skip only that
    # board and keep its cards (no tombstone, connector stays healthy).
    fake.denied.discard("b1")
    for code, status, permanent in (
            ("trello_not_found", 404, True),
            ("trello_request_failed", 400, True),
            ("trello_auth_failed", 401, True)):
        fake.sub_fail["b1"] = TrelloAPIError(code, status=status,
                                             permanent=permanent)
        assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
        sub = worker.run_one(T0)
        assert sub is not None and sub.status == "done", sub
        assert proj.g.query(
            "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
        ).result_set[0][0] is False
        assert "t_card1" in (cp.tables["connectors"][0]["sync_cursor"]
                              .get("cards") or {})
        assert proj.g.query(
            "MATCH (o:Object {id:'trello-card-card2'}) RETURN o.title"
        ).result_set[0][0] == "Write onboarding doc"
    fake.sub_fail.clear()


def test_card_moved_to_an_unselected_board_is_not_deleted(sdk) -> None:
    """Absence from the watched boards is not proof of deletion: a card the
    API still returns (it moved to a board this connector does not poll) must
    keep its WorkItem, not be tombstoned as `trello.card.deleted`."""
    fake = FakeTrello(cards=[_card(), _card("card2")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    now = {"t": T0}
    worker = _run_trello_worker(cp, sdk, fake, clock=lambda: now["t"])
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"

    # card1 moves to another board: it leaves the polled board's card list but
    # still exists upstream.
    fake.cards = [_card("card2")]
    fake.upstream_cards["card1"] = dict(_card("card1"), idBoard="b-other")
    now["t"] = T0 + timedelta(hours=1)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    moved_away = worker.run_one(now["t"])
    assert moved_away is not None and moved_away.status == "done", moved_away
    assert list(proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) "
        "RETURN o.trelloDeleted, o.title").result_set[0]) == [
            False, "Write onboarding doc"]
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) RETURN e.eventKind"
    ).result_set[0][0] == "trello.card.created"

    # The card is NOT re-probed on every poll: inside the throttle window the
    # poll spends no probe on it, however often it runs.
    probes_before = len([p for p, _ in fake.calls if p.startswith("/cards/")])
    now["t"] = T0 + timedelta(hours=1, minutes=5)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    assert worker.run_one(now["t"]).status == "done"
    assert len([p for p, _ in fake.calls
                if p.startswith("/cards/")]) == probes_before

    # A card that is really gone (probe 404) is still tombstoned once the
    # throttle window has passed.
    fake.upstream_cards.clear()
    fake.cards = []
    now["t"] = T0 + timedelta(hours=3)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    assert worker.run_one(now["t"]).status == "done"
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is True


def test_probe_failure_or_malformed_reply_keeps_card_alive(sdk) -> None:
    """Only an upstream 404 proves deletion. A 400 probe or a malformed 200
    response must keep the mirrored WorkItem alive and in the cursor."""
    fake = FakeTrello(cards=[_card(), _card("card2")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    now = {"t": T0}
    worker = _run_trello_worker(cp, sdk, fake, clock=lambda: now["t"])
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"

    fake.cards = [_card("card2")]
    fake.probe_errors["card1"] = TrelloAPIError(
        "trello_request_failed", status=400, permanent=True)
    now["t"] = T0 + timedelta(hours=1)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    rejected = worker.run_one(now["t"])
    assert rejected is not None and rejected.status == "done", rejected
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is False
    assert "t_card1" in (cp.tables["connectors"][0]["sync_cursor"]
                          .get("cards") or {})

    fake.probe_errors.clear()
    fake.probe_raw["card1"] = ["not", "a", "mapping"]
    now["t"] = T0 + timedelta(hours=3)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    malformed = worker.run_one(now["t"])
    assert malformed is not None and malformed.status == "done", malformed
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is False

    # A genuine 404 still tombstones the card.
    fake.probe_raw.clear()
    now["t"] = T0 + timedelta(hours=5)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    assert worker.run_one(now["t"]).status == "done"
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is True


def test_deletion_probes_are_capped_per_poll(sdk) -> None:
    """At most 50 deletion probes per poll — the first poll after N cards move
    away must not spend N requests — and the cap must not starve the tail."""
    n = 55
    fake = FakeTrello(cards=[_card(f"card{i}") for i in range(n)])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    now = {"t": T0}
    worker = _run_trello_worker(cp, sdk, fake, clock=lambda: now["t"])
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"

    # Every card leaves the watched board but still exists upstream.
    fake.cards = []
    for i in range(n):
        fake.upstream_cards[f"card{i}"] = dict(
            _card(f"card{i}"), idBoard="b-other")
    now["t"] = T0 + timedelta(hours=1)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    assert worker.run_one(now["t"]).status == "done"
    probed = {p.rsplit("/", 1)[-1] for p, _ in fake.calls
              if p.startswith("/cards/")}
    assert len(probed) == 50
    assert proj.g.query(
        "MATCH (o:Object) WHERE o.trelloDeleted = true RETURN count(*)"
    ).result_set[0][0] == 0

    # The next poll probes the five the cap left behind — nobody starves.
    now["t"] = T0 + timedelta(hours=2)
    assert worker.enqueue(
        ORG, CONN, trigger="manual", now=now["t"])["enqueued"]
    assert worker.run_one(now["t"]).status == "done"
    probed = {p.rsplit("/", 1)[-1] for p, _ in fake.calls
              if p.startswith("/cards/")}
    assert len(probed) == n


def test_probe_auth_failure_with_a_valid_token_keeps_the_card(sdk) -> None:
    """A 403 on one card whose TOKEN is still valid must keep the mirrored
    state, not park the tenant's whole connector."""
    fake = FakeTrello(cards=[_card(), _card("card2")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"

    fake.cards = [dict(_card("card2"), name="Edited card2")]
    fake.probe_errors["card1"] = TrelloAPIError(
        "trello_auth_failed", status=403, permanent=True)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    denied = worker.run_one(T0)
    assert denied is not None and denied.status == "done", denied
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloDeleted"
    ).result_set[0][0] is False
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card2'}) RETURN o.title"
    ).result_set[0][0] == "Edited card2"


def test_probe_errors_map_to_sync_retryable_or_permanent(sdk) -> None:
    """The deletion probe's API errors go through the same TrelloAPIError
    mapping as the board scan: rate-limit/timeout retry, revoked token parks."""
    fake = FakeTrello(cards=[_card(), _card("card2")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    adapter = TrelloConnector(
        config={"api_key": "unused", "token": "unused"},
        transport=fake, clock=lambda: T0)
    worker = ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-trello",
        adapters={"trello": adapter}, clock=lambda: T0)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor = cp.tables["connectors"][0]["sync_cursor"]
    assert "t_card1" in cursor["cards"]

    connector = {"config": {"board_ids": [BOARD_ID]}}
    fake.cards = [_card("card2")]
    fake.probe_errors["card1"] = TrelloAPIError(
        "trello_rate_limited", status=429)
    with pytest.raises(SyncRetryableError):
        adapter.poll_events(connector=connector, cursor=cursor,
                            credential="tok-1")
    # A per-card deny is NOT fatal while the token still validates: the card
    # keeps its mirrored state (a revoked TOKEN parks, at
    # test_poll_events_auth_failure_maps_to_permanent_error).
    fake.probe_errors["card1"] = TrelloAPIError(
        "trello_auth_failed", status=401, permanent=True)
    batch = adapter.poll_events(connector=connector, cursor=cursor,
                                credential="tok-1")
    assert batch.events == ()
    fake.probe_errors["card1"] = TrelloAPIError(
        "trello_api_unavailable", status=503)
    with pytest.raises(SyncRetryableError):
        adapter.poll_events(connector=connector, cursor=cursor,
                            credential="tok-1")


def test_probe_revoked_token_with_card_deny_parks_connector(sdk) -> None:
    """A per-card 401/403 re-validates the token: when the token itself is
    revoked the validation call must raise and park the connector, not keep
    the card alive silently."""
    fake = FakeTrello(cards=[_card(), _card("card2")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    adapter = TrelloConnector(
        config={"api_key": "unused", "token": "unused"},
        transport=fake, clock=lambda: T0)
    worker = ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-trello",
        adapters={"trello": adapter}, clock=lambda: T0)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    cursor = cp.tables["connectors"][0]["sync_cursor"]

    fake.cards = [_card("card2")]
    fake.probe_errors["card1"] = TrelloAPIError(
        "trello_auth_failed", status=401, permanent=True)
    fake.member_error = TrelloAPIError(
        "trello_auth_failed", status=401, permanent=True)
    me_calls = len([p for p, _ in fake.calls if p == "/members/me"])
    with pytest.raises(SyncPermanentError):
        adapter.poll_events(
            connector={"config": {"board_ids": [BOARD_ID]}},
            cursor=cursor, credential="tok-1")
    assert len([p for p, _ in fake.calls if p == "/members/me"]) == me_calls + 1


def test_cursorless_replay_carries_event_kind_and_signature(sdk) -> None:
    """A reconciled replay record must also reconcile the ConnectorEvent
    envelope (event_kind/signature) so metrics/ledger consumers agree with the
    graph and no consumer sees the superseded `created` transition."""
    from tortoise.connectors.event_feed import _carry_trello_event_kind

    fake = FakeTrello(cards=[_card()])
    cp = _connector_cp(config={"board_ids": [BOARD_ID]})
    adapter = TrelloConnector(
        config={"api_key": "unused", "token": "unused"},
        transport=fake, clock=lambda: T0)
    worker = ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-trello",
        adapters={"trello": adapter}, clock=lambda: T0)
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    proj = sdk._get_proj()

    fake.cards = [_card(closed=True)]
    batch = adapter.poll_events(
        connector={"config": {"board_ids": [BOARD_ID]}}, cursor=None,
        credential="tok-1")
    replay = batch.events[0]
    assert replay.event_kind == "trello.card.created"
    suffix = replay.signature.split("|", 1)[1]
    carried = _carry_trello_event_kind(proj, replay)
    assert carried.event_kind == "trello.card.archived"
    assert carried.signature == f"trello.card.archived|{suffix}"
    record = next(r for r in carried.records
                  if str(r.get("eventKind") or "").startswith("trello.card."))
    assert record["eventKind"] == "trello.card.archived"


def test_trello_erasure_tombstone_withholds_reingested_card(sdk) -> None:
    """An erased card coordinate is withheld on re-poll, and the connector's
    cursor still advances (the cursor carries the short link, not the erased
    canonical URL, so one erased card cannot dead-letter the whole board)."""
    fake = FakeTrello(cards=[_card()])
    cp = _connector_cp()
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    counts = _node_counts(proj)
    assert "https://trello.com/c/card1" not in json.dumps(
        cp.tables["connectors"][0]["sync_cursor"])

    cp.tables["connector_erasure_tombstones"] = [{
        "id": "tomb-trello-1", "org_id": ORG, "connector_id": CONN,
        "logical_source_key": "", "external_coordinate":
            "https://trello.com/c/card1",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    }]
    fake.cards = [_card(name="Changed after erasure")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done", outcome
    assert outcome.events_withheld == 1
    assert outcome.events_admitted == 0
    assert _node_counts(proj) == counts
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.title"
    ).result_set[0][0] == "Write onboarding doc"


def test_truncated_card_scan_does_not_tombstone_live_cards(sdk) -> None:
    """A scan that stopped at max_pages is partial: a card absent from that
    partial list is NOT deleted (live WorkItems must never be tombstoned by
    pagination truncation)."""
    fake = FakeTrello(cards=[_card("card2")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID],
                               "limit": 1, "max_pages": 1})
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done", first

    # A new card now sorts first; the page of 1 returns only card3, so card2
    # is missing from a TRUNCATED list.
    fake.cards = [_card("card3"), _card("card2")]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    second = worker.run_one(T0)
    assert second is not None and second.status == "done", second
    assert second.adapter_metrics.get("cards_scan_truncated_boards") == 1
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card2'}) "
        "RETURN o.trelloDeleted, o.trelloClosed"
    ).result_set[0] == [False, False]
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card2'}) RETURN e.eventKind"
    ).result_set[0][0] == "trello.card.created"
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card3'}) RETURN e.eventKind"
    ).result_set[0][0] == "trello.card.created"


def test_tenant_config_cannot_unbound_the_page_walk() -> None:
    """`max_pages` and `board_ids` come from a tenant-writable connector row:
    an unbounded page walk would pin the shared sync worker."""
    conn = TrelloConnector(
        config={"api_key": "app-key", "token": "tok-1"},
        transport=FakeTrello(), clock=lambda: T0)
    _, _, max_pages = conn._poll_options({"config": {"max_pages": 10**9}})
    assert max_pages == 1000, max_pages
    assert conn._poll_options({"config": {"max_pages": 0}})[2] == 1
    big = TrelloConnector(
        config={"api_key": "app-key", "token": "tok-1",
                "max_pages": 10**9},
        transport=FakeTrello(), clock=lambda: T0)
    assert big.max_pages == 1000
    assert len(big._configured_boards(
        {"config": {"board_ids": [f"b{i}" for i in range(500)]}})) == 100


def test_comment_pagination_and_truncation_flag() -> None:
    comments = [
        {"id": f"act{i:05d}", "date": "2026-01-02T11:00:00.000Z",
         "data": {"card": {"id": "card1"}, "text": f"comment {i}"},
         "memberCreator": {"fullName": "Bob"}}
        for i in range(1001)
    ]
    fake = FakeTrello(comments=comments)
    conn = TrelloConnector(
        config={"api_key": "app-key", "token": "tok-1",
                "board_ids": [BOARD_ID], "max_pages": 2},
        transport=fake, clock=lambda: T0)
    by_card, truncated = conn._fetch_board_comments(
        BOARD_ID, api_key="k", token="t", include_comments=True, max_pages=2)
    assert truncated is False
    assert len(by_card["card1"]) == 1001
    action_calls = [q for p, q in fake.calls if p.endswith("/actions")]
    assert len(action_calls) == 2 and "before" in action_calls[1]

    fake2 = FakeTrello(comments=comments)
    conn2 = TrelloConnector(
        config={"api_key": "app-key", "token": "tok-1",
                "board_ids": [BOARD_ID], "max_pages": 1},
        transport=fake2, clock=lambda: T0)
    _by_card, truncated2 = conn2._fetch_board_comments(
        BOARD_ID, api_key="k", token="t", include_comments=True, max_pages=1)
    assert truncated2 is True


def test_cursorless_replay_reconciles_event_kind_with_current_state(sdk) -> None:
    """A reconnect (cursor cleared) must not leave Event/Object contradicting
    each other: edit→archive becomes archived, open-after-archive becomes
    restored (endedAt cleared), and a repeated replay keeps the archive instant."""
    fake = FakeTrello(cards=[_card()])
    cp = _connector_cp()
    now = {"t": T0}
    adapter = TrelloConnector(
        config={"api_key": "unused", "token": "unused"},
        transport=fake, clock=lambda: now["t"])
    worker = ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-trello",
        adapters={"trello": adapter}, clock=lambda: T0)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"

    # Moves normally → kind moved.
    fake.cards = [_card(list_id=LIST_DOING)]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) RETURN e.eventKind"
    ).result_set[0][0] == "trello.card.moved"

    # Archived while the cursor is lost: the replay must become archived, not
    # stay mislabelled as moved/updated.
    now["t"] = T0.replace(day=10)
    fake.cards = [_card(list_id=LIST_DOING, closed=True)]
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    row = list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0])
    assert row[0] == "trello.card.archived" and row[1]
    archived_at = row[1]

    # Repeat the cursor-less replay: the archive instant must not drift.
    now["t"] = T0.replace(day=17)
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    row = list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0])
    assert row == ["trello.card.archived", archived_at]

    # Edited WHILE archived (cursor intact) → updated + a fresh endedAt; a
    # later cursor-less replay must keep THAT instant, not the replay's now.
    now["t"] = T0.replace(day=18)
    fake.cards = [_card(name="Edited while archived", list_id=LIST_DOING,
                        closed=True)]
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    edited = list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0])
    assert edited[0] == "trello.card.updated"
    # Editing a card that is ALREADY archived must not move its archive instant.
    assert edited[1] == archived_at
    now["t"] = T0.replace(day=20)
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    assert list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0]) == [
            "trello.card.archived", edited[1]]

    # Restored while cursor is lost: Event becomes restored/open, not archived.
    now["t"] = T0.replace(day=24)
    fake.cards = [_card(list_id=LIST_DOING, closed=False)]
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    row = list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0])
    assert row == ["trello.card.restored", None]
    assert list(proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.trelloClosed"
    ).result_set[0]) == [False]


def test_first_observed_closed_card_replay_preserves_ended_at(sdk) -> None:
    """A card first seen archived carries created + endedAt; a cursor-less
    replay must keep the original endedAt instead of drifting to now."""
    fake = FakeTrello(cards=[_card(closed=True)])
    cp = _connector_cp()
    now = {"t": T0}
    adapter = TrelloConnector(
        config={"api_key": "unused", "token": "unused"},
        transport=fake, clock=lambda: now["t"])
    worker = ConnectorSyncWorker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-trello",
        adapters={"trello": adapter}, clock=lambda: T0)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    first = list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0])
    assert first[0] == "trello.card.created" and first[1]

    now["t"] = T0.replace(day=15)
    cp.tables["connectors"][0]["sync_cursor"] = None
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    assert worker.run_one(T0).status == "done"
    replay = list(proj.g.query(
        "MATCH (e:Event {eventId:'trello-card-card1'}) "
        "RETURN e.eventKind, e.endedAt").result_set[0])
    assert replay == first


def test_skos_legacy_kind_map_migration_covers_trello_kind() -> None:
    """Latest DB-trigger `_skos_resolve_legacy()` carries the Trello source kind
    (and keeps the Notion kinds from the prior redefinition)."""
    latest = None
    for path in sorted((REPO_ROOT / "supabase" / "migrations").glob("*.sql")):
        text = path.read_text()
        if "CREATE OR REPLACE FUNCTION public._skos_resolve_legacy()" in text:
            latest = (path, text)
    assert latest is not None
    _path, sql = latest
    assert "WHEN 'trello_card' THEN 'core:sourceTypes:core:trello_card'" in sql
    assert ("WHEN 'core:trello_card' THEN "
            "'core:sourceTypes:core:trello_card'") in sql


def test_event_worker_and_manifest_register_trello(sdk) -> None:
    cp = _connector_cp()
    worker = build_connector_event_worker(
        cp, sdk_factory=lambda **_: sdk, worker_id="w-built", clock=lambda: T0)
    adapter = worker.get_adapter("trello")
    assert isinstance(adapter, TrelloConnector)
    assert adapter.provider == "trello"
    assert worker.get_adapter("github") is not None

    import yaml

    manifest = yaml.safe_load(
        (REPO_ROOT / "config" / "connector_manifest.yaml").read_text())
    entry = manifest["connectors"]["trello"]
    assert entry["module"] == "tortoise.connectors.trello"
    assert entry["class"] == "TrelloConnector"
    assert entry["active"] is False


def test_poll_events_requires_tenant_credential_not_ambient_token() -> None:
    """A connector row with no credential must NOT fall back to TRELLO_TOKEN
    (process env) — that would mirror another tenant's Trello workspace."""
    fake = FakeTrello(cards=[_card()])
    conn = TrelloConnector(
        config={"api_key": "app-key", "token": "ambient-env-token"},
        transport=fake, clock=lambda: T0)
    with pytest.raises(SyncPermanentError) as err:
        conn.poll_events(connector={"config": {}}, cursor=None,
                         credential=None)
    assert "trello_credentials_missing" in str(err.value)
    with pytest.raises(SyncPermanentError):
        conn.poll_events(connector={"config": {}}, cursor=None,
                         credential="{not-json")
    assert not any(p == "/members/me/boards" for p, _ in fake.calls)


def test_server_owned_app_key_outranks_the_credential_copy(monkeypatch) -> None:
    """An already-connected tenant follows a rotated TRELLO_API_KEY: the app
    key frozen into the credential at connect time is only a fallback."""
    monkeypatch.delenv("TRELLO_API_KEY", raising=False)
    fake = FakeTrello()
    conn = TrelloConnector(
        config={"api_key": "rotated-app-key"},
        transport=fake, clock=lambda: T0)
    conn.poll_events(
        connector={"config": {}}, cursor=None,
        credential=json.dumps({"api_key": "connect-time-key",
                               "token": "tok-1"}))
    assert fake.calls, "expected an upstream call"
    assert {call[1]["key"] for call in fake.calls} == {"rotated-app-key"}
    assert {call[1]["token"] for call in fake.calls} == {"tok-1"}


def test_card_title_with_pii_shape_does_not_refuse_the_cursor(sdk) -> None:
    """Titles are free text and may look like emails/phone numbers; the cursor
    stores only opaque ids/digests so one such card cannot dead-letter sync."""
    fake = FakeTrello(cards=[_card(
        name="Email bob@example.com or call 555-123-4567")])
    cp = _connector_cp()
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done", first
    cursor_json = json.dumps(cp.tables["connectors"][0]["sync_cursor"])
    assert "bob@example.com" not in cursor_json
    assert "555-123-4567" not in cursor_json
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN o.title"
    ).result_set[0][0] == "Email bob@example.com or call 555-123-4567"
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    again = worker.run_one(T0)
    assert again is not None and again.status == "done"
    assert again.events_created == 0


def test_all_digit_trello_ids_do_not_trip_cursor_pii_gate(sdk) -> None:
    """Trello ObjectIds are 24 hex chars whose timestamp prefix makes an
    all-decimal id possible; raw ids match the worker's PHONE_SHAPE gate and
    would dead-letter the connector. Stored cursor ids are prefixed and decoded
    on read, so a board/list/card with all-digit ids syncs and re-syncs."""
    digit_board = "695123456789012345678902"
    digit_list = "695123456789012345678903"
    digit_card = "695123456789012345678901"
    card = _card(digit_card, list_id=digit_list)
    card["idBoard"] = digit_board
    # Real Trello short links are 8 base62 chars, not the 24-hex ObjectId; keep
    # the URL coordinate realistic so this test exercises the CURSOR id gate.
    card["shortLink"] = "ab12cd34"
    card["shortUrl"] = "https://trello.com/c/ab12cd34"
    card["url"] = "https://trello.com/c/ab12cd34/1-write-onboarding-doc"
    fake = FakeTrello(
        boards=[{"id": digit_board, "name": "Digits", "closed": False,
                 "url": f"https://trello.com/b/{digit_board}"}],
        lists={digit_list: {"id": digit_list, "name": "Doing", "closed": False}},
        cards=[card],
    )
    cp = _connector_cp(config={"board_ids": [digit_board]})
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    first = worker.run_one(T0)
    assert first is not None and first.status == "done", first
    assert proj.g.query(
        f"MATCH (o:Object {{id:'trello-card-{digit_card}'}}) "
        "RETURN o.title").result_set[0][0] == "Write onboarding doc"
    cursor = cp.tables["connectors"][0]["sync_cursor"]
    assert f"t_{digit_card}" in cursor["cards"]
    # A second poll decodes the prefixed ids and is an unchanged no-op.
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    second = worker.run_one(T0)
    assert second is not None and second.status == "done", second
    assert second.events_created == 0


def test_per_connector_include_comments_false_is_honored(sdk) -> None:
    fake = FakeTrello(cards=[_card()], comments=[_comment("a1")])
    cp = _connector_cp(config={"board_ids": [BOARD_ID],
                               "include_comments": False})
    worker = _run_trello_worker(cp, sdk, fake)
    proj = sdk._get_proj()
    assert worker.enqueue(ORG, CONN, trigger="manual", now=T0)["enqueued"]
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done", outcome
    assert not any(p.endswith("/actions") for p, _ in fake.calls)
    assert proj.g.query(
        "MATCH (o:Object {id:'trello-card-card1'}) RETURN "
        "o.trelloCommentCount, o.trelloComments"
    ).result_set[0] == [0, []]


# ── hosted enable path (auth URL + connect + boards) ────────────────────────


@pytest.fixture
def trello_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from tests._http_fixtures import patched_tortoise_sdk
    from tortoise import supabase_control as sc

    cp = FakeControlPlane(tables={
        "organizations": [{"id": ORG, "name": "Org",
                           "graph_id": "graph-trello"}],
        "connectors": [],
    })
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    monkeypatch.setenv("TRELLO_API_KEY", "app-key")
    monkeypatch.delenv("TRELLO_RETURN_URL", raising=False)
    fake = FakeTrello()
    import tortoise.connectors.trello as trello_mod

    monkeypatch.setattr(trello_mod, "_http_json", fake)

    from tortoise.hosted_api import app, get_current_org_session_ungated
    app.dependency_overrides[get_current_org_session_ungated] = \
        lambda: {"org_id": ORG, "graph_id": "graph-trello",
                 "default_graph_id": "graph-trello"}
    try:
        with patched_tortoise_sdk(str(tmp_path / "trello-api.db")), \
                TestClient(app) as tc:
            yield tc, cp, fake
    finally:
        app.dependency_overrides.clear()


def test_hosted_auth_connect_rotate_and_boards(trello_client) -> None:
    tc, cp, fake = trello_client

    # The authorize URL is the 2-click start target; state is informational.
    started = tc.post("/v1/connectors/trello/auth")
    assert started.status_code == 200, started.text
    body = started.json()
    assert "https://trello.com/1/authorize?" in body["auth_url"]
    assert "key=app-key" in body["auth_url"]
    assert "scope=read" in body["auth_url"] and "expiration=never" in body["auth_url"]
    assert body["state"]

    # Boards picker works with the token alone (no stored credential read).
    boards = tc.post("/v1/connectors/trello/boards", json={"token": "tok-1"})
    assert boards.status_code == 200, boards.text
    assert boards.json()["boards"] == [{
        "id": BOARD_ID, "name": "Roadmap",
        "url": f"https://trello.com/b/{BOARD_ID}", "closed": False}]

    # Bad token → 401 and no connector row is written.
    bad = tc.post("/v1/connectors/trello/connect", json={"token": "bad-token"})
    assert bad.status_code == 401, bad.text
    assert cp.tables["connectors"] == []

    # Connect validates, stores the encrypted credential, leaves ONE row.
    created = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": [BOARD_ID]})
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["member"]["username"] == "alice"
    assert "credential_enc" not in payload["connector"]
    assert payload["sync_job"]["enqueued"] is True
    jobs = cp.tables.get("connector_sync_jobs") or []
    assert len(jobs) == 1 and jobs[0]["status"] == "queued"
    rows = cp.tables["connectors"]
    assert len(rows) == 1
    row = rows[0]
    assert row["source_type"] == "trello"
    assert row["graph_id"] == "graph-trello"
    assert row["config"]["board_ids"] == [BOARD_ID]
    from tortoise.crypto import decrypt_token
    cred = json.loads(decrypt_token(row["credential_enc"]))
    assert cred == {"api_key": "app-key", "token": "tok-1"}
    # A model-created source_type='trello' connector is accepted at the boundary.
    req = tc.post("/v1/connectors", json={
        "source_type": "trello", "graph_id": "graph-trello"})
    assert req.status_code == 409, req.text  # duplicate row → 409, not 422

    # Repeat connect ROTATES the same row (no second connector) and bumps
    # config_generation. A same-scope rotation (same boards) keeps the cursor
    # so the deletion baseline for mirrored cards survives; a board-selection
    # change clears it and starts a fresh sync.
    row["sync_cursor"] = {"schema": 1, "cards": {}, "boards": {}}
    same_scope = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": [BOARD_ID]})
    assert same_scope.status_code == 200, same_scope.text
    assert len(cp.tables["connectors"]) == 1
    row = cp.tables["connectors"][0]
    assert row["sync_cursor"] == {"schema": 1, "cards": {}, "boards": {}}
    assert int(row["config_generation"]) == 2
    fake.boards.append({"id": "b2", "name": "Second", "closed": False,
                        "url": "https://trello.com/b/b2"})
    rotated = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": ["b2"]})
    assert rotated.status_code == 200, rotated.text
    assert len(cp.tables["connectors"]) == 1
    row = cp.tables["connectors"][0]
    assert row["config"]["board_ids"] == ["b2"]
    assert row["sync_cursor"] is None
    assert int(row["config_generation"]) == 3

    # A board id the token cannot see is refused, naming it — persisting it
    # would 400 on every later poll.
    bogus = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": [BOARD_ID, "not-a-board"]})
    assert bogus.status_code == 422, bogus.text
    assert "not-a-board" in bogus.text

    # A real scope change (adding a board) clears the cursor...
    preserved = {"schema": 1, "cards": {"card1": {"digest": "d"}}}
    row["sync_cursor"] = dict(preserved)
    added = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": ["b2", BOARD_ID]})
    assert added.status_code == 200, added.text
    row = cp.tables["connectors"][0]
    assert row["sync_cursor"] is None
    assert int(row["config_generation"]) == 4
    # ...but an order-only reorder is the SAME scope: cursor survives.
    row["sync_cursor"] = dict(preserved)
    reordered = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": [BOARD_ID, "b2"]})
    assert reordered.status_code == 200, reordered.text
    row = cp.tables["connectors"][0]
    assert row["sync_cursor"] == preserved
    assert int(row["config_generation"]) == 5
    # Existing all-boards scope: [] and omitted/None are the SAME scope.
    row["config"] = {}
    row["sync_cursor"] = dict(preserved)
    all_boards = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "board_ids": []})
    assert all_boards.status_code == 200, all_boards.text
    row = cp.tables["connectors"][0]
    assert row["sync_cursor"] == preserved
    assert int(row["config_generation"]) == 6
    row["config"] = {"board_ids": []}
    row["sync_cursor"] = dict(preserved)
    omitted = tc.post("/v1/connectors/trello/connect", json={"token": "tok-1"})
    assert omitted.status_code == 200, omitted.text
    row = cp.tables["connectors"][0]
    assert row["sync_cursor"] == preserved
    assert int(row["config_generation"]) == 7

def test_hosted_trello_rotation_refuses_a_foreign_graph_row(
        trello_client) -> None:
    """A caller scoped to graph-trello cannot rotate an existing connector row
    scoped to another graph (the GET/PATCH/DELETE visibility boundary)."""
    tc, cp, _fake = trello_client
    cp.tables["connectors"].append({
        "id": "99999999-0000-0000-0000-000000000001",
        "org_id": ORG, "source_type": "trello",
        "config": {"board_ids": [BOARD_ID]},
        "sync_status": "idle", "sync_cursor": {"schema": 1, "cards": {}},
        "credential_enc": "keep-me", "config_generation": 3,
        "graph_id": "graph-other", "created_at": T0.isoformat(),
    })
    resp = tc.post("/v1/connectors/trello/connect", json={"token": "tok-1"})
    assert resp.status_code == 404, resp.text
    row = cp.tables["connectors"][0]
    assert row["credential_enc"] == "keep-me"
    assert int(row["config_generation"]) == 3
    assert row["sync_cursor"] == {"schema": 1, "cards": {}}


def test_hosted_trello_connect_normalizes_graph_id(trello_client) -> None:
    tc, cp, _fake = trello_client
    created = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "graph_id": "  graph-trello  "})
    assert created.status_code == 200, created.text
    assert cp.tables["connectors"][0]["graph_id"] == "graph-trello"
    # Whitespace-only graph_id falls back to the org graph rather than writing
    # an empty graph_id (which would make the connector permanently unusable).
    rotated = tc.post("/v1/connectors/trello/connect", json={
        "token": "tok-1", "graph_id": "   "})
    assert rotated.status_code == 200, rotated.text
    assert cp.tables["connectors"][0]["graph_id"] == "graph-trello"


def test_hosted_trello_offloads_use_the_oauth_pool(trello_client,
                                                  monkeypatch) -> None:
    """These routes are attacker-reachable and make a third-party HTTPS call
    with a 30s bound: on the AUTH-CRITICAL default pool eight slow requests
    would park every auth worker. They must run on the #3669 oauth lane."""
    import tortoise.hosted_api as hosted

    tc, _cp, _fake = trello_client
    seen: list[str] = []
    real_offload = hosted._cp_offload

    async def _recording(fn, *, op, **kwargs):
        seen.append(kwargs.get("pool") or "auth")
        return await real_offload(fn, op=op, **kwargs)

    monkeypatch.setattr(hosted, "_cp_offload", _recording)
    assert tc.post("/v1/connectors/trello/boards",
                   json={"token": "tok-1"}).status_code == 200
    assert tc.post("/v1/connectors/trello/connect",
                   json={"token": "tok-1"}).status_code == 200
    assert tc.post("/v1/connectors/trello/connect",
                   json={"token": "tok-1"}).status_code == 200
    assert len(seen) >= 5 and set(seen) == {"oauth"}, seen


def test_hosted_trello_endpoints_require_configured_key(trello_client,
                                                         monkeypatch) -> None:
    tc, _cp, _fake = trello_client
    monkeypatch.delenv("TRELLO_API_KEY", raising=False)
    assert tc.post("/v1/connectors/trello/auth").status_code == 503
    assert tc.post("/v1/connectors/trello/boards",
                   json={"token": "tok-1"}).status_code == 503
    assert tc.post("/v1/connectors/trello/connect",
                   json={"token": "tok-1"}).status_code == 503
