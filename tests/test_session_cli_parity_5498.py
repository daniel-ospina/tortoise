"""#5498 — the CLI session read surfaces must match the API they read.

Both shipped untested and both were wrong:

* ``tortoise session view`` raised on EVERY session — it read the ``turns``
  COUNT as if it were the turn LIST and called ``len()`` on an int.
* ``tortoise session list`` rendered only ``ID / Turns / Created``, dropping
  six of the nine fields the shared projection carries.

The parity assertions below iterate ``SESSION_LIST_FIELDS`` — the ONE shared
declaration in ``tortoise/session_projection.py`` — rather than a hardcoded
subset. That is the point: a test carrying its own copy of the field list
would drift exactly as the CLI did. Deriving every consumer from one
declaration makes parity structural rather than asserted.
"""

from __future__ import annotations

import io
import json
import re
from unittest import mock

from tortoise.__main__ import (
    _cmd_session_list,
    _cmd_session_view,
    _session_fields,
)
from tortoise.hosted_api import _session_row_dict
from tortoise.session_projection import (
    SESSION_DETAIL_FIELDS,
    SESSION_LIST_FIELDS,
    session_extraction_status,
)

# A realistic `GET /v1/sessions/{id}` body. `turns` is the COUNT and the LIST
# is `turn_points` — this is the exact shape the old CLI crashed on.
DETAIL = {
    "id": "sess-1",
    "created_at": "2026-09-26T00:00:00Z",
    "turns": 2,
    "extracted": 3,
    "actor_user_id": "3326a01e-aaaa-bbbb-cccc-ddddeeeeffff",
    "harness": "claude-code",
    "actor_display": "me@example.com",
    "machine_id": "mbp-14",
    "model": "claude-sonnet-4",
    # #3520: the per-session extraction status object, APPENDED at the end of
    # the projection. `GET /v1/sessions` and `{id}` both serve it and the CLI
    # renders BOTH of its facts — the status word and, when nothing recorded an
    # outcome, the `outcome not recorded` qualifier.
    "extraction": {"status": "stored-and-processed", "extractor": "v2",
                   "outcome_known": True},
    # #3516: the capture-provenance triplet is part of the declared projection,
    # so the fixture must carry it — that is what the binding below is for.
    "client_captured_at": 1700000000.0,
    "client_captured_at_source": "cli_observed",
    "capture_lane": "hook",
    "turn_points": [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ],
    "extracted_points": [],
    "source": "cli",
    # #15541: the persisted #15473 capture diagnostic — a DETAIL-only field, so
    # the fixture carries it in the shape the endpoint serves (an object, or
    # `null` when the session has none) for the same reason the rest of this
    # fixture carries its fields: the binding below is what stops a declared
    # field from being silently absent.
    "capture_diagnostics": {"search": {"mode": "graph"},
                            "consolidation": {"priors": {"points": 2}}},
}

# A positional row exactly as `list_sessions`' SQL RETURN clause produces it.
# The #3520 columns are the LAST two (r[8]/r[9]) — never inserted earlier.
ROW = (
    "sess-1",                      # s.id
    "2026-09-26T00:00:00Z",        # s.created_at
    2,                             # s.turn_count
    3,                             # count(p)
    "3326a01e-aaaa-bbbb-cccc-ddddeeeeffff",   # s.actor_user_id
    "claude-code",                 # s.harness
    "mbp-14",                      # s.machine_id
    "claude-sonnet-4",             # s.model
    True,                          # s.capture_ok         (NEW, #3520)
    "v2",                          # s.capture_extractor  (NEW, #3520)
    # #3516: appended, so the r[0..7] positions above are unchanged.
    1700000000.0,                  # s.client_captured_at
    "cli_observed",                # s.client_captured_at_source
    "hook",                        # s.capture_lane
    # #14232: the in-flight extraction-phase pair, APPENDED LAST (r[13]/r[14])
    # so no positional column above shifts — the same append-only rule #3520 and
    # #3516 followed. `_session_row_dict` reads them as the
    # `phase=`/`phase_at=` qualifiers of the extraction status, so a fixture
    # that stops at r[12] makes it raise IndexError on every row (that is how
    # this pin was found red at the #14232 head, "tuple index out of range").
    # ABSENT, never `null`, on a terminal row: `None` here is the
    # "in-flight, phase unrecorded" arm — see
    # `test_session_capture_status.py` for the terminal shape.
    None,                          # s.capture_extraction_phase    (NEW, #14232)
    None,                          # s.capture_extraction_phase_at (NEW, #14232)
)

