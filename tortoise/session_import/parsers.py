"""#1727 Slice 2 (Task 15) — per-harness session-store parsers (T2 backfill).

Each parser reads a harness's session file and returns the canonical
conversation shape POSTed to ``/v1/sessions``:

    [{"role": "user" | "assistant", "content": "<text>"}, ...]

Parsers are PURE functions over the file — no network, no writes — so a
re-parse of the same file is byte-identical (idempotency is a property of
the parser; the CLI's content-hash idempotency key + 2xx-only local receipt
are the idempotency/durability layer on top).

Supported stores:
  - ``codex``: Codex CLI session JSONL (``~/.codex/sessions/*.jsonl``).
    Records are ``{"type": "response_item", "payload": {"type": "message",
    "role": ..., "content": [{"type": "input_text"/"output_text", "text":
    ...}]}}``; legacy shapes (``user_message`` / ``assistant_message`` with a
    string ``content``) are tolerated. Tool calls / results are skipped.
  - ``pi``: Pi session JSONL (v2/v3 tree). Records are ``{"type":
    "message", "message": {"role": ..., "content": [...]}}``; every
    non-message entry (session header, ``model_change``,
    ``thinking_level_change``, compaction, …) is skipped. #3667: this is a
    DEDICATED shape branch, not the codex parser the plan aliased it to —
    the alias matched codex's ``payload`` shape and returned 0 turns for
    every real Pi session.
  - ``claude-desktop``: Claude project JSONL (``~/.claude/projects/*/
    *.jsonl`` — the same store Claude Desktop and Claude Code share).
    Records are ``{"message": {"role": ..., "content": <str | parts>}}`` —
    the same shape session-end.sh converts, ported to a shared parser.
  - ``cursor``: Cursor agent transcript JSONL
    (``~/.cursor/projects/<mangled-workspace>/agent-transcripts/<id>/<id>.jsonl``
    or the legacy ``agent-transcripts/<id>.jsonl``), plus Grok Build CLI
    ``updates.jsonl`` (ACP ``session/update`` stream) and ``chat_history.jsonl``
    (``ConversationItem`` records), which share this harness seam.  Cursor
    records are
    ``{"role": ..., "message": {"content": [{"type": "text", "text": …}]}}``
    — the shape Cursor's ``Tgd``/``ECf`` emit (verified against the installed
    bundle, Cursor 3.20.21).  The optional ``metadata`` header and the
    ``turn_ended`` markers carry no ``role`` and are skipped.
  - ``openclaw``: the Tortoise OpenClaw plugin's capture spool
    (``$OPENCLAW_STATE_DIR/tortoise/turns/<session>.jsonl``, default
    ``~/.openclaw/tortoise/turns/``) — ONE FILE PER SESSION, because
    ``sessions import`` files one session per file (it hashes the file for its
    idempotency key).  Records are
    ``{"session_key": …, "session_id": …, "agent_id": …, "ts": ISO-8601,
    "role": "user"|"assistant", "text": …}`` — one record per turn, written
    by ``tortoise/openclaw-plugin/index.mjs`` from OpenClaw's ``llm_output``
    hook (``event.prompt`` + ``event.assistantTexts``).  A DEDICATED branch:
    OpenClaw keeps no stable per-session JSONL file of its own (its runtime
    transcript is SQLite under
    ``~/.openclaw/agents/<agentId>/agent/openclaw-agent.sqlite``), so there is
    nothing for the codex/claude walkers to read (#2120).
  - ``antigravity``: Google Antigravity's per-conversation transcript
    (``<app_data_dir>/brain/<conversationId>/.system_generated/logs/
    transcript.jsonl``, the path its hook payload hands us as
    ``transcriptPath``). Live transcripts use ``type`` records
    (``USER_INPUT`` / ``PLANNER_RESPONSE``), mapped in
    ``_antigravity_role_content`` (#16011 / #16012); the union of the sibling
    harness shapes is kept as a fallback. An unrecognised schema yields 0 turns
    and a recorded parse failure, never a wrong transcript.
  - ``hermes``: Hermes (NousResearch/hermes-agent) ``$HERMES_HOME/state.db``
    — SQLite ``sessions`` + ``messages`` tables, MANY sessions per file (the
    only many-per-file store here).  ``<state.db>`` selects the most recent
    session; ``<state.db>::<session-id>`` selects one explicitly.  Read from a
    private temp SNAPSHOT ``mode=ro`` — the source directory is never written
    (#2121).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from tortoise.quota import MAX_SESSION_TURNS

_logger = logging.getLogger("tortoise.session_import")

# Roles we keep. Anything else (system, tool, function, model-rollout,
# …) is context noise for the capture surface — skipped, never coerced.
_KEEP_ROLES = {"user", "assistant"}

# Hosted POST /v1/sessions turn cap. This is the bound the HANDLER
# enforces — ``hosted_api._capture_session_impl`` raises HTTP 400 when
# ``len(conversation) > MAX_SESSION_TURNS`` (``tortoise/quota.py``). It is
# NOT ``SessionRequest.conversation``'s ``max_length=1000``: that is only the
# Pydantic boundary, so a payload the model accepts (500 < n <= 1000) still
# 400s at the handler and the backfill writes NO receipt. The live Pi capture
# extension caps at the same bound (``MAX_TURNS`` in
# ``tortoise/pi-hooks/tortoise-capture.ts``), pinned to this constant by
# ``tests/test_pi_capture_hooks.py`` so the two legs cannot drift. Measured on
# the real local Pi corpus (2026-09, 374 files with >=1 turn): 45 files
# (12.0%) exceed 500 turns; 21 (5.6%) exceed 1000 (max 2555).
MAX_TURNS = MAX_SESSION_TURNS


def window_turns(turns: list[dict]) -> tuple[list[dict], int]:
    """Cap a parsed conversation at the hosted turn cap (``MAX_SESSION_TURNS``).

    Keeps the **LAST** ``MAX_TURNS`` turns — recent context is what memory
    wants — and returns ``(windowed, dropped)`` so the caller can report the
    truncation instead of losing turns silently.
    """
    if len(turns) <= MAX_TURNS:
        return turns, 0
    return turns[-MAX_TURNS:], len(turns) - MAX_TURNS


def _text_from_parts(parts) -> str:
    """Flatten an LLM content array (codex input_text/output_text, Claude
    text blocks) into one string. Non-text parts are skipped.

    The STRING branch trims: every caller treats the result as an utterance
    and skips it on falsiness (``if not text``), so an untrimmed
    whitespace-only string was a phantom turn — while the list branch above
    already trimmed each part (#2121 caught it through the Hermes store, but
    it reached the legacy string-shaped codex records too).
    """
    if isinstance(parts, str):
        return parts.strip()
    if not isinstance(parts, list):
        return ""
    out = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = (part.get("text") or part.get("input_text")
                or part.get("output_text"))
        if text:
            out.append(str(text).strip())
    return " ".join(t for t in out if t).strip()


def _walk_codex_records(path: Path, *, role_key: str, pi_capture: bool = False) -> list[dict]:
    """Shared JSONL walk for the JSONL session stores.

    ``role_key`` selects where the message role lives (codex: the payload's
    ``type == "message"`` record; claude-desktop: the ``message`` sub-object
    of a user/assistant-typed record; pi: the ``message`` sub-object of a
    ``type == "message"`` record).
    Tolerant of malformed lines (skipped, logged at debug) — a single broken
    line must not fail the whole backfill.
    """
    turns: list[dict] = []
    try:
        raw = path.read_text(encoding="utf-8")
        lines = raw.split("\n") if role_key == "pi" else raw.splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"cannot read session file {path}: {e}") from e
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            _logger.debug("skip unparsable line %d in %s", lineno, path)
            continue
        role, content = _role_content(rec, role_key)
        if role not in _KEEP_ROLES:
            continue
        if pi_capture:
            from tortoise.consent_token import _JS_TRIM_WHITESPACE

            # Match Pi's flattenContent and JS trim before clipping. Trimming
            # each part changes the length marker on long multipart turns.
            if isinstance(content, list):
                content = "\n".join(part["text"] for part in content
                                    if isinstance(part, dict) and isinstance(part.get("text"), str))
            text = content.strip(_JS_TRIM_WHITESPACE) if isinstance(content, str) else ""
        else:
            text = _text_from_parts(content)
        if not text:
            continue
        turns.append({"role": role, "content": text})
    return turns


def _role_content(rec: dict, role_key: str) -> tuple[str | None, object]:
    """Extract (role, content) from one record.

    codex (role_key="payload"): ``{"type": "response_item", "payload":
    {"type": "message", "role": ..., "content": ...}}``; legacy
    ``{"type": "user_message", "content": ...}`` / ``{"type":
    "assistant_message", ...}`` carry the role in the record type.

    claude-desktop (role_key="message"): ``{"message": {"role": ...,
    "content": ...}}``.
    """
    if role_key == "message":
        # Claude store: the record-level `type` is authoritative when
        # present — only user/assistant records become turns (summary,
        # system, tool-result records are noise). Type ABSENT ⇒ trust the
        # message role (tolerant of minimal hand-written fixtures).
        rtype = rec.get("type") or ""
        if rtype and rtype not in ("user", "assistant"):
            return None, None
        msg = rec.get("message") or {}
        return msg.get("role"), msg.get("content")
    if role_key == "pi":
        # Pi session store (#3667): the message role lives in the `message`
        # sub-object and the record type is the literal "message".
        if (rec.get("type") or "") != "message":
            return None, None
        msg = rec.get("message") or {}
        return msg.get("role"), msg.get("content")
    if role_key == "cursor":
        # Cursor agent transcript (#3819): the ROLE is at the record level and
        # the content parts live under `message`.  The write path emits
        # exactly ``{"role": …, "message": {"content": [...]}}`` (bundle:
        # ``Tgd``), plus a `metadata` header and `turn_ended` markers that
        # carry no role.  Unlike the claude/pi branches the record has no
        # ``type`` to key on, so the role itself is the discriminator.
        role = rec.get("role")
        if not isinstance(role, str) or role not in _KEEP_ROLES:
            return None, None
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return None, None
        return role, msg.get("content")
    # codex path
    rtype = rec.get("type") or ""
    if rtype == "response_item":
        payload = rec.get("payload") or {}
        if payload.get("type") != "message":
            return None, None
        return payload.get("role"), payload.get("content")
    if rtype in ("user_message", "assistant_message"):
        role = rtype.split("_")[0]
        payload = rec.get("payload")
        content = rec.get("content")
        if isinstance(payload, dict) and "content" in payload:
            content = payload["content"]
        return role, content
    return None, None


def parse_codex(path: str | Path) -> list[dict]:
    """Parse a Codex CLI session JSONL into conversation turns."""
    return _walk_codex_records(Path(path), role_key="payload")


def parse_pi(path: str | Path) -> list[dict]:
    """Parse a Pi session JSONL (v2/v3 tree) into conversation turns.

    #3667: Pi's shape is ``{"type": "message", "message": {"role": ...,
    "content": [...]}}`` — a DEDICATED branch, not the codex parser this used
    to be aliased to (the codex parse matched the ``payload`` shape instead
    and silently returned 0 turns for every real Pi session)."""
    return _walk_codex_records(Path(path), role_key="pi")


def parse_claude_desktop(path: str | Path) -> list[dict]:
    """Parse a Claude (Desktop/Code) project JSONL into conversation turns."""
    return _walk_codex_records(Path(path), role_key="message")


_GROK_HUMAN_REASONS = frozenset(
    {"human", "interjection", "parent_human_message", "agent_message"}
)
_GROK_CONTEXT_WRAPPER_RE = re.compile(
    r"^\s*<(?:fork|resume)-context>[\s\S]*?</(?:fork|resume)-context>"
)


def _strip_grok_context_wrappers(text: str) -> str:
    """Strip leading ``<fork-context>`` / ``<resume-context>`` wrappers.

    Only wrappers at the start of the prompt are runtime-injected; a literal
    tag pair inside the user's own text is preserved.
    """
    while True:
        stripped = _GROK_CONTEXT_WRAPPER_RE.sub("", text, count=1)
        if stripped == text:
            return stripped
        text = stripped


_GROK_SYSTEM_TAGS = (
    "user_info",
    "project_layout",
    "git_status",
    "fork-context",
    "resume-context",
    "system-reminder",
    "agent-memory",
    "system_reminder",
    "background_context",
    "command-name",
    "command-message",
    "command-args",
    "rules",
)
_GROK_AUTO_CONTINUE_PROMPT = (
    "Continue the conversation from where it left off without asking the user any "
    "further questions. Resume directly - do not acknowledge the summary, do not "
    "recap what was happening, do not preface with \"I'll continue\" or similar.\n"
    "Pick up the last task as if the break never happened."
)


def _strip_grok_system_tags(text: str) -> str:
    """Remove runtime-injected metadata blocks from a Grok user message."""
    for tag in _GROK_SYSTEM_TAGS:
        open_tag = f"<{tag}>"
        close_tag = f"</{tag}>"
        while True:
            start = text.find(open_tag)
            if start == -1:
                break
            end = text.find(close_tag, start)
            if end == -1:
                break
            text = text[:start] + text[end + len(close_tag) :]
    return text.strip()


_GROK_QUERY_PREFIXES = (
    "The user sent a message while you were working:",
    "The user interrupted the previous turn:",
)


def _strip_grok_envelope_prefixes(text: str) -> str:
    """Remove leading runtime note / ``<image_files>`` blocks from a prompt."""
    while True:
        text = text.lstrip()
        for prefix in _GROK_QUERY_PREFIXES:
            # A note-only prompt loses its trailing newline to strip(), so
            # match the bare sentence too.
            if text == prefix:
                return ""
            if text.startswith(prefix + "\n"):
                text = text[len(prefix) + 1 :]
                break
        else:
            match = re.match(r"<image_files>[\s\S]*?</image_files>", text)
            if match is None:
                return text
            text = text[match.end() :]


_GROK_QUERY_TRAILERS = (
    "<skill_information>",
    "<attached_files>",
    "<focused_files>",
    "<open_files>",
    "If the user is asking for a response,",
)


def _grok_user_query_body(text: str) -> str | None:
    """Return the body of a leading ``<user_query>`` block."""
    open_tag = "<user_query>"
    close_tag = "</user_query>"
    start = text.find(open_tag)
    if start == -1:
        return None
    body_start = start + len(open_tag)
    first_close = text.find(close_tag, body_start)
    if first_close == -1:
        return None
    fallback = first_close
    search = first_close
    while search != -1:
        suffix = text[search + len(close_tag) :].lstrip()
        if not suffix or any(suffix.startswith(t) for t in _GROK_QUERY_TRAILERS):
            return text[body_start:search].strip()
        search = text.find(close_tag, search + len(close_tag))
        if search != -1:
            fallback = search
    # No close followed only by a known trailing block: use the last close
    # (nesting) so a literal inner pair does not truncate the query.
    return text[body_start:fallback].strip()


def _strip_leading_system_reminders(text: str) -> str:
    """Drop leading runtime ``<system-reminder>`` blocks from a prompt."""
    text = text.lstrip()
    while True:
        match = re.match(r"<system-reminder>[\s\S]*?</system-reminder>", text)
        if match is None:
            return text
        text = text[match.end() :].lstrip()


def _extract_grok_user_query(text: str) -> str:
    """Recover the typed query from Grok's model-facing user prompt envelope.

    Peel leading runtime wrappers, reminders and note / ``<image_files>``
    blocks (anchored at the prompt start only), then unwrap a leading
    ``<user_query>`` envelope after stripping system tags. Literal tags in
    unwrapped user text are preserved; a tag-only prompt is synthetic.
    """
    cleaned = text
    while True:
        before = cleaned
        cleaned = _strip_grok_context_wrappers(cleaned)
        cleaned = _strip_leading_system_reminders(cleaned)
        cleaned = _strip_grok_envelope_prefixes(cleaned)
        if cleaned == before:
            break
    stripped = _strip_grok_system_tags(cleaned)
    if stripped.startswith("<user_query>"):
        body = _grok_user_query_body(stripped)
        if body is not None:
            return body
    if not stripped:
        return ""
    return cleaned.strip()


def _clean_grok_user_text(text: str) -> str:
    """Normalize a Grok user item and drop synthetic session-internal turns."""
    text = _extract_grok_user_query(text)
    if (
        not text
        or text == "__auto_continue__"
        or text == _GROK_AUTO_CONTINUE_PROMPT
        or text.startswith("I executed a terminal command: `")
    ):
        return ""
    return text


def _grok_rewind_turns(
    turns: list[dict], turn_indices: list[int | None], target_prompt_index: int
) -> tuple[list[dict], list[int | None]]:
    """Keep turns belonging to prompt indices strictly before the rewind target."""
    kept_turns: list[dict] = []
    kept_indices: list[int | None] = []
    for turn, idx in zip(turns, turn_indices, strict=True):
        if idx is not None and idx >= target_prompt_index:
            break
        kept_turns.append(turn)
        kept_indices.append(idx)
    return kept_turns, kept_indices


def _parse_cursor_and_grok_build(path: Path) -> list[dict]:
    """Parse Cursor desktop agent transcripts and Grok Build CLI JSONL logs.

    Supports all three formats sharing the ``cursor`` harness seam:
    1. Cursor desktop agent transcripts (``{"role": ..., "message": {"content": [...]}}``);
    2. Grok Build CLI ``chat_history.jsonl`` (``ConversationItem`` records with
       allow-listed human ``synthetic_reason`` values);
    3. Grok Build CLI ``updates.jsonl`` (ACP ``session/update`` stream with
       ``user_message_chunk`` / ``agent_message_chunk`` delta concatenation and
       ``rewind_marker`` truncation).
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"cannot read session file {path}: {e}") from e

    turns: list[dict] = []
    turn_indices: list[int | None] = []
    open_role: str | None = None
    open_chunks: list[str] = []
    open_display_text: str | None = None
    open_prompt_index: int | None = None
    open_prompt_marked = False
    open_is_interjection = False
    last_prompt_index: int | None = None
    seen_marker = False
    legacy_index = 0

    def flush() -> None:
        nonlocal open_role, open_chunks, open_display_text
        nonlocal open_prompt_index, open_prompt_marked
        nonlocal open_is_interjection, last_prompt_index
        if open_role is not None:
            text = (
                open_display_text
                if open_display_text is not None
                else "".join(open_chunks)
            )
            if open_role == "user":
                # Runtime wrappers and reminders can appear in either order;
                # strip to a fixed point so a later wrapper is not leaked.
                while True:
                    before = text
                    text = _strip_grok_context_wrappers(text)
                    text = _strip_leading_system_reminders(text)
                    if text == before:
                        break
            text = text.strip()
            if (
                open_role == "user"
                and text
                and not _strip_grok_system_tags(text)
            ):
                # A turn consisting only of runtime metadata tag blocks
                # (session prefix, system reminder) is synthetic, even when
                # the blocks were split across streaming chunks.
                text = ""
            if text:
                turns.append({"role": open_role, "content": text})
                turn_indices.append(open_prompt_index)
            if open_role == "user":
                last_prompt_index = open_prompt_index
            open_role = None
            open_chunks = []
            open_display_text = None
            open_prompt_index = None
            open_prompt_marked = False
            open_is_interjection = False

    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            _logger.debug("skip unparsable line %d in %s", lineno, path)
            continue
        if not isinstance(rec, dict):
            continue

        # ── Grok Build CLI updates.jsonl (ACP / xAI envelope or bare update) ──
        is_xai = False
        update = None
        params = rec.get("params")
        if isinstance(params, dict) and isinstance(params.get("update"), dict):
            update = params["update"]
            is_xai = rec.get("method") == "_x.ai/session/update"
        elif isinstance(rec.get("update"), dict):
            update = rec["update"]

        if update is not None and isinstance(update.get("sessionUpdate"), str):
            tag = update["sessionUpdate"]
            if tag == "rewind_marker":
                flush()
                idx = update.get("target_prompt_index")
                if idx is None:
                    idx = update.get("targetPromptIndex")
                if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0:
                    turns, turn_indices = _grok_rewind_turns(turns, turn_indices, idx)
                    if not seen_marker:
                        legacy_index = idx
                continue
            if is_xai:
                continue
            if tag == "user_message_chunk":
                if open_role == "assistant":
                    flush()
                content = update.get("content")
                c_meta = content.get("_meta") if isinstance(content, dict) else None
                u_meta = update.get("_meta")
                if isinstance(u_meta, dict):
                    p_idx = u_meta.get("promptIndex")
                    if p_idx is None:
                        p_idx = u_meta.get("prompt_index")
                else:
                    p_idx = None
                if not (isinstance(p_idx, int) and not isinstance(p_idx, bool)):
                    p_idx = None
                if p_idx is not None:
                    seen_marker = True
                is_text = (
                    isinstance(content, dict)
                    and content.get("type") == "text"
                    and isinstance(content.get("text"), str)
                )
                host_turn = isinstance(u_meta, dict) and (
                    u_meta.get("hostTurn") is True
                    or u_meta.get("host_turn") is True
                )
                # Grok keeps the typed text in content._meta.displayText when
                # the wire text is an expanded prompt or a model-facing envelope.
                display_text = (
                    c_meta.get("displayText") if isinstance(c_meta, dict) else None
                )
                if isinstance(display_text, str):
                    display_text = display_text.strip() or None
                else:
                    display_text = None
                if isinstance(u_meta, dict) and u_meta.get("interjection") is True:
                    if not is_text:
                        continue
                    # A mid-turn interjection is its own user item.
                    flush()
                    open_role = "user"
                    open_chunks = []
                    open_display_text = display_text
                    if display_text is None:
                        open_chunks = [_extract_grok_user_query(content["text"])]
                    open_prompt_index = last_prompt_index
                    open_prompt_marked = False
                    open_is_interjection = True
                    continue
                hidden = (
                    isinstance(u_meta, dict)
                    and u_meta.get("hideFromScrollback") is True
                )
                user_text = display_text
                if user_text is None and is_text:
                    user_text = content["text"]
                bash_command = isinstance(c_meta, dict) and bool(
                    c_meta.get("bash_command")
                )
                whole_prompt_skip = bash_command or host_turn or hidden or not is_text
                skipped = whole_prompt_skip or not user_text
                if not is_text or skipped:
                    # Skipped prompts still consume a prompt_index: advance it so
                    # a reply after them is attributed to their index, not the
                    # previous prompt's.
                    if p_idx is not None:
                        if open_role == "user" and open_prompt_index != p_idx:
                            flush()
                        if open_role != "user":
                            last_prompt_index = p_idx
                    elif not seen_marker and whole_prompt_skip:
                        # Legacy streams carry no promptIndex; a whole-prompt
                        # skip (attachment, bash command, host turn, hidden)
                        # still occupies the next synthetic index. An empty
                        # text chunk is not a prompt of its own.
                        if open_role == "user":
                            flush()
                        if open_role != "user":
                            last_prompt_index = legacy_index
                        legacy_index += 1
                    continue
                if open_role == "user" and (
                    open_is_interjection
                    or (p_idx is not None) != open_prompt_marked
                    or (
                        p_idx is not None
                        and open_prompt_marked
                        and p_idx != open_prompt_index
                    )
                ):
                    flush()
                if open_role != "user":
                    open_role = "user"
                    open_chunks = []
                    open_display_text = None
                    open_prompt_marked = p_idx is not None
                    open_is_interjection = False
                    if p_idx is None and not seen_marker:
                        open_prompt_index = legacy_index
                        legacy_index += 1
                    else:
                        open_prompt_index = p_idx
                if display_text is not None:
                    # displayText is the typed prompt for the whole prompt,
                    # not a per-delta text; keep it once across chunks.
                    if open_display_text is None:
                        open_display_text = display_text
                else:
                    open_chunks.append(user_text)
                continue
            if tag == "agent_message_chunk":
                if open_role == "user":
                    flush()
                u_meta = update.get("_meta")
                if isinstance(u_meta, dict) and (
                    u_meta.get("hostTurn") is True
                    or u_meta.get("host_turn") is True
                ):
                    flush()
                    continue
                content = update.get("content")
                if (
                    isinstance(content, dict)
                    and content.get("type") == "text"
                    and isinstance(content.get("text"), str)
                ):
                    if open_role != "assistant":
                        open_role = "assistant"
                        open_chunks = []
                        open_prompt_index = last_prompt_index
                    open_chunks.append(content["text"])
                continue
            if tag == "agent_thought_chunk":
                continue
            flush()
            continue

        # ── Grok Build CLI chat_history.jsonl (ConversationItem) ──────────────
        rtype = rec.get("type")
        if isinstance(rtype, str):
            flush()
            if rtype == "user":
                reason = rec.get("synthetic_reason")
                if reason is None or (isinstance(reason, str) and reason in _GROK_HUMAN_REASONS):
                    # chat_history stores the model-facing prompt (wrapped query,
                    # skill blocks, reminders, session prefix); keep the typed
                    # query only and drop synthetic session-internal turns.
                    text = _clean_grok_user_text(
                        _text_from_parts(rec.get("content"))
                    )
                    if text:
                        turns.append({"role": "user", "content": text})
                        turn_indices.append(None)
            elif rtype == "assistant":
                text = _text_from_parts(rec.get("content"))
                if text:
                    turns.append({"role": "assistant", "content": text})
                    turn_indices.append(None)
            continue

        # ── Grok Build CLI legacy chat_history.jsonl (ChatRequestMessage) ────
        if "message" not in rec and "role" in rec and "content" in rec:
            flush()
            role = rec.get("role")
            if role in _KEEP_ROLES:
                text = _text_from_parts(rec.get("content"))
                if role == "user":
                    text = _clean_grok_user_text(text)
                if text:
                    turns.append({"role": role, "content": text})
                    turn_indices.append(None)
            continue

        # ── Cursor desktop agent transcript ───────────────────────────────────
        flush()
        role, content = _role_content(rec, "cursor")
        if role not in _KEEP_ROLES:
            continue
        text = _text_from_parts(content)
        if not text:
            continue
        turns.append({"role": role, "content": text})
        turn_indices.append(None)

    flush()
    return turns


