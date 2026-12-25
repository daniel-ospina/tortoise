"""Hybrid S1a task-boundary scan chunking — opt-in, mechanical (#14927).

The mechanism is adapted from Hindsight v1.3.3 `scan.py` (commit `8c67c156b`):
scan a compact outline, ask the model for ONLY the turn ids where work pieces
start, and let Python enforce contiguous, gap-free, overlap-free pieces.

Deliberately NOT adopted: Hindsight's fused-fact extraction prompt. Per
`docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md` §7 and the 2026-12-19 owner
directive, S2.1 keeps emitting atomic Points + IMPL/NAND edges. This module
never extracts, fuses, rewrites or drops a turn — it only plans boundaries and
slices the original EDU dicts verbatim.

`EXTRACTOR-V4-ARCHITECTURE.md` §4.1 keeps S0 mechanical. The only model call
this module can request is the opt-in start-index split for a session above the
single-call ceiling; it emits boundaries, never facts.

Opt-in: the default extractor path does not import this module. A caller
(harness / eval arm) chooses it explicitly.
"""
from __future__ import annotations

import itertools
import json
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: A line repeated in this many turns is boilerplate for the OUTLINE view only.
REPEATED_LINE_TURNS = 5
#: A piece shorter than this joins a neighbour (a verdict cut off its task).
MIN_PIECE_TURNS = 3
#: One split call reads at most this many outline lines.
OUTLINE_WINDOW_TURNS = 1000
#: How much of each turn the split call sees.
OUTLINE_HEAD_CHARS = 160

#: Inputs at or below this estimate route straight to single-call S1 (no split
#: call). Configurable; #14927's ladder spans 8k–16k for this ceiling.
DEFAULT_SINGLE_CALL_TOKEN_CEILING = 12_000
#: Pieces of a longer session are capped at this token estimate, matching the
#: #14927 faithfulness-ladder neighbourhood rather than Hindsight's 40k chars.
DEFAULT_PIECE_TOKEN_CAP = 8_000

_TOKEN_RANGE = (64, 200_000)
_TURN_GUARDRAIL_RANGE = (1, 10_000)
_OUTLINE_GUARDRAIL_RANGE = (1, 100_000)

ENV_SINGLE_CALL_TOKENS = "TORTOISE_SCAN_CHUNK_SINGLE_CALL_TOKENS"
ENV_PIECE_TOKENS = "TORTOISE_SCAN_CHUNK_PIECE_TOKENS"


def _fail_loud_env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(
            f"{name}={raw!r} is not an integer — refusing to fall back to "
            f"the default {default}") from None
    if not lo <= value <= hi:
        raise ValueError(f"{name}={value} is outside [{lo}..{hi}]")
    return value


