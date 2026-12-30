"""#4197 — the SAVED BACKLOG: offer the choice, price it, honour it.

The owner decision (recorded verbatim on #4197, 2026-09-19) is that a user whose
sessions were captured store-only (no provider key, #3892; or extraction turned
off, #4258) is OFFERED the choice to extract the saved backlog — with that
option RECOMMENDED and its cost visible before the spend — or to keep only
future conversations, with the choice re-offerable.

What made the choice impossible before this change is the property these tests
pin FIRST: a store-only 2xx was the only capture outcome that left no local
trace at all. A successful extraction writes a receipt; a failure writes a
breadcrumb; a store-only deferral writes neither (deliberately — a receipt
would make every later re-import skip the POST on a stale receipt, and the
session could then never gain its memory points). So the machine could not
enumerate its own backlog, could not price it, could not remember the user's
choice, and could not report which of the three states it was in.

MUTATIONS THAT RED THESE:
  * drop `record_not_processed` from the store-only branch of
    `sessions import` → the ledger stays empty and the report/offer vanish;
  * drop `mark_processed` from the receipt-write success path → a processed
    session stays offered forever (the report never flips);
  * let `record_not_processed` overwrite a `processed` record → a processed
    session is re-offered and re-processed;
  * make `set_policy` store an unknown choice, or make `read_policy` default to
    `declined` for an absent policy → the report claims a choice the user never
    made;
  * gate `--process` on the CLIENT's provider env → the hosted lane's
    recommended action is refused with a remedy its user cannot apply (the P1
    this suite pins in both directions).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from tests._provider_env import pin_provider_routing_env
from tortoise import __main__ as main
from tortoise import capture_backlog as backlog


@pytest.fixture
def places(monkeypatch, tmp_path):
    """A HOME-scoped local state: receipts + ledger derived from ONE base.

    `TORTOISE_IMPORT_RECEIPT_DIR` is the shared override — the ledger derives
    from its PARENT through `hook_install.local_state_dir`, the same derivation
    the receipt writer and the breadcrumb use. That is the property that keeps
    the three local records in one tree (#4373's class), so the fixture uses
    the real derivation rather than pointing the ledger somewhere else.
    """
    home = tmp_path / "home"
    receipts = tmp_path / "receipts"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TORTOISE_IMPORT_RECEIPT_DIR", str(receipts))
    monkeypatch.setenv("TORTOISE_TEST_MODE", "1")
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    (home / ".tortoise").mkdir(parents=True, exist_ok=True)
    (home / ".tortoise" / "credentials.json").write_text(json.dumps(
        {"api_key": "tt_test", "api_url": "https://legit.example.com"}),
        encoding="utf-8")
    for k in ("ANTHROPIC_API_KEY",
              "TORTOISE_SESSION_LLM_MOCK",
              # The upload identity must come from the fixture's own
              # `credentials.json`, never from an ambient shell — otherwise the
              # hosted/self-hosted direction a test pins would be decided by
              # the developer's environment.
              "TORTOISE_API_KEY", "TORTOISE_API_URL"):
        monkeypatch.delenv(k, raising=False)
    # ⚠️ The provider-key set is DERIVED, never the four-name literal this used
    # to carry — the #3695 / #5477 class. #8133 registered ``venice`` in
    # ``ingest._PROVIDERS``, so an ambient ``VENICE_API_KEY`` now makes the
    # backlog report an extraction it CAN run, which silently changes the
    # "missing key" note these tests pin.
    pin_provider_routing_env(monkeypatch)
    return home, receipts


def _transcript(tmp_path: Path, name: str = "session.jsonl", turns: int = 4):
    """A parses-as-pi transcript with `turns` real turns."""
    lines = [
        json.dumps({"type": "message",
                    "message": {"role": "user" if i % 2 == 0 else "assistant",
                                "content": f"saved turn {i} with content"}})
        for i in range(turns)
    ]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _claude_transcript(tmp_path: Path, name: str = "project.jsonl",
                       turns: int = 4):
    """A transcript in the `claude-desktop` shape — the shape the Claude Code
    hook's DURABLE source (`~/.claude/projects/*/*.jsonl`) carries, and the one
    the saved-backlog ledger records for a hook-captured deferral."""
    lines = [
        json.dumps({"type": "assistant" if i % 2 else "user",
                    "message": {"role": "assistant" if i % 2 else "user",
                                "content": f"saved turn {i} with content"}})
        for i in range(turns)
    ]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _text_transcript(tmp_path: Path, name: str = "hook-tmp.jsonl",
                     turns: int = 4):
    """A transcript in the `User:`/`Assistant:` text form `session capture`
    parses (`_parse_transcript`) — what the Claude Code hook's `mktemp`
    conversion holds, and what that hook passes as `--file`."""
    lines = [f"{'User' if i % 2 == 0 else 'Assistant'}: saved turn {i} with content"
             for i in range(turns)]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class _FakeResponse:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _store_only_body(session_id: str, turns: int = 4) -> dict:
    return {
        "session_id": session_id, "turns": turns, "extracted": 0, "points": [],
        "extraction_mode": "no-provider",
        "warnings": ["no LLM provider key configured (set e.g. "
                     "OPENROUTER_API_KEY or DEEPSEEK_API_KEY) — the session's "
                     "turns were STORED and remain searchable, but LLM "
                     "extraction into memory points was skipped"],
        "errors": [], "ok": False,
    }


def _deferred_body(session_id: str, turns: int = 4) -> dict:
    return {
        "session_id": session_id, "turns": turns, "extracted": 0, "points": [],
        "status": "partial", "extraction_mode": "deferred",
        "warnings": ["Transcript stored. Extraction deferred by graph_storage. "
                     "Retry this session when storage is available."],
        "errors": [], "ok": False,
    }


def _extracted_body(session_id: str, turns: int = 4) -> dict:
    body = _store_only_body(session_id, turns)
    body.update({"extraction_mode": "llm:mock", "extracted": 3, "ok": True,
                 "warnings": []})
    return body


def _posting(body_for):
    """A `urllib.request.urlopen` fake that records posted payloads."""
    posted: list[dict] = []

    def _urlopen(req, timeout=None):
        posted.append(json.loads(req.data.decode("utf-8")))
        return _FakeResponse(body_for(posted[-1]))

    return _urlopen, posted


# ── The ledger: three states, and the property none of them may violate ─────


def test_store_only_import_records_the_backlog_and_writes_no_receipt(places,
                                                                     tmp_path):
    """The core defect: the deferral used to leave NO local trace."""
    _, receipts = places
    transcript = _transcript(tmp_path)
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body("imp_store1"))[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness="pi", session_id="imp_store1"))

    assert rc == 0, "a store-only 2xx is a deferral, not a failure"
    assert not receipts.exists() or not list(receipts.glob("*.json")), \
        "a deferred store-only capture must write NO receipt (a receipt would " \
        "make every later re-import skip the POST, #4188)"

    records = backlog.sessions()
    assert [r["session_id"] for r in records] == ["imp_store1"]
    record = records[0]
    assert record["status"] == backlog.STATUS_NOT_PROCESSED
    assert record["file"] == str(transcript)
    assert record["harness"] == "pi"
    assert record["turns"] == 4
    assert record["estimate"] > 0, "the offer must be priceable from the record"
    assert record["reason"] == "no-provider", \
        "the recorded reason is `_deferral_reason`, the same value capture/drain " \
        "write for this body — not a second spelling minted here"


@pytest.mark.parametrize(("mode", "reason", "action"), [
    ("credit-paused", "cap", "raise your spending cap"),
    ("credit-paused", "balance", "add credits to resume now"),
    ("credit-paused", "unavailable", "Re-run this import when processing is available."),
    ("m2-retry-deferred", None, "Re-run this import when processing is available."),
])
def test_paused_import_keeps_wire_reason_out_of_display(
        places, tmp_path, capsys, mode, reason, action):
    transcript = _transcript(tmp_path)
    body = dict(_store_only_body("paused"), extraction_mode=mode,
                credit_pause_reason=reason, warnings=[])
    with mock.patch("urllib.request.urlopen", _posting(lambda _: body)[0]):
        assert main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness="pi", session_id="paused")) == 0
    err = capsys.readouterr().err
    assert action in err and mode not in err
    assert backlog.sessions()[0]["reason"] == mode
    report = backlog.format_report(backlog.summary())
    assert "processing is paused" in report and mode not in report


def test_storage_deferred_import_records_the_backlog_and_writes_no_receipt(
        places, tmp_path, capsys):
    """#17656: the host reports `extraction_mode: deferred` under the
    graph_storage hard stop. It is the same deferral class as store-only —
    a receipt would make every later re-import skip the POST."""
    _, receipts = places
    transcript = _transcript(tmp_path)
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _deferred_body("imp_def1"))[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness="pi", session_id="imp_def1"))

    assert rc == 0, "a storage-deferred 2xx is a deferral, not a failure"
    assert not receipts.exists() or not list(receipts.glob("*.json")), \
        "a storage-deferred capture must write NO receipt"
    records = backlog.sessions()
    assert [r["session_id"] for r in records] == ["imp_def1"]
    assert records[0]["reason"] == "deferred"
    assert "graph storage" in capsys.readouterr().err



@pytest.mark.parametrize(("harness", "expected", "transcript_fn"), [
    # The Pi leg returns inside `_pending_pi_import` before the shared guard.
    ("pi", "Pi import accepted, extraction outcome still unknown.", _transcript),
    # Only a non-Pi leg reaches the `outcome_unrecorded` guard, so a Pi-only
    # row left that guard unexercised (deleting it kept the suite green).
    ("claude-desktop", "outcome not recorded yet", _claude_transcript),
])
def test_a_queued_202_defers_without_a_receipt_or_priced_entry(
        places, tmp_path, capsys, harness, expected, transcript_fn):
    """P1: a 202 acceptance is not an imported receipt. Minting one would make
    every later re-import skip the POST, while the queue may still drain into a
    credit-paused store with no extraction."""
    _, receipts = places
    transcript = transcript_fn(tmp_path)
    queued = {
        "session_id": "imp_queued", "turns": 4, "extracted": 0, "points": [],
        "extraction_mode": None, "errors": [], "warnings": [],
        "extraction_outcome": "unknown",
    }
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: queued)[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness=harness, session_id="imp_queued"))

    assert rc == 0
    assert expected in capsys.readouterr().err, \
        "the honest state must be surfaced on both legs, not silently dropped"
    assert not (receipts / "imp_queued.json").exists(), \
        "a queued 202 must not write an import receipt"
    assert backlog.sessions() == [], \
        "an unrecorded outcome must not be priced as a known deferral (#12362)"


def test_summary_reports_all_three_states_with_cost(places):
    """not-processed / processed / declined — and the cost only counts what a
    run would still spend."""
    backlog.record_not_processed(session_id="s_pending", turns=3, estimate=9)
    backlog.record_not_processed(session_id="s_done", turns=5, estimate=15)
    backlog.mark_processed("s_done", processed_at="2026-10-07T00:00:00Z")

    state = backlog.summary()
    counts = state["counts"]
    assert counts[backlog.STATUS_NOT_PROCESSED] == 1
    assert counts[backlog.STATUS_PROCESSED] == 1
    assert state["declined"] is False, "an UNANSWERED choice is not a decline"
    assert state["cost_units"] == 9, \
        "an already-processed entry's spend already happened"
    assert state["turns"] == 3

    backlog.set_policy(backlog.CHOICE_FUTURE_ONLY, decided_at="2026-10-07T00:00:00Z")
    state = backlog.summary()
    assert state["declined"] is True
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1, \
        "declining is a POLICY: the saved sessions stay listed, not erased"


def test_policy_refuses_an_unknown_choice(places):
    """A typo'd policy would read as asked-and-answered."""
    assert backlog.set_policy("maybe") is False
    assert backlog.read_policy() == {}
    assert backlog.summary()["declined"] is False


def test_record_never_downgrades_a_processed_session(places):
    """A later store-only re-capture must not re-list an extracted session."""
    backlog.record_not_processed(session_id="s_x", turns=2, estimate=6)
    assert backlog.mark_processed("s_x", processed_at="t") is True
    assert backlog.record_not_processed(session_id="s_x", turns=2, estimate=6) \
        is False
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_mark_processed_is_a_noop_for_a_session_never_deferred(places):
    """Inventing a `processed` record would report a backlog that never was."""
    assert backlog.mark_processed("never_seen") is False
    assert backlog.sessions() == []


def test_session_id_cannot_escape_the_ledger_directory(places):
    """The id arrives from a CLI argument and a server response."""
    assert backlog.record_not_processed(session_id="../../escape",
                                        turns=1, estimate=1) is True
    written = list(backlog.backlog_dir().glob("*.json"))
    assert len(written) == 1
    assert written[0].parent == backlog.backlog_dir()
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1


def test_corrupt_records_read_as_nothing_recorded(places):
    """A malformed/unreadable record must not become a traceback in a report."""
    target = backlog.backlog_dir() / "s_broken.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{not json", encoding="utf-8")
    assert backlog.sessions() == []
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 0


def test_no_recommendation_over_an_empty_backlog(places):
    """A recommendation over nothing would turn every capture into an ad."""
    assert backlog.recommendation(backlog.summary()) is None
    assert main._print_backlog_offer() == 0


# ── The CLI: report, decline, process ──────────────────────────────────────


def test_backlog_report_shows_the_cost_before_the_choice(places, capsys):
    home, _ = places
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=6,
                                 estimate=18, reason="no LLM provider key",
                                 file=str(home / "a.jsonl"))
    rc = main.main(["sessions", "backlog"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "1 not-processed" in out
    assert "~18 estimated extraction unit(s)" in out
    assert "6 saved turn(s)" in out
    assert "--process" in out and "Recommended" in out, \
        "the backlog option must be the visibly recommended one"


def test_backlog_json_emits_the_machine_readable_state(places, capsys):
    """`--json` is the machine-readable half of the same state the report
    renders — so the three states are consumable without parsing prose."""
    home, _ = places
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(home / "a.jsonl"))
    rc = main.main(["sessions", "backlog", "--json"])
    out = capsys.readouterr().out

    assert rc == 0
    # JSON ONLY on stdout — a consumer doing `json.loads(out)` must not have to
    # strip a human report first (mirrors `_cmd_fail` / `_emit_json`).
    state = json.loads(out)
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    assert state["cost_units"] == 12
    assert state["declined"] is False
    assert state["statuses"] == [backlog.STATUS_NOT_PROCESSED,
                                 backlog.STATUS_PROCESSED]


def test_backlog_json_emits_the_state_for_an_empty_backlog(places, capsys):
    """An empty backlog is a STATE, not an absence: the machine-readable
    document must exist for it too, rather than an early-return sentence."""
    rc = main.main(["sessions", "backlog", "--json"])
    out = capsys.readouterr().out

    assert rc == 0
    state = json.loads(out)
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 0
    assert state["counts"][backlog.STATUS_PROCESSED] == 0
    assert state["declined"] is False


def _set_api_url(home, url: str) -> None:
    (home / ".tortoise" / "credentials.json").write_text(
        json.dumps({"api_key": "tt_test", "api_url": url}), encoding="utf-8")


def test_backlog_process_is_not_refused_on_a_hosted_target(places, capsys):
    """P1: on the HOSTED lane extraction is decided SERVER-side (the
    deployment sets the provider key), so a client with no local key must still
    be able to run the RECOMMENDED action. The old gate read the CLIENT's env,
    refused, and named a remedy a hosted user could not apply.

    MUTATION THAT REDS THIS: restore the unconditional
    `_llm_provider_available()` refusal in `_process_saved_backlog`.
    """
    home, _ = places
    _set_api_url(home, "https://api.premiselabs.co")
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(transcript))
    urlopen, posted = _posting(lambda payload: _extracted_body("s_1"))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert [p["session_id"] for p in posted] == ["s_1"], \
        "the hosted run must reach the POST the user asked for"
    assert "Cannot process" not in out
    assert "no LLM provider key is configured on this machine" not in out, \
        "the hosted lane gets no client-side key note"
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_backlog_process_notes_a_missing_key_only_for_a_self_hosted_target(
        places, capsys):
    """The genuinely-local direction: the note names the SELF-HOSTED target
    and a remedy its user can apply. It is a NOTE, not a refusal — the run's
    per-entry verdict comes from the LEDGER, so it is safe to attempt, and a
    refusal would still assert a server-side fact the client cannot have.

    MUTATION THAT REDS THIS: drop `_backlog_provider_warning()` → the local
    user gets no signal at all.
    """
    home, _ = places
    _set_api_url(home, "https://selfhosted.example.com")
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(transcript))
    urlopen, posted = _posting(lambda payload: _store_only_body("s_1"))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert "self-hosted (selfhosted.example.com)" in out, out
    assert "OPENROUTER_API_KEY" in out and "DEEPSEEK_API_KEY" in out
    assert [p["session_id"] for p in posted] == ["s_1"], \
        "a note is not a refusal — the run still attempts the re-capture"
    # The verdict is read from the ledger, so a still-store-only run is honest.
    assert rc == 1
    assert "still not extracted" in out
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1