def parse_cursor(path: str | Path) -> list[dict]:
    """Parse a Cursor desktop or Grok Build CLI transcript JSONL into turns.

    #3819: Cursor's agent transcripts use ``{"role": …, "message": {"content":
    [parts]}}`` (with ``metadata`` and ``turn_ended`` markers interleaved).
    Grok Build CLI shares the ``cursor`` hook seam and persists either
    ``updates.jsonl`` (ACP ``session/update`` stream) or ``chat_history.jsonl``
    (``ConversationItem`` records)."""
    return _parse_cursor_and_grok_build(Path(path))


# Hermes `state.db` selector separator: ``<state.db>::<session-id>``.
#
# Hermes is the FIRST harness whose store holds MANY sessions in ONE file — a
# SQLite ``$HERMES_HOME/state.db`` with ``sessions`` + ``messages`` tables
# (verified against hermes-agent @ main, 2026-10-11: `hermes_state.py`
# ``DEFAULT_DB_PATH = get_hermes_home() / "state.db"``; the DDL lives in
# `hermes_state_common.py`). Every other parser here reads a transcript that
# already IS one session (codex/pi/claude/cursor: one file per session), so
# the shared ``parse_transcript(path, harness)`` signature has no session
# argument to carry. The selector keeps that signature intact for the common
# case (``state.db`` alone → the most recent session) and gives the escape
# hatch for a specific one without inventing a new CLI flag or changing the
# parser dispatch contract.
_HERMES_SELECTOR = "::"