def _validated_int(name: str, value: int, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if not lo <= value <= hi:
        raise ValueError(f"{name}={value} is outside [{lo}..{hi}]")
    return value


@dataclass(frozen=True)
class ScanChunkConfig:
    """Resolved scan-chunking bounds; invalid values raise, never fall back."""

    single_call_token_ceiling: int = DEFAULT_SINGLE_CALL_TOKEN_CEILING
    piece_token_cap: int = DEFAULT_PIECE_TOKEN_CAP
    repeated_line_turns: int = REPEATED_LINE_TURNS
    min_piece_turns: int = MIN_PIECE_TURNS
    outline_window_turns: int = OUTLINE_WINDOW_TURNS
    outline_head_chars: int = OUTLINE_HEAD_CHARS
    pack_adjacent: bool = False

    def __post_init__(self) -> None:
        ceiling = _validated_int(
            "single_call_token_ceiling", self.single_call_token_ceiling,
            *_TOKEN_RANGE)
        cap = _validated_int(
            "piece_token_cap", self.piece_token_cap, *_TOKEN_RANGE)
        if cap > ceiling:
            raise ValueError(
                f"piece_token_cap={cap} exceeds "
                f"single_call_token_ceiling={ceiling} — a split piece would be "
                "larger than the single-call ceiling it is meant to fit under")
        _validated_int("repeated_line_turns", self.repeated_line_turns,
                       *_TURN_GUARDRAIL_RANGE)
        _validated_int("min_piece_turns", self.min_piece_turns,
                       *_TURN_GUARDRAIL_RANGE)
        _validated_int("outline_window_turns", self.outline_window_turns,
                       *_OUTLINE_GUARDRAIL_RANGE)
        _validated_int("outline_head_chars", self.outline_head_chars,
                       *_OUTLINE_GUARDRAIL_RANGE)

    @classmethod
    def from_env(cls) -> ScanChunkConfig:
        return cls(
            single_call_token_ceiling=_fail_loud_env_int(
                ENV_SINGLE_CALL_TOKENS, DEFAULT_SINGLE_CALL_TOKEN_CEILING,
                *_TOKEN_RANGE),
            piece_token_cap=_fail_loud_env_int(
                ENV_PIECE_TOKENS, DEFAULT_PIECE_TOKEN_CAP, *_TOKEN_RANGE),
        )


@dataclass(frozen=True)
class Split:
    """The split call's ONLY output: turn ids where pieces start."""

    starts: list[int] = field(default_factory=list)


SPLIT_PROMPT = """Below is the outline of an AI agent's work session: one line per turn (id, role, size, opening). Split it into consecutive pieces of work. A piece of work is one task the agent took on, from the request through every attempt to its verdict or feedback and the agent's reflection on it: a piece never ends before the turn that judges its outcome. Return the turn id where each piece starts. Do not merge separate tasks; do not split one task.

OUTLINE ({n} turns):
{outline_block}"""


def _render_outline_block(outline_text: str) -> str:
    """Frame the outline as untrusted DATA (#10301/#10311).

    Reuses the house clause + nonce boundary; lazily imported so this opt-in
    module stays importable without loading extractor_v2.
    """
    from tortoise.extractor_v2 import _render_untrusted_block
    return _render_untrusted_block("WORK SESSION OUTLINE", outline_text)


@dataclass(frozen=True)
class _OutlineTurn:
    role: str
    text: str
    at: str = ""


@dataclass(frozen=True)
class ScanPlan:
    """The planned S1 pieces plus the auditable facts behind them."""

    pieces: list[list[dict]]
    single_call: bool
    transcript_tokens: int
    outline_calls: int
    outline_windows: int
    turns: int
    starts: tuple[int, ...]
    piece_token_estimates: tuple[int, ...]
    over_cap_single_turns: tuple[int, ...]
    outline_suppressed_lines: int


# Token estimation matches the conservative estimator proposed in #16916
# (PR #16928). Delegate to it when present so the two chunkers cannot drift
# once the PR lands.
_ASCII_PUNCT_RE = re.compile(r"[!-/:-@\[-`{-~]")


def _local_token_estimate(text: str) -> int:
    if not text:
        return 0
    non_ascii = len(text) - len(text.encode("ascii", "ignore"))
    ascii_chars = len(text) - non_ascii
    punctuation = len(_ASCII_PUNCT_RE.findall(text))
    plain = max(0, ascii_chars - punctuation)
    return max(1, math.ceil(plain / 4) + punctuation + (non_ascii * 2))


def estimate_tokens(text: str) -> int:
    """Conservative offline token estimate (aligned with #16916).

    Delegation is an explicit lazy import so the estimate does not depend on
    whether extractor_v2 happened to be imported earlier in the process.
    """
    if not text:
        return 0
    try:
        from tortoise.extractor_v2 import _chunk_token_estimate
    except ImportError:
        return _local_token_estimate(text)
    return int(_chunk_token_estimate(text))


def render_edus(edus: Sequence[Mapping[str, Any]]) -> str:
    """Render EDUs exactly as the extractor's S1 input does."""
    return "\n".join(
        f"{e['index']}: {e['role']}: {e['text']}" for e in edus)


def _outline_turns(
        edus: Sequence[Mapping[str, Any]],
        *,
        repeated_line_turns: int) -> tuple[list[_OutlineTurn], int]:
    raw = [
        _OutlineTurn(
            str(e.get("role", "unknown")),
            str(e.get("text") or ""),
            str(e.get("at") or e.get("timestamp") or ""),
        )
        for e in edus
    ]
    seen_in = Counter(
        line for turn in raw for line in set(turn.text.splitlines()) if line.strip())
    shown: set[str] = set()
    suppressed = 0
    turns: list[_OutlineTurn] = []
    for turn in raw:
        keep: list[str] = []
        for line in turn.text.splitlines():
            if seen_in[line] >= repeated_line_turns:
                if line in shown:
                    suppressed += 1
                    continue
                shown.add(line)
            if line.strip():
                keep.append(re.sub(r" {2,}", " ", line).rstrip())
        turns.append(_OutlineTurn(turn.role, "\n".join(keep), turn.at))
    return turns, suppressed


def _render_outline_turns(
        turns: Sequence[_OutlineTurn],
        *,
        first_id: int,
        head_chars: int) -> str:
    lines = []
    for i, turn in enumerate(turns, first_id):
        at = f" {turn.at[:16]}" if turn.at else ""
        head = " ".join(turn.text.split())[:head_chars]
        lines.append(
            f"#{i} {turn.role[:1].upper()}{at} {len(turn.text)}c | {head}")
    return "\n".join(lines)


def build_outline(
        edus: Sequence[Mapping[str, Any]],
        *,
        first_id: int = 0,
        config: ScanChunkConfig | None = None) -> str:
    """Mechanical outline view: boilerplate deduped, head-truncated per turn."""
    cfg = config or ScanChunkConfig.from_env()
    turns, _suppressed = _outline_turns(
        edus, repeated_line_turns=cfg.repeated_line_turns)
    return _render_outline_turns(
        turns, first_id=first_id, head_chars=cfg.outline_head_chars)


def split_from_value(value: Any) -> Split:
    """Coerce a split reply into `Split(starts)`; reject malformed types."""
    if isinstance(value, Split):
        raw = value.starts
    elif isinstance(value, Mapping):
        raw = value.get("starts")
    elif hasattr(value, "starts") and not isinstance(value, (str, bytes)):
        raw = value.starts
    elif isinstance(value, (list, tuple)):
        raw = value
    else:
        raise ValueError(f"split reply must carry start turn ids, got {value!r}")
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"split starts must be a list, got {raw!r}")
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"split start must be an int, got {item!r}")
        out.append(item)
    return Split(starts=out)