def test_backlog_process_re_runs_the_capture_and_marks_the_entry_processed(
        places, capsys, monkeypatch):
    """The backlog run drives the EXISTING re-capture path (the #2335 gate) —
    the same POST the keyed `sessions import` makes, so the #4194 turn write
    (and its embedding) lands for the stored turns too."""
    home, receipts = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(transcript))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    urlopen, posted = _posting(lambda payload: _extracted_body("s_1"))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert [p["session_id"] for p in posted] == ["s_1"]
    assert "re-capturing s_1" in out, "progress is visible (#4197 AC6)"
    assert "extracted ✓" in out
    assert "1 processed, 0 still not-processed" in out, "completion is visible"
    assert (receipts / "s_1.json").exists(), \
        "the re-capture took the normal receipt path"
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_PROCESSED] == 1
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 0
    assert state["cost_units"] == 0


def test_a_multi_entry_run_prints_one_cost_report_and_one_completion(
        places, capsys, monkeypatch):
    """The cost is shown ONCE before the spend, then progress, then a
    completion — never N copies of the report burying the verdict."""
    home, _ = places
    first = _transcript(home, "a.jsonl")
    second = _transcript(home, "b.jsonl")
    for sid, path in (("s_1", first), ("s_2", second)):
        backlog.record_not_processed(session_id=sid, harness="pi", turns=4,
                                     estimate=12, reason="no LLM provider key",
                                     file=str(path))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    urlopen, _ = _posting(lambda payload: _extracted_body("mock"))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert out.count("Saved backlog:") == 1, out
    assert out.count("Saved backlog run complete") == 1, out
    assert "[1/2]" in out and "[2/2]" in out
    assert "2 processed, 0 still not-processed" in out
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 2


def test_backlog_process_keeps_a_failed_entry_and_reports_it(places, capsys,
                                                             monkeypatch):
    """A verdict read from the LEDGER, never from the import's exit code: a
    still-store-only re-import exits 0 while extracting nothing."""
    home, _ = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(transcript))
    # A key is "available" but the server still stores-only (extraction
    # disabled org / provider rejected the work): the run must NOT claim it.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body("s_1"))[0]):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 1
    assert "still not extracted" in out
    assert "0 processed, 1 still not-processed" in out
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1


def test_backlog_process_reports_a_missing_transcript(places, capsys,
                                                      monkeypatch):
    home, _ = places
    backlog.record_not_processed(session_id="s_gone", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(home / "vanished.jsonl"))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 1
    assert "still not extracted" in out
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1


def test_future_only_records_the_choice_and_leaves_the_backlog_alone(
        places, capsys):
    home, _ = places
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(home / "a.jsonl"))
    with mock.patch("urllib.request.urlopen") as urlopen:
        rc = main.main(["sessions", "backlog", "--future-only"])
    out = capsys.readouterr().out

    assert rc == 0
    assert not urlopen.called, "declining must not extract anything"
    assert "Only future conversations" in out or "only future conversations" in out
    state = backlog.summary()
    assert state["declined"] is True
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1

    # The declined state is distinguishable from "processed" and the choice is
    # re-offerable: the report names the way back.
    following = main.main(["sessions", "backlog"])
    out = capsys.readouterr().out
    assert following == 0
    assert "declined" in out
    assert "--process" in out


def test_future_only_is_overridden_by_a_later_explicit_process(places,
                                                               monkeypatch,
                                                               capsys):
    home, _ = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(transcript))
    assert backlog.set_policy(backlog.CHOICE_FUTURE_ONLY, decided_at="t") is True
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_1"))[0]):
        rc = main.main(["sessions", "backlog", "--process"])
    capsys.readouterr()

    assert rc == 0
    assert backlog.read_policy()["choice"] == backlog.CHOICE_BACKLOG
    assert backlog.summary()["declined"] is False


def test_a_keyed_import_retires_the_entry_and_offers_what_remains(
        places, capsys, monkeypatch):
    """The offer appears at the point the key just proved it works (#4197 AC1),
    and only while a backlog remains."""
    home, _ = places
    first = _transcript(home, "a.jsonl")
    second = _transcript(home, "b.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(first))
    backlog.record_not_processed(session_id="s_2", harness="pi", turns=4,
                                 estimate=12, reason="no LLM provider key",
                                 file=str(second))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_1"))[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(first), harness="pi", session_id="s_1"))
    out = capsys.readouterr().out

    assert rc == 0
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_PROCESSED] == 1
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    assert "Saved backlog: 1 not-processed" in out
    assert "--process" in out

    # With the backlog exhausted the offer goes silent — an ordinary import
    # must not become an advertisement.
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_2"))[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(second), harness="pi", session_id="s_2"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "Saved backlog" not in out
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 0


def test_doctor_reports_the_backlog_and_the_recommended_action(places, capsys,
                                                               tmp_path):
    """`tortoise doctor` is where the provider key's state is reported, so it is
    where the owner's choice belongs."""
    home, _ = places
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=10,
                                 estimate=30, reason="no LLM provider key",
                                 file=str(home / "a.jsonl"))
    main.main(["doctor", "--offline", "--path", str(tmp_path / "doctor.db")])
    out = capsys.readouterr().out

    line = next(ln for ln in out.splitlines() if "Saved backlog" in ln)
    assert "1 saved session(s)" in line
    assert "~30 estimated extraction unit(s)" in line
    assert "--process" in line and "Recommended" in line


def test_doctor_is_silent_about_a_backlog_that_does_not_exist(places, capsys,
                                                              tmp_path):
    main.main(["doctor", "--offline", "--path", str(tmp_path / "doctor.db")])
    out = capsys.readouterr().out
    assert "Saved backlog" not in out


def test_the_stored_backlog_survives_an_unwritable_ledger(places, capsys):
    """Every ledger write is best-effort: losing the offer must never cost the
    capture (the hook path's fail-open contract)."""
    with mock.patch.object(backlog, "_write_json", return_value=False):
        assert backlog.record_not_processed(session_id="s_1", turns=1,
                                            estimate=3) is False
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 0


# ── The contracts the read path and the run must not violate ───────────────


def test_a_degraded_extraction_does_not_retire_the_entry(places, tmp_path,
                                                        monkeypatch, capsys):
    """A receipt is NOT proof that extraction ran. A DEGRADED 2xx
    (`extraction_mode` error/empty, or a non-empty `errors` list) stored the
    turns and extracted nothing, so it DEFERS like a store-only response:
    retiring the entry would mark a session `processed` that gained no memory
    points, and writing a receipt would make every later re-import
    short-circuit BEFORE the POST, so the entry could never be retired either.
    This runs the whole loop twice, so it also reds the livelock."""
    _, receipts = places
    transcript = _transcript(tmp_path)
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 file=str(transcript), estimate=12,
                                 reason="no LLM provider key")
    degraded = _store_only_body("s_1")
    degraded.update({"extraction_mode": "error", "extracted": 0, "ok": False,
                     "errors": ["upstream provider 500"], "warnings": []})
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: degraded)[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness="pi", session_id="s_1"))

    assert rc == 0, "a degraded 2xx is a deferral, not a hard failure"
    assert not (receipts / "s_1.json").exists(), \
        "a receipt would make every later re-import skip the POST, so the " \
        "session could never gain its memory points"
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1, \
        "the entry must stay pending: no extraction ever ran for it"
    assert state["counts"][backlog.STATUS_PROCESSED] == 0

    # …and the pending entry must still be ACTIONABLE: the recommended run has
    # to be able to re-POST it, or every read surface offers it forever.
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    urlopen, posted = _posting(lambda payload: _extracted_body("s_1"))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert [p["session_id"] for p in posted] == ["s_1"], \
        "the re-offer must actually re-POST, not be skipped by a stale receipt"
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_a_session_id_cannot_shadow_the_policy_record(places):
    """The policy record lives in its OWN subdirectory, so no session id can
    address it — including the spellings a naive reserved-name rule misses.
    A relocating rule (`policy` -> `_policy`) is also not injective, and a
    case-insensitive filesystem collapses `POLICY` onto `policy`; both left
    the user's recorded choice destroyed and the session record invisible,
    since the scan skipped that name."""
    assert backlog.set_policy(backlog.CHOICE_FUTURE_ONLY, decided_at="t") is True
    for sid in ("policy", "POLICY", "Policy", "_policy", "s-policy"):
        assert backlog.record_not_processed(session_id=sid, turns=2,
                                            estimate=6) is True

    assert backlog.read_policy()["choice"] == backlog.CHOICE_FUTURE_ONLY, \
        "no session id may overwrite the recorded policy"
    ids = {r["session_id"] for r in backlog.sessions()}
    assert {"policy", "POLICY", "Policy"} & ids, \
        "a session id spelled like the old reserved name must be VISIBLE"
    # The separation is injective: `_policy` is its own record, not the
    # policy's and not `policy`'s (which the relocating rule this replaced
    # would have collided).
    assert {"_policy", "s-policy"} <= ids
    # …and the policy record sits in its own namespace, so it can never be one
    # of the session records.
    policy_dir = backlog.backlog_dir() / "policy"
    assert (policy_dir / "choice.json").is_file()
    assert not any(p.parent == policy_dir for p in backlog.backlog_dir().glob("*.json"))
    assert backlog.summary()["declined"] is True
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] >= 3


def test_the_ledger_never_reaches_the_developers_real_home(monkeypatch):
    """A test (or a PROCESS a test spawns) must never write into the
    developer machine's real ledger (#3721's trap — the same rule
    `capture_spool.spool_dir` and `hook_install`'s src-dir base follow).
    Without an explicit override the path is derived from the test id."""
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    monkeypatch.setenv("HOME", os.path.expanduser("~"))
    assert "tortoise-capture-backlog-tests" in backlog.backlog_dir().parts