def _hermes_split_selector(path: str | Path) -> tuple[Path, str | None]:
    """Split ``<state.db>::<session-id>`` into (db path, session id or None).

    A ``::`` that is part of a path that EXISTS on disk is never a selector:
    the split is only applied when the whole argument does not resolve, so a
    store living under a directory whose name legitimately contains ``::``
    (``/tmp/a::b/state.db``) is read literally rather than misread as
    ``/tmp/a`` + session ``b/state.db`` (#2121 review).
    """
    raw = str(path)
    literal = Path(raw)
    if literal.exists():
        return literal, None
    db, sep, session_id = raw.rpartition(_HERMES_SELECTOR)
    if not sep or not db:
        return literal, None
    return Path(db), (session_id.strip() or None)


def _hermes_rows(conn, sql: str, params: tuple = ()):
    """Run one read against the store, converting every sqlite failure into
    an honest ``ValueError`` (the CLI surfaces it as a parse failure and
    writes a breadcrumb — never a silent 0-turn import)."""
    import sqlite3
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.DatabaseError as e:
        raise ValueError(f"cannot read Hermes session store: {e}") from e


# Hermes does NOT store a list/dict ``content`` directly: ``sqlite3`` binds only
# scalars, so `hermes_state_messages.py::_encode_content` writes it as a
# SENTINEL-PREFIXED JSON string and every read path reverses that with
# ``_decode_content`` (a reserved prefix that is not valid JSON is returned raw
# — fail closed). Reading the raw column instead hands ``_text_from_parts`` a
# STRING, so its list branch is never reached and the serialized JSON (NUL byte
# included) is filed as the utterance. Hermes persists list content for real
# (``compose_user_api_content`` / ``append_notes_to_multimodal_content``), so
# this is the multimodal user turn, not a hypothetical (#2121 review).
_HERMES_CONTENT_JSON_PREFIX = "\x00json:"