def parse_split_reply(text: str) -> Split:
    """Parse a model reply carrying a JSON `{"starts": [...]}` (or list)."""
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        match = re.search(r"\{[^{}]*\"starts\"[^{}]*\}", stripped, re.S)
        if not match:
            raise ValueError(
                f"split reply did not contain a JSON starts object: {text[:200]!r}") from None
        payload = json.loads(match.group(0))
    return split_from_value(payload)


def _normalise_starts(starts: Any, n: int) -> list[int]:
    split = split_from_value(starts)
    # In-range only: 0 is always a boundary and n is the end boundary. Dups
    # collapse so a repeated start cannot create an empty/overlapping piece.
    return sorted({i for i in split.starts if 0 < i < n})


def pieces_from_starts(
        edus: Sequence[Mapping[str, Any]],
        starts: Any,
        *,
        min_piece_turns: int = MIN_PIECE_TURNS,
        piece_token_cap: int = DEFAULT_PIECE_TOKEN_CAP,
        pack_adjacent: bool = False) -> tuple[list[list[dict]], tuple[int, ...]]:
    """Tile the turn list contiguously, merge tiny tails, cap by tokens.

    Zero gaps, zero overlaps, zero discard: every original turn appears in
    exactly one piece, in order, and the dicts are passed through unmodified.
    A single turn above the token cap stays whole as its own piece (cutting it
    would violate the verbatim-turn contract) and is reported in the returned
    over-cap turn positions.
    """
    turns = list(edus)
    n = len(turns)
    if n == 0:
        return [], ()
    bounds = [*sorted({0, *_normalise_starts(starts, n)}), n]

    # A piece under MIN_PIECE_TURNS joins a neighbour. The first piece has no
    # previous one, so it joins the next (a lone header turn has nothing to
    # extract); every later short piece merges into the one before it.
    while len(bounds) > 2:
        short = next(
            (k for k in range(len(bounds) - 1)
             if bounds[k + 1] - bounds[k] < min_piece_turns),
            None,
        )
        if short is None:
            break
        del bounds[1 if short == 0 else short]

    pieces: list[list[dict]] = []
    for a, b in itertools.pairwise(bounds):
        current: list[dict] = []
        for i in range(a, b):
            candidate = [*current, turns[i]]
            if current and estimate_tokens(render_edus(candidate)) > piece_token_cap:
                pieces.append(current)
                current = [turns[i]]
            else:
                current = candidate
        if current:
            pieces.append(current)

    if pack_adjacent and len(pieces) > 1:
        packed: list[list[dict]] = []
        for piece in pieces:
            if (packed and estimate_tokens(render_edus([*packed[-1], *piece]))
                    <= piece_token_cap):
                packed[-1] = [*packed[-1], *piece]
            else:
                packed.append(piece)
        pieces = packed

    over_cap_positions: list[int] = []
    cursor = 0
    for piece in pieces:
        if len(piece) == 1 and estimate_tokens(render_edus(piece)) > piece_token_cap:
            over_cap_positions.append(cursor)
        cursor += len(piece)
    return pieces, tuple(over_cap_positions)