#: The RETURN clause is append-only, so the fixture must cover EVERY positional
#: column it reads. Pinned explicitly rather than left implicit: a short tuple
#: only shows up as an opaque `IndexError` inside `_session_row_dict`, which
#: reads as a code defect instead of the fixture drift this binding exists to
#: catch. Extending the RETURN therefore reds HERE, with the arity named.
_ROW_POSITIONAL_COLUMNS = 15  # r[0..14]


def _fake_urlopen(payload):
    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return lambda *a, **k: _Resp(json.dumps(payload).encode())


def _recording_urlopen(payload, calls):
    """Intercept one GET and record what the real command requested."""
    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _open(*args, **kwargs):
        req = args[0] if args else kwargs.get("url")
        if isinstance(req, str):
            method, url, headers = "GET", req, {}
        else:
            method, url = req.get_method(), req.full_url
            headers = {k.lower(): v for k, v in req.header_items()}
        calls.append({"method": method, "url": url,
                      "auth": headers.get("authorization")})
        return _Resp(json.dumps(payload).encode())

    return _open


# ── the P0: it crashed on every session ───────────────────────────────────


def test_session_view_renders_turn_points_without_crashing(capsys):
    """`len()` on the `turns` COUNT raised TypeError on every session."""
    args = mock.Mock(id="sess-1")
    with mock.patch("urllib.request.urlopen", _fake_urlopen(DETAIL)):
        rc = _cmd_session_view(args, "k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    # the count comes from `turns`, the rendered turns come from `turn_points`
    assert re.search(r"^turns\s+2$", out, re.M), out
    assert "[1] USER: hello" in out
    assert "[2] ASSISTANT: hi" in out


def test_turns_is_a_count_and_turn_points_is_the_list(capsys):
    """The distinction the old CLI got wrong, pinned through the REAL command.

    Asserted on the command's OUTPUT, not on the module-level fixture: the
    fixture lives in this file, so asserting on it is true by construction and
    would pass even if `_cmd_session_view` were reverted to `len(data["turns"])`.
    """
    args = mock.Mock(id="sess-1")
    with mock.patch("urllib.request.urlopen", _fake_urlopen(DETAIL)):
        rc = _cmd_session_view(args, "k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    # a COUNT of 2 AND exactly 2 rendered turns
    assert re.search(r"^turns\s+2$", out, re.M), out
    assert re.search(r"^turn_points\s+2$", out, re.M), out
    assert out.count("] USER:") + out.count("] ASSISTANT:") == DETAIL["turns"]


# ── parity: iterate the SHARED declaration, never a local subset ──────────


def _field_lines(out: str) -> list[str]:
    """The non-empty `name value` lines a command printed BEFORE the turns.

    Everything after the first blank line is a different section (the rendered
    turn list), which is legitimately not part of the projection.
    """
    head = out.split("\n\n", 1)[0]
    return [ln for ln in head.splitlines() if ln.strip()]


def _assert_only_declared_field_lines(out: str, declared: frozenset[str]) -> None:
    """Every field line must be `<declared name> <value>` — and nothing else.

    Stronger than comparing a set of scanned names. A `^\\w+` name scan is
    blind to a leaked line whose first token is not a word character, so a
    stray `print("--- debug ---")` or a raw `json.dumps` dump would pass a
    name-set comparison while violating the projection. Checking the first
    TOKEN of every line closes that, and still rejects the substring laxity a
    bare `field in out` had (where `actor_user_id` satisfied a check for `id`).
    """
    lines = _field_lines(out)
    assert lines, f"no field lines rendered; output was {out!r}"
    for line in lines:
        name = line.split()[0]
        assert name in declared, f"undeclared output line: {line!r}"
    assert {ln.split()[0] for ln in lines} == set(declared), out


def test_session_fields_helper_carries_the_values():
    """`_session_fields` renders the VALUES, not merely the labels.

    Values are the part not guaranteed by construction — an error in the
    rendering branches changes them. (That the helper RETURNS every declared
    KEY is true by construction, since it iterates the declared tuple; the
    key-name coverage that matters is asserted on the commands, below.)
    """
    rendered = _session_fields(DETAIL)
    assert rendered["id"] == "sess-1"
    assert rendered["created_at"] == "2026-09-26T00:00:00"
    assert rendered["turns"] == "2"
    assert rendered["extracted"] == "3"
    assert rendered["actor_user_id"] == "3326a01e-aaaa-bbbb-cccc-ddddeeeeffff"
    assert rendered["harness"] == "claude-code"
    assert rendered["actor_display"] == "me@example.com"
    assert rendered["machine_id"] == "mbp-14"
    assert rendered["model"] == "claude-sonnet-4"
    # #3520: the extraction status renders the SERVER's vocabulary member
    # verbatim (the CLI shows what the API said, never a re-worded second
    # opinion) — a dict repr would be a Python data structure at the user, and
    # the unknown-outcome qualifier is spoken beside it below.
    assert rendered["extraction"] == "stored-and-processed"
    # every declared field is bound by a value assertion above — a regression
    # that erased one (e.g. rendered `-`) must not be able to ship green
    assert set(rendered) == set(SESSION_LIST_FIELDS)


def test_session_fields_helper_renders_missing_values_as_dash():
    """Absent fields render `-`; a zero COUNT renders `0`, not `-`."""
    rendered = _session_fields(
        {"id": "s", "created_at": None, "turns": 0, "extracted": None,
         "actor_user_id": None, "harness": None, "actor_display": None,
         "machine_id": None, "model": None, "extraction": None}
    )
    assert rendered["harness"] == "-"
    assert rendered["turns"] == "0"
    assert rendered["extraction"] == "-"
    assert "None" not in set(rendered.values())


def test_session_fields_renders_the_unrecorded_outcome_qualifier():
    """#3520: an UNKNOWN extraction outcome is not rendered as `stored`.

    A commit-created / budget-hold / demo-seeded / longmem-ingest session
    carries `capture_ok = NULL`, so the server reports `stored` with
    `outcome_known: false`. Printing the bare status word would tell the CLI's
    user the session was not processed when nothing recorded whether it was.
    """
    rendered = _session_fields({
        "extraction": {"status": "stored", "extractor": None,
                       "outcome_known": False}})
    assert rendered["extraction"] == "stored (outcome not recorded)"
    assert rendered["extraction"] != "stored"
    # A KNOWN not-processed status (a store-only capture) keeps the plain word —
    # the qualifier is only spoken when the server spoke it.
    known = _session_fields({
        "extraction": {"status": "stored", "extractor": "none",
                       "outcome_known": True}})
    assert known["extraction"] == "stored"


def test_retry_display_shows_current_unknown_outcome_in_both_commands(capsys):
    """#16346: both session commands distinguish a prior result from a retry.

    A retry keeps the previous attempt's status in `extraction` while
    `outcome_known` is explicitly false. Both real commands must print the
    existing neutral CLI value for every recognized status, while known,
    legacy, malformed and unknown controls keep their exact current rendering.
    """
    ABSENT = object()
    UNKNOWN = "stored (outcome not recorded)"
    visible_point = [{"id": "p-visible", "kind": "statement",
                      "content": "already extracted"}]
    cases = [
        # Actual projection: queued/extracting retry after failure, and a
        # retained phase after a previous success.
        ("queued retry after failure",
         session_extraction_status(False, "v2", phase="queued",
                                   phase_at="2026-12-15T00:00:00Z"),
         UNKNOWN, 3, []),
        ("extracting retry after failure with visible point",
         session_extraction_status(False, "v2", phase="extracting",
                                   phase_at="2026-12-15T00:00:00Z"),
         UNKNOWN, 1, visible_point),
        ("retained phase after previous success",
         session_extraction_status(True, "v2", phase="extracting",
                                   phase_at="2026-12-15T00:00:00Z"),
         UNKNOWN, 3, []),
        # Every recognized status explicitly unknown, including without phase.
        ("stored explicitly unknown without phase",
         {"status": "stored", "extractor": None, "outcome_known": False},
         UNKNOWN, 3, []),
        ("processed explicitly unknown without phase",
         {"status": "stored-and-processed", "extractor": "v2",
          "outcome_known": False},
         UNKNOWN, 3, []),
        ("failed explicitly unknown without phase",
         {"status": "stored-extraction-failed", "extractor": "v2",
          "outcome_known": False},
         UNKNOWN, 3, []),
        # Known results and the legacy/malformed/unknown controls.
        ("known failure", session_extraction_status(False, "v2"),
         "stored-extraction-failed", 3, []),
        ("known success", session_extraction_status(True, "v2"),
         "stored-and-processed", 3, []),
        ("known store-only", session_extraction_status(False, "none"),
         "stored", 3, []),
        ("missing extraction block", ABSENT, "-", 3, []),
        ("omitted qualifier", {"status": "stored-extraction-failed",
                                "extractor": "v2"},
         "stored-extraction-failed", 3, []),
        ("numeric zero qualifier", {"status": "stored-extraction-failed",
                                     "extractor": "v2", "outcome_known": 0},
         "stored-extraction-failed", 3, []),
        ("missing status without qualifier", {"extractor": "v2"},
         "-", 3, []),
        ("missing status explicitly unknown",
         {"extractor": "v2", "outcome_known": False},
         "- (outcome not recorded)", 3, []),
        ("unknown status",
         {"status": "future-state", "extractor": "v2",
          "outcome_known": True},
         "future-state", 3, []),
        ("unknown status explicitly unknown",
         {"status": "future-state", "extractor": "v2",
          "outcome_known": False},
         "future-state (outcome not recorded)", 3, []),
        ("non-dictionary extraction", "stored", "-", 3, []),
    ]
    failures = []
    for label, extraction, expected, extracted, extracted_points in cases:
        detail = dict(DETAIL)
        detail.pop("extraction", None)
        if extraction is not ABSENT:
            detail["extraction"] = extraction
        detail["extracted"] = extracted
        detail["extracted_points"] = extracted_points
        list_payload = {k: detail[k] for k in SESSION_LIST_FIELDS
                        if k in detail}
        detail_original = json.loads(json.dumps(detail))
        list_original = json.loads(json.dumps(list_payload))
        expected_extraction_line = f"{'extraction':<17} {expected}"

        list_calls = []
        with mock.patch("urllib.request.urlopen",
                        _recording_urlopen(
                            {"sessions": [list_payload]}, list_calls)):
            rc = _cmd_session_list("k", "https://api.example.invalid")
        list_out = capsys.readouterr().out
        if rc != 0:
            failures.append(f"{label} [list]: rc={rc}")
        expected_list_call = {"method": "GET",
                              "url": "https://api.example.invalid/v1/sessions",
                              "auth": "Bearer k"}
        if list_calls != [expected_list_call]:
            failures.append(
                f"{label} [list]: requests {list_calls!r} "
                f"!= {[expected_list_call]!r}")
        list_lines = _field_lines(list_out)
        list_extraction_lines = [
            ln for ln in list_lines if ln.split()[0] == "extraction"]
        if list_extraction_lines != [expected_extraction_line]:
            failures.append(
                f"{label} [list]: extraction {list_extraction_lines!r} "
                f"!= {[expected_extraction_line]!r}")
        try:
            _assert_only_declared_field_lines(
                list_out, frozenset(SESSION_LIST_FIELDS))
        except AssertionError as exc:
            failures.append(f"{label} [list]: {exc}")
        if list_payload != list_original or detail != detail_original:
            failures.append(f"{label} [list]: payload mutated by read")

        view_calls = []
        with mock.patch("urllib.request.urlopen",
                        _recording_urlopen(detail, view_calls)):
            rc = _cmd_session_view(mock.Mock(id="sess-1"), "k",
                                   "https://api.example.invalid")
        view_out = capsys.readouterr().out
        if rc != 0:
            failures.append(f"{label} [view]: rc={rc}")
        expected_view_call = {
            "method": "GET",
            "url": "https://api.example.invalid/v1/sessions/sess-1",
            "auth": "Bearer k"}
        if view_calls != [expected_view_call]:
            failures.append(
                f"{label} [view]: requests {view_calls!r} "
                f"!= {[expected_view_call]!r}")
        view_lines = _field_lines(view_out)
        view_extraction_lines = [
            ln for ln in view_lines if ln.split()[0] == "extraction"]
        if view_extraction_lines != [expected_extraction_line]:
            failures.append(
                f"{label} [view]: extraction {view_extraction_lines!r} "
                f"!= {[expected_extraction_line]!r}")
        try:
            _assert_only_declared_field_lines(
                view_out, frozenset(SESSION_DETAIL_FIELDS))
        except AssertionError as exc:
            failures.append(f"{label} [view]: {exc}")
        if detail != detail_original or list_payload != list_original:
            failures.append(f"{label} [view]: payload mutated by read")
        if not re.search(r"^turns\s+2$", view_out, re.M):
            failures.append(f"{label} [view]: turns field changed")
        if not re.search(r"^turn_points\s+2$", view_out, re.M):
            failures.append(f"{label} [view]: turn_points count changed")
        if "[1] USER: hello" not in view_out or "[2] ASSISTANT: hi" not in view_out:
            failures.append(f"{label} [view]: saved turns changed")
        if {ln for ln in list_lines if ln.split()[0] != "extraction"} != {
                ln for ln in view_lines
                if ln.split()[0] in SESSION_LIST_FIELDS
                and ln.split()[0] != "extraction"}:
            failures.append(f"{label}: shared surrounding fields differ")

    assert not failures, "\n".join(failures)


def test_api_row_dict_serves_exactly_the_shared_projection():
    """The BINDING: the wire dict and the declaration cannot disagree.

    Exercised on the real unit (`_session_row_dict`), not re-implemented here —
    a test that rebuilds the dict it is checking would be green on a no-op.
    """
    # The fixture's ARITY is part of the binding (#14232): the RETURN clause is
    # append-only, so a fixture that stops short of the newest columns raises an
    # opaque `IndexError` inside `_session_row_dict` instead of naming the drift.
    assert len(ROW) == _ROW_POSITIONAL_COLUMNS, (
        f"the positional fixture carries {len(ROW)} column(s) but the shared "
        f"RETURN clause reads {_ROW_POSITIONAL_COLUMNS} (r[0.."
        f"{_ROW_POSITIONAL_COLUMNS - 1}]) — append the new column(s) to ROW, "
        "never insert them (#3520/#3516/#14232 all append-only)")
    d = _session_row_dict(ROW, {})
    assert set(d) == set(SESSION_LIST_FIELDS)
    assert d["turns"] == 2  # the COUNT, straight from s.turn_count
    # fail-soft: with no member map the display FALLS BACK to the raw id
    assert d["actor_display"] == ROW[4]
    d2 = _session_row_dict(ROW, {ROW[4]: "me@x.com"})
    assert d2["actor_display"] == "me@x.com"
    # a legacy row with NO actor resolves to None, not to a stringified None
    legacy = (*ROW[:4], None, *ROW[5:])
    assert _session_row_dict(legacy, {})["actor_display"] is None


def test_detail_projection_is_the_shared_list_plus_detail_only_fields():
    """The detail payload is the shared projection plus the detail extras."""
    assert set(SESSION_DETAIL_FIELDS) >= set(SESSION_LIST_FIELDS)
    extras = set(SESSION_DETAIL_FIELDS) - set(SESSION_LIST_FIELDS)
    assert extras == {"turn_points", "extracted_points", "source",
                      # #15541: the capture diagnostic is a DETAIL question ("why
                      # did THIS capture not relate two contradictory claims?"),
                      # so it stays off the list projection on purpose.
                      "capture_diagnostics"}
    missing = [f for f in SESSION_DETAIL_FIELDS if f not in DETAIL]
    assert not missing, f"detail fixture is missing declared field(s): {missing}"


# ── the renderers themselves, not just the helper they share ──────────────
#
# `_session_fields` being correct does NOT prove the commands use it. A test
# that only exercises the helper stays green if `_cmd_session_list` is reverted
# to its old hardcoded `ID / Turns / Created` table — which is the very
# regression this change fixes. So drive the REAL command bodies.


def test_session_list_command_renders_every_declared_field(capsys):
    """The regression: `session list` dropped 6 of the 9 declared fields."""
    with mock.patch(
        "urllib.request.urlopen", _fake_urlopen({"sessions": [DETAIL]})
    ):
        rc = _cmd_session_list("k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    # exact in BOTH directions: every declared field appears, and no
    # undeclared line does — the substring laxity is gone.
    _assert_only_declared_field_lines(out, frozenset(SESSION_LIST_FIELDS))
    # the VALUES, not merely the labels
    assert "claude-code" in out
    assert "mbp-14" in out
    assert "claude-sonnet-4" in out
    assert "me@example.com" in out


def test_session_list_command_renders_nothing_outside_the_declaration(capsys):
    """The other direction, through the REAL command.

    Asserted on the command's output because the helper builds its result by
    iterating the declared tuple — an assertion there is true by construction
    and can never fail, however the renderer is changed.
    """
    payload = dict(DETAIL)
    payload["not_a_projection_field"] = "surprise"
    with mock.patch(
        "urllib.request.urlopen", _fake_urlopen({"sessions": [payload]})
    ):
        rc = _cmd_session_list("k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    assert "not_a_projection_field" not in out
    assert "surprise" not in out
    _assert_only_declared_field_lines(out, frozenset(SESSION_LIST_FIELDS))


def test_session_list_command_handles_a_session_with_no_actor(capsys):
    """A legacy row must render `-`, never the string `None`."""
    legacy = dict(DETAIL)
    legacy["actor_user_id"] = None
    legacy["actor_display"] = None
    legacy["machine_id"] = None
    legacy["model"] = None
    with mock.patch(
        "urllib.request.urlopen", _fake_urlopen({"sessions": [legacy]})
    ):
        rc = _cmd_session_list("k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    assert "None" not in out


def test_session_view_command_renders_exactly_the_declared_detail_fields(capsys):
    """`session view` printed 5 fields by hand before this — not the other 7.

    EXACT equality, not a superset: a superset assertion cannot catch a `view`
    that leaks an undeclared key, while the equivalent `list` leak is caught.
    """
    args = mock.Mock(id="sess-1")
    with mock.patch("urllib.request.urlopen", _fake_urlopen(DETAIL)):
        rc = _cmd_session_view(args, "k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    _assert_only_declared_field_lines(out, frozenset(SESSION_DETAIL_FIELDS))


def test_session_view_command_renders_nothing_outside_the_declaration(capsys):
    """The other direction, through the REAL `view` command."""
    payload = dict(DETAIL)
    payload["not_a_projection_field"] = "surprise"
    args = mock.Mock(id="sess-1")
    with mock.patch("urllib.request.urlopen", _fake_urlopen(payload)):
        rc = _cmd_session_view(args, "k", "http://example.invalid")

    out = capsys.readouterr().out
    assert rc == 0
    assert "not_a_projection_field" not in out
    assert "surprise" not in out
    _assert_only_declared_field_lines(out, frozenset(SESSION_DETAIL_FIELDS))


# ── ONE declaration, not two that must be edited in lockstep ──────────────


def test_the_sdk_read_tuple_is_the_same_object_as_the_shared_declaration():
    """#3557 declared these in `sdk.py`; #5498 hoisted them into one module.

    Identity, not equality: an equal-but-separate tuple in `sdk.py` would be a
    second copy that has to be edited in lockstep — the drift class this change
    removes. `tests/test_hosted_api.py` binds whichever object `tortoise.sdk`
    exposes, so that assertion only means something if it IS this one.
    """
    from tortoise.sdk import SESSION_READ_FIELDS as SDK_READ_FIELDS
    from tortoise.session_projection import SESSION_READ_FIELDS

    assert SDK_READ_FIELDS is SESSION_READ_FIELDS