# `sanitize_context` ported from hermes-agent `agent/memory_manager.py`: the
# three patterns, verbatim and in the source's own substitution order. Hermes'
# memory provider fences recalled context in `<memory-context>` tags and adds a
# system note; ``_loaded_view_content`` strips both from user/assistant rows
# before the model sees them, so a backfill that skips it can file an INJECTED
# context block as the user's own words. Ported, not imported: Hermes is the
# harness being read, not a dependency of tortoise. Drift is possible and is
# pinned by `tests/test_hermes_seam.py` (which asserts the stripped result, not
# the regex source).
_HERMES_INTERNAL_CONTEXT_RE = re.compile(
    r"<\s*memory-context\s*>[\s\S]*?</\s*memory-context\s*>", re.IGNORECASE)
_HERMES_INTERNAL_NOTE_RE = re.compile(
    r"\[System note:\s*The following is recalled memory context,\s*"
    r"NOT new user input\.\s*Treat as (?:informational background data|"
    r"authoritative reference data[^\]]*)\.\]\s*", re.IGNORECASE)
_HERMES_FENCE_TAG_RE = re.compile(r"</?\s*memory-context\s*>", re.IGNORECASE)


def _hermes_decode_content(content):
    """Reverse ``_encode_content``: a sentinel-prefixed JSON string decodes back
    to its list/dict; anything else — including a malformed marker row — stays
    raw, exactly as the store's own fail-closed ``_decode_content`` does."""
    if isinstance(content, str) and content.startswith(_HERMES_CONTENT_JSON_PREFIX):
        try:
            return json.loads(content[len(_HERMES_CONTENT_JSON_PREFIX):])
        except (TypeError, ValueError):
            return content
    return content


def _hermes_loaded_view(role: str, content):
    """One stored ``messages.content`` as Hermes' own loader hands it over:
    decoded, then ``sanitize_context(...).strip()`` for user/assistant STRINGS
    (`_loaded_view_content`). Non-string content — the decoded parts list — is
    passed through UNSANITIZED, matching the loader rather than improving on
    it."""
    content = _hermes_decode_content(content)
    if role in _KEEP_ROLES and isinstance(content, str):
        for pattern in (_HERMES_INTERNAL_CONTEXT_RE, _HERMES_INTERNAL_NOTE_RE,
                        _HERMES_FENCE_TAG_RE):
            content = pattern.sub("", content)
        return content.strip()
    return content


