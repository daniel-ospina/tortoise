#!/usr/bin/env python3
"""
bridge.py — Minutes markdown → Twenty CRM + Tortoise

Parses Minutes meeting markdown files from ~/meetings/,
matches speakers to Twenty CRM contacts, creates meeting notes,
and pushes meeting data to Tortoise/FalkorDB.

Idempotent: content_hash prevents duplicate notes on re-run.
Review queue: unresolved speakers are queued; on resolution, bridge applies matches.

Usage:
    python3 bridge.py ~/meetings/2026-07-29-client-call.md
    python3 bridge.py --watch ~/meetings/       # Watch directory mode
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
from datetime import date as _date
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests
import yaml

CAL_STATE_FILE = os.path.expanduser("~/.minutes/cal-trigger-state.json")


# --- Configuration ---

CONFIG = {
    "twenty_base_url": os.getenv("TWENTY_BASE_URL", "http://localhost:3001"),
    "twenty_api_key": os.getenv("TWENTY_API_KEY", ""),
    "review_queue_path": os.path.join(str(Path.home()), ".minutes", "review_queue.json"),
    "retry_max": 3,
    "retry_backoff_base": 5,
}


# --- Startup Validation ---

def validate_config():
    """Fail fast if critical config is missing."""
    if not CONFIG["twenty_api_key"]:
        print("FATAL: TWENTY_API_KEY not set. Export it or add to .env.")
        print("  Get your API key from Twenty UI: Settings → Developers → API Keys")
        sys.exit(1)


# --- Twenty CRM API ---

def _api(method: str, path: str, params: dict | None = None, json_data: dict | None = None) -> dict:
    """Call Twenty REST API with auth and retry."""
    url = f"{CONFIG['twenty_base_url']}/rest{path}"
    headers = {
        "Authorization": f"Bearer {CONFIG['twenty_api_key']}",
        "Content-Type": "application/json",
    }

    for attempt in range(CONFIG["retry_max"]):
        try:
            resp = requests.request(
                method, url, params=params, json=json_data,
                headers=headers, timeout=10
            )
            if resp.status_code in (200, 201):
                try:
                    return resp.json()
                except (json.JSONDecodeError, ValueError):
                    return {"error": "json_decode", "detail": resp.text[:200]}
            if resp.status_code == 401:
                print("FATAL: TWENTY_API_KEY is invalid. Check your .env file.", file=sys.stderr)
                sys.exit(1)
            if resp.status_code == 404:
                return {"error": "not_found"}
            if resp.status_code == 409:
                return {"error": "conflict", "detail": "Duplicate — already exists"}
            if resp.status_code == 429 or resp.status_code >= 500:
                time.sleep(CONFIG["retry_backoff_base"] * (2 ** attempt))
                continue
            return {"error": f"http_{resp.status_code}", "detail": resp.text}
        except (requests.RequestException, json.JSONDecodeError) as e:
            if attempt == CONFIG["retry_max"] - 1:
                return {"error": "unreachable", "detail": str(e), "retry_after": 60}
            time.sleep(CONFIG["retry_backoff_base"] * (2 ** attempt))

    return {"error": "max_retries"}


def find_person_by_email(email: str) -> Optional[dict]:  # noqa: UP045
    """Find a Twenty contact by email. Returns contact dict or None."""
    result = _api("GET", "/people", params={"filter": f"email[eq]={email}"})
    contacts = result.get("data", {}).get("contacts", {}).get("edges", [])
    if contacts:
        return contacts[0]["node"]
    return None


def create_person(name: str, email: str = "") -> dict:
    """Create a new person in Twenty."""
    return _api("POST", "/people", json_data={"name": name, "email": email})


def create_opportunity(person_id: str, name: str) -> dict:
    """Create an opportunity linked to a person."""
    from datetime import datetime
    return _api("POST", "/opportunities", json_data={
        "name": name,
        "pointOfContactId": person_id,
        "closeDate": datetime.now().strftime("%Y-%m-%d"),
    })


def find_company_by_domain(domain: str) -> Optional[dict]:  # noqa: UP045
    """Find a Twenty company by domain."""
    result = _api("GET", "/companies", params={"filter": f"domain[eq]={domain}"})
    companies = result.get("data", {}).get("companies", {}).get("edges", [])
    if companies:
        return companies[0]["node"]
    return None


def create_company(name: str, domain: str = "") -> dict:
    """Create a new company in Twenty."""
    return _api("POST", "/companies", json_data={"name": name, "domain": domain})


def find_note_by_external_id(external_id: str) -> Optional[dict]:  # noqa: UP045
    """Check if a note with this external_id already exists (idempotency)."""
    result = _api("GET", "/notes", params={"filter": f"externalId[eq]={external_id}"})
    notes = result.get("data", {}).get("notes", {}).get("edges", [])
    if notes:
        return notes[0]["node"]
    return None


def create_note(person_id: str, title: str, body: str, external_id: str) -> dict:
    """Create a meeting note in Twenty."""
    return _api("POST", "/notes", json_data={
        "personId": person_id,
        "title": title,
        "body": body,
        "externalId": external_id,
    })


# --- Review Queue ---

def _lock_queue(queue_path: Path):
    """Acquire exclusive lock on review queue file."""
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.touch(exist_ok=True)
    fd = open(queue_path, "r+")  # noqa: SIM115
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _unlock_queue(fd):
    """Release lock on review queue file."""
    fcntl.flock(fd, fcntl.LOCK_UN)
    fd.close()


def load_resolved_speakers() -> list:
    """Load and clear resolved speakers from review queue."""
    queue_path = Path(CONFIG["review_queue_path"])
    if not queue_path.exists():
        return []

    fd = _lock_queue(queue_path)
    try:
        fd.seek(0)
        content = fd.read()
        if not content.strip():
            return []
        try:
            queue = json.loads(content)
        except json.JSONDecodeError:
            return []
        resolved = [item for item in queue if item.get("resolved_at")]
        remaining = [item for item in queue if not item.get("resolved_at")]
        fd.seek(0)
        fd.truncate()
        json.dump(remaining, fd, indent=2)
        return resolved
    finally:
        _unlock_queue(fd)


def queue_unmatched_speaker(meeting_id: str, speaker: dict) -> None:
    """Write unmatched speaker to review queue with file locking."""
    queue_path = Path(CONFIG["review_queue_path"])
    fd = _lock_queue(queue_path)
    try:
        fd.seek(0)
        content = fd.read()
        queue = json.loads(content) if content.strip() else []
        queue.append({
            "meeting_id": meeting_id,
            "speaker_name": speaker.get("name", "Unknown"),
            "segments": speaker.get("segments", 0),
            "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        fd.seek(0)
        fd.truncate()
        json.dump(queue, fd, indent=2)
    finally:
        _unlock_queue(fd)


# --- Tortoise Integration ---

def tortoise_available() -> bool:
    """Check if the Tortoise daemon is reachable over MCP (#338 T2.2).

    Real connectivity probe (not an import check) — graceful when the
    daemon is down: scripts skip, never crash.
    """
    try:
        from tortoise.mcp_client import available
        return available()
    except (ImportError, ValueError):
        return False


def _point_id(result) -> tuple[str | None, str | None]:
    """Extract (point_id, error) from an MCP call_tool result.

    Fail-closed (code-review P1, #338): a rejected engine call carries an "error"
    key in its JSON text — detect it so the caller never reports success for a
    failed write. Returns (None, error_msg) on failure.

    ⚠️ Delivery shape, since #11153: a rejected hosted call now RAISES `ToolError`
    (the client runs `raise_on_error=True`, and the surface flags the refusal with
    `isError: true`), so `_write` converts it to the dict shape this function reads.
    The `is_error`/JSON-text arms below cover a refusal that still arrives IN BAND
    (a self-hosted server, or a tool whose payload carries the error as data).

    ⚠️ The in-band text is passed through as-is, NOT `describe_failure`-redacted
    (#10605): it is the SERVER's answer inside an ordinary result, the pre-#11153
    shape, and this function has no exception to redact. The RAISED arm is the one
    that reaches stdout from `main()`, and `_write` redacts it — named here so the
    asymmetry is a decision rather than an oversight (review round 12).
    """
    import json as _json

    try:
        if getattr(result, "is_error", False):
            return None, "engine_error"
        if hasattr(result, "content"):
            # The PAYLOAD is `content[0]`; later blocks are appended LAST by the
            # dispatch seam (the #10084 graph disclosure, a retired-name warning)
            # and are PROSE, never JSON. So read the payload block by position
            # instead of `json.loads`-ing whatever a later block happens to hold.
            # (Not a bug fix: the previous whole-list loop reached the same answer
            # on every shape this function can see — it just got there by parsing
            # prose.)
            blocks = list(result.content or [])
            if blocks:
                text = getattr(blocks[0], "text", None)
                if text:
                    parsed = _json.loads(text)
                    if isinstance(parsed, dict):
                        if "error" in parsed:
                            return None, str(parsed.get("error"))[:200]
                        node = parsed.get("node")
                        return parsed.get("id") or (
                            node.get("id") if isinstance(node, dict) else None
                        ), None
        # dict-shaped fallback (some fastmcp versions unwrap)
        if isinstance(result, dict):
            if "error" in result:
                return None, str(result.get("error"))[:200]
            node = result.get("node")
            return result.get("id") or (
                node.get("id") if isinstance(node, dict) else None
            ), None
    except (TypeError, ValueError, AttributeError):
        pass
    return None, "unparseable_result"


def push_to_tortoise(frontmatter: dict) -> dict:
    """Push meeting data to Tortoise epistemic graph over MCP (#338 T2.2).

    Connects to the daemon (TORTOISE_MCP_URL, default http://localhost:8000/mcp)
    — never imports the engine. Idempotency preserved via dedup=True.
    """
    if not tortoise_available():
        return {"status": "skipped", "reason": "tortoise_unavailable"}

    # ⛔ DECLARED BEFORE the `try` so the failure handler below can report them
    # (#11153 review round 9): anything that already landed is STILL on the graph
    # when an exception escapes mid-loop, and a handler that cannot see the ids
    # produces an unreconcilable partial push — the same class `_write` narrows for
    # `ToolError`, one exception class over (a `ConnectionError`/`McpError`/
    # transport error between writes).
    point_ids: list[dict] = []
    failures: list[dict] = []

    try:
        from tortoise.mcp_client import call_tool

        def _write(name: str, payload: dict) -> dict:
            """One write, with a REFUSAL handed back as a payload.

            #11153: the surface now flags a refused call with `isError: true`, and
            `tortoise.mcp_client` runs fastmcp's client with
            `raise_on_error=True`, so a refusal arrives as a raised `ToolError`.
            Left uncaught it aborted this loop into `tortoise_push_failed`,
            DISCARDING the ids of the points that had already landed — a partial
            minutes push that cannot be reconciled, from a DESIGNED refusal. The
            payload shape keeps `_point_id`'s existing accounting, so the result
            stays `tortoise_push_partial` with the ids AND the refusal detail.
            """
            from fastmcp.exceptions import ToolError

            from tortoise.mcp_client import describe_failure

            try:
                return call_tool("tortoise_admin_tool", {
                    "name": name, "arguments": payload,
                })
            except ToolError as exc:
                # ⛔ `describe_failure`, not `str(exc)`: this dict travels to
                # `push_to_tortoise`'s result and `main()` PRINTS it on stdout, where
                # scripted callers log it — and fastmcp carries the server's own
                # JSON-RPC text, which may echo the credential it rejected (#10605,
                # the same rule `client/tortoise_client/cli.py` applies to this exact
                # refusal shape). Measured: the arm shipped unredacted while the CLI's
                # arm was redacted in the same change (review round 12).
                return {"error": describe_failure(exc)[:200]}

        def _write_point(kind: str, content: str) -> dict:
            return _write("create_entity", {
                "type": "point",
                "name": content,
                "props": {
                    "pointKind": kind,
                    "authoredBy": "minutes-bridge",
                    "dedup": True,
                },
            })

        meeting_point = _write_point(
            "event",
            f"Meeting: {frontmatter['title']} ({frontmatter['date']})")
        mid, merr = _point_id(meeting_point)
        point_ids.append({"type": "meeting", "id": mid})
        if merr:
            failures.append({"type": "meeting", "error": merr})

        for idx, decision in enumerate(frontmatter.get("decisions", [])):
            if not decision.get("text"):
                continue
            dp = _write_point("decision", decision["text"])
            did, derr = _point_id(dp)
            point_ids.append({"type": "decision", "index": idx, "id": did})
            if derr:
                failures.append({"type": "decision", "index": idx, "error": derr})

        for idx, commitment in enumerate(frontmatter.get("commitments", [])):
            if not commitment.get("text"):
                continue
            cp = _write_point("commitment", commitment["text"])
            cid, cerr = _point_id(cp)
            point_ids.append({"type": "commitment", "index": idx, "id": cid})
            if cerr:
                failures.append({"type": "commitment", "index": idx, "error": cerr})

        if failures:
            # The TERM says what actually landed. `tortoise_push_partial` means
            # "some rows are on the graph, reconcile the ids"; a push where NOTHING
            # landed (a server crash on every write — `_write` hands back any
            # `ToolError`, not only a refusal) is a different report, and reporting
            # it as `partial` would stop the `tortoise_push_failed` alarm firing for
            # a bridge that is simply broken (review round 5, measured).
            landed = any(p.get("id") for p in point_ids)
            return {"status": "error",
                    "reason": "tortoise_push_partial" if landed else "tortoise_push_failed",
                    "points": point_ids, "failed": failures}
        return {"status": "ok", "points": point_ids}

    except Exception:
        import traceback
        traceback.print_exc()
        # The TERM follows what actually landed, exactly as the `failures` arm above
        # does — an escape between writes must not report a push with landed rows as
        # a total failure, or the caller discards ids that are on the graph.
        landed_any = any(p.get("id") for p in point_ids)
        return {"status": "error",
                "reason": "tortoise_push_partial" if landed_any else "tortoise_push_failed",
                "points": point_ids, "failed": failures}


def _as_calendar_day(value) -> _date | None:
    """Calendar day of an ISO-8601-ish timestamp, or None when unparseable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


# ``cal-trigger.py::start_recording`` stores ``event.get("title", "Meeting")[:50]``,
# so a state's ``event_title`` is capped there — and when the calendar title is
# longer than the cap, the stored title is a hard-truncated PREFIX of it. That
# truncation is the only ACCEPTABLE nesting: it makes the stored title a strict
# prefix of a longer artifact title AND leaves it exactly at the cap, which is
# what `_title_relation` requires. Any other nesting is not the cap's doing and
# is UNDETERMINED (a series variant, "Weekly Standup" vs "Weekly Standup
# (Engineering)", produces the same prefix shape at a shorter stored length; a
# legitimately shortened artifact title produces the mirror one), so the stored
# title stays silent and the day arm decides.
_TITLE_WRITER_CAP = 50

# The title arm exists for ONE event recorded ACROSS MIDNIGHT: ``started_at`` is
# the recording start and the artifact's ``date`` is the meeting's date, so the
# state can only PREDATE the artifact, by one calendar day at most. It is bounded
# in that direction only: a state dated AFTER the artifact is a LATER occurrence
# of the same recurring title (today's call recorded while yesterday's
# still-unprocessed artifact is being re-run — it is only skipped once a note
# exists), never this meeting's recording. Same-day is the day arm's job. Left
# unbounded, either mirror grounds on the title alone and promotes another
# occurrence's calendar participants into this meeting's CRM at machine
# confidence — #8491's stated harm, on the arm this grounding fix itself adds.
# The bound is calendar-day granular, so it cannot tell an across-midnight
# recording from a DAILY recurrence one day earlier; that residual is stated in
# the contract docstring below rather than papered over.
_TITLE_ARM_MAX_DAY_GAP = 1


def _title_relation(want_title: str, have_title: str,
                    have_raw_len: int) -> str | None:
    """``"same"`` / ``"different"`` / ``None`` for two normalised titles.

    ``have_raw_len`` is the stored ``event_title`` LENGTH BEFORE normalisation,
    because the writer's cap counts raw characters: a title whose 50th character
    is whitespace strips to 49 and would otherwise look un-truncated.

    ``None`` is ABSENCE of evidence: a side is absent, or the two titles nest in
    a way the writer's cap does not explain — on either side (the stored title
    shorter than the artifact's, OR the artifact's shorter than the stored one),
    or the stored title is LONGER than the cap, which a capped writer cannot
    have produced. Those name neither this event nor a different one, so the day
    arm decides. ``"different"`` (two titles that do not nest) always
    disqualifies, whatever their length: it names another event.
    """
    if not want_title or not have_title:
        return None
    if want_title == have_title:
        return "same"
    short, long_ = sorted((want_title, have_title), key=len)
    if long_.startswith(short):
        # Agreement by TRUNCATION requires the stored side to sit EXACTLY at the
        # writer's cap (it never stores more) with the artifact's title
        # continuing past it. Anything else that nests cannot ground on its own —
        # including a store longer than the cap, which the cap cannot have
        # produced (a foreign/older writer), so it is not its truncation.
        if (short == have_title and have_raw_len == _TITLE_WRITER_CAP
                and len(long_) > len(short)):
            return "same"
        return None
    return "different"


def _title_arm_grounds(relation: str | None, want_day: _date | None,
                       have_day: _date | None) -> bool:
    """Whether the TITLE ALONE may ground the state for this meeting.

    Requires BOTH calendar days to be known: the bound is the whole point of the
    arm, and an unreadable ``started_at`` leaves the state's age unknowable —
    refuse rather than guess, exactly as the no-evidence case does.

    The gap must be non-negative and at most ``_TITLE_ARM_MAX_DAY_GAP``: the
    state PREDATES the artifact (the across-midnight recording), never the other
    way round, where the state belongs to a LATER occurrence than the artifact
    under process.
    """
    if relation != "same":
        return False
    if not want_day or not have_day:
        return False
    gap = (want_day - have_day).days
    return 0 <= gap <= _TITLE_ARM_MAX_DAY_GAP


def get_calendar_attendees(meeting_date: str = None,  # noqa: RUF013
                           meeting_title: str = None) -> list:  # noqa: RUF013
    """Calendar attendees for THE MEETING under process — never a neighbour's.

    ``~/.minutes/cal-trigger-state.json`` is a SINGLE-VALUED store: cal-trigger.py
    calls ``save_state()`` on every recording start, so the file describes the
    MOST RECENT event only and carries no ``meeting_id``. Reading it unscoped
    (what this function did before #8491) promoted *another* meeting's calendar
    participants into this meeting's CRM — ``process_meeting`` auto-creates one
    ``Person`` and one "First call" ``Opportunity`` per entry, so a re-run or a
    ``--watch`` backfill over an older file seeded the CRM with people who were
    never on that call, at machine confidence. That is the failure class of
    #8491 (attendees promoted into a structured identity surface ungrounded
    against evidence already in hand), on the read path its fix direction 3
    names.

    Grounding therefore comes from the artifact's OWN evidence, since the state
    has no id to match on: the same ``event_title`` (compared on the writer's
    50-character truncation, so a long calendar title can still match) recorded
    no more than one calendar day EARLIER — the across-midnight case the arm
    exists for, and never a LATER occurrence. The bound is calendar-day
    granular, so an earlier occurrence MORE than a day before refuses, while one
    exactly a day before cannot be told apart from an across-midnight recording
    of a daily-recurring title (``_title_arm_grounds``) — or the same local
    calendar day (state ``started_at`` vs the meeting ``date``).

    A state whose title names a DIFFERENT event is DISQUALIFYING evidence — it
    says the store describes another call — so the day arm cannot rescue it: a
    same-day neighbour is exactly the residue a ``--watch`` pass or a retry
    (``watchdog.sh`` re-enters on failure) meets, and it is the #8491 harm
    narrowed, not removed. "Different" means two titles that do not nest, at any
    length. The day arm therefore decides every case where the title cannot
    SPEAK: no ``event_title`` at all, two titles that nest without the
    writer's 50-character cap explaining it — the stored title shorter than the
    artifact's (a series variant), or the artifact's shorter than the stored one
    (a cut-short artifact title) (``_title_relation``) — or two EQUAL titles
    whose state is not dated in the one calendar day BEFORE the meeting, which
    is a later occurrence, or an earlier one more than a day before, rather than
    this recording (``_title_arm_grounds``). Neither arm matches — or no evidence
    was supplied — and this returns ``[]``: refuse rather than guess, so an
    ungrounded attendee is never written as a contact.
    """
    if not os.path.exists(CAL_STATE_FILE):
        return []
    try:
        with open(CAL_STATE_FILE) as f:
            state = json.load(f)
    except (json.JSONDecodeError, IOError):  # noqa: UP024
        return []
    if not isinstance(state, dict):
        return []

    want_title = str(meeting_title).strip().casefold() if meeting_title else ""
    raw_have_title = str(state.get("event_title") or "")
    have_title = raw_have_title.strip().casefold()

    # A CLEARED state is absence, not a mismatch: ``cal-trigger.py::stop_recording``
    # writes ``{recording_pid: None, current_event_uid: None, started_at: None}``
    # on every normal stop and ``watchdog.sh`` reads the file seconds later, so
    # warning here would fire on every ordinary meeting and cost the warning
    # below its signal. Still refuses — it just does so silently.
    if not state.get("started_at") and not have_title:
        return []

    want_day = _as_calendar_day(meeting_date)
    have_day = _as_calendar_day(state.get("started_at"))

    relation = _title_relation(want_title, have_title, len(raw_have_title))
    same_day = bool(want_day and have_day and want_day == have_day)
    grounded = _title_arm_grounds(relation, want_day, have_day) or bool(
        same_day and relation != "different")
    if not grounded:
        print(
            "⚠️  cal-trigger state does not describe this meeting "
            f"(state started_at={state.get('started_at')!r}, "
            f"event_title={state.get('event_title')!r}; meeting "
            f"date={meeting_date!r}, title={meeting_title!r}) — "
            "skipping calendar attendees rather than attributing them to "
            "this call (#8491)",
            file=sys.stderr,
        )
        return []
    return state.get("attendees", [])


# --- Core Pipeline ---

def process_meeting(md_path: str) -> dict:
    """Process a Minutes meeting markdown file end-to-end."""
    path = Path(md_path)
    if not path.exists():
        return {"status": "error", "reason": "file_not_found"}

    text = path.read_text()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {"status": "error", "reason": "invalid_yaml", "detail": "No YAML frontmatter"}

    try:
        frontmatter = yaml.safe_load(parts[1])
    except yaml.YAMLError as e:
        return {"status": "error", "reason": "invalid_yaml", "detail": str(e)}

    if not isinstance(frontmatter, dict):
        return {"status": "error", "reason": "invalid_yaml", "detail": "Frontmatter is not a dict"}

    meeting_id = frontmatter.get("id", path.stem)
    content_hash = frontmatter.get("content_hash", hashlib.sha256(text.encode()).hexdigest()[:16])

    # Apply resolved speakers from review queue
    resolved = load_resolved_speakers()
    resolved_map = {}
    for item in resolved:
        key = f"{item.get('meeting_id', '')}:{item.get('speaker_name', '')}"
        resolved_map[key] = item

    # Idempotency check
    existing = find_note_by_external_id(content_hash)
    if existing and "error" not in existing:
        return {"status": "skipped", "reason": "already_processed", "note_id": existing.get("id")}

    # Auto-create contacts from calendar attendees AND create opportunities.
    # Grounded on THIS meeting's own evidence — the cal-trigger state is
    # single-valued (most recent recording), so an unqualified read would seed
    # the CRM from a different call (#8491).
    cal_attendees = get_calendar_attendees(
        frontmatter.get("date"), frontmatter.get("title"))
    # PyYAML parses an UNQUOTED ISO `date:` into a ``datetime``/``date``, which is
    # not subscriptable — ``_as_calendar_day`` is the one place that shape is
    # handled, so the opportunity label reuses it instead of slicing. An
    # unparseable label still falls back to the old string prefix.
    _raw_date = frontmatter.get("date")
    _meeting_day = _as_calendar_day(_raw_date)
    day_label = (_meeting_day.isoformat() if _meeting_day
                 else str(_raw_date or "")[:10])
    for att in cal_attendees:
        email = att.get("email", "")
        name = att.get("name", "")
        if email:
            existing_contact = find_person_by_email(email)
            if not existing_contact or "error" in existing_contact:
                create_person(name, email)
                # Auto-create opportunity at "Contacted" stage for new contacts
                new_person = find_person_by_email(email)
                if new_person and "error" not in new_person:
                    create_opportunity(
                        new_person["id"],
                        f"{name} — First call {day_label}")
                log(f"Auto-created contact: {name} <{email}>") if 'log' in dir() else None  # noqa: F821

    # Match speakers to contacts
    person_ids = []
    for speaker in frontmatter.get("speakers", []):
        name = speaker.get("name", "")
        email = speaker.get("email", "")

        # Check if this speaker was resolved in review queue
        resolved_key = f"{meeting_id}:{name}"
        if resolved_key in resolved_map:
            resolved_item = resolved_map[resolved_key]
            if resolved_item.get("email"):
                email = resolved_item["email"]
            if resolved_item.get("resolved_name"):
                name = resolved_item["resolved_name"]

        contact = None
        if email:
            contact = find_person_by_email(email)
        elif name:
            contact = None  # only match by email, not bare name

        if not contact or "error" in contact:
            queue_unmatched_speaker(meeting_id, speaker)
            continue

        if "error" not in contact and contact.get("id"):
            person_ids.append(contact["id"])

    # Create note (attached to first matched contact)
    if not person_ids:
        return {
            "status": "partial",
            "reason": "no_contacts_matched",
            "queued_speakers": len(frontmatter.get("speakers", [])),
        }

    title = frontmatter.get("title", path.stem)
    
    # Extract transcript from markdown (parts[2] is text after YAML frontmatter)
    transcript_text = parts[2].strip() if len(parts) > 2 else ""
    # Include transcript summary (first 50 lines) in CRM note
    transcript_lines = transcript_text.split("\n")[:50]
    transcript_excerpt = "\n".join(transcript_lines)
    if len(transcript_text.split("\n")) > 50:
        transcript_excerpt += f"\n\n... ({len(transcript_text.split(chr(10)))} lines total — full transcript in ~/meetings/)"
    
    body_parts = [
        f"📅 {frontmatter.get('date', 'unknown')} | ⏱ {frontmatter.get('duration_sec', 0)}s",
        "",
        "## Transcript",
        transcript_excerpt,
        "",
        "## Decisions",
        *[f"- {d.get('text', '')}" for d in frontmatter.get("decisions", []) if d.get("text")],
        "",
        "## Commitments",
        *[f"- {c.get('text', '')} ({c.get('person', '?')}, due: {c.get('deadline', '?')})"
          for c in frontmatter.get("commitments", []) if c.get("text")],
    ]
    body = "\n".join(body_parts)

    note = create_note(person_ids[0], title, body, content_hash)

    # Handle 409 conflict (concurrent processing race)
    if "error" in note and note.get("error") == "conflict":
        existing = find_note_by_external_id(content_hash)
        if existing and "error" not in existing:
            return {"status": "skipped", "reason": "already_processed", "note_id": existing.get("id")}

    # Only push to Tortoise if note creation succeeded
    tortoise_result = {"status": "skipped", "reason": "note_creation_failed"}
    if "error" not in note:
        tortoise_result = push_to_tortoise(frontmatter)

    return {
        "status": "ok" if "error" not in note else "partial",
        "person_ids": person_ids,
        "note_id": note.get("id") if "error" not in note else None,
        "note_error": note.get("error") if "error" in note else None,
        "tortoise": tortoise_result,
    }


# --- CLI ---

def main():
    parser = argparse.ArgumentParser(description="Minutes → Twenty CRM + Tortoise bridge")
    parser.add_argument("meeting", nargs="?", help="Path to meeting markdown file")
    parser.add_argument("--watch", help="Watch directory for new meetings")
    args = parser.parse_args()

    validate_config()

    if args.watch:
        print(f"👀 Watching {args.watch} for new meetings...")
        watch_dir = Path(args.watch)
        processed = set()
        while True:
            for md_file in watch_dir.glob("*.md"):
                if md_file.name not in processed:
                    result = process_meeting(str(md_file))
                    print(f"  {md_file.name}: {result['status']}")
                    processed.add(md_file.name)
            time.sleep(5)
    elif args.meeting:
        result = process_meeting(args.meeting)
        print(json.dumps(result, indent=2))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