def plan_scan_chunks(
        edus: Sequence[Mapping[str, Any]],
        *,
        ask: Callable[[str], Any] | None = None,
        config: ScanChunkConfig | None = None) -> ScanPlan:
    """Plan S1 pieces: single call under the ceiling, outline split above it.

    `ask` receives the SPLIT_PROMPT text for each outline window and returns
    a `Split` / `{"starts": [...]}` / list. It is NEVER called for an input at
    or below `single_call_token_ceiling`.
    """
    cfg = config or ScanChunkConfig.from_env()
    turns = list(edus)
    if not turns:
        return ScanPlan(
            pieces=[], single_call=True, transcript_tokens=0,
            outline_calls=0, outline_windows=0, turns=0, starts=(),
            piece_token_estimates=(), over_cap_single_turns=(),
            outline_suppressed_lines=0)

    transcript_tokens = estimate_tokens(render_edus(turns))
    if transcript_tokens <= cfg.single_call_token_ceiling:
        return ScanPlan(
            pieces=[turns], single_call=True, transcript_tokens=transcript_tokens,
            outline_calls=0, outline_windows=0, turns=len(turns), starts=(),
            piece_token_estimates=(transcript_tokens,),
            over_cap_single_turns=(), outline_suppressed_lines=0)

    outline_turns, suppressed = _outline_turns(
        turns, repeated_line_turns=cfg.repeated_line_turns)
    starts: list[int] = []
    outline_calls = 0
    windows = 0
    if len(turns) >= 2 * cfg.min_piece_turns:
        if ask is None:
            raise ValueError(
                "input exceeds the single-call token ceiling and there are "
                "enough turns to split, but no outline split `ask` was supplied")
        offsets = list(range(0, len(outline_turns), cfg.outline_window_turns))
        windows = len(offsets)
        for offset in offsets:
            window = outline_turns[offset:offset + cfg.outline_window_turns]
            outline_text = _render_outline_turns(
                window, first_id=offset, head_chars=cfg.outline_head_chars)
            reply = ask(SPLIT_PROMPT.format(
                n=len(window),
                outline_block=_render_outline_block(outline_text)))
            split = split_from_value(reply)
            outline_calls += 1
            starts.append(offset)  # a window edge always starts a piece
            starts.extend(split.starts)

    cuts = _normalise_starts(starts, len(turns))
    pieces, over_cap = pieces_from_starts(
        turns, starts,
        min_piece_turns=cfg.min_piece_turns,
        piece_token_cap=cfg.piece_token_cap,
        pack_adjacent=cfg.pack_adjacent)
    return ScanPlan(
        pieces=pieces,
        single_call=False,
        transcript_tokens=transcript_tokens,
        outline_calls=outline_calls,
        outline_windows=windows,
        turns=len(turns),
        starts=tuple(cuts),
        piece_token_estimates=tuple(
            estimate_tokens(render_edus(piece)) for piece in pieces),
        over_cap_single_turns=over_cap,
        outline_suppressed_lines=suppressed,
    )