def parse_hermes(path: str | Path) -> list[dict]:
    """Parse a Hermes `state.db` session into conversation turns.

    Hermes (NousResearch/hermes-agent) keeps its sessions in ONE SQLite file
    — ``$HERMES_HOME/state.db`` (default ``~/.hermes/state.db``), tables
    ``sessions`` (``id``, ``started_at``, ...) and ``messages`` (``session_id``,
    ``role``, ``content``, ``active``, ``_compressed_summary``, ordered by
    ``id`` — ``timestamp`` is NOT monotonic, the store's own reads page by
    ``id``: `hermes_state_messages.py::get_messages`).

    Selection:
      * ``<state.db>`` — the most recently started session
        (``started_at DESC, id DESC``; deterministic ties);
      * ``<state.db>::<session-id>`` — that explicit session.

    Row filter — the captured set is the ACTIVE, non-summary utterances of
    the ONE selected session (not "everything the model can see"):
      * ``active = 1`` — ``active = 0`` rows are rewound/taken-back turns AND
        turns a prior IN-PLACE compaction archived (``hermes_state_messages
        .py``: ``UPDATE messages SET active = 0, compacted = 1``);
      * ``_compressed_summary = 0`` (post-compaction summary rows are
        GENERATED text, not an utterance — capturing them would file the
        summariser as a user);
      * ``role IN ('user', 'assistant')`` (tool/system/session_meta rows are
        context noise, skipped — never coerced).

    LIMITATION — in-place compaction, not just rotation: after a compaction
    Hermes archives the summarized turns (``active = 0``) AND writes a
    generated summary row (``_compressed_summary = 1``).  Both sit outside
    the filter above, so a backfill of a compacted session captures only the
    post-compaction TAIL — neither the archived turns nor the summary that
    replaced them.  That is deliberate (only real utterances are filed, never
    generated text), and it is recorded here rather than left implied by a
    "live model-visible transcript" claim.  The separate ROTATION lineage gap
    (a compaction that rotates into a parent session) is #8113.

    Each row's ``content`` goes through the store's OWN read lens before it is
    treated as an utterance (``_decode_content`` → ``_loaded_view_content``):
    a ``"\x00json:"``-prefixed JSON string decodes back to its parts list, and
    injected ``<memory-context>`` blocks / system notes are stripped — a
    backfill must not file the store's storage encoding or its injected
    context as the user's words.

    Reads ONLY: the store is copied to a PRIVATE temp dir (``state.db`` plus a
    present ``-wal``) and the COPY is opened ``mode=ro``.  A direct read-only
    open of a WAL database whose ``-shm`` is absent makes SQLite CREATE
    ``state.db-shm``/``state.db-wal`` beside the original — writing the live
    store's DIRECTORY even though the main DB bytes stay intact.  Hermes runs
    WAL, so the source is never opened in place; the snapshot confines any
    sidecar creation to the temp dir and the source directory is never
    written.  A copy taken while Hermes is mid-write is a point-in-time
    approximation, never a writable open of the source (#2121 review).

    NOT walked: Hermes' compression lineage (``sessions.parent_session_id``,
    the ``include_ancestors`` read in ``get_messages_as_conversation``). A
    rotation after compaction puts the pre-rotation transcript in a parent
    session; this parser reads the one selected session. Filed as #8113 rather
    than silently absorbed.
    """
    db_path, wanted_session = _hermes_resolve_store(path)
    with _hermes_ro_connection(db_path) as conn:
        session_id = _hermes_selected_session(conn, db_path, wanted_session)
        rows = _hermes_rows(
            conn,
            "SELECT role, content FROM messages WHERE session_id = ? "
            "AND active = 1 AND _compressed_summary = 0 "
            "AND role IN ('user', 'assistant') ORDER BY id ASC",
            (session_id,))

    turns: list[dict] = []
    for row in rows:
        # Decode the store's content encoding and lens the row the way Hermes'
        # own loader does BEFORE flattening parts — otherwise structured
        # (multimodal) turns are filed as a `"\x00json:"` blob and injected
        # context is filed as the user's utterance (#2121 review).
        text = _text_from_parts(_hermes_loaded_view(row["role"], row["content"]))
        if not text:
            continue
        turns.append({"role": row["role"], "content": text})
    return turns


def _hermes_resolve_store(path: str | Path) -> tuple[Path, str | None]:
    """Validate ``path`` and return ``(state.db file, wanted session | None)``.

    ``::`` is a session selector only when the whole argument does not exist on
    disk, so a store under a directory legitimately named ``a::b`` is read
    literally (:func:`_hermes_split_selector` owns that rule); accepting the
    store DIRECTORY too (``$HERMES_HOME``) appends ``state.db``.
    """
    db_path, wanted_session = _hermes_split_selector(path)
    if not db_path.exists():
        raise ValueError(f"Hermes session store not found: {db_path}")
    if db_path.is_dir():
        candidate = db_path / "state.db"
        if not candidate.exists():
            raise ValueError(
                f"Hermes session store is a directory without a state.db: "
                f"{db_path}")
        db_path = candidate
    return db_path, wanted_session


@contextmanager
def _sqlite_ro_connection(db_path: Path, *, label: str, prefix: str):
    """Yield a READ-ONLY connection to a PRIVATE SNAPSHOT of a SQLite store.

    ``mode=ro`` does NOT stop SQLite creating/refreshing ``-wal``/``-shm``
    sidecars beside a WAL store when they are absent, so an in-place open
    writes the live store's directory. Copying the DB (plus any ``-wal``)
    into a private temp dir confines all sidecars and never writes the source.
    """
    import shutil
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        snapshot = Path(tmp) / db_path.name
        try:
            shutil.copy2(db_path, snapshot)
            source_wal = Path(f"{db_path}-wal")
            if source_wal.exists():
                shutil.copy2(source_wal, Path(f"{snapshot}-wal"))
        except OSError as e:
            raise ValueError(
                f"cannot snapshot {label} session store {db_path}: {e}") from e
        try:
            conn = sqlite3.connect(
                f"file:{quote(str(snapshot))}?mode=ro", uri=True)
        except sqlite3.Error as e:
            raise ValueError(
                f"cannot open {label} session store {db_path} read-only: "
                f"{e}") from e
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


@contextmanager
def _hermes_ro_connection(db_path: Path):
    """Yield a READ-ONLY connection to a PRIVATE SNAPSHOT of Hermes ``state.db``."""
    with _sqlite_ro_connection(db_path, label="Hermes", prefix="tortoise-hermes-") as conn:
        yield conn


def _hermes_selected_session(conn, db_path: Path, wanted: str | None) -> str:
    """The session id to read: the explicit one, else the most recent.

    ONE derivation, shared by :func:`parse_hermes` and
    :func:`hermes_selected_session_id`, so the parser's selection and the
    CLI's idempotency key can never disagree.
    """
    if wanted:
        known = _hermes_rows(
            conn, "SELECT 1 FROM sessions WHERE id = ? LIMIT 1", (wanted,))
        if not known:
            raise ValueError(f"no Hermes session {wanted!r} in {db_path}")
        return str(wanted)
    newest = _hermes_rows(
        conn,
        "SELECT id FROM sessions ORDER BY started_at DESC, id DESC LIMIT 1")
    if not newest:
        raise ValueError(f"no sessions in Hermes session store {db_path}")
    return str(newest[0]["id"])


def hermes_selected_session_id(path: str | Path) -> str:
    """The session id :func:`parse_hermes` reads for ``path`` — the KEY input.

    Hermes keeps MANY sessions in one ``state.db``, so hashing the store FILE
    is not a per-session key: the SAME session imported as ``<db>`` (newest)
    and as ``<db>::<that id>`` derives two ids and is filed twice, while an
    unrelated session's appended turn re-keys it. The CLI hashes the id this
    returns together with the parsed turns, identically for both spellings
    (#2121 review).
    """
    db_path, wanted_session = _hermes_resolve_store(path)
    with _hermes_ro_connection(db_path) as conn:
        return _hermes_selected_session(conn, db_path, wanted_session)


def parse_openclaw(path: str | Path) -> list[dict]:
    """Parse a Tortoise OpenClaw capture spool into conversation turns.

    #2120: OpenClaw's runtime transcript is SQLite and carries no documented
    file contract, so the plugin writes this spool instead — the ingestion
    half of the seam then rides the ONE existing import pipeline (consent,
    receipts, provenance, REPHRASE dedup) rather than a second capture path.

    The plugin writes ONE FILE PER SESSION (``sessions import`` files one
    session per file, so a shared spool would file every session as a single
    merged conversation).  This parser still GROUPS by
    ``session_key``/``session_id`` in first-seen order and orders each group by
    its own ``ts`` — stable, so a re-parse is byte-identical, and a merged or
    appended file degrades honestly instead of interleaving two sessions'
    turns.  Records with no keepable role, or no ``text``, are skipped; a
    malformed line never aborts the file.
    """
    groups: dict[str, list[tuple[str, str, str]]] = {}
    order: list[str] = []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        _logger.warning("openclaw spool unreadable: %s", path)
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        role = record.get("role")
        body = record.get("text")
        if role not in _KEEP_ROLES or not isinstance(body, str):
            continue
        content = body.strip()
        if not content:
            continue
        key = str(record.get("session_key") or record.get("session_id") or "")
        if key not in groups:
            groups[key] = []
            order.append(key)
        stamp = record.get("ts") if isinstance(record.get("ts"), str) else ""
        groups[key].append((stamp, role, content))
    turns: list[dict] = []
    for key in order:
        for _stamp, role, content in sorted(groups[key], key=lambda row: row[0]):
            turns.append({"role": role, "content": content})
    return turns