def test_an_unresolvable_home_cannot_break_the_read_path(monkeypatch):
    """`Path.home()` is fallible (`$HOME` as a literal `~`) and these run on a
    capture's SUCCESS path — a local-bookkeeping failure must degrade to the
    neutral state, never to a traceback after the POST has committed.
    Precedent: `test_hook_run_observation.py`'s resolvable-home guard.

    `PYTEST_CURRENT_TEST` is cleared so the derivation really is reached (the
    test-id fail-safe would otherwise mask it)."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("TORTOISE_IMPORT_RECEIPT_DIR", raising=False)
    monkeypatch.setenv("HOME", "~")
    assert backlog.sessions() == []
    assert backlog.read_policy() == {}
    assert backlog.set_policy(backlog.CHOICE_BACKLOG) is False
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 0
    assert state["declined"] is False
    assert backlog.recommendation(state) is None


def test_a_malformed_record_reads_as_unpriced_not_as_a_traceback(places):
    """The read path runs after a successful capture: a record a human (or an
    older build) edited must read as unpriced, never as a crash and never as a
    free run."""
    target = backlog.backlog_dir() / "s_bad.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({
        "session_id": "s_bad", "status": backlog.STATUS_NOT_PROCESSED,
        "turns": "not-a-number", "estimate": "not-a-number",
    }), encoding="utf-8")

    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    assert state["cost_units"] == 0
    assert state["cost_unknown"] == 1
    report = backlog.format_report(state)
    assert "could not be priced" in report
    assert "cost unknown" in report


def test_the_offer_price_is_the_product_estimator(places):
    """The number the offer shows and the number the hosted 402 gate charges
    are the SAME unit (`sdk._session_extraction_estimate`), so a regression
    that re-priced the offer locally would show up here. An estimator FAILURE
    is `None` (unpriced), never `0` — a free-looking run that spends budget is
    the inverse of the cost-visible-before-the-spend promise."""
    from tortoise.sdk import _session_extraction_estimate

    conversation = [{"role": "user", "content": "a" * 400},
                    {"role": "assistant", "content": "b" * 400}]
    assert backlog.estimate_units(conversation) == \
        int(_session_extraction_estimate(conversation))
    assert backlog.estimate_units(conversation) > 0
    assert backlog.estimate_units(None) == 0
    assert backlog.estimate_units([]) == 0

    with mock.patch("tortoise.sdk._session_extraction_estimate",
                    side_effect=RuntimeError("estimator unavailable")):
        assert backlog.estimate_units(conversation) is None, \
            "a failed price is UNKNOWN, not free"

    # …and an unpriced entry must read as unpriced end to end, rather than
    # being summed as a zero-cost run.
    assert backlog.record_not_processed(session_id="s_unpriced", turns=3,
                                        estimate=None) is True
    state = backlog.summary()
    assert state["cost_units"] == 0
    assert state["cost_unknown"] == 1
    assert "could not be priced" in backlog.format_report(state)


def test_a_verify_probe_is_never_recorded_in_the_backlog(places, tmp_path):
    """A `session verify` probe's transcript is synthetic and lives in a
    tempdir removed at exit; recording it would leave a ledger entry that no
    read surface could ever act on."""
    from tortoise.capture_spool import is_probe_session_id

    probe_id = "verify-claude-20261011T000000Z-abcdef"
    assert is_probe_session_id(probe_id)
    transcript = _transcript(tmp_path)
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body(probe_id))[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness="pi", session_id=probe_id))

    assert rc == 0
    assert backlog.sessions() == []


def test_future_only_on_an_empty_backlog_prints_no_recommendation(places,
                                                                 capsys):
    """`recommendation()` is `None` when nothing is pending; printing it
    unguarded emitted a literal `None`."""
    rc = main.main(["sessions", "backlog", "--future-only"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "None" not in out
    assert backlog.read_policy()["choice"] == backlog.CHOICE_FUTURE_ONLY


def test_the_process_report_matches_the_action_it_starts(places, capsys,
                                                        monkeypatch):
    """Overriding a prior `--future-only` must READ as an override: rendering
    the PRE-run state printed "the saved backlog is NOT extracted" immediately
    before extracting it."""
    home, _ = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, file=str(transcript))
    assert backlog.set_policy(backlog.CHOICE_FUTURE_ONLY, decided_at="t") is True
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_1"))[0]):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    run_report = out.split("[1/1]")[0]
    assert "NOT extracted" not in run_report
    # The report describes the run being STARTED: the policy override is
    # recorded first, so the state reads `not declined`, not `declined`.
    assert "not declined" in run_report


def test_an_unwritable_ledger_fails_softly_for_real(places):
    """The "every write is best-effort and never raises" contract is only
    proven against a REAL failure — a regular file where the ledger directory
    must be — not against a mock that guarantees the result."""
    directory = backlog.backlog_dir()
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.write_text("not a directory", encoding="utf-8")

    assert backlog.record_not_processed(session_id="s_1", turns=1,
                                        estimate=3) is False
    assert backlog.mark_processed("s_1") is False
    assert backlog.set_policy(backlog.CHOICE_BACKLOG) is False
    assert backlog.sessions() == []
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 0


# ── The hook path: recorded durably, and actually re-processable ───────────


def test_a_store_only_session_capture_records_the_durable_transcript(
        places, tmp_path):
    """The Claude Code hook's `--file` is its own `mktemp` conversion, deleted
    on exit — so `--transcript-path` (the durable Claude project transcript) is
    what the ledger must record, under the PARSER name `claude-desktop`, not
    the capture alias `claude` that `sessions import` has no parser for."""
    home, _ = places
    transient = _text_transcript(home, "hook-tmp.jsonl")
    durable = _claude_transcript(home, "project.jsonl")

    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body("s_hook"))[0]):
        rc = main._cmd_session_capture(
            main.argparse.Namespace(file=str(transient), harness="claude",
                                    transcript_path=str(durable),
                                    session_id="s_hook", model=None),
            "tt_test", "https://legit.example.com")
    transient.unlink()  # the hook's `trap` — gone before the user ever asks

    assert rc == 0
    record = backlog.sessions()[0]
    assert record["status"] == backlog.STATUS_NOT_PROCESSED
    assert record["file"] == str(durable), \
        "a deleted temp path can never be re-processed"
    assert record["harness"] == "claude-desktop", \
        "the parser name for the durable file — `claude` has no parser"
    assert durable.exists()


def test_a_hook_recorded_entry_is_actually_processable(places, capsys,
                                                      monkeypatch):
    """The point of recording the DURABLE transcript: an entry written by the
    hook path must be re-capturable, not merely listed. Both halves of the old
    defect would red this — the deleted temp path AND the `claude` harness
    `parse_transcript` refuses."""
    home, _ = places
    transient = _text_transcript(home, "hook-tmp.jsonl")
    durable = _claude_transcript(home, "project.jsonl")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body("s_hook"))[0]):
        assert main._cmd_session_capture(
            main.argparse.Namespace(file=str(transient), harness="claude",
                                    transcript_path=str(durable),
                                    session_id="s_hook", model=None),
            "tt_test", "https://legit.example.com") == 0
    transient.unlink()

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    urlopen, posted = _posting(lambda payload: _extracted_body("s_hook"))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert [p["session_id"] for p in posted] == ["s_hook"]
    assert "1 processed, 0 still not-processed" in out
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_a_legacy_claude_harness_record_still_processes(places, capsys,
                                                       monkeypatch):
    """A record written before the harness alias existed (`claude`, the hook's
    capture name) must still process: `parse_transcript` knows
    `claude-desktop`, and the alias is resolved at the point of use."""
    home, _ = places
    transcript = _claude_transcript(home, "legacy.jsonl")
    backlog.record_not_processed(session_id="s_legacy", harness="claude",
                                 turns=4, estimate=12, file=str(transcript))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_legacy"))[0]):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "1 processed, 0 still not-processed" in out
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_the_transcript_path_flag_reaches_the_ledger_through_the_parser(
        places, tmp_path):
    """The flag must be wired in the REAL parser, not only in a hand-built
    Namespace: the consumer reads it with `getattr(args, "transcript_path",
    None)`, which SILENTLY falls back to the transient `--file` if the flag
    ever leaves the parser — reintroducing the deleted-temp-path defect with
    the suite still green."""
    home, _ = places
    transient = _text_transcript(home, "hook-tmp.jsonl")
    durable = _claude_transcript(home, "project.jsonl")

    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body("s_cli"))[0]):
        rc = main.main(["session", "capture", "--file", str(transient),
                        "--harness", "claude",
                        "--transcript-path", str(durable),
                        "--session-id", "s_cli"])
    transient.unlink()

    assert rc == 0
    record = backlog.sessions()[0]
    assert record["file"] == str(durable)
    assert record["harness"] == "claude-desktop"


def test_a_hook_capture_that_extracts_retires_a_deferred_entry(places,
                                                               tmp_path):
    """The hook path's OTHER half: once the hook captures a previously
    deferred session WITH extraction, its ledger entry must be retired. Only
    the `sessions import` half is otherwise pinned, so deleting this call left
    a session deferred once and forever re-offered."""
    home, _ = places
    first = _text_transcript(home, "hook-tmp.jsonl")
    args = main.argparse.Namespace(file=str(first), harness="claude",
                                   transcript_path=None,
                                   session_id="s_retire", model=None)
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _store_only_body("s_retire"))[0]):
        assert main._cmd_session_capture(
            args, "tt_test", "https://legit.example.com") == 0
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1

    # The second capture carries MORE turns, so the spool sees new content and
    # actually re-files it (an unchanged entry is "already filed — nothing to
    # capture" and never reaches the extraction branch).
    args.file = str(_text_transcript(home, "hook-tmp.jsonl", turns=6))
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_retire"))[0]):
        assert main._cmd_session_capture(
            args, "tt_test", "https://legit.example.com") == 0
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_PROCESSED] == 1, \
        "a hook capture that extracted must retire the entry"
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 0


def test_process_names_an_entry_with_no_recorded_transcript(places, capsys,
                                                            monkeypatch):
    """A record with no `file` (a hand-edited ledger, or an older build) must
    be NAMED as skipped rather than silently counted as processed."""
    home, _ = places
    good = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_file", harness="pi", turns=4,
                                 estimate=12, file=str(good))
    backlog.record_not_processed(session_id="s_nofile", harness="pi", turns=2,
                                 estimate=6, file=None)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_file"))[0]):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "1 processed, 0 still not-processed" in out
    assert "skipped s_nofile" in out
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_PROCESSED] == 1
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    # The skipped entry stays not-processed, so the run must not report a
    # fully-drained backlog.
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1


def test_process_with_nothing_to_do_does_not_blame_the_provider_key(
        places, capsys):
    """An empty backlog on a keyless machine is a no-op, not a missing-key
    error: the stated cause would be false."""
    rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "No saved backlog to process." in out
    assert "no LLM provider key" not in out


def test_json_refuses_to_be_combined_with_an_action(places):
    """`--json` is the state document, not an action. Both action branches
    return before the report, so combining them used to print prose and NO
    document while the flag was silently ignored. argparse must refuse it."""
    with pytest.raises(SystemExit):
        main.main(["sessions", "backlog", "--future-only", "--json"])
    with pytest.raises(SystemExit):
        main.main(["sessions", "backlog", "--process", "--json"])


# ── `session drain`: the THIRD consent-gated transmission primitive ─────────


def test_a_drain_delivered_store_only_session_is_recorded(places, capsys,
                                                          tmp_path,
                                                          monkeypatch):
    """`session drain` files a session spooled by an interrupted capture, and a
    store-only server response there left NO local record at all — turns stored,
    no receipt (by design), the capture-failure breadcrumb cleared by the 2xx —
    so the offer missed exactly the case it exists for. The drain must record
    it.

    The spool keeps the turns but not the transcript PATH, so the entry is
    recorded without one; the read surface and `--process` say so instead of
    claiming the backlog is empty.

    MUTATION THAT REDS THIS: drop `_record_drain_deferrals` from
    `_cmd_session_drain`.
    """
    from tortoise.capture_spool import (
        PostOutcome,
        Snapshot,
        key_fingerprint,
        spool_dir,
        write_spool_entry,
    )

    home, _ = places
    _set_api_url(home, "https://legit.example.com")
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("TORTOISE_CAPTURE", "1")
    turns = [{"role": "user", "content": "stored turn"},
             {"role": "assistant", "content": "stored reply"}]
    write_spool_entry(spool_dir(), Snapshot(
        session_id="s_drained", turns=turns, source="t", machine_id="m",
        harness="claude", destination={"endpoint": "https://legit.example.com", "org_id": None, "graph_id": None},
        credential_fingerprint=key_fingerprint("tt_test")))

    monkeypatch.setattr(
        main, "_session_post",
        lambda api_key, api_url: (lambda payload: PostOutcome(
            ok=True, status=200, body=_store_only_body("s_drained"))))
    rc = main.main(["session", "drain"])
    out = capsys.readouterr().out

    assert rc == 0, out
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    record = backlog.sessions()[0]
    assert record["session_id"] == "s_drained"
    assert record["harness"] == "claude"
    assert record["turns"] == 2
    assert record["reason"] == "no-provider"
    assert record["file"] is None, "the spool holds turns, not the path"


def test_a_drain_record_never_erases_a_known_transcript_path(places):
    """A record written WITHOUT a path must not erase one a previous writer
    recorded: `session capture` knows the durable transcript, the drain does
    not. Losing the path would leave an entry the run can no longer act on.

    MUTATION THAT REDS THIS: make `record_not_processed` rebuild the record
    from its own arguments alone (the pre-fix shape).
    """
    home, _ = places
    transcript = home / "a.jsonl"
    transcript.write_text("User: hi\nAssistant: yes\n", encoding="utf-8")
    assert backlog.record_not_processed(
        session_id="s_1", harness="claude-desktop", file=str(transcript),
        turns=2, estimate=6) is True
    assert backlog.record_not_processed(
        session_id="s_1", harness="claude", turns=2, estimate=6,
        reason="no-provider") is True

    assert backlog.sessions()[0]["file"] == str(transcript)


def test_process_reports_unprocessable_entries_instead_of_claiming_no_backlog(
        places, capsys):
    """A drain-recorded entry has no transcript path. `--process` must not say
    "No saved backlog to process" — the backlog is not empty, it is
    unprocessable — and must give the remedy.

    MUTATION THAT REDS THIS: restore the `if not entries: print("No saved
    backlog to process.")` early return that skipped the skipped-entry lines.
    """
    backlog.record_not_processed(session_id="s_drained", harness="claude",
                                 turns=4, estimate=12, reason="no-provider")
    rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "No saved backlog to process" not in out
    assert "no transcript path" in out
    assert "s_drained" in out
    assert "skipped" in out


# ── The read surface must not assert a state it cannot know ────────────────


def test_the_read_surface_reports_a_local_record_not_a_server_verdict(
        places, capsys):
    """The ledger is retired only by the capture/re-import paths on THIS
    machine, so a session extracted since by another path (the hosted MCP
    `tortoise_session_capture`, or `TortoiseSDK.capture_session` — deleted by #4282)
    is invisible here. The report and `doctor` must say the record is LOCAL rather than
    assert a state this surface cannot know — the server-side status read is
    #3520's, deliberately not absorbed here.

    MUTATION THAT REDS THIS: restore the unqualified "were captured without
    extraction" wording.
    """
    home, _ = places
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=10,
                                 estimate=30, reason="no LLM provider key",
                                 file=str(home / "a.jsonl"))
    assert main.main(["sessions", "backlog"]) == 0
    out = capsys.readouterr().out
    assert "Local record only" in out
    assert "not visible here" in out

    # `--offline`: this test asserts the SAVED-BACKLOG row, and the hosted
    # probe is not its subject — the store it seeds carries an `api_url`
    # (`https://legit.example.com`) that would otherwise be dialled from a test
    # (#11912 review round 2 measured the DNS attempts).
    main.main(["doctor", "--offline", "--path", str(home / "doctor.db")])
    doctor_out = capsys.readouterr().out
    line = next(ln for ln in doctor_out.splitlines() if "Saved backlog" in ln)
    assert "LOCALLY RECORDED" in line
    assert "not visible here" in line


# ── The staged write must be atomic PER WRITER ─────────────────────────────


def test_each_ledger_writer_stages_through_its_own_temp_file(places,
                                                             monkeypatch):
    """The temp-then-`replace` is atomic only if every writer owns its temp
    file. A fixed `<name>.tmp` is shared by two concurrent writers of the SAME
    session (per-turn hooks fire concurrently): their writes interleave and one
    `replace` publishes a TORN record, which `_read_json` then reads as
    "nothing recorded" — the entry silently drops out of the offer.

    MUTATION THAT REDS THIS: restore `tmp = path.with_name(path.name + ".tmp")`.
    """
    import os as _os

    seen: list[str] = []
    real_replace = _os.replace

    def spy(src, dst):
        seen.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(_os, "replace", spy)
    assert backlog.record_not_processed(session_id="s1", turns=1, estimate=1)
    assert backlog.record_not_processed(session_id="s1", turns=2, estimate=2)

    assert len(seen) == 2
    assert seen[0] != seen[1], "each writer needs its OWN temp file"
    assert all(name.endswith(".tmp") for name in seen)
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    assert not list(backlog.backlog_dir().glob("*.tmp")), \
        "a consumed temp file must not be left behind"


# ── A DEGRADED 2xx defers at EVERY writer, not just at `sessions import` ────


def test_a_degraded_capture_records_the_deferral_and_still_fails(places,
                                                                 tmp_path,
                                                                 capsys):
    """`session capture` is the Claude Code SessionEnd hook — where most of the
    backlog comes from — and a DEGRADED 2xx there used to leave NO trace at all:
    the 2xx stamps `filed_key` in the spool (so no later drain re-POSTs it), it
    clears the capture-failure breadcrumb, no receipt is written by design, and
    the hook discards stderr (`2>/dev/null || exit 0`). The turns were stored
    with no memory points and the offer never saw them. Only the `sessions
    import` site was pinned, so the other two writers were free to disagree.

    MUTATION THAT REDS THIS: move the `_degraded_extraction` branch back to a
    bare `return 1` (the pre-fix shape, which ran BEFORE the store-only branch
    that records).
    """
    home, _ = places
    transient = _text_transcript(home, "hook-tmp.jsonl")
    durable = _claude_transcript(home, "project.jsonl")
    degraded = _store_only_body("s_deg")
    degraded.update({"extraction_mode": "error", "extracted": 0, "ok": False,
                     "errors": ["upstream provider 500"]})

    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: degraded)[0]):
        rc = main.main(["session", "capture", "--file", str(transient),
                        "--harness", "claude",
                        "--transcript-path", str(durable),
                        "--session-id", "s_deg"])
    transient.unlink()  # the hook's own trap does this moments later

    assert rc == 1, "a degraded extraction is still a FAILED capture"
    assert "capture failed" in capsys.readouterr().err
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1, \
        "the stored-but-un-extracted session must be offered for a re-capture"
    record = backlog.sessions()[0]
    # …and it must carry the transcript a later run can RE-READ: the hook's
    # `--file` is gone, so only the durable path is actionable.
    assert record["file"] == str(durable)
    assert record["harness"] == "claude-desktop", \
        "the parser-named harness, not the capture alias"
    assert record["reason"] == "extraction failed: error"


def test_a_degraded_drain_is_recorded(places, capsys, tmp_path, monkeypatch):
    """The third writer. `flush_spool` marks the entry filed on ANY 2xx, so a
    drain-delivered degraded extraction was unreachable by the offer forever.

    MUTATION THAT REDS THIS: narrow `_record_drain_deferrals` back to the two
    store-only modes.
    """
    from tortoise.capture_spool import (
        PostOutcome,
        Snapshot,
        key_fingerprint,
        spool_dir,
        write_spool_entry,
    )

    home, _ = places
    (home / ".tortoise" / "credentials.json").write_text(
        json.dumps({"api_key": "tt_test",
                    "api_url": "https://legit.example.com"}), encoding="utf-8")
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    write_spool_entry(spool_dir(), Snapshot(
        session_id="s_deg_drain",
        turns=[{"role": "user", "content": "stored turn"},
               {"role": "assistant", "content": "stored reply"}],
        source="t", machine_id="m", harness="claude", destination={"endpoint": "https://legit.example.com", "org_id": None, "graph_id": None},
        credential_fingerprint=key_fingerprint("tt_test")))
    degraded = _store_only_body("s_deg_drain")
    degraded.update({"extraction_mode": "empty", "extracted": 0, "ok": False,
                     "errors": []})

    monkeypatch.setattr(
        main, "_session_post",
        lambda api_key, api_url: (lambda payload: PostOutcome(
            ok=True, status=200, body=degraded)))
    rc = main.main(["session", "drain"])
    out = capsys.readouterr().out

    assert rc == 0, out
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    record = backlog.sessions()[0]
    assert record["session_id"] == "s_deg_drain"
    assert record["reason"] == "extraction failed: empty"
    assert record["turns"] == 2
    assert record["file"] is None, "the spool holds turns, not the path"


# ── The id -> path map is INJECTIVE ────────────────────────────────────────


def test_colliding_session_ids_never_share_a_record(places):
    """`_session_path` sanitises by SUBSTITUTION, which merges `a/b`, `a..b` and
    `a_b` onto one path. That is not cosmetic: the writers PRESERVE a recorded
    transcript path, so the second id would inherit the first's `file` and
    `--process` would re-import one session's transcript under a DIFFERENT
    session id — memory points attributed to the wrong session. A digest of the
    RAW id disambiguates.

    MUTATION THAT REDS THIS: drop the `safe != raw` digest from `_session_path`.
    """
    first = _transcript(backlog.backlog_dir().parent, "first.jsonl")
    backlog.record_not_processed(session_id="a/b", harness="pi",
                                 file=str(first), turns=4, estimate=12)
    backlog.record_not_processed(session_id="a..b", harness="pi",
                                 turns=7, estimate=21)
    backlog.record_not_processed(session_id="a_b", harness="pi",
                                 turns=2, estimate=6)

    records = {r["session_id"]: r for r in backlog.sessions()}
    assert set(records) == {"a/b", "a..b", "a_b"}, \
        "three distinct ids must be three distinct records"
    assert records["a..b"].get("file") is None, \
        "a colliding id must never inherit another session's transcript"
    assert records["a/b"]["file"] == str(first)
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 3


def test_a_session_id_spelled_like_another_records_name_does_not_collide(places):
    """Appending the digest ONLY when the sanitiser changed the id leaves the
    collision open in the other direction: a raw id spelled like another's
    suffixed name maps back onto it. The digest is therefore ALWAYS present, so
    no SPELLING can reproduce a name.

    MUTATION THAT REDS THIS: restore the `if safe != raw` guard around the
    digest.
    """
    doomed = backlog._session_path("a/b").name
    crafted = doomed[: -len(".json")]

    assert backlog.record_not_processed(session_id="a/b", turns=4) is True
    assert backlog.record_not_processed(session_id=crafted, turns=9) is True

    records = {r["session_id"]: r for r in backlog.sessions()}
    assert set(records) == {"a/b", crafted}, \
        "no id spelling may reproduce another record's name"
    assert records["a/b"]["turns"] == 4
    assert records[crafted]["turns"] == 9


def test_a_session_id_can_never_be_written_outside_the_ledger(places):
    """The injectivity digest must not weaken the traversal guard it joined: a
    `../..` id still lands INSIDE the ledger, and still lands somewhere the
    directory scan can see (a write the reader cannot see is a write-nothing)."""
    assert backlog.record_not_processed(session_id="../../etc/passwd",
                                        turns=1, estimate=3) is True
    directory = backlog.backlog_dir()
    written = list(directory.glob("*.json"))
    assert len(written) == 1
    assert written[0].parent == directory
    assert [r["session_id"] for r in backlog.sessions()] == ["../../etc/passwd"]


# ── One record per session id, and the LATEST one wins ─────────────────────


def test_two_records_for_one_id_report_the_latest(places):
    """An orphan that shares a session id (an earlier layout left one, or a path
    collision) must not pin the session's state: the `--process` verdict lookup
    takes the FIRST match by `recorded_at`, so an older `not-processed` record
    would report a session as never-extracted forever and keep the pending count
    and price inflated.

    MUTATION THAT REDS THIS: return the sorted list without the dedupe.
    """
    backlog.record_not_processed(session_id="s_dup", turns=4, estimate=12)
    orphan = backlog.backlog_dir() / "orphan.json"
    orphan.write_text(json.dumps({
        "session_id": "s_dup", "harness": "pi", "file": None,
        "turns": 4, "estimate": 12, "reason": "no LLM provider key",
        "recorded_at": "2000-01-01T00:00:00Z", "status": "processed",
    }), encoding="utf-8")

    records = backlog.sessions()
    assert [r["session_id"] for r in records] == ["s_dup"], \
        "one id must be one record"
    assert records[0]["status"] == backlog.STATUS_PROCESSED, \
        "the LATEST write wins, whatever the filename ordering"
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 0
    assert state["counts"][backlog.STATUS_PROCESSED] == 1


# ── The policy record's earlier, top-level layout is still READ ────────────


def test_a_legacy_top_level_policy_record_is_still_honoured(places):
    """The policy record moved into its own subdirectory. The shape never
    shipped (this module debuts in this change), but a development machine can
    still hold the old one, and reading it as "the user was never asked" would
    silently REVERSE an explicit "keep only future conversations" into "the
    choice is still open" — the conflation the module exists to keep apart.

    MUTATION THAT REDS THIS: drop the `_LEGACY_POLICY_FILE` fallback.
    """
    (backlog.backlog_dir()).mkdir(parents=True, exist_ok=True)
    (backlog.backlog_dir() / "policy.json").write_text(json.dumps(
        {"choice": backlog.CHOICE_FUTURE_ONLY,
         "decided_at": "2026-01-01T00:00:00Z"}), encoding="utf-8")

    assert backlog.read_policy()["choice"] == backlog.CHOICE_FUTURE_ONLY
    state = backlog.summary()
    assert state["declined"] is True
    assert state["choice"] == backlog.CHOICE_FUTURE_ONLY

    # …and the fallback is READ-ONLY: the next recorded choice uses the new
    # location, so the old file can never win again.
    assert backlog.set_policy(backlog.CHOICE_BACKLOG,
                              decided_at="2026-02-02T00:00:00Z") is True
    assert (backlog.backlog_dir() / "policy" / "choice.json").is_file()
    assert backlog.read_policy()["choice"] == backlog.CHOICE_BACKLOG

    # A record with no session id is NOT a session record: the legacy policy
    # file must not be enumerated as one.
    assert backlog.sessions() == []


# ── Both cost surfaces render an UNPRICED entry the same way ───────────────


def test_doctor_renders_an_unpriced_entry(places, capsys, tmp_path):
    """`cost_units` sums an unpriced entry as 0, so a doctor row that reads only
    `cost_units` prints "~0 estimated extraction unit(s)" for a backlog that is
    merely unknown-priced — the inverse of the cost-visible-before-the-spend
    promise, and a divergence from `format_report`, which says so.

    MUTATION THAT REDS THIS: drop the `cost_unknown` clause from the doctor row.
    """
    home, _ = places
    with mock.patch("tortoise.sdk._session_extraction_estimate",
                    side_effect=RuntimeError("estimator unavailable")):
        assert backlog.record_not_processed(
            session_id="s_unpriced", harness="pi", turns=3,
            estimate=backlog.estimate_units([{"role": "user", "content": "x"}]),
            file=str(home / "a.jsonl")) is True

    main.main(["doctor", "--offline", "--path", str(tmp_path / "doctor.db")])
    line = next(ln for ln in capsys.readouterr().out.splitlines()
                if "Saved backlog" in ln)
    assert "~0 estimated extraction unit(s)" in line
    assert "could not be priced" in line, \
        "an unpriced backlog must not read as a free one"


def test_future_only_write_failure_goes_to_stderr(places, capsys):
    """This CLI's failure contract is human text on STDERR (#875 P2), asserted
    by `_cmd_fail` and followed by every sibling refusal. A caller that consumes
    stdout would otherwise see failure prose where the report belongs.

    MUTATION THAT REDS THIS: drop `file=sys.stderr` from that print.
    """
    with mock.patch.object(backlog, "set_policy", return_value=False):
        rc = main.main(["sessions", "backlog", "--future-only"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "Could not record the choice" not in captured.out
    assert "Could not record the choice" in captured.err


# ── A `replayed` receipt with a REFUSED upgrade is a deferral, not success ──


def _refused_replay_body(session_id: str, *, disabled: bool = False) -> dict:
    """A `replayed` 2xx carrying an upgrade-refused warning — the SDK's way of
    saying the prior store-only capture was replayed and the upgrade was
    REFUSED, so the session still has no memory points."""
    from tortoise.sdk import (
        _CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING,
        _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING,
    )
    body = _store_only_body(session_id)
    body.update({
        "extraction_mode": "replayed", "extracted": 0, "ok": True,
        "warnings": [_CAPTURE_EXTRACTION_DISABLED_UPGRADE_REFUSED_WARNING
                     if disabled
                     else _CAPTURE_KEYLESS_UPGRADE_REFUSED_WARNING],
    })
    return body


def test_a_refused_upgrade_on_the_capture_path_is_recorded(places, tmp_path,
                                                           capsys):
    """`replayed` is NOT proof that extraction ran. Reading it as proof made
    `session capture` print "already captured — replayed (no new extraction)" —
    the exact false statement the SDK's upgrade-refused warning exists to
    correct — and record nothing.

    MUTATION THAT REDS THIS: return on `replayed` before consulting
    `_deferral_reason`.
    """
    home, _ = places
    transient = _text_transcript(home, "hook-tmp.jsonl")
    durable = _claude_transcript(home, "project.jsonl")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _refused_replay_body("s_ref"))[0]):
        rc = main.main(["session", "capture", "--file", str(transient),
                        "--harness", "claude",
                        "--transcript-path", str(durable),
                        "--session-id", "s_ref"])

    assert rc == 0, "a replay is not a hard failure"
    err = capsys.readouterr().err
    assert "replayed (no new extraction)" not in err
    assert "capture deferred" in err, "the refusal must be said out loud"
    record = backlog.sessions()[0]
    assert record["reason"] == "upgrade refused: no provider key"
    assert record["file"] == str(durable)


def test_the_recorded_reason_is_single_sourced_across_the_writers(
        places, tmp_path):
    """`_deferral_reason` is the SINGLE definition of "this 2xx still needs a
    re-attempt" — so the ledger `reason` every writer records for one body must
    be identical, because that field is the only diagnosis the offer and the
    report render. `sessions import` recorded its own `_why` spelling ("no LLM
    provider key") while `session capture` and `session drain` recorded
    `_deferral_reason(body)` ("upgrade refused: no provider key"), so one body
    produced two different diagnoses.

    MUTATION THAT REDS THIS: record `_why` instead of `_deferral_reason(result)`
    on the import deferral path (the pre-fix shape).
    """
    transcript = _transcript(tmp_path, "import.jsonl")
    body = _refused_replay_body("s_imp_ref")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: body)[0]):
        rc = main._cmd_sessions_import(main.argparse.Namespace(
            file=str(transcript), harness="pi", session_id="s_imp_ref"))

    assert rc == 0, "a refused upgrade is a deferral, not a failure"
    record = backlog.sessions()[0]
    assert record["reason"] == "upgrade refused: no provider key", \
        "the import writer must record `_deferral_reason`, exactly as " \
        "`session capture` and `session drain` do for the same body"


def test_a_refused_upgrade_on_the_drain_is_recorded(places, capsys, tmp_path,
                                                    monkeypatch):
    """The same body through the drain used to be recorded NOWHERE: the mode
    filter accepted only the two store-only modes, and `flush_spool` stamps
    `filed_key` on any 2xx — so the entry was never re-POSTed and the stored,
    un-extracted session was invisible to the offer forever. Reachable on an
    upgrade, for exactly the population this backfill exists to recover.

    MUTATION THAT REDS THIS: filter the drain on `extraction_mode` alone again.
    """
    from tortoise.capture_spool import (
        PostOutcome,
        Snapshot,
        key_fingerprint,
        spool_dir,
        write_spool_entry,
    )

    home, _ = places
    (home / ".tortoise" / "credentials.json").write_text(
        json.dumps({"api_key": "tt_test",
                    "api_url": "https://legit.example.com"}), encoding="utf-8")
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(tmp_path / "spool"))
    write_spool_entry(spool_dir(), Snapshot(
        session_id="s_ref_drain",
        turns=[{"role": "user", "content": "stored turn"},
               {"role": "assistant", "content": "stored reply"}],
        source="t", machine_id="m", harness="claude", destination={"endpoint": "https://legit.example.com", "org_id": None, "graph_id": None},
        credential_fingerprint=key_fingerprint("tt_test")))

    monkeypatch.setattr(
        main, "_session_post",
        lambda api_key, api_url: (lambda payload: PostOutcome(
            ok=True, status=200,
            body=_refused_replay_body("s_ref_drain", disabled=True))))
    rc = main.main(["session", "drain"])
    out = capsys.readouterr().out

    assert rc == 0, out
    state = backlog.summary()
    assert state["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    assert backlog.sessions()[0]["reason"] == "upgrade refused: extraction disabled"


# ── A missed retirement must SELF-HEAL, and a dead end must be clearable ────


def test_the_run_reconciles_an_entry_whose_receipt_already_landed(places,
                                                                  capsys,
                                                                  tmp_path,
                                                                  monkeypatch):
    """The receipt and the retirement are two independent writes. A kill
    between them (or a `mark_processed` write failure, which the module
    documents as possible) left BOTH a receipt and a `not-processed` entry —
    and every later `--process` then short-circuited at the receipt check
    BEFORE the POST, counted the entry failed and exited 1 forever, with
    `doctor` warning and no command able to clear it. A receipt is PROOF
    extraction ran (every deferring shape returns before the receipt write), so
    it must reconcile.

    MUTATION THAT REDS THIS: drop the `_import_receipt_for(...).exists()` branch.
    """
    home, receipts = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_recon", harness="pi",
                                 file=str(transcript), turns=4, estimate=12)
    receipts.mkdir(parents=True, exist_ok=True)
    (receipts / "s_recon.json").write_text(
        json.dumps({"session_id": "s_recon", "turns": 4}), encoding="utf-8")
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    with mock.patch("urllib.request.urlopen", side_effect=AssertionError(
            "the receipt proves the POST already happened — no re-POST")):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "reconciled from its import receipt" in out
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_a_failed_reconciliation_is_reported_as_failed_not_processed(
        places, capsys, tmp_path, monkeypatch):
    """A receipt proves extraction ran, but retiring the ledger entry is a
    SEPARATE write and the module documents it as best-effort. When it does not
    land, counting the entry processed is the exact lie this feature exists to
    prevent: the run printed "N processed, 0 still not-processed" and exited 0
    while the ledger still said `not-processed` and `doctor` kept warning.

    MUTATION THAT REDS THIS: ignore `mark_processed`'s return value (the
    pre-fix reconciliation branch).
    """
    home, receipts = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_recon_fail", harness="pi",
                                 file=str(transcript), turns=4, estimate=12)
    receipts.mkdir(parents=True, exist_ok=True)
    (receipts / "s_recon_fail.json").write_text(
        json.dumps({"session_id": "s_recon_fail", "turns": 4}),
        encoding="utf-8")
    monkeypatch.setattr(backlog, "mark_processed", lambda *a, **k: False)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    with mock.patch("urllib.request.urlopen", side_effect=AssertionError(
            "the receipt proves the POST already happened — no re-POST")):
        rc = main.main(["sessions", "backlog", "--process"])
    out = capsys.readouterr().out

    assert rc == 1, out
    assert "0 processed, 1 still not-processed" in out
    assert "could not retire the record from its import receipt" in out
    assert "reconciled from its import receipt" not in out, \
        "a failed retirement must not claim the entry was reconciled"
    counts = backlog.summary()["counts"]
    assert counts[backlog.STATUS_PROCESSED] == 0
    assert counts[backlog.STATUS_NOT_PROCESSED] == 1


def test_a_record_nothing_can_act_on_can_be_dropped(places, capsys):
    """A `session drain` record carries no transcript path (the spool keeps the
    turns, not the path), so `--process` can only skip it. Without a way out,
    the record inflates the pending count, the price and the `doctor` row while
    no command clears it — a surface that can never converge.

    MUTATION THAT REDS THIS: drop the `--forget` branch from
    `_cmd_sessions_backlog`.
    """
    backlog.record_not_processed(session_id="s_dead", harness="claude",
                                 turns=2, estimate=6, file=None)

    main.main(["sessions", "backlog", "--process"])
    skipped = capsys.readouterr().out
    assert "no transcript path was recorded" in skipped
    assert "tortoise sessions backlog --forget" in skipped, \
        "the way out must be named where the dead end is reported"

    assert main.main(["sessions", "backlog", "--forget", "s_dead"]) == 0
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 0
    assert "Dropped the saved-backlog record for s_dead." in \
        capsys.readouterr().out

    # An unknown id is refused, not silently ignored.
    assert main.main(["sessions", "backlog", "--forget", "s_missing"]) == 1
    assert "No saved-backlog record for s_missing." in capsys.readouterr().err


def test_forget_also_reaches_a_legacy_named_record(places):
    """The record's identity is its `session_id` FIELD, not its filename: an
    earlier layout wrote `<sanitised id>.json` with no digest, and such a record
    must be findable for every state transition — otherwise it could never be
    retired (or dropped) and would be counted forever."""
    legacy = backlog.backlog_dir() / "s_legacy.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({
        "session_id": "s_legacy", "harness": "pi", "file": None, "turns": 3,
        "estimate": 9, "reason": "no LLM provider key",
        "recorded_at": "2026-01-01T00:00:00Z", "status": "not-processed",
    }), encoding="utf-8")

    # The transition must address the record it FOUND, not the canonical path
    # it would write: a second file at the canonical name would leave the old
    # one reading `not-processed` (so the entry could never be retired).
    assert backlog.mark_processed("s_legacy", processed_at="t") is True
    records = backlog.sessions()
    assert [r["status"] for r in records] == ["processed"]
    assert len(list(backlog.backlog_dir().glob("*.json"))) == 1, \
        "no second file may be written beside the legacy-named record"

    # …and the monotonic guard SEES the legacy `processed` record instead of
    # resurrecting it as a fresh not-processed entry.
    assert backlog.record_not_processed(session_id="s_legacy", turns=3,
                                        estimate=9) is False
    assert [r["status"] for r in backlog.sessions()] == ["processed"]

    # …and a record nothing can act on is droppable by identity too.
    assert backlog.forget("s_legacy") is True
    assert backlog.sessions() == []


def test_forget_drops_every_record_for_an_id_not_just_the_first(places):
    """An earlier layout left `<sanitised>.json` orphans beside the canonical
    `<sanitised>-<digest>.json`. Resolving ONE path let `forget` unlink the
    canonical file, report "Dropped …", and leave the legacy orphan still
    listed by `sessions()` — the dead end the flag exists to clear, still there,
    with the command asserting the opposite.

    MUTATION THAT REDS THIS: resolve a single path in `forget` (the pre-fix
    `_existing_path` shape).
    """
    canonical = backlog._session_path("s_dup")
    canonical.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "session_id": "s_dup", "harness": "pi", "file": None, "turns": 3,
        "estimate": 9, "reason": "no LLM provider key",
        "recorded_at": "2026-01-02T00:00:00Z", "status": "not-processed",
    }
    canonical.write_text(json.dumps(record), encoding="utf-8")
    legacy = backlog.backlog_dir() / "s_dup.json"
    legacy.write_text(json.dumps(dict(
        record, recorded_at="2026-01-01T00:00:00Z")), encoding="utf-8")
    assert {p.name for p in backlog.backlog_dir().glob("*.json")} == \
        {canonical.name, legacy.name}
    assert [r["session_id"] for r in backlog.sessions()] == ["s_dup"]

    assert backlog.forget("s_dup") is True
    assert list(backlog.backlog_dir().glob("*.json")) == [], \
        "forget must drop EVERY record for the id, not just the first path"
    assert backlog.sessions() == []


# ── The reports must not contradict the run they introduce ─────────────────


def test_the_run_report_does_not_recommend_the_running_command(places, capsys,
                                                               tmp_path,
                                                               monkeypatch):
    """The report is rendered IMMEDIATELY before the run it describes, so the
    `--process` recommendation told the user to run the command already
    executing.

    MUTATION THAT REDS THIS: drop `suppress_recommendation=True` from the
    `--process` report call.
    """
    home, _ = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_run", harness="pi",
                                 file=str(transcript), turns=4, estimate=12)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    with mock.patch("urllib.request.urlopen",
                    _posting(lambda payload: _extracted_body("s_run"))[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 0

    out = capsys.readouterr().out
    run_report = out.split("Not processed")[0] if "Not processed" in out else out
    assert "Recommended: `tortoise sessions backlog --process`" not in run_report
    assert "extracted ✓" in out


def test_future_only_announces_the_choice_once(places, capsys):
    """`--future-only` printed its own confirmation and then the declined
    recommendation, which re-announced the same choice in a second wording —
    reading as a duplicate confirmation rather than a confirmation followed by
    the way back.

    MUTATION THAT REDS THIS: restore the `Choice recorded:` prefix on
    `recommendation()`'s declined text.
    """
    backlog.record_not_processed(session_id="s_1", harness="pi", turns=4,
                                 estimate=12, file=None)
    assert main.main(["sessions", "backlog", "--future-only"]) == 0

    out = capsys.readouterr().out
    assert out.count("Choice recorded:") == 1
    assert "to change that (recommended)" in out


def test_the_empty_state_speaks_for_the_local_record_only(places, capsys):
    """The ledger is written by three paths and NOT by the Pi capture
    extension, so an empty ledger cannot support "nothing was captured without
    extraction" — a host that DID capture store-only sessions reaches this
    branch.

    MUTATION THAT REDS THIS: restore the unqualified sentence.
    """
    assert main.main(["sessions", "backlog"]) == 0
    out = capsys.readouterr().out
    assert "LOCALLY RECORDED" in out
    assert "nothing was captured without extraction" not in out


def test_an_unwritable_policy_does_not_make_the_report_contradict_the_run(
        places, capsys, tmp_path, monkeypatch):
    """`--process` ignored `set_policy`'s result while `--future-only` failed
    loudly on the same call. When the write failed, the report rendered just
    before the run still said the backlog was NOT extracted — the exact
    contradiction the ordering exists to prevent — and the failure was silent.

    MUTATION THAT REDS THIS: drop the `_policy_recorded` check.
    """
    home, _ = places
    transcript = _transcript(home, "a.jsonl")
    backlog.record_not_processed(session_id="s_nw", harness="pi",
                                 file=str(transcript), turns=4, estimate=12)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    calls = {"n": 0}
    real = backlog.set_policy

    def _flaky(choice, **kw):
        calls["n"] += 1
        if choice == backlog.CHOICE_BACKLOG:
            return False
        return real(choice, **kw)

    with mock.patch.object(backlog, "set_policy", side_effect=_flaky), \
            mock.patch("urllib.request.urlopen",
                       _posting(lambda payload: _extracted_body("s_nw"))[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 0

    captured = capsys.readouterr()
    assert "Could not record the choice" in captured.err
    assert "NOT extracted" not in captured.out


def _pi_spool(home, monkeypatch, receipt, sid="pi-saved"):
    """Seed the shared disk format, with a real Pi transcript for re-import."""
    from tortoise import capture_spool as spool

    root = home / "spool"
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(root))
    path = _transcript(home, sid + ".jsonl")
    turns = [json.loads(line)["message"] for line in path.read_text().splitlines()]
    snap = spool.Snapshot(
        session_id=sid, harness="pi", source=sid, machine_id="m", turns=turns,
        destination={"endpoint": "https://legit.example.com"},
        credential_fingerprint=spool.key_fingerprint("tt_test"))
    spool.write_spool_entry(root, snap)
    meta = spool.read_spool_meta(root, sid)
    meta["transcript_path"] = str(path)
    if receipt is not None:
        meta.update(filed_key=meta["capture_key"], backlog_receipt=receipt,
                    backlog_key=meta["capture_key"])
    spool._write_meta(root, meta)
    return root, snap, path


def test_pi_doctor_prices_spooled_turns_and_process_reimports(places, monkeypatch, capsys):
    from tortoise import sdk

    home, _ = places
    _, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    with mock.patch.object(sdk, "_session_extraction_estimate", return_value=71) as price:
        main.main(["doctor", "--offline", "--path", str(home / "doctor.db")])
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "Saved backlog" in ln)
    assert "~71 estimated extraction unit(s)" in line
    price.assert_called_once_with(snap.turns)
    record, = backlog.sessions()
    assert (record["file"], record["turns"], record["reason"]) == (str(path), 4, "no-provider")

    urlopen, posted = _posting(lambda p: _extracted_body(p["session_id"]))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    payload, = posted
    assert (payload["session_id"], payload["harness"], payload["conversation"]) == (
        snap.session_id, "pi", snap.turns)
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_pi_backlog_retries_failed_write_and_forget_survives_resync(places, monkeypatch, capsys):
    from tortoise import capture_spool as spool

    home, _ = places
    receipt = _refused_replay_body("pi-saved", disabled=True)
    root, snap, _ = _pi_spool(home, monkeypatch, receipt)
    cmd = ["sessions", "backlog", "--json"]
    with mock.patch.object(backlog, "record_not_processed", return_value=False):
        main.main(cmd)
    capsys.readouterr()
    assert not backlog.pi_receipt_absorbed(spool.read_spool_meta(root, snap.session_id))
    main.main(cmd)
    record, = json.loads(capsys.readouterr().out)["not_processed"]
    assert record["reason"] == "upgrade refused: extraction disabled"
    assert main.main(["sessions", "backlog", "--forget", snap.session_id]) == 0
    snap.turns.append({"role": "user", "content": "resumed"})
    spool.write_spool_entry(root, snap)
    capsys.readouterr()
    main.main(cmd)
    assert json.loads(capsys.readouterr().out)["not_processed"] == []


def test_pi_drain_absorbs_filed_markers_and_keeps_path_for_its_own_post(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"errors": True})
    _, _, other = _pi_spool(home, monkeypatch, None, "interrupted")
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda payload: spool.PostOutcome(
        ok=True, status=200, body={"extraction_mode": "extraction-disabled"}))
    main.main(["session", "drain"])
    assert {r["session_id"]: (r["file"], r["reason"]) for r in backlog.sessions()} == {
        snap.session_id: (str(path), "extraction failed: error"),
        "interrupted": (str(other), "extraction-disabled")}
    meta = spool.read_spool_meta(root, snap.session_id)
    assert backlog.pi_receipt_absorbed(meta)
    assert meta["filed_key"] == meta["capture_key"]


@pytest.mark.parametrize("change", ["endpoint", "credential", "graph", "assertion", "transcript"])
def test_pi_backlog_preserves_destination_after_spool_eviction(places, monkeypatch, change):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "empty"})
    if change == "assertion":
        meta = spool.read_spool_meta(root, snap.session_id)
        meta["destination"].update(org_id="team", org_asserted=True)
        meta.pop("credential_fingerprint")
        key = spool.capture_key(snap.session_id, snap.turns, meta["destination"])
        meta.update(capture_key=key, filed_key=key, backlog_key=key)
        spool._write_meta(root, meta)
    main.main(["sessions", "backlog"])
    spool.remove_spool_entry(root, snap.session_id)
    if change == "transcript":
        path.write_text(path.read_text().replace("saved turn", "other team"))
    elif change == "endpoint":
        _set_api_url(home, "https://other.example.com")
    elif change in ("credential", "assertion"):
        config = {"api_key": "tt_rotated", "api_url": "https://legit.example.com"}
        if change == "assertion":
            config["org_id"] = "team"  # a store hint cannot replace a project assertion
        (home / ".tortoise" / "credentials.json").write_text(json.dumps(config))
    else:
        monkeypatch.chdir(home)
        (home / ".tortoise.json").write_text(json.dumps({"write_graph": "elsewhere"}))
    urlopen, posted = _posting(lambda p: _extracted_body(p["session_id"]))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 1
    assert posted == []


def test_pi_backlog_skips_unusable_or_unconfirmed_entries(places, monkeypatch):
    from tortoise import capture_spool as spool
    from tortoise.session_verify import _probe_id

    home, _ = places
    # Only an extraction receipt for this route and window counts.
    path = _transcript(home, "extracted.jsonl")
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body("extracted"))[0]):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path),
                          "--session-id", "extracted"]) == 0
    for sid, fields in {
        "legacy": {"transcript_path": None},
        "relative": {"transcript_path": "a.jsonl"},
        "other": {"harness": "claude"},
        "torn": {"content_digest": "stale"},
        "unrelated": {"backlog_receipt": {"warnings": ["not an upgrade refusal"]}},
        "extracted": {},
        _probe_id("pi"): {},
    }.items():
        root, _, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"}, sid)
        meta = spool.read_spool_meta(root, sid)
        spool._write_meta(root, {**meta, **fields})
    main.main(["sessions", "backlog"])
    assert backlog.sessions() == []


def test_pi_forget_does_not_claim_success_if_acknowledgment_fails(places, monkeypatch):
    home, _ = places
    _, snap, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "empty"})
    cmd = ["sessions", "backlog", "--forget", snap.session_id]
    with mock.patch.object(backlog, "absorb_pi_receipt", return_value=False):
        assert main.main(cmd) == 1
    assert main.main(cmd) == 0
    main.main(["sessions", "backlog"])
    assert backlog.sessions() == []


def test_pi_resnapshot_during_reconciliation_keeps_new_turns(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    receipt = {"extraction_mode": "no-provider"}
    root, snap, path = _pi_spool(home, monkeypatch, receipt)
    original = backlog.record_not_processed

    def grow(**kwargs):
        snap.turns.append({"role": "user", "content": "another turn"})
        spool.write_spool_entry(root, snap)
        return original(**kwargs)

    with mock.patch.object(backlog, "record_not_processed", grow):
        main.main(["sessions", "backlog"])
    meta = spool.read_spool_meta(root, snap.session_id)
    assert (meta["turns_count"], meta["transcript_path"]) == (5, str(path))
    assert not meta.get("backlog_receipt")
    assert not meta.get("backlog_key")
    main.main(["sessions", "backlog"])
    # The old POST only covered the four turns seen before the concurrent edit.
    assert backlog.sessions()[0]["turns"] == 4


@pytest.mark.parametrize("picked_up", [False, True])
def test_pi_later_extraction_supersedes_pending_receipt(places, monkeypatch, picked_up):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    if picked_up:
        main.main(["sessions", "backlog"])
    snap.turns.append({"role": "user", "content": "continued"})
    spool.write_spool_entry(root, snap)
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda payload: spool.PostOutcome(
        ok=True, status=200, body=_extracted_body(snap.session_id)))
    main.main(["session", "drain"])
    assert [r["status"] for r in backlog.sessions()] == (
        [backlog.STATUS_PROCESSED] if picked_up else [])


def test_pi_backlog_cannot_pair_another_projects_file_with_frozen_destination(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "empty"})
    main.main(["sessions", "backlog"])
    meta = spool.read_spool_meta(root, snap.session_id)
    meta["transcript_path"] = str(_transcript(home, "other.jsonl"))
    meta["destination"]["graph_id"] = "other"
    meta["backlog_receipt"] = {"extraction_mode": "no-provider"}
    spool._write_meta(root, meta)
    main.main(["sessions", "backlog"])
    assert backlog.sessions()[0]["file"] == str(path)
    assert not backlog.pi_receipt_absorbed(spool.read_spool_meta(root, snap.session_id))
    assert not backlog.record_not_processed(
        session_id=snap.session_id, file=meta["transcript_path"], destination=meta["destination"])
    assert main.main(["sessions", "backlog", "--forget", snap.session_id]) == 0
    main.main(["sessions", "backlog"])
    assert backlog.sessions() == []


def test_pi_queued_reimport_stays_retryable(places, monkeypatch, capsys):
    home, receipts = places
    _, snap, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    queued = {"status": "accepted", "extraction_outcome": "unknown", "extracted": 0,
              "extraction_mode": None, "errors": [], "warnings": []}
    with mock.patch("urllib.request.urlopen", _posting(lambda p: queued)[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 1
    assert "extracted ✓" not in capsys.readouterr().out
    assert not (receipts / f"{snap.session_id}.json").exists()
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(p["session_id"]))[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 0


def test_pi_concurrent_forget_serializes_with_receipt_write(places, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    home, _ = places
    _, snap, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    backlog.record_not_processed(session_id=snap.session_id, harness="pi")
    entered, resume = Event(), Event()
    writer = backlog.record_not_processed

    def paused(**kwargs):
        entered.set()
        assert resume.wait(5)
        return writer(**kwargs)

    with ThreadPoolExecutor(2) as pool:
        with mock.patch.object(backlog, "record_not_processed", paused):
            scan = pool.submit(main._reconcile_pi_backlog)
            assert entered.wait(5)
        # The scan has already checked the receipt. Forget must wait for
        # the pending ledger write or it will immediately be undone.
        try:
            with mock.patch.object(main, "_reconcile_pi_backlog"):
                forget = pool.submit(main.main, ["sessions", "backlog", "--forget", snap.session_id])
                assert not wait([forget], timeout=0.5).done
        finally:
            resume.set()
        scan.result(timeout=5)
        assert forget.result(timeout=5) == 0
    main.main(["sessions", "backlog"])
    assert backlog.sessions() == []


def test_pi_refused_upgrade_reprices_growth_but_unrelated_warning_keeps_forget(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    main.main(["sessions", "backlog"])
    snap.turns.append({"role": "user", "content": "continued"})
    spool.write_spool_entry(root, snap)
    meta = spool.read_spool_meta(root, snap.session_id)
    warning, = _refused_replay_body(snap.session_id)["warnings"]
    meta["filed_key"] = meta["capture_key"]
    meta["backlog_receipt"] = {"warning_keys": {warning: meta["capture_key"], "z notice": "unrelated"}}
    spool._write_meta(root, meta)
    main.main(["sessions", "backlog"])
    entry, = backlog.sessions()
    assert (entry["turns"], entry["reason"]) == (5, "upgrade refused: no provider key")
    assert main.main(["sessions", "backlog", "--forget", snap.session_id]) == 0
    meta["backlog_receipt"]["warning_keys"]["other notice"] = "new-key"
    spool._write_meta(root, meta)
    main.main(["sessions", "backlog"])
    assert backlog.sessions() == []


def test_pi_multipart_reimport_matches_hook_before_clipping(places, monkeypatch):
    from tortoise import capture_spool as spool
    from tortoise.sdk import _capture_turn_window

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, None)
    lines = path.read_text().splitlines()
    last = json.loads(lines[-1])
    parts = ["first\n\n", "x" * 5100]
    last["message"]["content"] = [{"type": "text", "text": part} for part in parts]
    path.write_text("\n".join([*lines[:-1], json.dumps(last)]) + "\n")
    snap.turns[-1]["content"] = "\n".join(parts)
    snap.turns = _capture_turn_window(snap.turns)
    spool.write_spool_entry(root, snap)
    meta = spool.read_spool_meta(root, snap.session_id)
    meta.update(filed_key=meta["capture_key"], backlog_receipt={"extraction_mode": "no-provider"},
                backlog_key=meta["capture_key"])
    spool._write_meta(root, meta)
    urlopen, posted = _posting(lambda p: _extracted_body(p["session_id"]))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert posted[0]["conversation"] == snap.turns


def test_pi_drain_cannot_apply_a_stale_post_to_new_turns(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, _ = _pi_spool(home, monkeypatch, None)

    def grow(payload):
        snap.turns.append({"role": "user", "content": "new turn"})
        spool.write_spool_entry(root, snap)
        return spool.PostOutcome(ok=True, status=200, body={"extraction_mode": "no-provider"})

    monkeypatch.setattr(main, "_session_post", lambda *_: grow)
    main.main(["session", "drain"])
    assert len(spool.read_spool_turns(root, snap.session_id)) == 5
    meta = spool.read_spool_meta(root, snap.session_id)
    assert not meta.get("filed_key")
    assert not meta.get("backlog_receipt")
    assert backlog.sessions() == []


def test_pi_drain_retry_uses_the_filed_receipt_after_ledger_failure(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    _, snap, path = _pi_spool(home, monkeypatch, None)
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda payload: spool.PostOutcome(
        ok=True, status=200, body=_refused_replay_body(snap.session_id)))
    with mock.patch.object(backlog, "record_not_processed", return_value=False):
        main.main(["session", "drain"])
    main.main(["sessions", "backlog"])
    entry, = backlog.sessions()
    assert (entry["file"], entry["reason"]) == (str(path), "upgrade refused: no provider key")


@pytest.mark.parametrize("text", ["\ufeffhello", "hello\u2028world"])
def test_pi_unicode_jsonl_matches_live_hook(places, monkeypatch, text):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, None)
    message = {"role": "user", "content": text}
    with path.open("a") as stream:
        stream.write(json.dumps({"type": "message", "message": message}, ensure_ascii=False) + "\n")
    snap.turns.append({"role": "user", "content": text.lstrip("\ufeff")})
    spool.write_spool_entry(root, snap)
    meta = spool.read_spool_meta(root, snap.session_id)
    meta.update(filed_key=meta["capture_key"], backlog_receipt={"extraction_mode": "no-provider"},
                backlog_key=meta["capture_key"])
    spool._write_meta(root, meta)
    urlopen, posted = _posting(lambda p: _extracted_body(p["session_id"]))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert posted[0]["conversation"] == snap.turns


@pytest.mark.parametrize(("body", "expected"), [
    ({"errors": ["detail"]}, {"errors": True}),
    ({"extraction_outcome": "unknown", "errors": ["timeout"]}, None),
    ({"confirmed": "unextracted"}, None),
    ({"extraction_mode": "replayed"}, None),
    ({"extraction_mode": "deferred"}, {"extraction_mode": "deferred"}),
    ({"extraction_mode": "processing-paused"},
     {"extraction_mode": "processing-paused"}),
    ({"extraction_mode": "credit-paused"},
     {"extraction_mode": "credit-paused"}),
    ({"extraction_mode": "m2-retry-deferred"},
     {"extraction_mode": "m2-retry-deferred"}),
])
def test_pi_drain_receipt_matches_extension(places, monkeypatch, body, expected):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, _ = _pi_spool(home, monkeypatch, None)
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda payload: spool.PostOutcome(
        ok=True, status=200, body=body))
    main.main(["session", "drain"])
    meta = spool.read_spool_meta(root, snap.session_id)
    assert meta.get("backlog_receipt") == expected
    if expected:
        assert meta["backlog_key"] == meta["filed_key"]


def test_pi_drain_records_a_storage_deferred_backlog_entry(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    _, snap, _ = _pi_spool(home, monkeypatch, None)
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda payload: spool.PostOutcome(
        ok=True, status=200, body=_deferred_body(snap.session_id)))
    main.main(["session", "drain"])
    meta = spool.read_spool_meta(spool.spool_dir(), snap.session_id)
    assert meta["backlog_receipt"] == {"extraction_mode": "deferred"}
    assert meta["backlog_key"] == meta["filed_key"]
    main.main(["sessions", "backlog"])
    entry, = backlog.sessions()
    assert (entry["session_id"], entry["reason"]) == (snap.session_id, "deferred")


@pytest.mark.parametrize("change", ["turns", "destination", "warning"])
def test_pi_stale_filing_never_prices_or_posts_a_new_snapshot(places, monkeypatch, change):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    prior = spool.read_spool_meta(root, snap.session_id)
    if change == "destination":
        # Even a stale capture_key cannot authorize a different destination.
        prior["destination"].update(org_id="team", graph_id="new-graph")
        spool._write_meta(root, prior)
    else:
        snap.turns.append({"role": "user", "content": "another project"})
        with path.open("a") as stream:
            stream.write(json.dumps({"type": "message", "message": snap.turns[-1]}) + "\n")
        spool.write_spool_entry(root, snap)
        meta = spool.read_spool_meta(root, snap.session_id)
        # Reproduce the old extension's carry even after the writer is fixed.
        if change == "warning":
            warning, = _refused_replay_body(snap.session_id)["warnings"]
            meta["backlog_receipt"] = {"warning_keys": {warning: prior["capture_key"]}}
        else:
            meta.update(backlog_receipt=prior["backlog_receipt"], backlog_key=prior["capture_key"])
        spool._write_meta(root, meta)
    urlopen, posted = _posting(lambda p: _extracted_body(p["session_id"]))
    with mock.patch("urllib.request.urlopen", urlopen):
        main.main(["sessions", "backlog", "--process"])
    assert posted == []
    assert backlog.sessions() == []


def test_pi_drain_rejects_destination_change_during_post(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, _ = _pi_spool(home, monkeypatch, None)

    def move(payload):
        snap.destination = {**snap.destination, "org_id": "team", "graph_id": "new-graph"}
        spool.write_spool_entry(root, snap)
        return spool.PostOutcome(ok=True, status=200, body={"extraction_mode": "no-provider"})

    monkeypatch.setattr(main, "_session_post", lambda *_: move)
    main.main(["session", "drain"])
    meta = spool.read_spool_meta(root, snap.session_id)
    assert meta["destination"]["graph_id"] == "new-graph"
    assert not meta.get("filed_key")
    assert not meta.get("backlog_receipt")
    assert backlog.sessions() == []


@pytest.mark.parametrize("outcome", ["queued", "replayed"])
def test_pi_explicit_recovery_requires_positive_extraction(places, capsys, outcome):
    home, receipts = places
    sid = "pi-explicit"
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(_transcript(home)),
           "--session-id", sid]
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(sid))[0]):
        assert main.main(cmd) == 0
    queued = {"status": "accepted", "extraction_outcome": "unknown", "extracted": 0}
    replayed = {"extraction_mode": "replayed", "extracted": 0}
    body = queued if outcome == "queued" else replayed
    with mock.patch("urllib.request.urlopen", _posting(lambda p: body)[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 1
        assert main.main(cmd) == 0
    output = capsys.readouterr()
    assert "extracted ✓" not in output.out
    if outcome == "queued":
        assert output.err.count("extraction outcome still unknown") == 2
    assert not (receipts / f"{sid}.json").exists()
    assert backlog.summary()["counts"][backlog.STATUS_NOT_PROCESSED] == 1
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(sid))[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert (receipts / f"{sid}.json").exists()


def test_pi_explicit_import_keeps_unicode_line_separators(places):
    home, _ = places
    path = _transcript(home, turns=1)
    message = {"role": "assistant", "content": "one\u2028two\u2029three"}
    with path.open("a") as stream:
        stream.write(json.dumps({"type": "message", "message": message}, ensure_ascii=False) + "\n")
    urlopen, posted = _posting(lambda p: _extracted_body(p["session_id"]))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path)]) == 0
    assert len(posted[0]["conversation"]) == 2
    assert posted[0]["conversation"][-1] == message


@pytest.mark.parametrize("picked_up", [False, True])
@pytest.mark.parametrize("change", ["graph", "turns", "credential", "same", "graph_retry", "turns_retry"])
def test_pi_import_scope_preserves_original_offer(places, monkeypatch, picked_up, change):
    home, receipts = places
    monkeypatch.chdir(home)
    from tortoise import capture_spool as spool

    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    sid = snap.session_id
    meta = spool.read_spool_meta(root, sid)
    meta["destination"]["org_asserted"] = False
    spool._write_meta(root, meta)
    if picked_up:
        main.main(["sessions", "backlog"])
    route = home / ".tortoise.json"
    credentials = home / ".tortoise" / "credentials.json"
    original = credentials.read_text()
    if change.startswith("graph"):
        route.write_text(json.dumps({"org": "team", "write_graph": "new-graph"}))
    elif change.startswith("turns"):
        path = _transcript(home, "different.jsonl")
        path.write_text(path.read_text().replace("saved turn", "other turn"))
    elif change == "credential":
        credentials.write_text(original.replace("tt_test", "tt_another"))
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(path), "--session-id", sid]
    if change.endswith("_retry"):
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(sid))[0]):
            assert main.main(cmd) == 0
        entry, = backlog.summary()["not_processed"]
        assert entry["file"] == meta["transcript_path"]
        assert entry["destination"].get("graph_id") is None
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(cmd) == 0
        assert main.main(cmd) == 0
    assert len(posted) == 1
    assert (receipts / f"{sid}.json").is_file()
    route.unlink(missing_ok=True)
    credentials.write_text(original)
    main.main(["sessions", "backlog"])
    assert len(backlog.summary()["not_processed"]) == (0 if change == "same" else 1)
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == (1 if change == "same" else 2)
    if change != "same":
        assert posted[-1]["conversation"] == snap.turns
    assert not backlog.summary()["not_processed"]


@pytest.mark.parametrize("picked_up", [False, True])
@pytest.mark.parametrize("copy", [False, True])
def test_pi_explicit_growth_import_retires_covered_offer(places, monkeypatch, picked_up, copy):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    sid = snap.session_id
    if picked_up:
        main.main(["sessions", "backlog"])
        assert backlog.summary()["not_processed"]
        _transcript(home, path.name, turns=5)
        snap.turns = [json.loads(line)["message"] for line in path.read_text().splitlines()]
        spool.write_spool_entry(root, snap)
    else:
        _transcript(home, path.name, turns=5)
    target = path
    if copy:
        target = home / "copy.jsonl"
        target.write_text(path.read_text(), encoding="utf-8")
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(target),
                          "--session-id", sid]) == 0
    assert len(posted) == 1
    main.main(["sessions", "backlog"])
    assert backlog.summary()["not_processed"] == []
    if picked_up:
        assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


@pytest.mark.parametrize("history", ["deferred", "queued", "store_only", "spool", "replay", "first"])
def test_pi_id_only_is_not_recovery_evidence(places, monkeypatch, history):
    home, receipts = places
    sid = "pi-real"
    if history == "spool":
        _, _, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"}, sid)
    else:
        path = _transcript(home)
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(path), "--session-id", sid]
    if history in ("deferred", "store_only"):
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(sid))[0]):
            assert main.main(cmd) == 0
    if history == "replay":
        replay = {"extraction_mode": "replayed", "extracted": 0}
        with mock.patch("urllib.request.urlopen", _posting(lambda p: replay)[0]):
            assert main.main(cmd) == 0
    if history in ("deferred", "queued"):
        queued = {"status": "accepted", "extraction_outcome": "unknown", "extracted": 0}
        with mock.patch("urllib.request.urlopen", _posting(lambda p: queued)[0]):
            assert main.main(cmd) == 0
    with mock.patch("urllib.request.urlopen", _posting(lambda p: {"session_id": sid})[0]):
        assert main.main(cmd) == 0
    assert (receipts / f"{sid}.json").exists() == (history == "first")
    main.main(["sessions", "backlog"])
    assert len(backlog.summary()["not_processed"]) == int(history in ("deferred", "store_only", "spool"))
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(cmd) == 0
    assert len(posted) == int(history != "first")
    assert not backlog.summary()["not_processed"]


@pytest.mark.parametrize("proof", ["other_graph", "unscoped", "legacy_id_only", "matching", "both_graphs"])
def test_pi_receipt_before_pickup_must_prove_extraction(places, monkeypatch, proof):
    home, receipts = places
    monkeypatch.chdir(home)
    sid = "pi-early"
    path = _transcript(home, sid + ".jsonl")
    route = home / ".tortoise.json"
    if proof == "unscoped":
        receipts.mkdir()
        (receipts / f"{sid}.json").write_text(json.dumps({"session_id": sid}))
    else:
        if proof == "both_graphs":
            with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(sid))[0]):
                assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path),
                                  "--session-id", sid]) == 0
        if proof in ("other_graph", "both_graphs"):
            route.write_text(json.dumps({"write_graph": "elsewhere"}))
        response = {"session_id": sid} if proof == "legacy_id_only" else _extracted_body(sid)
        with mock.patch("urllib.request.urlopen", _posting(lambda p: response)[0]):
            assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path),
                              "--session-id", sid]) == 0
        route.unlink(missing_ok=True)
    _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"}, sid)
    main.main(["sessions", "backlog"])
    assert len(backlog.summary()["not_processed"]) == int(proof not in ("matching", "both_graphs"))
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == int(proof not in ("matching", "both_graphs"))


def test_pi_unbound_filing_can_be_adopted_once(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, _ = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    meta = spool.read_spool_meta(root, snap.session_id)
    meta.pop("credential_fingerprint")
    meta["destination"]["org_asserted"] = False
    spool._write_meta(root, meta)
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == 1
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


@pytest.mark.parametrize("picked_up", [False, True])
@pytest.mark.parametrize("deferred", [False, True])
def test_pi_legacy_ack_is_scoped_to_its_own_graph(places, monkeypatch, picked_up, deferred):
    home, _ = places
    monkeypatch.chdir(home)
    _, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    if picked_up:
        main.main(["sessions", "backlog"])
    route = home / ".tortoise.json"
    other = json.dumps({"write_graph": "elsewhere"})
    route.write_text(other)
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(path),
           "--session-id", snap.session_id]
    if deferred:
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(snap.session_id))[0]):
            assert main.main(cmd) == 0
        route.unlink()
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(snap.session_id))[0]):
            assert main.main(["sessions", "backlog", "--process"]) == 0
        route.write_text(other)
    urlopen, posted = _posting(lambda p: {"session_id": snap.session_id})
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(cmd) == 0
        assert main.main(cmd) == 0
    assert len(posted) == (2 if deferred else 1)
    route.unlink()
    main.main(["sessions", "backlog"])
    assert len(backlog.summary()["not_processed"]) == int(not deferred)
    if not deferred:
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(snap.session_id))[0]):
            assert main.main(["sessions", "backlog", "--process"]) == 0
        route.write_text(other)
        with mock.patch("urllib.request.urlopen", urlopen):
            assert main.main(cmd) == 0
        assert len(posted) == 1


def test_pi_relative_retry_keeps_durable_path(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    monkeypatch.chdir(home)
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    meta = spool.read_spool_meta(root, snap.session_id)
    meta["destination"]["org_asserted"] = False
    spool._write_meta(root, meta)
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(snap.session_id))[0]):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", path.name,
                          "--session-id", snap.session_id]) == 0
    monkeypatch.chdir(home.parent)
    assert backlog.sessions()[0]["file"] == str(path)
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(snap.session_id))[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 0


def test_pi_timeout_preserves_other_filing_and_needs_retry_evidence(places, monkeypatch):
    from urllib.error import URLError

    home, _ = places
    monkeypatch.chdir(home)
    _, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    route = home / ".tortoise.json"
    route.write_text(json.dumps({"org": "team", "write_graph": "new-graph"}))
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(path),
           "--session-id", snap.session_id]
    with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
        assert main.main(cmd) == 1
    main.main(["sessions", "backlog"])
    original, = backlog.summary()["not_processed"]
    assert original["destination"].get("graph_id") is None
    with mock.patch("urllib.request.urlopen", _posting(lambda p: {"session_id": snap.session_id})[0]):
        assert main.main(cmd) == 0
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(cmd) == 0
    assert len(posted) == 1
    assert backlog.summary()["not_processed"] == [original]


@pytest.mark.parametrize("outcome", ["stored", "extracted", "explicit_then_drain"])
def test_pi_manual_retry_drain_cannot_replace_frozen_turns(places, monkeypatch, outcome):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, original = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    meta = spool.read_spool_meta(root, snap.session_id)
    meta["destination"]["org_asserted"] = False
    spool._write_meta(root, meta)
    other = _transcript(home, "other.jsonl")
    other.write_text(other.read_text().replace("saved turn", "other turn"))
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(other),
           "--session-id", snap.session_id]
    with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
        assert main.main(cmd) == 1
    if outcome == "explicit_then_drain":
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(snap.session_id))[0]):
            assert main.main(cmd) == 0
    sent = []

    def post(payload):
        sent.append(payload)
        response = _store_only_body if outcome == "stored" else _extracted_body
        return spool.PostOutcome(ok=True, status=200, body=response(snap.session_id))

    monkeypatch.setattr(main, "_session_post", lambda *_: post)
    main.main(["session", "drain"])
    assert len(sent) == 1
    assert str(other) not in json.dumps(sent)
    saved, = backlog.summary()["not_processed"]
    assert saved["file"] == str(original)
    assert saved["turn_digest"] == spool.content_digest(snap.turns)
    assert spool.read_spool_meta(root, snap.session_id)["transcript_path"] == str(other)
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert posted[0]["conversation"] == snap.turns


@pytest.mark.parametrize("extracted", [False, True])
def test_pi_import_does_not_block_live_growth(places, monkeypatch, extracted):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    main.main(["sessions", "backlog"])
    _transcript(home, path.name, turns=5)
    snap.turns = [json.loads(line)["message"] for line in path.read_text().splitlines()]
    spool.write_spool_entry(root, snap)
    result = _extracted_body if extracted else _store_only_body
    with mock.patch("urllib.request.urlopen", _posting(lambda p: result(snap.session_id))[0]):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path),
                          "--session-id", snap.session_id]) == 0
    meta = spool.read_spool_meta(root, snap.session_id)
    meta.update(filed_key=meta["capture_key"], backlog_key=meta["capture_key"],
                backlog_receipt={"extraction_mode": "no-provider"})
    spool._write_meta(root, meta)
    main.main(["sessions", "backlog"])
    if extracted:
        assert not backlog.summary()["not_processed"]
    else:
        assert backlog.sessions()[0]["turns"] == 5
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == int(not extracted)


@pytest.mark.parametrize("timeout", [False, True])
def test_pi_manual_import_preserves_uncollected_filing_on_write_failure(places, monkeypatch, timeout):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    monkeypatch.chdir(home)
    root, snap, original = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    other = _transcript(home, "other.jsonl")
    other.write_text(other.read_text().replace("saved turn", "other turn"))
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(other),
           "--session-id", snap.session_id]
    save = backlog.record_not_processed
    attempts = []

    def fail_once(**kwargs):
        attempts.append(kwargs["file"])
        return len(attempts) > 1 and save(**kwargs)

    response = URLError("timeout") if timeout else _posting(lambda p: _store_only_body(snap.session_id))[0]
    with mock.patch.object(backlog, "record_not_processed", side_effect=fail_once), \
            mock.patch("urllib.request.urlopen", side_effect=response):
        assert main.main(cmd) == int(timeout)
    assert attempts == [str(original)]
    assert spool.read_spool_meta(root, snap.session_id)["transcript_path"] == str(original)
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(snap.session_id))[0]):
        assert main.main(cmd) == 0
    main.main(["sessions", "backlog"])
    saved, = backlog.summary()["not_processed"]
    assert saved["turn_digest"] == spool.content_digest(snap.turns)


@pytest.mark.parametrize("extracted", [False, True])
def test_pi_import_serializes_ledger_updates_with_pickup(places, monkeypatch, extracted):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    main.main(["sessions", "backlog"])
    old, = backlog.sessions()
    key = backlog.pi_record_key(old)
    snap.turns.append({"role": "user", "content": "more"})
    spool.write_spool_entry(root, snap)
    meta = spool.read_spool_meta(root, snap.session_id)
    meta.update(filed_key=meta["capture_key"], backlog_key=meta["capture_key"],
                backlog_receipt={"extraction_mode": "no-provider"})
    spool._write_meta(root, meta)
    entered, resume, started = Event(), Event(), Event()
    write = backlog._write_json

    def pause_new_record(target, record):
        if record.get("turns") == 5:
            entered.set()
            assert resume.wait(5)
        return write(target, record)

    def finish_old_import():
        started.set()
        if extracted:
            main._flush_backlog_offer(session_id=snap.session_id, import_keys={key}, offer=False)
        else:
            main._record_backlog_deferral(
                session_id=snap.session_id, harness="pi", file_path=path, turns=4,
                destination=old["destination"], turn_digest=old["turn_digest"],
                import_key=key, reason="no-provider", estimate=1)

    with mock.patch.object(backlog, "_write_json", pause_new_record), ThreadPoolExecutor(2) as pool:
        scan = pool.submit(main._reconcile_pi_backlog)
        assert entered.wait(5)
        try:
            finish = pool.submit(finish_old_import)
            assert started.wait(5)
            assert not wait([finish], timeout=0.5).done
        finally:
            resume.set()
        scan.result(timeout=5)
        finish.result(timeout=5)
    saved, = backlog.summary()["not_processed"]
    assert saved["turn_digest"] == spool.content_digest(snap.turns)


def test_pi_legacy_backlog_refuses_growth_before_post(places, capsys):
    home, _ = places
    sid = "pi-legacy"
    path = _transcript(home, turns=4)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path),
                                        turns=4, estimate=12, reason="no-provider")
    _transcript(home, turns=5)
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 1
        assert not posted
        assert "Pi transcript has changed" in capsys.readouterr().err
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path),
                          "--session-id", sid]) == 0
        saved, = backlog.summary()["not_processed"]
        assert saved["turns"] == 4
        _transcript(home, turns=4)
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert [len(p["conversation"]) for p in posted] == [5, 4]
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


def test_pi_legacy_row_retires_from_scoped_proof_after_failed_write(places):
    home, _ = places
    sid = "pi-legacy"
    path = _transcript(home)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path),
                                        turns=4, reason="no-provider")
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        with mock.patch.object(backlog, "mark_processed", return_value=False):
            assert main.main(["sessions", "backlog", "--process"]) == 1
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == 1
    assert backlog.summary()["counts"][backlog.STATUS_PROCESSED] == 1


@pytest.mark.parametrize("outcome", ["cached", "success", "deferred", "id_only", "timeout", "growth"])
def test_pi_legacy_row_ignores_another_transcript(places, monkeypatch, outcome):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    monkeypatch.setenv("TORTOISE_CAPTURE_SPOOL_DIR", str(home / "spool"))
    sid = "pi-legacy"
    first = _transcript(home, "first.jsonl")
    other = _transcript(home, "other.jsonl")
    other.write_text(other.read_text().replace("saved turn", "other turn"))
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(other), "--session-id", sid]
    if outcome == "cached":
        with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(sid))[0]):
            assert main.main(cmd) == 0
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(first),
                                        turns=4, reason="no-provider")
    if outcome == "growth":
        cmd[cmd.index(str(other))] = str(_transcript(home, first.name, turns=5))
    if outcome == "timeout":
        with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
            assert main.main(cmd) == 1
        monkeypatch.setattr(main, "_session_post", lambda *_: lambda p: spool.PostOutcome(
            ok=True, status=200, body=_extracted_body(sid)))
        main.main(["session", "drain"])
        assert backlog.summary()["not_processed"][0]["file"] == str(first)
    body = {"id_only": {"session_id": sid}, "deferred": _store_only_body(sid)}.get(
        outcome, _extracted_body(sid))
    urlopen, posted = _posting(lambda p: body)
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(cmd) == 0
        assert main.main(cmd) == 0
    assert len(posted) == {"cached": 0, "deferred": 2}.get(outcome, 1)
    saved, = backlog.summary()["not_processed"]
    assert saved["file"] == str(first)
    if outcome == "growth":
        _transcript(home, first.name, turns=4)
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _extracted_body(sid))[0]):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert not backlog.summary()["not_processed"]


def test_pi_confirmed_filing_keeps_first_legacy_import_idempotent(places, monkeypatch):
    home, _ = places
    _, snap, path = _pi_spool(home, monkeypatch, {"confirmed": "filed"})
    main.main(["sessions", "backlog"])
    cmd = ["sessions", "import", "--harness", "pi", "--file", str(path),
           "--session-id", snap.session_id]
    urlopen, posted = _posting(lambda p: {"session_id": snap.session_id})
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(cmd) == 0
        assert main.main(cmd) == 0
    assert len(posted) == 1
    assert not backlog.sessions()


@pytest.mark.parametrize("change", ["new_graph", "receipt"])
def test_pi_legacy_receipt_rechecks_after_concurrent_change(places, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from tortoise import capture_spool as spool

    home, receipts = places
    sid = "legacy-race"
    path = _transcript(home)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path), turns=4)
    receipts.mkdir()
    receipt = receipts / f"{sid}.json"
    receipt.write_text(json.dumps({"session_id": sid, "turns": 4}))
    checked, resume = Event(), Event()
    completed = main._import_completed

    def pause_after_check(session_id, key, **kwargs):
        result = completed(session_id, key, **kwargs)
        if key is None and result:
            checked.set()
            assert resume.wait(10)
        return result

    with mock.patch.object(main, "_import_completed", pause_after_check), \
            mock.patch("urllib.request.urlopen") as post, ThreadPoolExecutor(1) as pool:
        run = pool.submit(main.main, ["sessions", "backlog", "--process"])
        try:
            assert checked.wait(10)
            if change == "new_graph":
                root, snap, _ = _pi_spool(home, monkeypatch, None, sid)
                snap.destination["graph_id"] = "new-graph"
                snap.destination["org_id"] = "team"
                snap.turns.append({"role": "user", "content": "a new turn"})
                spool.write_spool_entry(root, snap)
                meta = spool.read_spool_meta(root, sid)
                meta.update(filed_key=meta["capture_key"], backlog_key=meta["capture_key"],
                            backlog_receipt={"extraction_mode": "no-provider"})
                spool._write_meta(root, meta)
                main._reconcile_pi_backlog(root)
                updated, = backlog.summary()["not_processed"]
                assert updated["destination"]["graph_id"] == "new-graph"
                assert updated["turns"] == 5
            else:
                with backlog.pi_receipt_lock():
                    receipt.write_text(json.dumps({"session_id": sid, "turns": 5}))
        finally:
            resume.set()
        assert run.result(timeout=10) == 1
        post.assert_not_called()
    pending, = backlog.summary()["not_processed"]
    assert pending["turns"] == (5 if change == "new_graph" else 4)


@pytest.mark.parametrize("field,value", [
    ("turns", 5), ("file", "elsewhere.jsonl"), ("harness", "codex"),
    ("session_id", "other"), ("destination", {"graph_id": "other"}), ("turn_digest", "other"),
])
def test_pi_legacy_receipt_rejects_conflicting_fields(places, field, value):
    home, receipts = places
    sid = "legacy-fields"
    path = _transcript(home)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path), turns=4)
    receipts.mkdir()
    proof = {"session_id": sid, "file": str(path), "harness": "pi", "turns": 4}
    proof[field] = value
    (receipts / f"{sid}.json").write_text(json.dumps(proof))
    with mock.patch("urllib.request.urlopen") as post:
        assert main.main(["sessions", "backlog", "--process"]) == 1
        post.assert_not_called()
    assert backlog.summary()["not_processed"][0]["turns"] == 4


def test_pi_legacy_backlog_checks_count_before_windowing(places):
    home, _ = places
    sid = "legacy-limit"
    path = _transcript(home, turns=500)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path), turns=500)
    _transcript(home, turns=501)
    urlopen, posted = _posting(lambda p: _extracted_body(sid, 500))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
        assert not posted
        assert rc == 1
        assert backlog.summary()["not_processed"][0]["turns"] == 500
        _transcript(home, turns=500)
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == 1


def test_pi_legacy_oversized_row_names_its_exit_and_never_claims_the_window(places, capsys):
    """Main recorded the WINDOWED count, so a legacy row for a >500-turn
    transcript says 500 while the file parses to more. Without a digest the
    window cannot be verified: `--process` refuses, its message names the
    `--forget` exit instead of blaming a changed transcript, and an explicit
    import of the same file must not retire the offer it cannot prove.

    MUTATION THAT REDS THIS: fall back to the plain "transcript has changed"
    refusal, which states a change that did not happen and leaves the entry
    with no named way out.
    """
    home, _ = places
    sid = "legacy-oversized"
    path = _transcript(home, turns=700)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path),
                                        turns=500, estimate=12, reason="no-provider")
    urlopen, posted = _posting(lambda p: _extracted_body(sid, 500))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 1
        assert not posted
        err = capsys.readouterr().err
        assert "transcript has changed" not in err
        assert "sessions backlog --forget" in err
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(path),
                          "--session-id", sid]) == 0
        assert backlog.summary()["not_processed"][0]["turns"] == 500
        assert main.main(["sessions", "backlog", "--forget", sid]) == 0
    assert [len(p["conversation"]) for p in posted] == [500]
    assert backlog.sessions() == []


@pytest.mark.parametrize("grew", [False, True])
def test_pi_moved_transcript_retry_survives_spool_dedup(places, monkeypatch, grew):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    prior = {"extraction_mode": "no-provider"} if grew else None
    root, snap, path = _pi_spool(home, monkeypatch, prior)
    if grew:
        main.main(["sessions", "backlog"])
        _transcript(home, path.name, turns=5)
        snap.turns = [json.loads(line)["message"] for line in path.read_text().splitlines()]
        spool.write_spool_entry(root, snap)
    moved = path.rename(home / "moved.jsonl")
    with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(moved),
                          "--session-id", snap.session_id]) == 1
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda p: spool.PostOutcome(
        ok=True, status=200, body=_store_only_body(snap.session_id, len(snap.turns))))
    assert main.main(["session", "drain"]) == 0
    saved, = backlog.summary()["not_processed"]
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id, len(snap.turns)))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    assert (rc, len(posted)) == (0, 1)
    assert saved["turns"] == len(snap.turns)
    assert saved["file"] == str(moved)
    assert spool.read_spool_meta(root, snap.session_id)["transcript_path"] == str(moved)
    assert posted[0]["conversation"] == snap.turns


def test_pi_legacy_receipt_holds_lock_through_retirement(places):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    home, receipts = places
    sid = "legacy-lock"
    path = _transcript(home)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path), turns=4)
    receipts.mkdir()
    (receipts / f"{sid}.json").write_text(json.dumps({"session_id": sid, "turns": 4}))
    writing, resume, competing = Event(), Event(), Event()
    write = backlog._write_json

    def paused_write(target, record):
        if record.get("status") == backlog.STATUS_PROCESSED:
            writing.set()
            assert resume.wait(10)
        return write(target, record)

    def concurrent_read():
        competing.set()
        with backlog.pi_receipt_lock():
            return backlog.pi_record(sid)["status"]

    with mock.patch.object(backlog, "_write_json", paused_write), ThreadPoolExecutor(2) as pool:
        run = pool.submit(main.main, ["sessions", "backlog", "--process"])
        try:
            assert writing.wait(10)
            read = pool.submit(concurrent_read)
            assert competing.wait(10)
            assert not wait([read], timeout=0.5).done
        finally:
            resume.set()
        assert run.result(timeout=10) == 0
        assert read.result(timeout=10) == backlog.STATUS_PROCESSED


@pytest.mark.parametrize("concurrent_growth", [False, True])
def test_pi_moved_filed_transcript_keeps_newer_spool(places, monkeypatch, concurrent_growth):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, original = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    main.main(["sessions", "backlog"])
    moved = original.rename(home / "moved.jsonl")
    write = spool._write_meta
    advanced = False

    def grow():
        nonlocal advanced
        if not advanced:
            advanced = True
            snap.turns.append({"role": "user", "content": "new live turn"})
            spool.write_spool_entry(root, snap)

    def concurrent_write(directory, meta):
        if concurrent_growth:
            grow()
        write(directory, meta)

    with mock.patch.object(spool, "_write_meta", concurrent_write), \
            mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(moved),
                          "--session-id", snap.session_id]) == 1
    if concurrent_growth:
        grow()
        meta = spool.read_spool_meta(root, snap.session_id)
        assert meta["turns_count"] == 5
        assert not spool._entry_is_filed(meta)
    saved, = backlog.summary()["not_processed"]
    assert saved["file"] == str(moved)
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == 1


def test_pi_moved_filed_transcript_requires_matching_scope(places, monkeypatch):
    from urllib.error import URLError

    home, _ = places
    monkeypatch.chdir(home)
    _, snap, original = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    main.main(["sessions", "backlog"])
    moved = original.rename(home / "moved.jsonl")
    (home / ".tortoise.json").write_text(json.dumps({"write_graph": "another-graph"}))
    with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(moved),
                          "--session-id", snap.session_id]) == 1
    assert backlog.summary()["not_processed"][0]["file"] == str(original)


@pytest.mark.parametrize("outcome", ["extracted", "store-only", "timeout", "dedup"])
def test_pi_explicit_window_preserves_legacy_offer(places, monkeypatch, outcome):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    sid = "legacy-window"
    path = _transcript(home, turns=500)
    assert backlog.record_not_processed(session_id=sid, harness="pi", file=str(path),
                                        turns=500, estimate=1500, reason="no-provider")
    original, = backlog.sessions()
    command = ["sessions", "import", "--harness", "pi", "--file", str(path), "--session-id", sid]
    if outcome == "dedup":
        # An older parked retry can have identical final turns. Prepending
        # a turn changes the source count without changing the upload.
        with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
            assert main.main(command) == 1
        path.write_text(path.read_text().splitlines()[1] + "\n" + path.read_text())
    else:
        _transcript(home, turns=501)
    parked = outcome in ("timeout", "dedup")
    body = (_extracted_body if outcome == "extracted" else _store_only_body)(sid, 500)
    posted = []

    def upload(payload):
        posted.append(payload)
        if parked:
            raise URLError("timeout")
        return body

    with mock.patch("urllib.request.urlopen", _posting(upload)[0]):
        assert main.main(command) == int(parked)
    assert len(posted) == 1
    assert len(posted[0]["conversation"]) == 500
    first = 0 if outcome == "dedup" else 1
    assert posted[0]["conversation"][0]["content"] == f"saved turn {first} with content"
    if parked:
        monkeypatch.setattr(main, "_session_post", lambda *_: lambda p: spool.PostOutcome(
            ok=True, status=200, body=body))
        assert main.main(["session", "drain"]) == 0
        assert spool.read_spool_meta(spool.spool_dir(), sid)["backlog_receipt"]
    assert backlog.sessions() == [original]
    if outcome == "extracted":
        # A matching explicit import must still retire the legacy offer.
        _transcript(home, turns=500)
        urlopen, sent = _posting(lambda p: body)
        with mock.patch("urllib.request.urlopen", urlopen):
            assert main.main(command) == 0
        assert len(sent) == 1
        assert backlog.sessions()[0]["status"] == backlog.STATUS_PROCESSED


def test_pi_moved_retry_serializes_with_drain(places, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, None)
    moved = path.rename(home / "moved.jsonl")
    writing, resume, filed = Event(), Event(), Event()
    write = spool._atomic_write
    filings = []

    def pause_move(target, text):
        if "moved.jsonl" in text and "filed_key" not in text:
            writing.set()
            assert resume.wait(10)
        write(target, text)
        if target == spool._meta_path(root, snap.session_id) and "filed_key" in text:
            filed.set()

    def post(payload):
        filings.append(payload)
        return spool.PostOutcome(ok=True, status=200, body=_store_only_body(snap.session_id))

    monkeypatch.setattr(main, "_session_post", lambda *_: post)
    with mock.patch.object(spool, "_atomic_write", pause_move), \
            mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")), ThreadPoolExecutor(2) as pool:
        retry = pool.submit(main.main, ["sessions", "import", "--harness", "pi",
                                        "--file", str(moved), "--session-id", snap.session_id])
        try:
            assert writing.wait(10)
            drain = pool.submit(main.main, ["session", "drain"])
            # The drain has committed its receipt while the move is paused.
            assert filed.wait(10)
        finally:
            resume.set()
        assert retry.result(timeout=10) == 1
        assert drain.result(timeout=10) == 0
    meta = spool.read_spool_meta(root, snap.session_id)
    assert meta.get("filed_key") == meta["capture_key"]
    assert meta["backlog_receipt"]["extraction_mode"] == "no-provider"
    assert meta["transcript_path"] == str(moved)
    assert backlog.summary()["not_processed"][0]["file"] == str(moved)
    assert main.main(["session", "drain"]) == 0
    assert len(filings) == 1


@pytest.mark.parametrize("result", [
    {"status": "accepted", "extraction_outcome": "unknown"},
    {"extraction_mode": "replayed", "extracted": 0},
], ids=["queued", "replayed"])
@pytest.mark.parametrize("stage", ["ledger", "filed", "undelivered"])
def test_pi_moved_unconfirmed_retry_stays_processable(places, monkeypatch, result, stage):
    from tortoise import capture_spool as spool

    home, _ = places
    receipt = None if stage == "undelivered" else {"extraction_mode": "no-provider"}
    root, snap, path = _pi_spool(home, monkeypatch, receipt)
    if stage == "ledger":
        assert main.main(["sessions", "backlog"]) == 0
    moved = path.rename(home / "moved.jsonl")

    def pending(payload):
        if stage == "undelivered":
            # Backoff changes while the import is in flight. The source
            # and the window are unchanged, so the move still applies.
            def unavailable(_):
                return spool.PostOutcome(ok=False, status=503)

            spool.flush_spool(root, unavailable, now=1, only_session_id=snap.session_id,
                              destination_resolver=lambda *_: unavailable)
            assert spool.read_spool_meta(root, snap.session_id)["attempts"] == 1
        return {"session_id": snap.session_id, **result}

    with mock.patch("urllib.request.urlopen", _posting(pending)[0]):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(moved),
                          "--session-id", snap.session_id]) == 0
    if stage == "undelivered":
        assert not backlog.sessions()
        monkeypatch.setattr(main, "_session_post", lambda *_: lambda p: spool.PostOutcome(
            ok=True, status=200, body=_store_only_body(snap.session_id)))
        assert main.main(["session", "drain"]) == 0
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    assert (rc, len(posted)) == (0, 1)
    assert posted[0]["conversation"] == snap.turns


def test_pi_unconfirmed_growth_keeps_exact_transcript(places, monkeypatch):
    home, _ = places
    _, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    assert main.main(["sessions", "backlog"]) == 0
    longer = _transcript(home, "longer.jsonl", turns=5)
    queued = {"session_id": snap.session_id, "status": "accepted", "extraction_outcome": "unknown"}
    with mock.patch("urllib.request.urlopen", _posting(lambda p: queued)[0]):
        assert main.main(["sessions", "import", "--harness", "pi", "--file", str(longer),
                          "--session-id", snap.session_id]) == 0
    assert backlog.summary()["not_processed"][0]["file"] == str(path)


def test_pi_moved_queued_retry_with_other_parked_filing(places, monkeypatch):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    _, snap, path = _pi_spool(home, monkeypatch, {"extraction_mode": "no-provider"})
    cmd = ["sessions", "import", "--harness", "pi", "--session-id", snap.session_id, "--file"]
    other = _transcript(home, "other.jsonl", turns=3)
    with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
        assert main.main([*cmd, str(other)]) == 1
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda p: spool.PostOutcome(
        ok=True, status=200, body=_store_only_body(snap.session_id, 3)))
    assert main.main(["session", "drain"]) == 0
    moved = path.rename(home / "moved.jsonl")
    queued = {"session_id": snap.session_id, "status": "accepted", "extraction_outcome": "unknown"}
    with mock.patch("urllib.request.urlopen", _posting(lambda p: queued)[0]):
        assert main.main([*cmd, str(moved)]) == 0
    urlopen, posted = _posting(lambda p: _extracted_body(snap.session_id))
    with mock.patch("urllib.request.urlopen", urlopen):
        rc = main.main(["sessions", "backlog", "--process"])
    assert (rc, len(posted)) == (0, 1)
    assert posted[0]["conversation"] == snap.turns


def test_pi_source_update_belongs_to_one_snapshot(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, path = _pi_spool(home, monkeypatch, None)
    sid = snap.session_id
    original = spool.read_spool_meta(root, sid)
    size = spool._entry_bytes(root, sid)
    snap.import_transcript_path = str(path.rename(home / "moved.jsonl"))
    spool.write_spool_entry(root, snap)
    source = spool._pi_source_path(root, sid)
    assert spool._entry_bytes(root, sid) == size + source.stat().st_size
    # A slower retry that observed the old path cannot undo a newer move.
    spool._refresh_pi_source(root, original, str(home / "stale.jsonl"), 4)
    assert spool.read_spool_meta(root, sid)["transcript_path"] == snap.import_transcript_path
    # A later live snapshot owns its own location, even for identical turns.
    spool._write_meta(root, {**original, "updated_at": "2026-01-01T00:00:00Z"})
    assert spool.read_spool_meta(root, sid)["transcript_path"] == str(path)
    spool.remove_spool_entry(root, sid)
    assert not source.exists()


@pytest.mark.parametrize("timeout, empty", [(False, False), (True, False), (True, True)],
                         ids=["queued", "timeout", "first-timeout"])
def test_pi_delayed_retry_preserves_newer_move(places, monkeypatch, timeout, empty):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, original = _pi_spool(home, monkeypatch, None)
    sid = snap.session_id
    if empty:
        spool.remove_spool_entry(root, sid)
    moved = original.rename(home / "moved.jsonl")
    newer = home / "newer.jsonl"
    cmd = ["sessions", "import", "--harness", "pi", "--session-id", sid, "--file"]
    queued = {"session_id": sid, "status": "accepted", "extraction_outcome": "unknown"}
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda p: spool.PostOutcome(
        ok=True, status=200, body=_store_only_body(sid)))

    def move_again(payload):
        moved.rename(newer)
        response = URLError("timeout") if empty else _posting(lambda p: queued)[0]
        with mock.patch("urllib.request.urlopen", side_effect=response):
            assert main.main([*cmd, str(newer)]) == int(empty)
        if timeout:
            raise URLError("timeout")
        assert main.main(["session", "drain"]) == 0
        return queued

    with mock.patch("urllib.request.urlopen", _posting(move_again)[0]):
        assert main.main([*cmd, str(moved)]) == int(timeout)
    if timeout:
        assert main.main(["session", "drain"]) == 0
    assert spool.read_spool_meta(root, sid)["transcript_path"] == str(newer)
    assert backlog.pi_record(sid)["file"] == str(newer)
    urlopen, posted = _posting(lambda p: _extracted_body(sid))
    with mock.patch("urllib.request.urlopen", urlopen):
        assert main.main(["sessions", "backlog", "--process"]) == 0
    assert len(posted) == 1


@pytest.mark.parametrize("populated", [True, False], ids=["populated", "empty"])
def test_pi_delayed_shorter_retry_keeps_newer_turns(places, monkeypatch, populated):
    from urllib.error import URLError

    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, original = _pi_spool(home, monkeypatch, None)
    sid = snap.session_id
    if not populated:
        spool.remove_spool_entry(root, sid)
    moved = original.rename(home / "moved.jsonl")
    newer = _transcript(home, "newer.jsonl", turns=5)
    cmd = ["sessions", "import", "--harness", "pi", "--session-id", sid, "--file"]

    def during_first(payload):
        with mock.patch("urllib.request.urlopen", side_effect=URLError("timeout")):
            assert main.main([*cmd, str(newer)]) == 1
        raise URLError("timeout")

    with mock.patch("urllib.request.urlopen", _posting(during_first)[0]):
        assert main.main([*cmd, str(moved)]) == 1
    meta = spool.read_spool_meta(root, sid)
    assert meta["turns_count"] == 5
    assert meta["transcript_path"] == str(newer)
    assert len(spool.read_spool_turns(root, sid)) == 5


def test_pi_delayed_store_only_keeps_newer_ledger_path(places, monkeypatch):
    home, _ = places
    _, snap, original = _pi_spool(home, monkeypatch, None)
    sid = snap.session_id
    moved = original.rename(home / "moved-a.jsonl")
    newer = home / "moved-b.jsonl"
    newer.write_text(moved.read_text())
    cmd = ["sessions", "import", "--harness", "pi", "--session-id", sid, "--file"]

    def during_first(payload):
        urlopen, _ = _posting(lambda p: _store_only_body(sid))
        with mock.patch("urllib.request.urlopen", urlopen):
            assert main.main([*cmd, str(newer)]) == 0
        return _store_only_body(sid)

    with mock.patch("urllib.request.urlopen", _posting(during_first)[0]):
        assert main.main([*cmd, str(moved)]) == 0
    assert backlog.pi_record(sid)["file"] == str(newer)


def test_pi_store_only_import_refreshes_undelivered_source(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, original = _pi_spool(home, monkeypatch, None)
    sid = snap.session_id
    moved = original.rename(home / "moved.jsonl")
    cmd = ["sessions", "import", "--harness", "pi", "--session-id", sid, "--file", str(moved)]
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(sid))[0]):
        assert main.main(cmd) == 0
    assert backlog.pi_record(sid)["file"] == str(moved)
    assert spool.read_spool_meta(root, sid)["transcript_path"] == str(moved)


def test_pi_store_only_moved_path_survives_following_drain(places, monkeypatch):
    from tortoise import capture_spool as spool

    home, _ = places
    root, snap, original = _pi_spool(home, monkeypatch, None)
    sid = snap.session_id
    moved = original.rename(home / "moved.jsonl")
    cmd = ["sessions", "import", "--harness", "pi", "--session-id", sid, "--file", str(moved)]
    with mock.patch("urllib.request.urlopen", _posting(lambda p: _store_only_body(sid))[0]):
        assert main.main(cmd) == 0
    assert backlog.pi_record(sid)["file"] == str(moved)
    assert spool.read_spool_meta(root, sid)["transcript_path"] == str(moved)
    monkeypatch.setattr(main, "_session_post", lambda *_: lambda payload: spool.PostOutcome(
        ok=True, status=200, body=_store_only_body(sid)))
    assert main.main(["session", "drain"]) == 0
    assert backlog.pi_record(sid)["file"] == str(moved)
    assert spool.read_spool_meta(root, sid)["transcript_path"] == str(moved)
