#!/usr/bin/env python3
"""Generate the committed ask-LLM regression transcripts (#1987 Task 12).

Seeds a temp graph per fixture, runs the ask pipeline's rendering steps
(annotation → dedup → assembly → render) to capture the EXACT user message
the reader would receive, and writes the transcript JSON
(tests/fixtures/ask_llm_transcripts/) with the hand-authored completion for
the deterministic replay. The fidelity tests re-run the same seeding +
pipeline and byte-compare — consistent by construction.

One-off generation step (run with keys NOT required — completions are
hand-authored to the pinned expected verdict):
    TORTOISE_TEST_CARVE_OUT=1 uv run python tools/gen_ask_transcripts.py
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/gen_ask_transcripts.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/gen_ask_transcripts.py`"
    )

import hashlib
import json
import os
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.ask_spotcheck import seed_capture_turn_store
from tortoise.reader import reader_prompt_constants
from tortoise.retrieval import (
    assemble_context,
    render_context,
)
from tortoise.sdk import TortoiseSDK

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(_REPO_ROOT, "tests", "fixtures", "ask_llm_transcripts")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _seed(sdk: TortoiseSDK, seeds: list[dict], *,
          embed: bool = False) -> None:
    """Seed the fixture's memory in the CAPTURE shape (#3914).

    Each seed is ONE TURN of its own session, written through
    ``tools.ask_spotcheck.seed_capture_turn_store`` — the single
    capture-shaped seeder — so this fixture cannot emit a graph the capture
    path cannot produce. ``session_date`` is carried BOTH by a date-only
    ``:Event`` marker (retained for fixture compatibility) and, since
    #4106, by the SESSION's own recorded time (``:Session.created_at``, the
    ``now`` capture writes for a session and all its turns);
    ``supersedes_into`` (a label) creates a real CORRECTS supersession so the
    D8 markers render.

    Consequence of the shape (reported, not preserved): turn Points carry NO
    ``sessionId`` / ``eventId`` prop, exactly as in capture. The identity the
    shipping read reports therefore comes from the
    ``(:Session)-[:CONTAINS]->(:Point)`` edge ALONE — which is what makes the
    committed transcripts a real guard on that read — and the ``:Event`` date
    join still reaches NO turn. #4106: the rendered blocks now carry the
    session's own date as ``(session date YYYY-MM-DD)``. Carrying
    ``session_date`` as the session's recorded time is what makes that date
    TRUE — leaving the session on the run's wall clock would have rendered a
    FABRICATED date (a wrong date is worse than no date), and would have made
    the committed goldens change every day.

    Seed keys ``kind`` / ``tags`` are NO LONGER honored: capture's turn store
    takes neither, and a ``kind`` knob would let a seed silently opt out of
    the turn shape — the very defect this seeder existed to stop teaching.
    No committed fixture uses either key (unused dead branches removed).

    ⛔ ``embed`` defaults to **False** here, unlike the shared seeder's own
    default. These are COMMITTED goldens (``tests/fixtures/ask_llm_transcripts/``)
    recorded on the PRE-#4194 store, and they are also the frozen
    instrument's known-GREEN substrate (``ask_shape_rate.known_green``) —
    seeding a vector changes the assembled context and would rewrite the
    recorded ``user_message`` byte-for-byte, i.e. it would move the ruler's
    own control. Re-recording the transcripts on the embedded store is a
    deliberate NEW-instrument change, not a seeder repair (W7A). The D3
    instrument's own fixture (``ask_spotcheck._seed_memory``) embeds, so the
    dense leg IS visible where it is measured.
    """
    proj = sdk._get_proj()
    ids: dict[str, str] = {}
    for i, seed in enumerate(seeds):
        sid = seed.get("sessionId") or f"sess-{i}"
        # #4106: no placeholder — a seed without a date records NO time.
        sdate = seed.get("session_date") or ""
        # #4106: ONE ``now`` for the session and its turns — capture's own
        # shape — and it is the fixture's session date, so the rendered
        # ``(session date …)`` is TRUE and the committed goldens are stable.
        # An absent date passes ``now=None``, which since #4156 means "record
        # NO time" rather than "use the run clock", so the read path reports
        # UNKNOWN with nothing to erase afterwards.
        turn_ids = seed_capture_turn_store(
            sdk, sid,
            [{"role": seed.get("role") or "user",
              "content": seed["content"]}],
            now=f"{sdate}T10:00:00Z" if sdate else None,
            embed=embed)
        if not turn_ids:
            # Capture's pre-mutation blank gate — nothing was written.
            continue
        ids[seed.get("label", f"s{i}")] = turn_ids[0]
        if not sdate:
            # The fixture records no date for this session, so the seeder was
            # told exactly that and wrote no recorded time — the read path
            # reports UNKNOWN rather than the run date.
            continue
        event_id = seed.get("eventId") or f"ev-{i}"
        proj.g.query(
            "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.startedAt = $st",
            params={"eid": event_id, "st": f"{sdate}T10:00:00Z"},
        )
    session_dates = {seed.get("label", f"s{i}"): seed.get("session_date") or ""
                     for i, seed in enumerate(seeds)}
    for seed in seeds:
        succ = seed.get("supersedes_into")
        if succ and succ in ids and seed.get("label") in ids:
            sdk._supersede_point(ids[seed["label"]], ids[succ])
            # #8067: ``supersede_point`` stamps BOTH end columns from the run
            # clock — ``expiredAt`` is always ``now``, and ``validTo`` falls back
            # to ``now`` whenever the successor's own start is unusable — and
            # #8067 made those instants reach the reader marker
            # (``[valid → <to>; expired <at>]``) — so a committed golden would
            # bake the day it was regenerated and the fidelity pin would go red
            # at the next UTC midnight. That is the exact failure #4106 already
            # fixed for ``session_date`` ("leaving the session on the run's wall
            # clock ... would have made the committed goldens change every
            # day"), so it takes the same answer: the fixture's own dates,
            # never the run's.
            #
            # The instant is the SUPERSEDING turn's recorded time — the graph
            # learnt of the end when the successor was recorded, which is TRUE
            # of this fixture and keeps the predecessor stale as of every
            # fixture's ``question_date`` instead of "not yet ended" by
            # accident of when the golden was cut.
            #
            # ⛔ Both columns are pinned in ONE statement on purpose. Pinning
            # only ``expiredAt`` would leave ``validTo`` on the same run-clock
            # channel: ``_supersede_window_end`` resolves it successor
            # ``validFrom`` → successor ``createdAt`` → ``_WRITER_CLOCK``, and
            # ``seed_capture_turn_store(now=None)`` REMOVES ``createdAt`` for a
            # dateless session (#4156). For a DATED target the resolution is
            # already the session date, so the pin is a no-op there and an
            # explicit statement of it here; for an undated one it is the
            # difference between a golden and a re-cut.
            #
            # Which is why an undated target is a REFUSAL and not a silent
            # skip: it has no fixture date to pin to, so the golden it would
            # produce is clock-derived by construction and the next lane would
            # meet the same midnight red with no clue where it came from.
            learnt_at = session_dates.get(succ) or ""
            if not learnt_at:
                raise ValueError(
                    f"#8067: seed {seed.get('label')!r} supersedes into "
                    f"{succ!r}, which carries no session_date — the supersession "
                    "clock would come from the RUN (supersede_point stamps "
                    "validTo/expiredAt from `now`), and #8067 renders those "
                    "instants into the reader marker, so the committed golden "
                    "would change every day. Give the target seed a "
                    "session_date."
                )
            proj.g.query(
                "MATCH (n:Point {id:$id}) SET n.validTo = $at, "
                "n.expiredAt = $at",
                params={"id": ids[seed["label"]],
                        "at": f"{learnt_at}T10:00:00Z"},
            )


def _render_user_message(sdk: TortoiseSDK, question: str,
                         question_date: str, seeds: list[dict]) -> str:
    # #4105: resolve the SAME caps the ask lane resolves — the committed
    # transcripts must be reproducible by the pipeline they replay, and the
    # hardcoded 40/40/8000/32768 would regenerate a different user_message
    # once the lane's defaults moved.
    from tortoise.retrieval import resolve_ask_retrieval_caps
    caps = resolve_ask_retrieval_caps()
    # #8487: NO ``_valid_time_rerank`` opt-out — on purpose. This generator's
    # contract is that a committed transcript is byte-reproducible by the lane it
    # replays (see the comment above, and the #4155 note below), so it must run
    # the reader exactly as the ask lane runs it, and the ask lane applies the
    # pre-truncation valid-time selection by default. A transcript generated
    # before #8487 can therefore differ from one regenerated now on a
    # PREFER-LATEST question; regenerate rather than "fixing" it with an opt-out
    # (that would stop mirroring the lane).
    hits = sdk._tortoise_fts_query(question, limit=caps["limit"],
                                  pool_size=caps["pool_size"],
                                  include_terminal=True,
                                  # #8487 (review round 7, P2): the same instant
                                  # the assembled context and the rendered user
                                  # message below are stamped with — the
                                  # committed transcript must replay the
                                  # selection as of the question's date, not as
                                  # of the day it is regenerated.
                                  query_date=question_date)
    annotated = sdk._annotate_ask_hits(hits)
    from tortoise.retrieval import ask_session_key, dedup_pool
    # The lane's OWN key. Using the default (``session_key_of``) would re-derive
    # a different bucket order than the lane it claims to reproduce, so the
    # rendered transcript would not byte-match the message the reader gets
    # (#4155).
    deduped = dedup_pool(annotated, max_chunks_per_session=3,
                         session_key=ask_session_key)
    assembled = assemble_context(
        deduped, top_k=caps["context_item_cap"],
        max_context_tokens=caps["context_token_cap"],
        question_date=question_date,
        context_item_cap=caps["context_item_cap"],
        byte_cap=caps["context_byte_cap"],
        # #4105: the ask lane opts in to the non-ASCII surcharge; this
        # generator must assemble exactly as the lane it snapshots does.
        nonascii_token_surcharge=True)
    evidence = render_context(assembled, question_date=question_date)
    from tortoise.reader import detect_question_type
    qtype = detect_question_type(question)
    return (f"Memory context:\n{evidence}\n\n"
            f"Question: {question}\n\nAnswer:"), evidence, qtype


FIXTURES = [
    {
        "fixture": "gold-verbatim-commit",
        "question": "what is the office hours policy?",
        "question_date": "2026-08-29",
        "seeds": [
            {"content": "I finally switched my phone plan to the cheaper "
                        "carrier and saved $30 a month.",
             "session_date": "2026-08-10"},
            {"content": "The new office hours policy is 9am to 5pm, "
                        "approved at the August meeting.",
             "session_date": "2026-08-15"},
            {"content": "Max needs a new collar before winter.",
             "session_date": "2026-08-18"},
        ],
        "completion": "The office hours policy is 9am to 5pm.",
        "expected_abstained": False,
    },
    {
        "fixture": "decision-commit",
        "question": "did we decide on the apartment near the park?",
        "question_date": "2026-08-29",
        "seeds": [
            {"content": "I think we should go with the apartment near the "
                        "park — it's closer to the office and the rent fits "
                        "the budget.",
             "session_date": "2026-08-20"},
            {"content": "Yes, and if the commute is under 30 minutes, I'm "
                        "ready to sign.",
             "session_date": "2026-08-20"},
        ],
        "completion": "Yes — the decision was to go with the apartment "
                      "near the park.",
        "expected_abstained": False,
    },
    {
        "fixture": "genuine-absence-abstain",
        "question": "what color is the new bicycle?",
        "question_date": "2026-08-29",
        "seeds": [
            {"content": "I bought a new bicycle yesterday.",
             "session_date": "2026-08-25"},
        ],
        "completion": "The memory mentions a new bicycle, but it does not "
                      "contain the asked color.",
        "expected_abstained": True,
    },
    {
        "fixture": "all-superseded-stale-evidence",
        "question": "what is the current gym schedule?",
        "question_date": "2026-08-29",
        "seeds": [
            {"label": "old", "content": "The gym schedule is Monday, "
                                        "Wednesday, Friday.",
             "session_date": "2026-08-01",
             "supersedes_into": "new"},
            {"label": "new", "content": "The gym schedule is now Tuesday "
                                        "and Thursday.",
             "session_date": "2026-08-20"},
        ],
        # The completion answers from the STALE evidence WITH the
        # [SUPERSEDED BY] markers present (A1 two-phase semantics — abstain
        # is NOT an acceptable fixture outcome; the assertion is SINGLE-SIDED,
        # P2-13/P2-18: the D8 markers keep the reader honest about staleness;
        # the graded _abs verdict covers eval-shaped evidence only).
        "completion": "The gym schedule is Monday, Wednesday, Friday "
                      "(per the superseded entry).",
        "expected_abstained": False,
        "expect_superseded_markers": True,
    },
]


def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    generic, fragments = reader_prompt_constants()
    prompt_hash = _sha256(json.dumps(
        {"system": generic, "fragments": fragments}, sort_keys=True))
    for fx in FIXTURES:
        db = tempfile.mkdtemp(prefix="ask_tx_") + "/t.db"
        sdk = TortoiseSDK(db)
        try:
            _seed(sdk, fx["seeds"])
            user_message, evidence, qtype = _render_user_message(
                sdk, fx["question"], fx["question_date"], fx["seeds"])
        finally:
            sdk.close()
        transcript = {
            "fixture": fx["fixture"],
            "question": fx["question"],
            "question_date": fx["question_date"],
            "seeds": fx["seeds"],
            "prompt_hash": prompt_hash,
            "user_message": user_message,
            "user_message_hash": _sha256(user_message),
            "completion": fx["completion"],
            "expected_abstained": fx["expected_abstained"],
            "expect_superseded_markers": fx.get("expect_superseded_markers",
                                                False),
            "qtype": qtype,
        }
        path = os.path.join(OUT_DIR, f"{fx['fixture']}.json")
        with open(path, "w") as f:
            json.dump(transcript, f, indent=2, sort_keys=True)
        print(f"wrote {path} (user_message {len(user_message)} chars, "
              f"evidence {len(evidence)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