_ANTIGRAVITY_TYPE_ROLES = {
    "USER_INPUT": "user",
    "PLANNER_RESPONSE": "assistant",
}

# #16033: live ``USER_INPUT.content`` is an envelope, not the prompt —
# Antigravity wraps the user's words in ``<USER_REQUEST>`` and appends
# ``<ADDITIONAL_METADATA>`` / ``<USER_SETTINGS_CHANGE>`` blocks that are the
# agent's scaffold. Filing the raw value stores that scaffold as the user's
# own stated memory. Same problem the Hermes arm solves with
# ``_HERMES_INTERNAL_CONTEXT_RE``; ported, not imported, and pinned by
# ``tests/test_antigravity_seam.py``.
_ANTIGRAVITY_SCAFFOLD_RE = re.compile(
    r"<\s*(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|t3_code_instructions)\s*>.*?</\s*\1\s*>",
    re.IGNORECASE | re.DOTALL)
_ANTIGRAVITY_USER_REQUEST_BODY_RE = re.compile(
    r"<\s*USER_REQUEST\s*>\s*([\s\S]*?)\s*</\s*USER_REQUEST\s*>",
    re.IGNORECASE)


def _strip_antigravity_scaffold(text: str) -> str:
    """Drop known scaffold blocks that sit outside a ``<USER_REQUEST>`` body.

    A user prompt may mention a scaffold tag name itself; stripping inside the
    request envelope would delete the user's words. A request nested inside a
    scaffold block is the client's decoy, so stripping that block still drops
    it.
    """
    blocks = list(_ANTIGRAVITY_SCAFFOLD_RE.finditer(text))
    if not blocks:
        return text
    requests = [
        m for m in _ANTIGRAVITY_USER_REQUEST_BODY_RE.finditer(text)
        if not any(b.start() <= m.start() and m.end() <= b.end()
                   for b in blocks)
    ]
    pieces: list[str] = []
    pos = 0
    for block in blocks:
        if any(r.start() <= block.start() and block.end() <= r.end()
               for r in requests):
            continue
        pieces.append(text[pos:block.start()])
        pos = block.end()
    pieces.append(text[pos:])
    return "".join(pieces)


def _unwrap_antigravity_user_request(text: str) -> str:
    """Return the user's prompt with Antigravity's envelope stripped.

    Order is the behaviour:
      * scaffold blocks outside any request are stripped first, so a
        ``<USER_REQUEST>`` inside one cannot be mistaken for the prompt;
      * one or more complete ``<USER_REQUEST>…</USER_REQUEST>`` pairs then
        contribute their bodies, joined in order — adjacent envelopes stay
        separate instead of leaking tags into the body;
      * a literal ``<USER_REQUEST>`` the user typed inside plain prose has no
        complete pair and must survive.
    """
    text = _strip_antigravity_scaffold(text)
    bodies = _ANTIGRAVITY_USER_REQUEST_BODY_RE.findall(text)
    if bodies:
        return "\n\n".join(b.strip() for b in bodies if b.strip()).strip()
    return text.strip()


def _antigravity_content_truncated(rec: dict) -> bool:
    """True when a compact record names ``content`` in ``truncated_fields``."""
    fields = rec.get("truncated_fields")
    return isinstance(fields, (list, tuple)) and "content" in fields


def _antigravity_read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"cannot read session file {path}: {e}") from e


def _antigravity_turns(lines: list[str], path: Path, *,
                       surface_truncation: bool) -> list[dict]:
    """One Antigravity JSONL file's records into turns.

    ``surface_truncation`` selects the compact-file arm: when the caller is
    reading the COMPACT transcript (no full sibling available), a kept record
    whose ``truncated_fields`` names ``content`` is filed with an explicit
    truncation notice and counted in a warning — never silently filed as if
    complete (#16033).
    """
    turns: list[dict] = []
    truncated = 0
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            _logger.debug("skip unparsable line %d in %s", lineno, path)
            continue
        if not isinstance(rec, dict):
            continue
        role, content = _antigravity_role_content(rec)
        if role not in _KEEP_ROLES:
            continue
        text = _text_from_parts(content)
        if role == "user":
            text = _unwrap_antigravity_user_request(text)
        if not text:
            continue
        if surface_truncation and _antigravity_content_truncated(rec):
            truncated += 1
            text += ("\n[truncated in compact transcript.jsonl; sibling "
                     "transcript_full.jsonl unavailable]")
        turns.append({"role": role, "content": text})
    if truncated:
        _logger.warning(
            "antigravity compact transcript %s filed %d truncated content "
            "turn(s); sibling transcript_full.jsonl unavailable",
            path, truncated)
    return turns


def parse_antigravity(path: str | Path) -> list[dict]:
    """Parse an Antigravity conversation transcript into turns.

    Antigravity writes ``<app_data_dir>/brain/<conversationId>/
    .system_generated/logs/transcript.jsonl`` and hands it to every hook as
    ``transcriptPath``. Live transcripts (#16011, resolving #15607 unknown 1)
    use ``type`` rather than ``role``:

    * ``{"type": "USER_INPUT", "content": <str>, ...}`` → ``user``
    * ``{"type": "PLANNER_RESPONSE", "content": <str | null>, ...}`` →
      ``assistant`` (tool-only steps carry ``content: null`` or omit it and are
      skipped)
    * ``GENERIC``, ``SYSTEM_MESSAGE``, ``CHECKPOINT`` → skipped as noise

    The union of sibling shapes is also kept as fallback:

    * ``{"role": "user"|"assistant", "content": <str | parts>}``
    * ``{"message": {"role": …, "content": <str | parts>}}``
    * ``{"type": "message", "message": {"role": …, "content": …}}`` (the Pi
      shape, which is the ``message`` form with a record type in front)

    ``content`` may be a string or a list of parts; the shared
    ``_text_from_parts`` handles both. Every other record (tool calls, system
    notices, metadata headers) is skipped, and a malformed LINE is skipped
    rather than failing the whole file — the same tolerance
    ``_walk_codex_records`` documents.

    #16033 fidelity: the hook payload names the COMPACT ``transcript.jsonl``,
    whose long fields are clipped and named in ``truncated_fields``. The named
    path is validated readable first — a missing or unreadable named file is a
    named failure even when a full sibling exists. When the named path is
    ``transcript.jsonl`` and a readable, non-empty sibling
    ``transcript_full.jsonl`` exists, the sibling is parsed first (full text,
    no truncation notice); if reading the sibling fails (unreadable or invalid
    UTF-8) a warning is logged and parsing falls back to the named compact
    file, where any kept turn whose content was truncated is filed with an
    explicit notice and a warning — never silently as if complete.

    A schema this cannot read produces ZERO turns, which the CLI reports as a
    parse failure with the file named — never a silently empty session.
    """
    p = Path(path)
    lines = _antigravity_read_lines(p)
    if p.name == "transcript.jsonl":
        full = p.with_name("transcript_full.jsonl")
        try:
            full_nonempty = full.is_file() and full.stat().st_size > 0
        except OSError as e:
            _logger.warning(
                "antigravity full transcript %s unreadable (%s); "
                "falling back to compact %s", full, e, p)
            full_nonempty = False
        if full_nonempty:
            try:
                full_lines = _antigravity_read_lines(full)
            except ValueError as e:
                _logger.warning(
                    "antigravity full transcript %s unreadable (%s); "
                    "falling back to compact %s", full, e, p)
            else:
                full_turns = _antigravity_turns(
                    full_lines, full, surface_truncation=False)
                if full_turns:
                    return full_turns
    return _antigravity_turns(lines, p, surface_truncation=True)


def _antigravity_role_content(rec: dict) -> tuple[str | None, object]:
    """``(role, content)`` from one Antigravity record, or ``(None, None)``.

    Checks live Antigravity ``type`` records (``USER_INPUT``,
    ``PLANNER_RESPONSE``) first (#16011), then falls back to records that name
    a ``role`` directly or nest one under ``message``; anything else is noise.
    """
    rec_type = rec.get("type")
    if isinstance(rec_type, str) and rec_type in _ANTIGRAVITY_TYPE_ROLES:
        return _ANTIGRAVITY_TYPE_ROLES[rec_type], rec.get("content")
    role = rec.get("role")
    if isinstance(role, str) and role in _KEEP_ROLES:
        return role, rec.get("content")
    msg = rec.get("message")
    if isinstance(msg, dict):
        inner = msg.get("role")
        if isinstance(inner, str) and inner in _KEEP_ROLES:
            return inner, msg.get("content")
    return None, None


_GEMINI_TYPE_ROLES: dict[str, str] = {
    "user": "user",
    "gemini": "assistant",
}


def _gemini_part_text(content) -> str:
    """Extract plain text from a Gemini ``PartListUnion`` (skipping thoughts/tool parts)."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        if content.get("thought") is True:
            return ""
        text = content.get("text")
        return text.strip() if isinstance(text, str) else ""
    if isinstance(content, list):
        pieces: list[str] = []
        for part in content:
            if isinstance(part, str):
                s = part.strip()
                if s:
                    pieces.append(s)
            elif isinstance(part, dict):
                if part.get("thought") is True:
                    continue
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    pieces.append(text.strip())
        return "\n".join(pieces).strip()
    return ""


def parse_gemini(path: str | Path) -> list[dict]:
    """Parse a Gemini CLI session file (``.jsonl`` event log or legacy ``.json``).

    Verified against ``google-gemini/gemini-cli@main``
    (``packages/core/src/services/chatRecordingService.ts`` and
    ``chatRecordingTypes.ts``):

    - Modern sessions are JSONL event logs under
      ``~/.gemini/tmp/<project_slug>/chats/session-*.jsonl`` containing
      ``MessageRecord`` rows (``type: "user" | "gemini"``), ``$patch``
      content updates, ``$rewindTo`` truncations, and ``$set`` metadata/message
      updates.
    - Legacy/checkpoint snapshots (``session-*.json``) are single JSON objects
      with a top-level ``messages`` list.
    """
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"cannot read Gemini CLI session file {p}: {e}") from e

    stripped = raw.strip()
    if not stripped:
        return []

    messages: dict[str, dict] = {}
    seq = 0

    def _update_content(update: dict) -> None:
        mid = update.get("id")
        if isinstance(mid, str) and mid in messages and "content" in update:
            messages[mid]["content"] = update["content"]

    def _apply_gemini_patch(patch: dict) -> None:
        # Replay updateMessagesFromHistory in Gemini CLI's recording order.
        _update_content(patch)
        updates = patch.get("updates")
        if isinstance(updates, list):
            for update in updates:
                if isinstance(update, dict):
                    _update_content(update)
        remove_ids = patch.get("removeIds")
        if isinstance(remove_ids, list):
            for mid in remove_ids:
                if isinstance(mid, str):
                    messages.pop(mid, None)
        order_ids = patch.get("orderIds")
        if isinstance(order_ids, list):
            # Move listed messages to the end, preserving the unlisted prefix.
            ordered = {
                mid: messages[mid] for mid in order_ids if isinstance(mid, str) and mid in messages
            }
            for mid in ordered:
                del messages[mid]
            messages.update(ordered)

    def _put_message(msg: dict) -> None:
        nonlocal seq
        mtype = msg.get("type")
        if mtype not in _GEMINI_TYPE_ROLES:
            return
        mid = msg.get("id")
        key = str(mid) if isinstance(mid, str) and mid else f"__anon_{seq}"
        seq += 1
        messages[key] = dict(msg)

    # Try full-document JSON first (legacy ConversationRecord snapshot).
    parsed_whole = None
    try:
        parsed_whole = json.loads(stripped)
    except json.JSONDecodeError:
        parsed_whole = None

    if isinstance(parsed_whole, dict) and isinstance(parsed_whole.get("messages"), list):
        for msg in parsed_whole["messages"]:
            if isinstance(msg, dict):
                _put_message(msg)
    elif isinstance(parsed_whole, dict) and parsed_whole.get("type") in _GEMINI_TYPE_ROLES:
        _put_message(parsed_whole)
    else:
        for lineno, line in enumerate(raw.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                _logger.debug("skip unparsable Gemini line %d in %s", lineno, p)
                continue
            if not isinstance(rec, dict):
                continue
            if isinstance(rec.get("$rewindTo"), str):
                target_id = rec["$rewindTo"]
                if target_id in messages:
                    keys = list(messages.keys())
                    cut = keys.index(target_id)
                    for k in keys[cut:]:
                        del messages[k]
                else:
                    messages.clear()
            elif isinstance(rec.get("$patch"), dict):
                _apply_gemini_patch(rec["$patch"])
            elif isinstance(rec.get("$set"), dict):
                set_obj = rec["$set"]
                if isinstance(set_obj.get("messages"), list):
                    messages.clear()
                    for msg in set_obj["messages"]:
                        if isinstance(msg, dict):
                            _put_message(msg)
            elif rec.get("type") in _GEMINI_TYPE_ROLES:
                _put_message(rec)
            elif isinstance(rec.get("messages"), list):
                for msg in rec["messages"]:
                    if isinstance(msg, dict):
                        _put_message(msg)

    turns: list[dict] = []
    for msg in messages.values():
        role = _GEMINI_TYPE_ROLES.get(msg.get("type", ""))
        if role not in _KEEP_ROLES:
            continue
        text = _gemini_part_text(msg.get("content"))
        if text:
            turns.append({"role": role, "content": text})
    return turns


def _opencode_resolve_store(path: str | Path) -> tuple[Path, str | None]:
    """Validate ``path`` and return ``(opencode.db file, wanted session | None)``."""
    db_path, wanted_session = _hermes_split_selector(path)
    if not db_path.exists():
        raise ValueError(f"OpenCode session store not found: {db_path}")
    if db_path.is_dir():
        candidate = db_path / "opencode.db"
        if not candidate.exists():
            raise ValueError(
                f"OpenCode session store is a directory without an opencode.db: "
                f"{db_path}")
        db_path = candidate
    return db_path, wanted_session


def _opencode_schema_version(conn) -> str:
    """Detect OpenCode SQLite schema generation: ``'v2'`` or ``'v1'``."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    tables = {str(r["name"]) for r in rows}
    if {"session_v2", "session_message"}.issubset(tables):
        return "v2"
    if {"session", "message"}.issubset(tables):
        return "v1"
    raise ValueError(
        "SQLite file is not a recognised OpenCode session store "
        "(missing session_v2/session_message or session/message tables)")


def _opencode_selected_session(
    conn, db_path: Path, wanted: str | None, version: str
) -> str:
    table = "session_v2" if version == "v2" else "session"
    if wanted:
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1", (wanted,)
        ).fetchone()
        if not row:
            raise ValueError(f"no OpenCode session {wanted!r} in {db_path}")
        return str(wanted)
    row = conn.execute(
        f"SELECT id FROM {table} ORDER BY time_updated DESC, id DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise ValueError(f"no sessions in OpenCode session store {db_path}")
    return str(row["id"])


def opencode_selected_session_id(path: str | Path) -> str:
    """Return the session ID :func:`parse_opencode` selects for ``path``."""
    db_path, wanted_session = _opencode_resolve_store(path)
    with _sqlite_ro_connection(
        db_path, label="OpenCode", prefix="tortoise-opencode-"
    ) as conn:
        version = _opencode_schema_version(conn)
        return _opencode_selected_session(conn, db_path, wanted_session, version)


def _json_dict_or_empty(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _opencode_part_texts(content) -> list[str]:
    """Visible text from an OpenCode ``content`` array.

    Mirrors ``Message.text`` in ``@opencode/ai``: only ``type == "text"``
    parts count. ``reasoning`` parts are private chain-of-thought and must
    never be imported as assistant content.
    """
    if isinstance(content, str):
        text = content.strip()
        return [text] if text else []
    if not isinstance(content, list):
        return []
    out: list[str] = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            out.append(text.strip())
    return out


def parse_opencode(path: str | Path) -> list[dict]:
    """Parse an OpenCode ``opencode.db`` SQLite session into conversation turns.

    Verified against ``anomalyco/opencode@v2.6.7``
    (``packages/core/src/session/sql.ts``, ``packages/schema/src/session-message.ts``):

    - Supports both OpenCode V2 (``session_v2`` / ``session_message`` /
      ``session_part``) and V1 (``session`` / ``message`` / ``part``).
    - Accepts ``<opencode.db>``, ``<data-dir>`` (appends ``opencode.db``), or
      ``<opencode.db>::<session-id>``.
    - Reads a private temp-dir WAL-safe snapshot ``mode=ro``; never writes to
      the live OpenCode data directory.
    """
    import sqlite3

    db_path, wanted_session = _opencode_resolve_store(path)
    with _sqlite_ro_connection(
        db_path, label="OpenCode", prefix="tortoise-opencode-"
    ) as conn:
        try:
            version = _opencode_schema_version(conn)
            session_id = _opencode_selected_session(
                conn, db_path, wanted_session, version)
            turns: list[dict] = []
            if version == "v2":
                has_parts = bool(conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='session_part'"
                ).fetchone())
                msg_rows = conn.execute(
                    "SELECT id, type, data FROM session_message "
                    "WHERE session_id = ? ORDER BY seq ASC, id ASC",
                    (session_id,),
                ).fetchall()
                parts_by_msg: dict[str, list[str]] = {}
                if has_parts:
                    part_rows = conn.execute(
                        "SELECT message_id, type, data FROM session_part "
                        "WHERE session_id = ? AND type = 'text' "
                        "ORDER BY message_id ASC, ordinal ASC",
                        (session_id,),
                    ).fetchall()
                    for prow in part_rows:
                        pdata = _json_dict_or_empty(prow["data"])
                        ptext = pdata.get("text")
                        if isinstance(ptext, str) and ptext.strip():
                            parts_by_msg.setdefault(
                                str(prow["message_id"]), []
                            ).append(ptext.strip())
                for mrow in msg_rows:
                    mtype = str(mrow["type"] or "")
                    mdata = _json_dict_or_empty(mrow["data"])
                    if mtype == "user":
                        text = (
                            mdata["text"].strip()
                            if isinstance(mdata.get("text"), str)
                            else _text_from_parts(mdata.get("content"))
                        )
                        if text:
                            turns.append({"role": "user", "content": text})
                    elif mtype == "assistant":
                        mid = str(mrow["id"])
                        # OpenCode V2 withParts appends inline content after stored rows.
                        part_texts = parts_by_msg.get(mid, []) + _opencode_part_texts(
                            mdata.get("content")
                        )
                        if part_texts:
                            text = "\n".join(part_texts).strip()
                        elif isinstance(mdata.get("text"), str):
                            text = mdata["text"].strip()
                        else:
                            text = ""
                        if text:
                            turns.append({"role": "assistant", "content": text})
            else:
                has_parts = bool(conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='part'"
                ).fetchone())
                msg_rows = conn.execute(
                    "SELECT id, data FROM message "
                    "WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                    (session_id,),
                ).fetchall()
                parts_by_msg = {}
                if has_parts:
                    part_rows = conn.execute(
                        "SELECT message_id, data FROM part "
                        "WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                        (session_id,),
                    ).fetchall()
                    for prow in part_rows:
                        pdata = _json_dict_or_empty(prow["data"])
                        if pdata.get("type") == "text":
                            ptext = pdata.get("text")
                            if isinstance(ptext, str) and ptext.strip():
                                parts_by_msg.setdefault(
                                    str(prow["message_id"]), []
                                ).append(ptext.strip())
                for mrow in msg_rows:
                    mdata = _json_dict_or_empty(mrow["data"])
                    role = mdata.get("role") or mdata.get("type")
                    if role not in _KEEP_ROLES:
                        continue
                    mid = str(mrow["id"])
                    part_texts = parts_by_msg.get(mid, []) + _opencode_part_texts(
                        mdata.get("content")
                    )
                    if part_texts:
                        text = "\n".join(part_texts).strip()
                    elif isinstance(mdata.get("text"), str):
                        text = mdata["text"].strip()
                    else:
                        text = ""
                    if text:
                        turns.append({"role": role, "content": text})
            return turns
        except sqlite3.Error as e:
            raise ValueError(
                f"cannot query OpenCode session store {db_path}: {e}") from e


_CLINE_ENV_DETAILS_RE = re.compile(
    r"<environment_details>.*?</environment_details>", re.DOTALL
)


def parse_cline(path: str | Path) -> list[dict]:
    """Parse a Cline ``api_conversation_history.json`` transcript into turns.

    Verified against ``cline/cline@main`` (``apps/vscode/proto/cline/hooks.proto``
    and ``openDiskConversationHistory.ts``): the file is a JSON array of
    ``{"role": "user" | "assistant", "content": str | [{"type": "text", "text": ...}]}``
    message objects. Cline's injected ``<environment_details>`` blocks are
    stripped so only real utterances are ingested.
    """
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"cannot read Cline session file {p}: {e}") from e
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"invalid JSON in Cline session file {p}: {e}") from e

    if isinstance(doc, dict) and isinstance(doc.get("messages"), list):
        items = doc["messages"]
    elif isinstance(doc, list):
        items = doc
    else:
        return []

    turns: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in _KEEP_ROLES:
            continue
        content = item.get("content")
        if isinstance(content, list):
            text_parts = [
                part for part in content
                if isinstance(part, dict)
                and (part.get("type") in (None, "text", "input_text", "output_text"))
            ]
            text = _text_from_parts(text_parts)
        else:
            text = _text_from_parts(content)
        if role == "user" and text:
            text = _CLINE_ENV_DETAILS_RE.sub("", text).strip()
        if text:
            turns.append({"role": role, "content": text})
    return turns


def parse_devin(path: str | Path) -> list[dict]:
    """Parse a Tortoise Devin CLI hook-capture JSONL spool into turns (#2124).

    Devin CLI's local SQLite store has no documented public schema, so
    ``tortoise install devin`` captures both sides of each turn via Devin's
    documented lifecycle hooks into ``~/.tortoise/devin-turns/<session>.jsonl``:
      * ``UserPromptSubmit`` (``volunteer-turn.sh devin``) → ``role: "user"``
      * ``Stop`` (``devin-hooks/capture-stop.sh``) → ``role: "assistant"``

    Records are grouped by ``session_id`` in first-seen order, stably sorted by
    timestamp, and consecutive identical ``(prompt_id, role, text)`` entries
    (from a Stop retry loop) are deduplicated.
    """
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"cannot read Devin CLI spool file {p}: {e}") from e

    groups: dict[str, list[tuple[str, int, str, str, str]]] = {}
    order: list[str] = []
    for seq, line in enumerate(raw.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        role = rec.get("role")
        body = rec.get("text")
        if (not isinstance(role, str) or role not in _KEEP_ROLES
                or not isinstance(body, str)):
            continue
        content = body.strip()
        if not content:
            continue
        key = str(rec.get("session_id") or "")
        if key not in groups:
            groups[key] = []
            order.append(key)
        stamp = rec.get("ts") if isinstance(rec.get("ts"), str) else ""
        pid = rec.get("prompt_id") if isinstance(rec.get("prompt_id"), str) else ""
        groups[key].append((stamp, seq, pid, role, content))

    turns: list[dict] = []
    for key in order:
        last_dedup: tuple[str, str, str] | None = None
        for _stamp, _seq, pid, role, content in sorted(
            groups[key], key=lambda r: (r[0], r[1])
        ):
            sig = (pid, role, content)
            if pid and sig == last_dedup:
                continue
            last_dedup = sig
            turns.append({"role": role, "content": content})
    return turns


PARSERS: dict[str, Callable[[str | Path], list[dict]]] = {
    "codex": parse_codex,
    "claude-desktop": parse_claude_desktop,
    "cursor": parse_cursor,
    "hermes": parse_hermes,
    "pi": parse_pi,
    "openclaw": parse_openclaw,
    "antigravity": parse_antigravity,
    "gemini": parse_gemini,
    "opencode": parse_opencode,
    "cline": parse_cline,
    "devin": parse_devin,
}


def parse_transcript(path: str | Path, harness: str) -> list[dict]:
    """Dispatch a session file to its harness parser.

    Raises ValueError for an unknown harness (the CLI surfaces it as an
    honest parse failure — never a silent no-op).
    """
    parser = PARSERS.get(harness)
    if parser is None:
        raise ValueError(
            f"no parser for harness {harness!r} "
            f"(supported: {sorted(PARSERS)})")
    return parser(path)
