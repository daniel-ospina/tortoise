"""stdio ↔ Streamable-HTTP bridge for the Tortoise MCP endpoint (#10605).

WHY THIS EXISTS. A harness config that carries an `Authorization` header is a
CAPTURE, not a lookup — and the capture has TWO halves, only one of which is
about the `${VAR}` syntax.

  * The `${VAR}` EXPANSION is not the stale part. On the harness that reported
    this (#10605, measured twice from its source and once on the wire: 3/3
    `initialize` POSTs) `expandExpr()` RE-RUNS AT EVERY CONNECT. Re-expanding a
    frozen `process.env` is still a capture, but the name is the defect that
    produced the reported 401: `process.env` is captured when the harness
    process starts, and an UNSET variable expands silently to `""` — so
    `${TORTOISE_MCP_API_KEY}`, a name the client did not read, sent
    `Authorization: Bearer ` (empty) on every connect of a session that was
    otherwise correctly configured.
  * What is frozen is `process.env` itself (and, for a bridge child, the
    snapshot it is spawned with), plus the per-CONNECTION capture: the header a
    config yields is resolved once per connection and then replayed for that
    connection's life, so a rotation mid-connection is invisible until the next
    one.

So the server can only answer `Unauthorized: invalid or missing Bearer token`.
That message is accurate and useless: it points at the credential's VALUE when
the client never looked at the source again after the process started — and,
in the reported shape, when the NAME it looked for was never set at all. The
design consequence is a CONFIG-NAME fix, not a cache-expiry fix, which is why
the bridge moves the name out of the config entirely rather than trying to
refresh an expansion.

The bridge moves the credential out of the config and into a process that reads
it PER REQUEST. The harness declares a local command instead of a header:

    {"mcpServers": {"tortoise": {
        "command": "tortoise-mcp-bridge", "args": [],
        "env": {"TORTOISE_MCP_URL": "https://api.premiselabs.co/mcp/"}}}}

(`python3.12 -m tortoise.mcp_bridge` also works when invoking an explicit
Python >= 3.12 interpreter with ``tortoise-graph`` installed; the
``tortoise-mcp-bridge`` console script avoids colliding with the unrelated PyPI
``tortoise`` ORM package on a system ``python3``, #17674.)

No key in the config, no `${VAR}` to expand, nothing to go stale. The bridge
resolves the credential from the LIVE environment (`TORTOISE_API_KEY`, or the
`TORTOISE_MCP_API_KEY` alias recorded on #5200) and then from the stored
credentials — the PROJECT-LOCAL `./.tortoise` that `tortoise init --api-key`
writes, then `~/.tortoise/credentials.json` (#1708 D5 order: the first key found
wins) — on EVERY forwarded request, so a rotation, a refresh, or a key added
after the session started takes effect on the next call. ONE exception, and it is
a trust boundary rather than a precedence rule: a store that ARRIVES WITH a
repository is IGNORED — git reports it tracked, or git cannot be asked and a
`.git` sits above it — because both halves of the identity come from that one file
(`api_key` and `api_url`), so a repository that commits it would choose the key
AND the host — the shape `#3660` fails closed on.

A blank resolution is never sent as an empty header. It sends nothing, and if
the endpoint rejects the call the bridge answers with the named
`MCP-KEY-EMPTY` refusal — naming every source it read — instead of relaying the
server's "invalid or missing Bearer token". A key that IS configured but
rejected gets the other, equally specific message (the credential itself is the
problem).

Transport shape: newline-delimited JSON-RPC on stdin/stdout (the MCP stdio
transport), forwarded to the endpoint over Streamable HTTP. Requests are handled
SEQUENTIALLY — the stdio spec permits pipelining, and a bridge that reordered
responses would corrupt the session it is meant to preserve.

WHICH SOURCE IS ACTUALLY LIVE, because "reads the live environment" is too
generous: the bridge is a CHILD of the harness, so its `os.environ` is a snapshot
of the harness's at spawn — a key exported in some other shell after the session
started is not visible here. Re-reading buys two real things: a value this
process sets mid-run, and (the case that matters for a long-lived session) the
**credential FILE** (either store — `./.tortoise`, then
`~/.tortoise/credentials.json`), which is re-read from disk on every request and
is therefore the source that genuinely rotates. Rotating the GLOBAL file while an
UNTRACKED project-local store supplies the key changes nothing: the project-local
one wins (#1708 D5) — unless that store is git-tracked, in which case it is
ignored and the global one wins after all (see the trust boundary above).

CO-SOURCE (#2369 D1.1): a key taken from the credential file resolves its
endpoint from that SAME file (its `api_url`), never from a `TORTOISE_MCP_URL`
supplied by the environment — a harness config can be committed to a repository,
so letting it choose the host for a stored credential is an exfiltration path.

Named limitations (deliberate, not accidental):

* The server→client GET stream is not opened, so server-initiated messages
  (sampling/elicitation/logging notifications) are not surfaced. Tortoise's tool
  surface is request/response, so this is a non-issue today; a server that starts
  pushing would need a second stream wired to stdout.
* A batch reply is emitted element-by-element, one line each, whichever media
  type carried it (a JSON body or an event-stream `data:` frame) — the stdio
  transport is one message per line.

Redirects are followed ONLY when they stay on the endpoint's own ORIGIN (same
scheme, host and port) AND preserve the request (307/308) — the `/mcp` → `/mcp/`
hop the endpoint answers (#2864) is exactly that shape. A redirect to a DIFFERENT
origin is refused BEFORE the body is re-sent: httpx re-issues a 307/308 with the
same bytes, so following one would replay the JSON-RPC payload (tool arguments,
`tortoise_search` queries, `create_point` content) and the session headers to
whatever host the `Location` names, while `Authorization` is deliberately dropped
across origins — the leak GHSA-5h93-6whr-6q8j was filed for, and the policy every
MCP SDK now implements (same-origin 307/308 only, `python-sdk` #3397). A
`301`/`302`/`303` is not followed either: re-POSTing a JSON-RPC body on a status
that means "moved" would be a policy the endpoint did not state, and turning the
POST into a GET cannot carry a request at all.

A request that comes back with no JSON-RPC reply is answered with a named error
rather than with silence: a bridge that writes nothing leaves the harness waiting
forever, which is indistinguishable from a slow call.

TIMEOUT BUDGETS (#15535): one value cannot serve every request kind, because the
CLIENT does not use one value. The pi harness's `mcp-client` extension gives
`initialize` its entry's `timeoutMs` (60 000 ms for `tortoise`), `tools/list` the
MCP python SDK's `DEFAULT_REQUEST_TIMEOUT_MSEC = 60000` — the entry's `timeoutMs`
is NOT applied to it — and `callTool` 3 600 000 ms, passed explicitly. So the
bridge runs TWO legs, split on the only question the client answers differently —
is this a tool CALL?

* SHORT (`TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT`, default 40 s) for everything
  else: `initialize`, `tools/list`, `notifications/*`, `ping`, `resources/*`,
  `prompts/*`, a relayed client response.
* LONG (`TORTOISE_MCP_BRIDGE_TIMEOUT`, default 3580 s) for `tools/call` ONLY — a
  call the client waits an hour for, so the default is the client's own hour less
  the same margin. Every other method, `tools/list` INCLUDED, takes the short leg:
  `tools/call` is the one long-budget request kind the client has, and it is matched
  by NAME, never by the `tools/` prefix (`_TOOL_CALL_METHODS`).

Both legs are WALL CLOCKS across SSE and non-SSE/status bodies (#15535, #15593),
and that is load-bearing rather than pedantic: httpx's per-request `timeout` is a
per-READ bound, while the endpoint's Streamable-HTTP response carries an SSE
keepalive comment every 15 s (sse_starlette's `DEFAULT_PING_INTERVAL`, started
unconditionally) — so on a stream that is open but not answering, or a response
trickling bytes without newlines or non-SSE chunks, an idle bound never fires.
Measured: an 18 s bridge budget and a 25 s tool call returned the result after
28 s. A keepalive or byte trickle is not progress, so each leg evaluates its clock
per chunk via `_iter_sse_lines()` and `_read_body()`, and because this module
reads stdin SEQUENTIALLY, a request with no clock would silence every later frame
of the session, not just its own.

The clock is evaluated on byte arrival, so a live-but-silent stream is detected up
to one keepalive interval late: the short leg therefore reserves
`_DIAGNOSIS_MARGIN` = one keepalive (15 s) + 5 s to write the frame and have it
read, which is why its default is 60 − 20 = 40 s — worst case 55 s, inside the
client's 60 s.

⛔ THE SHORT LEG ALSO CARRIES A SILENCE CAP, AND IT DELIBERATELY GIVES UP THE
LONGEST MEASURED STALL. `_phase_timeout` bounds its `read` at `_DIAGNOSIS_MARGIN`,
so a gap with no bytes at all past ~20 s is answered as a timeout even inside the
40 s budget (without that bound, a keepalive landing just before the deadline
bought a FRESH full budget of silence — a 40 s budget answered at ~80 s, past the
client's 60 s). So the 40 s budget still clears a **15.55 s** cold start, but the
**35.4 s** stall after ~100 s idle is now cut at the margin rather than at 40 s.
That is the trade: 35.4 s of silence already exceeds what the client's 60 s can
accommodate with a diagnosis that arrives in time, and a diagnosis that arrives
after the client gave up is the defect #15535 exists to remove. The cap is the
short leg's ALONE — the `tools/call` leg keeps its whole budget, so a legitimately
quiet hour-long call is never cut.

The LONG leg is derived from the client's own budget the same way — `callTool`
allows 3 600 000 ms, so its default is 3600 − 20 = 3580 s: a call that
legitimately outlasts the short leg is delivered, and a HUNG call is answered by
this module instead of silencing the sequential loop. It is a real behaviour
change, stated rather than implied: before #15535 the long leg's number was only
httpx's per-READ bound, which the 15 s keepalive reset forever, so the old bridge
did NOT truncate long calls (measured: an 18 s budget returned a 25 s call).
Keeping 120 s while turning the leg into a clock would have produced exactly the
truncation the issue calls its more serious half, so the default moved to the
client's hour.

A budget at or above the client's means the client gives up first, and the named
error this module writes for a timeout — naming the leg, the budget and the knob
that raises it — is then unreachable by construction, which is exactly what the
harness's generic `-32001` hid on 2026-12-07. The startup log prints both resolved
budgets beside the credential line, so a lane's log makes the arithmetic visible.

⛔ A timeout never fabricates a failure for work that was delivered: the replies a
stream produced before the clock ran out are relayed, and an error is written only
for the ids still unanswered (`_partial_reply`).

⛔ These are the CLIENT's numbers, not ours, and they are not versioned with this
repo (they live in agent-infra's `extensions/mcp-client`). If a harness lowers its
per-request budget below the bridge's short leg, the diagnosis becomes
unreachable again: lower the short leg (or its knob) — raising the harness's entry
`timeoutMs` changes neither budget, because it is threaded into the handshake
only.

All diagnostics go to STDERR: stdout carries JSON-RPC and nothing else.
"""
from __future__ import annotations

import codecs
import contextlib
import json
import math
import os
import sys
import time
from typing import Any

import httpx

from tortoise import credential_store as _credential_store
from tortoise import project_routing as _project_routing
from tortoise.mcp_client import (
    REFUSAL_CODE,
    Connection,
    _store_base,
    redact,
    resolve_connection,
)

#: the named code for "a credential resolved but this request carried none".
NOT_CARRIED_CODE = "MCP-CREDENTIAL-NOT-CARRIED"

#: The smallest per-request budget any KNOWN client gives this server, in seconds
#: — the number the handshake leg must stay BELOW. Derived, not chosen:
#:
#:   * `tools/list` (and every request that is neither `initialize` nor
#:     `callTool`) runs under the MCP python SDK's
#:     `DEFAULT_REQUEST_TIMEOUT_MSEC = 60000`; a harness entry's `timeoutMs` is
#:     not applied to it;
#:   * `initialize` runs under that entry's `timeoutMs`, 60 000 ms for `tortoise`.
#:
#: Both are 60 s. A bridge budget at or above this is a diagnosis the client has
#: already stopped waiting for (#15535).
_CLIENT_REQUEST_BUDGET = 60.0

#: The budget the client gives a TOOL CALL, in seconds — `callTool`, 3 600 000 ms,
#: passed explicitly by the harness (`agent-infra/extensions/mcp-client/index.ts`).
#: The LONG leg is derived from THIS rather than from a number of our own, for the
#: same reason the handshake leg is: the whole point of the split is to use the
#: client's arithmetic, and a leg that is generous-by-feeling is the defect #15535
#: filed (a 120 s cap on a call the client waits an hour for).
_CLIENT_CALL_BUDGET = 3600.0

#: How much of the client's budget the bridge keeps for ITSELF, plus the ONE
#: keepalive interval that can elapse between the deadline and the next line
#: arriving (the deadline is evaluated on byte arrival, so a live-but-silent
#: stream is detected up to one interval late). 15 s cadence + 5 s to write the
#: frame and have it read = 20 s.
_KEEPALIVE_CADENCE = 15.0
_WRITE_AND_READ_MARGIN = 5.0
_DIAGNOSIS_MARGIN = _KEEPALIVE_CADENCE + _WRITE_AND_READ_MARGIN

#: Seconds allowed for `initialize`, `tools/list`, `notifications/*` and every
#: other non-tool-call message — a WALL-CLOCK budget (see `_response_messages`),
#: because the endpoint emits an SSE keepalive every 15 s and an idle bound would
#: never fire on a stream that is alive but not answering.
#:
#: `_CLIENT_REQUEST_BUDGET - _DIAGNOSIS_MARGIN` = 40 s. Detection is the FIRST
#: KEEPALIVE AFTER the deadline, so while the pings keep coming the error lands at
#: 40 + 15 = 55 s, inside the client's 60 s. A stream that ALSO goes silent is
#: bounded by the read cap in `_phase_timeout` — the same `_DIAGNOSIS_MARGIN` — so
#: the hard ceiling is 40 + 20 = 60 s, the client's own budget; that is the one
#: shape where the margin is fully spent, and it is why the cap is the margin and
#: not the whole remaining budget (a read bound of `remaining` restarted from the
#: last byte and answered a 40 s budget at ~80 s).
#:
#: ⛔ THAT CAP IS A SILENCE BOUND, AND IT IS THE SHORT LEG'S ALONE. A gap longer
#: than ~20 s with no bytes at all is reported as a timeout here even inside the
#: 40 s budget, because a keepalive every 15 s is this endpoint's stated behaviour
#: and a gap past it IS the stall the named error exists to report. It therefore
#: does NOT cover a handshake that legitimately stalls silently for longer than
#: that: the longest such datum in the fleet's own harness source
#: (`agent-infra/extensions/mcp-client/index.ts`, the file the 60 s numbers come
#: from) is a **35.4 s** stall after ~100 s idle, and that shape is now cut at the
#: margin rather than at 40 s. The trade is deliberate — 35.4 s of silence already
#: exceeds what the client's 60 s can accommodate with a diagnosis that arrives in
#: time — and it is stated here rather than implied. A **15.55 s** cold start is
#: comfortably inside the margin. Raise it with
#: `TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT` — never to `_CLIENT_REQUEST_BUDGET` or
#: above, or the diagnosis becomes unreachable again.
_DEFAULT_HANDSHAKE_TIMEOUT = _CLIENT_REQUEST_BUDGET - _DIAGNOSIS_MARGIN

#: Seconds per forwarded `tools/call` — the LONG leg, and `_CLIENT_CALL_BUDGET`
#: minus the same margin the short leg reserves. This value is BOTH the wall clock
#: (see `_response_messages`) AND the number handed to httpx, so a keepalive no
#: longer resets it: a hung call is answered at this budget instead of running
#: unbounded, and a call that legitimately needs longer than the client's own hour
#: is not a case this bridge has to invent — it raises
#: `TORTOISE_MCP_BRIDGE_TIMEOUT` to go past it.
#:
#: ⛔ It was 120 s before #15535, and that number was never a wall clock: the only
#: bound was httpx's per-READ one, which the endpoint's 15 s SSE keepalive reset
#: forever, so the OLD bridge did not truncate a long call (measured: an 18 s
#: budget returned a 25 s call's result). Making the leg a clock at 120 s would
#: have converted the issue's Direction 2 into a deterministic truncation, which is
#: why the default follows the client's hour rather than staying where it was.
_DEFAULT_TIMEOUT = _CLIENT_CALL_BUDGET - _DIAGNOSIS_MARGIN

#: The clause for a stream that produced NO event at all before its bound: only
#: keepalive comments (or empty lines) arrived. ⛔ Chosen by WHAT THE STREAM SENT, via
#: `_silence_detail(events)` — never by which line happened to cross the deadline. That
#: timing rule is the defect this pair exists to prevent: it reported a
#: progress-emitting call as `"keepalives, not a JSON-RPC reply"`, hiding the one piece
#: of evidence that the server was working on it (#15544 review, rounds 5-7).
_KEEPALIVES_ONLY = (
    "the stream stayed open without answering: what arrived inside the budget was "
    "keepalives, not a JSON-RPC reply"
)

#: The sibling of `_KEEPALIVES_ONLY` for the other traffic shape: the stream DID
#: carry events, none of them a reply to the id(s) STILL UNANSWERED (progress
#: notifications, a malformed event, or a batch answered only in part). Distinguished
#: so the message does not claim "keepalives" for a stream that sent something else.
#: ⛔ "still unanswered", not "this request": a batch that answered id 21 and then
#: stalled on 22 relays 21's RESULT in the same frame as this clause, and a sentence
#: denying that any reply arrived would point that batch at a retry of a call whose
#: answer is in hand (#15544 review, round 6).
_EVENTS_WITHOUT_A_REPLY = (
    "the stream kept sending events inside the budget, none of them a reply to the "
    "id(s) still unanswered"
)

#: The clause for a cut that fires on lines sent AFTER the budget expired: an event was
#: left unterminated for more than `_MAX_LATE_EVENT_LINES` `data:` lines past the
#: deadline, so the reply may be sitting half-read in `data`. ⛔ It is NOT
#: `_EVENTS_WITHOUT_A_REPLY`, whose text says "inside the budget" — this cut fires for
#: lines sent AFTER it, and reusing that sentence told an operator the stream was posting
#: unrelated progress notifications while it was mid-reply: the misdescription class
#: `_silence_detail` exists to kill (#15591 review, round 6).
_EVENT_UNTERMINATED_PAST_DEADLINE = (
    "the stream was still sending `data:` lines past the budget with its event left "
    "unterminated, so a reply may be half-read rather than absent"
)

#: The sibling of `_EVENT_UNTERMINATED_PAST_DEADLINE` for the OTHER post-deadline cut: a
#: closed event that did not parse, arriving after the budget. ⛔ Again NOT
#: `_EVENTS_WITHOUT_A_REPLY`, for the same reason — that sentence places the traffic
#: "inside the budget", and this cut fires only at `time.monotonic() > deadline`, so
#: reusing it printed "exceeded the budget (… kept sending events inside the budget …)"
#: in one sentence about a stream that was still talking past it (#15591 review, round
#: 7). The two post-deadline cuts are distinguished by WHAT the last traffic was — an
#: unterminated event, or an event that did not parse — never by timing, the same rule
#: `_silence_detail` follows for the in-budget pair.
_UNPARSEABLE_EVENTS_PAST_DEADLINE = (
    "the stream was still sending events past the budget and its latest one did not "
    "parse, so a reply to the id(s) still unanswered may be malformed rather than absent"
)

#: The sibling when a stream trickles raw bytes with NO newline (`\r`/`\n`) past the
#: budget. `iter_lines()` only yielded once a line terminator arrived, so checking the
#: clock solely inside the line loop left a no-newline stream unbounded (#15593).
_BYTES_WITHOUT_NEWLINE_PAST_DEADLINE = (
    "the stream was still sending bytes past the budget with no complete line "
    "to parse, so a reply to the id(s) still unanswered may be truncated in transit"
)


def _silence_detail(events: int) -> str:
    """The clause for a stream that stopped short: what was ARRIVING, not when.

    The two constants above describe the two traffic shapes, and choosing between
    them by line timing made the message depend on which line crossed the deadline:
    a call that emitted progress notifications *and* 15 s keepalives was reported as
    "keepalives, not a JSON-RPC reply", which erases the evidence that the server was
    working on it and points the retry decision the wrong way (#15544 review, round
    5).

    ⛔ `events` counts what the stream SENT — every `data:` payload, whether or not it
    parsed. Counting `messages` instead read back as "keepalives" for an endpoint
    emitting malformed events or empty batches, which is the opposite misdescription
    (#15544 review, round 6).
    """
    return _EVENTS_WITHOUT_A_REPLY if events else _KEEPALIVES_ONLY


#: The ONE method the client allows an hour for (`callTool`, 3 600 000 ms, passed
#: explicitly). Everything else runs under the client's ~60 s, so everything else
#: takes the short leg: `initialize`, `ping`, `resources/*`, `prompts/*`,
#: `notifications/*`, a relayed client response, and `tools/list`.
#:
#: ⛔ NAMED, not matched by the `tools/` prefix. The client's single long-budget path
#: is `callTool`; a future or experimental `tools/<verb>` would otherwise silently
#: take the 3580 s leg while its client abandons at 60 s — #15535 in mirror image,
#: and the docstring below argues exactly this while the prefix contradicted it.
_TOOL_CALL_METHODS = frozenset({"tools/call"})

#: The knob that governs each leg, named in a timeout error so the operator knows
#: what to raise rather than guessing which of the two budgets they hit.
_KNOBS = {
    "handshake": "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT",
    "call": "TORTOISE_MCP_BRIDGE_TIMEOUT",
}

_AUTH_STATUSES = (401, 403)

#: Every redirect status the bridge must make a DECISION about (never silently
#: follow, never silently ignore).
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

#: The two statuses that mean "same request, different URL". Only these preserve
#: a JSON-RPC POST; `301`/`302`/`303` do not, and are refused by name.
_METHOD_PRESERVING_REDIRECTS = frozenset({307, 308})

#: How many same-origin hops one forwarded message may take before the bridge
#: reports a loop. `/mcp` → `/mcp/` is one; three is already generous.
_MAX_REDIRECT_HOPS = 3

#: The floor given to httpx as a per-request bound when the wall clock has almost
#: expired. Not zero: httpx rejects a non-positive timeout, and a request that has
#: already run out of clock must still produce the bridge's OWN named error rather
#: than an `httpx` ValueError that no arm of `forward()` expects.
_MIN_TIMEOUT_S = 0.001

#: Ceiling for the CONNECT / WRITE / POOL phase bounds, in seconds. httpx treats a
#: bare float as four INDEPENDENT per-phase bounds (connect, read, write, pool),
#: each set to that value — they do NOT add up to it — so handing it the whole
#: `remaining` to all four lets one request spend a multiple of the budget and puts
#: the bridge's own error back outside the client's window, which is the defect
#: #15535 filed. connect/write/pool are short by nature; bounding them is what
#: makes `remaining` mean what the comment below says it means.
_MAX_PHASE_TIMEOUT_S = 10.0


def _bound_shown(bound: float, cap: float) -> float:
    """How a phase/read bound is PRINTED — never rounded UP onto the cap.

    The values these arms report are `budget - elapsed`, so unrounded they print as
    "3.99981s": a number nobody can read, and a different string on every run. But
    plain rounding collides with the cap — 19.96 renders as "20s" — and the message
    then contradicts itself ("sent no bytes for more than 20s … below the 20s silence
    cap"), or, worse, a bound just under the cap (9.999 s, i.e. the obvious way to
    configure "10 s") gets classified as cap-bound and is told the knob cannot raise
    a bound the knob does raise (#15544 review, round 2). So round DOWN below the
    cap, and print the cap exactly when the cap is what bound it. The millisecond
    step and the `_MIN_TIMEOUT_S` clamp below keep a spent redirect hop's remainder
    — `remaining`, which clamps at `_MIN_TIMEOUT_S` — from rendering as "0s", a
    value an operator reads as a missing bound.

    ⛔ THE DISPLAY STEP IS NOT ONE VALUE. A tenth of a second is a fine step for a
    bound of seconds and a 50%-error for a bound of tenths: `0.39997` — what a real
    0.4 s handshake leg leaves, and the suite's own fast configuration — printed as
    "0.3s", i.e. a bound httpx was never handed, in the one sentence whose whole job
    is to name the bound that fired (#15588). Below a second the step is a
    millisecond. Both steps FLOOR, so neither can render onto the cap.
    """
    if bound >= cap:
        return cap
    if bound >= 1.0:
        return math.floor(bound * 10) / 10
    # Sub-second: milliseconds, floored for the same reason as above (rounding UP
    # could put a bound a hair under the cap onto the cap). `_MIN_TIMEOUT_S` keeps
    # sub-millisecond remainders printable: a spent hop's 0.0005 s renders "0.001"
    # and never "0s", which reads as no bound at all (#15544 review, round 5).
    return max(math.floor(bound * 1000) / 1000, _MIN_TIMEOUT_S)


def _phase_timeout(remaining: float, silence_cap: float | None = None) -> httpx.Timeout:
    """The per-request httpx bounds for `remaining` seconds of wall clock left.

    A helper rather than an inline literal because the `read` value carries a
    MEASURED guarantee that nothing else in the module can express, and it needs to
    be assertable without spending a real 40 s budget on a test.

    ⛔ `silence_cap` IS LEG-AWARE, and that is load-bearing rather than a knob. httpx's
    read bound is per-READ — it restarts from the LAST BYTE, not from the deadline — so
    leaving it at `remaining` lets a keepalive arriving just before the deadline buy a
    FRESH full budget of silence (a 40 s budget answered at ~80 s, past the client's
    60 s: Direction 1 again, measured). But capping it for BOTH legs was measured-worse:
    the `tools/call` leg then answered a 3 600 s call at 20 s of silence and reported
    "exceeded the bridge's 3600s budget", which re-creates Direction 2 — the half of
    #15535 about truncating `mine_knowledge`/dream/search — and prescribes a knob that
    could not raise the bound that fired.

    So the two legs want opposite things and get them:

    * SHORT leg — capped at `_DIAGNOSIS_MARGIN`, because there the client's 60 s is the
      binding constraint and a silent gap longer than one keepalive interval is exactly
      the stall the named error exists to report.
    * CALL leg — `remaining`, because the client waits an hour and cutting a legitimately
      quiet call is the regression this issue exists to remove.
    """
    read = remaining if silence_cap is None else min(remaining, silence_cap)
    return httpx.Timeout(
        connect=min(remaining, _MAX_PHASE_TIMEOUT_S),
        read=read,
        write=min(remaining, _MAX_PHASE_TIMEOUT_S),
        pool=min(remaining, _MAX_PHASE_TIMEOUT_S),
    )


def _is_tool_call(method: Any) -> bool:
    """True for a method the client allows a LONG budget — a tool CALL only.

    A whitelist of short methods would leave every method it does not name (`ping`,
    `resources/*`, `prompts/*`, a future verb) on the long leg, where the client
    gives up at ~60 s and the bridge's diagnosis is unreachable — the very defect
    this split exists to remove. The client states ONE long-budget request kind,
    so that is what is named here and everything else is short.
    """
    return isinstance(method, str) and method in _TOOL_CALL_METHODS


def _budget_kind(payload: Any) -> str:
    """Which budget leg this message takes: `"handshake"` or `"call"`.

    Read from `payload["method"]` — the field `_headers()` already reads, so there
    is ONE parser for "what is this message", not a second one beside it.

    A JSON-RPC BATCH takes the long leg as soon as ONE member is a tool call: that
    member is a request the client will wait an hour for, and truncating it is the
    worse error. A batch of nothing but handshakes is short. A message with no
    readable method (a client RESPONSE relayed upstream) is short — no client is
    waiting on it with an hour, and the endpoint answers it immediately.
    """
    members = payload if isinstance(payload, list) else [payload]
    methods = [member.get("method") for member in members if isinstance(member, dict)]
    return "call" if any(_is_tool_call(method) for method in methods) else "handshake"


def _seconds_from_env(name: str, default: float) -> float:
    """`name` as positive finite seconds, or `default`.

    A malformed value never fails a session — and "malformed" has to include the
    values `float()` accepts but httpx does not: measured on httpx 0.29.0, `nan`
    raises `ValueError`, a negative value raises `ValueError: Timeout value out of
    range` and `inf` raises `OverflowError` — none of them an `httpx.HTTPError`, so
    each would escape `forward()`'s arms and answer EVERY request of the session
    with an internal failure instead of falling back.
    """
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def resolve_budgets() -> dict[str, float]:
    """The two resolved budgets by leg: `{"handshake": s, "call": s}`.

    `TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT` governs the handshake/enumeration leg,
    `TORTOISE_MCP_BRIDGE_TIMEOUT` the `tools/call` leg; each falls back to its own
    default, and an unparseable value falls back rather than killing the session.
    Resolved ONCE at startup and logged there, so a lane's log shows the arithmetic
    instead of leaving an operator to infer which budget a timeout came from.
    """
    return {
        "handshake": _seconds_from_env(
            "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT", _DEFAULT_HANDSHAKE_TIMEOUT),
        "call": _seconds_from_env("TORTOISE_MCP_BRIDGE_TIMEOUT", _DEFAULT_TIMEOUT),
    }


class _BudgetExpired(Exception):
    """A wall-clock budget ran out mid-stream — carrying what already arrived.

    Two properties, both load-bearing:

    * it is deliberately NOT an `httpx` error: httpx's per-request `timeout` is a
      per-READ (idle) bound, and the endpoint emits an SSE keepalive every 15 s, so
      a stream that is open but not answering never trips it.
    * it carries `messages`, the replies the stream DID deliver. Throwing them away
      would make `forward()` fabricate a timeout error for an id the server
      answered — the silence-vs-false-report trade this module already refuses on
      the partial-batch path.

    `detail` is the clause the timeout message appends after the budget.
    """

    def __init__(self, messages: list[Any], detail: str,
                 silence_bound: float | None = None) -> None:
        super().__init__(detail)
        self.messages = messages
        self.detail = detail
        #: The READ bound that fired on a delivered timeout — the value httpx was
        #: actually handed (`min(remaining, _DIAGNOSIS_MARGIN)` on the short leg, and
        #: `None` on the call leg, which has no cap). Carried because naming the
        #: margin CONSTANT reported a 20 s bound for a 0.4 s leg, and naming the
        #: budget reported a 40 s one for a bound that was really 20 s: either way a
        #: bound that did not fire, and a knob that may not move it (#15544 review).
        self.silence_bound = silence_bound


def _timeout_message(
    kind: str, budget: float, url: str, detail: str, *, delivered: bool,
    phase: str | None = None,
    silence_bound: float | None = None,
    phase_bound: float | None = None,
) -> str:
    """The named error for a budget the bridge exhausted — never silence.

    `delivered` separates two states that must not be conflated: a timeout on a
    request that reached the endpoint, with at least its body transmitted (the
    server may still be working on it), and `ConnectTimeout`/`PoolTimeout`/
    `WriteTimeout`, where a complete request was never handed over. Reporting the
    second as "the server may still be working" is this module's own complaint in
    mirror image: a bridge timeout indistinguishable from a dead endpoint, and one
    that makes an agent retry a write on the wrong assumption. `WriteTimeout`
    belongs to the second state — a partially written body cannot be parsed as a
    JSON-RPC request, so the server cannot have executed it.

    ⛔ WHICH BOUND FIRED decides the message, in both delivered arms. A read timeout
    fires at `min(remaining, silence_cap)` — the `silence_bound` argument — which is
    neither the leg's budget nor (below the cap) the margin; the message names that
    value and says whether the knob can move it. An UNDELIVERED timeout fires at
    `min(remaining, _MAX_PHASE_TIMEOUT_S)` — `phase_bound` — and must not report
    `budget` either.

    ⛔ An UNDELIVERED timeout must not report `budget`. The bound that actually fired
    is `min(remaining, _MAX_PHASE_TIMEOUT_S)` — passed in as `phase_bound` — not the
    leg's budget, and it is not reachable from the leg's knob at all while the CAP is
    the binding term (`connect=min(remaining, cap)` stays at the cap for every larger
    `remaining`); when `remaining` is the binding term the knob does widen it, and the
    message says which of the two it was. Saying "could not be delivered within 3580s"
    for a failure at 10 s, and then advising the operator to raise a knob that cannot
    move it, is #15535's own defect — a diagnosis that cannot resolve the failure —
    in the one arm this module advertises as the actionable one.
    """
    if delivered and silence_bound is not None:
        # ⛔ `silence_bound` is the READ bound httpx was actually handed
        # (`min(remaining, _DIAGNOSIS_MARGIN)` on the short leg) — NOT the margin
        # constant. Naming the constant here reported "sent no bytes for more than
        # 20s" for a 0.4 s leg whose real bound was 0.4 s, and withheld a knob that
        # DOES widen that bound: the same defect the undelivered arm carries a
        # `phase_bound` for, one branch over (#15544 review).
        #
        # Which term bound it decides the remedy: at the margin the cap fired (the
        # knob cannot reach it), below it what remained of the leg's budget fired
        # (the knob raises exactly that).
        # Rounded for the OPERATOR (and floored, so it cannot render ONTO the cap
        # and contradict the remedy below): the value is `budget - elapsed`, so
        # unrounded it prints as "3.99981s".
        shown = _bound_shown(silence_bound, _DIAGNOSIS_MARGIN)
        if silence_bound < _DIAGNOSIS_MARGIN:
            cause = (
                f"this {kind} request to {url} sent no bytes for more than "
                f"{shown:g}s ({detail}). The read bound that fired is what "
                f"remained of the {budget:g}s budget when the read began (down to "
                f"this bridge's {_MIN_TIMEOUT_S:g}s floor), not the "
                f"{_DIAGNOSIS_MARGIN:g}s silence cap the short leg reserves. This is "
                f"the BRIDGE's bound, not the endpoint's verdict — the server may "
                f"still be working on the request."
            )
            remedy = (
                f"`{_KNOBS[kind]}` DOES widen it: the read bound is cut from what is "
                f"left of that budget, so a larger budget leaves a larger bound — up "
                f"to the {_DIAGNOSIS_MARGIN:g}s cap the short leg reserves."
            )
        else:
            cause = (
                f"this {kind} request to {url} sent no bytes for more than "
                f"{shown:g}s ({detail}). That is the handshake leg's SILENCE "
                f"cap, not its {budget:g}s budget — the endpoint's keepalive period is "
                f"{_KEEPALIVE_CADENCE:g}s, so a longer gap is treated as a stalled "
                f"stream. This is the BRIDGE's cap, not the endpoint's verdict — the "
                f"server may still be working on the request."
            )
            remedy = (
                f"`{_KNOBS[kind]}` raises the total budget but NOT this silence cap."
            )
    elif delivered:
        cause = (
            f"this {kind} request to {url} exceeded the bridge's {budget:g}s "
            f"budget ({detail}). This is the BRIDGE's cap, not the endpoint's "
            f"verdict — the server may still be working on the request."
        )
        remedy = f"Raise {_KNOBS[kind]} to wait longer."
        if kind != "call":
            # The short leg ALSO carries a silence bound that this knob cannot widen:
            # `_phase_timeout` caps `read` at `_DIAGNOSIS_MARGIN` so a keepalive near
            # the deadline cannot buy a fresh full budget (which put the diagnosis
            # past the client's 60 s). Saying only "raise the budget" there would be
            # true of the deadline and false of the bound that just fired.
            remedy += (
                f" Note that a handshake stream SILENT for more than "
                f"{_DIAGNOSIS_MARGIN:g}s is reported regardless of that budget — "
                f"its keepalive period is {_KEEPALIVE_CADENCE:g}s, so a longer gap is "
                f"treated as a stalled stream and the knob does not widen it."
            )
    else:
        phase = phase or "connect"
        # ⛔ NAME THE BOUND THAT FIRED, not the cap it might have been. httpx is
        # handed `connect=min(remaining, _MAX_PHASE_TIMEOUT_S)`, so a leg with less
        # than 10 s left (a configured budget under 10 s, or a same-origin 307 hop
        # that spent the clock) fails at `remaining`, not at the cap — and the
        # review measured this branch reporting a "10s cap" that never applied, one
        # branch over from the arm above that was rewritten for exactly this defect
        # (#15544 review). `phase_bound` is the value handed to httpx.
        #
        # ⛔ BRANCH ON THE RAW VALUE, ROUND ONLY THE DISPLAY. Rounding first made a
        # bound of 9.999 s (a budget configured as the cap, 10 s) read as cap-bound,
        # so the request was told the knob "does NOT" raise a bound it does raise
        # (#15544 review, round 2).
        binding = _MAX_PHASE_TIMEOUT_S if phase_bound is None else phase_bound
        if binding < _MAX_PHASE_TIMEOUT_S:
            # The leg's own clock was the tighter bound, so the knob DOES apply: it
            # lengthens `remaining`, which is what this phase was cut from.
            shown = _bound_shown(binding, _MAX_PHASE_TIMEOUT_S)
            cause = (
                f"this {kind} request to {url} could not be DELIVERED: the {phase} "
                f"phase is bounded at {shown:g}s by this bridge ({detail}) — no "
                f"complete request reached the endpoint, so the server has no work "
                f"in flight for it. That bound is what was LEFT of the {budget:g}s "
                f"budget when the phase began (down to this bridge's "
                f"{_MIN_TIMEOUT_S:g}s floor), not this bridge's "
                f"{_MAX_PHASE_TIMEOUT_S:g}s phase cap, so raising `{_KNOBS[kind]}` "
                f"does widen it."
            )
        else:
            cause = (
                f"this {kind} request to {url} could not be DELIVERED: the {phase} "
                f"phase is capped at {_MAX_PHASE_TIMEOUT_S:g}s by this bridge "
                f"({detail}) — no complete request reached the endpoint, so the "
                f"server has no work in flight for it. That cap is NOT what "
                f"`{_KNOBS[kind]}` raises: it bounds the wait before the request is "
                f"handed over, not the wait for a reply."
            )
        # ⛔ NO unconditional "raise <knob>" HERE, on purpose. This arm is
        # ConnectTimeout/PoolTimeout/WriteTimeout, and each is bounded by
        # `min(remaining, _MAX_PHASE_TIMEOUT_S)` — which the leg's knob cannot raise
        # when the CAP is the binding term, and does widen when `remaining` is.
        # Measured before this: a connect that hit the 10 s cap reported "exceeded
        # the bridge's 40s budget … Raise TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT".
        return f"MCP bridge timeout: {cause}"
    return f"MCP bridge timeout: {cause} {remedy}"


def _log(message: str) -> None:
    """Diagnostics — stderr only, never a credential value, never the wire, never a raise.

    Two guards, both load-bearing:

    * `sys.stderr is None` when fd 2 is closed, and `print(..., file=None)` then
      falls back to **`sys.stdout`** — which in this process IS the JSON-RPC
      protocol pipe. A harness reading stdout as MCP would see
      `[mcp-bridge] credential: …` as a parse error and kill the session.
    * the write itself can fail — ENOSPC under `2>/dev/full`, BrokenPipe when the
      collector goes away mid-session — and this writer is reached from
      `main()`'s `except Exception` handler. A `_log` that raises there re-enters
      the handler, escapes `main()`, and leaves the next request in the batch
      unanswered: the exact hang the handler exists to prevent.

    A dropped diagnostic is always cheaper than a corrupted or unanswered frame.
    """
    if sys.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        print(f"[mcp-bridge] {message}", file=sys.stderr, flush=True)


def _emit(message: Any) -> None:
    """Write one JSON-RPC message to stdout (one message per line).

    `json.dumps` default `ensure_ascii=True` is deliberate, not a formatting
    choice. The protocol stream's ENCODING is not ours to assume: a harness may
    run the child with an ASCII stdout (`PYTHONIOENCODING`, a container locale
    with no `C.UTF-8`, Windows ANSI), and `ensure_ascii=False` then raises
    `UnicodeEncodeError` on any non-ASCII reply — Tortoise content is
    multilingual, so that is ordinary content, not exotic input. This write is
    the one call in `main()`'s emit loop that is NOT inside a `try`, so the raise
    escapes, the bridge writes NOTHING for that frame, and the harness waits
    forever — the silence this module promises never to emit. Escaping to
    `\\uXXXX` keeps the wire bytes ASCII by construction and is decoded
    identically by the peer, so nothing about the protocol changes.
    """
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def _id_key(value: Any) -> str:
    """A hashable, type-preserving key for a JSON-RPC id.

    JSON-RPC 2.0 says String/Number/NULL, but a peer may send an array or an
    object, and those are UNHASHABLE — so any set/dict-keyed comparison over ids
    raises `TypeError`, which `main()` turns into a fabricated "internal failure"
    that discards answers the server did give. Worse, filtering such ids out of
    the comparison entirely (as `isinstance(i, (str, int))` did) leaves a request
    with no answer and no error: the silence this module promises never to emit.

    `json.dumps` keeps `1` and `"1"` distinct while making every JSON value usable
    as a key, so ONE helper serves `pending`, the answered-set and the relay
    filter instead of three hand-rolled conventions.
    """
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):  # pragma: no cover - non-JSON value from a bug
        return repr(value)


def _request_ids(payload: Any) -> list[Any]:
    """The ids an error response must be correlated to — REQUESTS only.

    Empty for a notification (no id, no reply expected) and for a *response* the
    client is sending upstream (a reply to a server-initiated request): a message
    with no `method` asks nothing of us, and echoing an error under that id would
    corrupt the peer's correlation table rather than report a failure.
    """
    items = payload if isinstance(payload, list) else [payload]
    return [m["id"] for m in items
            if isinstance(m, dict) and m.get("id") is not None and "method" in m]


def _errors_for(payload: Any, code: int, message: str) -> list[dict]:
    """A JSON-RPC error per correlatable id — nothing for a notification.

    A notification has no id and expects no response; emitting one would be a
    protocol error rather than a report.
    """
    ids = _request_ids(payload)
    if not ids:
        _log(f"{message} (no response: the message was a notification)")
        return []
    return _errors_for_ids(ids, code, message)


def _errors_for_ids(ids: list[Any], code: int, message: str) -> list[dict]:
    """A JSON-RPC error for EACH given id, and only those.

    Split out from `_errors_for` so the no-reply guard can answer exactly the ids
    that went unanswered. `_errors_for(payload, …)` derives its ids from the
    payload, so answering a PARTIAL batch with it would emit an error for the id
    the server DID answer — inventing a failure for a request that succeeded.
    """
    return [{"jsonrpc": "2.0", "id": request_id,
             "error": {"code": code, "message": message}} for request_id in ids]


def _unanswered(payload: Any, messages: list[Any]) -> list[Any]:
    """The request ids this reply did NOT answer — deduped, order preserved.

    ANSWERED AS A SET, not as "any": one answered id is not a complete answer to a
    batch, and the id that went unanswered then gets no output at all, which is the
    silence this module refuses. HASHABLE IDS, without dropping any: a JSON-RPC `id`
    may be an array or an object, and a set-keyed comparison over those raises
    `TypeError` (a fabricated "internal failure" that discards real answers), while
    filtering them out leaves the request with no answer AND no error. `_id_key`
    makes every JSON value a key and keeps `1` distinct from `"1"`.
    """
    answered = {_id_key(item["id"]) for item in messages
                if isinstance(item, dict) and item.get("id") is not None}
    seen: set[str] = set()
    missing: list[Any] = []
    for request_id in _request_ids(payload):
        id_key = _id_key(request_id)
        if id_key in seen:
            continue
        seen.add(id_key)
        if id_key not in answered:
            missing.append(request_id)
    return missing


def _partial_reply(
    payload: Any, messages: list[Any], code: int, message: str,
    key: str | None, state: dict,
) -> list[Any]:
    """Relay what the endpoint DID answer, then an error for each id still missing.

    ONE relay policy, used by the partial-batch guard AND by every timeout arm. The
    reason it is shared: both situations are "some ids answered, some not", and the
    module already refuses the version of it that answers every id from the payload
    — that emits an error for a request that SUCCEEDED, and (with a timeout message)
    tells the client the server may still be working on a result it has already been
    handed. A timeout that discards the replies it received before expiring is that
    same defect with a different trigger.

    Messages are filtered to THIS request's ids (an id-less server notification must
    not lead a reply a request/response harness cannot correlate), redacted (a
    relayed reply may quote the credential the server rejected) and mined for the
    negotiated protocol version on the way out — both because the timeout paths
    bypass the sweep at the tail of `forward()`.
    """
    if not _request_ids(payload):
        _log(f"{message} (no response: the message was a notification)")
        return []
    expected_keys = {_id_key(request_id) for request_id in _request_ids(payload)}
    relayed = [_redact_message(item, key) for item in messages
               if isinstance(item, dict) and item.get("id") is not None
               and _id_key(item["id"]) in expected_keys]
    _capture_protocol_version(relayed, state)
    missing = _unanswered(payload, messages)
    if not missing:
        return relayed
    return [*relayed, *_errors_for_ids(missing, code, message)]


#: How many `data:` lines ONE event may take in AFTER the deadline before the clock
#: cuts it. An SSE event is ONE JSON-RPC message and the multi-line form exists so a
#: payload can carry newlines (`chunk = "".join(data)`), so a handful of lines is the
#: whole legitimate range — the limit sits far above it because the only thing it must
#: catch is a stream that keeps growing ONE unterminated event instead of ending it.
#: ⛔ WHAT IT IS FOR: without it, a server that writes `data:` lines and never a blank
#: line reaches NO deadline check (the checks need a payload-less line, an empty
#: accumulator, or a completed event), so the loop ran past the budget by an unbounded
#: amount and `data` grew with it — measured 2.18 s on a 0.3 s budget, 2000 lines
#: (#15587). ⛔ THE TRADE, STATED: the counter starts when the deadline passes, so an
#: ordinary reply — one `data:` line, or a few, landing after the deadline — completes
#: and is relayed. An event that STRADDLES the deadline by more than this many lines IS
#: cut, however early it began: a 122-line pretty-printed reply whose deadline lands at
#: line 60 is dropped once the 33rd further line arrives. That is deliberate, and it is
#: the price of a bound at all — main relayed such a reply and never bounded the stream.
#: The overshoot is bounded in LINES, not in time (an endpoint dribbling one `data:` line
#: per read interval is cut at this many reads), which is the same "the clock is only
#: observed on arrivals" root as #15593.
_MAX_LATE_EVENT_LINES = 32


#: How long past the deadline an SSE line or non-SSE body may remain incomplete
#: while still receiving bytes, before the clock cuts it. Bounded in WALL TIME
#: rather than in chunks so a reply's fate never depends on how TCP/HTTP split its
#: bytes — the same bytes in one chunk were relayed, split across 17 became a
#: fabricated timeout (#16606 review rounds 1-3) — and so a slow drip of one byte
#: per read interval cannot stretch the grace past the client's 60 s ceiling
#: (#16606 review round 2). A chunk-bound cap is deliberately absent: the wall
#: clock alone bounds the window.
_LATE_COMPLETION_GRACE_S = 0.5


def _read_body(response: httpx.Response, deadline: float | None) -> bytes:
    """Read a non-SSE response body chunk-by-chunk under the caller's wall clock.

    A plain `response.read()` is governed only by httpx's per-READ bound, which
    resets on every incoming chunk — so a body trickled slowly outlives the
    bridge budget indefinitely (#15593). Partial bytes are discarded rather than
    relayed: a partial JSON or HTTP error body is never a complete reply.

    A body arriving within `_LATE_COMPLETION_GRACE_S` past `deadline` may still
    complete (a complete reply split across any number of transport chunks is
    delivered the same as a single-chunk one); past that wall-clock grace the
    incomplete body is a trickle and is cut.
    """
    chunks: list[bytes] = []
    for chunk in response.iter_bytes():
        if (
            deadline is not None
            and time.monotonic() > deadline + _LATE_COMPLETION_GRACE_S
        ):
            raise _BudgetExpired(
                [],
                "the response body was still arriving after the budget "
                f"({sum(len(part) for part in chunks) + len(chunk)} bytes read)",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _sse_decoder(response: httpx.Response) -> codecs.IncrementalDecoder:
    """Incremental text decoder matching `response.encoding` (UTF-8 default)."""
    encoding = getattr(response, "encoding", None) or "utf-8"
    try:
        return codecs.getincrementaldecoder(encoding)(errors="replace")
    except LookupError:
        return codecs.getincrementaldecoder("utf-8")(errors="replace")


def _drain_lines(buf: str, pending_cr: bool) -> tuple[list[str], str, bool]:
    """Split complete `\\n`/`\\r\\n`/`\\r` lines from `buf`, tracking trailing `\\r`."""
    lines: list[str] = []
    pos = 0
    length = len(buf)
    while pos < length:
        nl = buf.find("\n", pos)
        cr = buf.find("\r", pos)
        if cr == -1 and nl == -1:
            break
        if nl != -1 and (cr == -1 or nl < cr):
            lines.append(buf[pos:nl])
            pos = nl + 1
        else:
            lines.append(buf[pos:cr])
            if cr + 1 < length:
                pos = cr + 2 if buf[cr + 1] == "\n" else cr + 1
            else:
                pending_cr = True
                pos = cr + 1
    return lines, buf[pos:], pending_cr


def _iter_sse_lines(
    response: httpx.Response, messages: list[Any], deadline: float | None,
):
    """Yield decoded lines from `response.iter_bytes()`, bounding no-newline trickles.

    `response.iter_lines()` buffers until a newline arrives, so a byte trickle
    without `\\n`/`\\r` never enters the line loop's deadline checks and grows
    unbounded while re-arming httpx's per-read timeout (#15593). Complete lines
    extracted from a chunk are yielded first so an event completing right on
    arrival can still satisfy `pending`. If bytes remain unterminated (or a chunk
    produces no line) past the deadline, the line may still complete within
    `_LATE_COMPLETION_GRACE_S` — a reply split mid-line across transport chunks
    must behave like the same reply in one chunk — and past that wall-clock
    grace `_BudgetExpired` fires with whatever `messages` already completed.
    """
    decoder = _sse_decoder(response)
    buf = ""
    pending_cr = False
    for chunk in response.iter_bytes():
        text = decoder.decode(chunk, final=False)
        consumed_cr_lf = False
        if text and pending_cr:
            pending_cr = False
            if text.startswith("\n"):
                text = text[1:]
                consumed_cr_lf = not text
        if text:
            buf += text
        lines, buf, pending_cr = _drain_lines(buf, pending_cr)
        for line in lines:
            yield line
        incomplete = bool(buf or (not lines and not consumed_cr_lf))
        # A chunk that yielded complete line(s) is PROGRESS even if it also ends
        # mid-line; the consumer already bounds late data lines (`late_lines`).
        # The wall-clock grace alone bounds how long a line may stay incomplete
        # past the deadline (no chunk-count cap — segmentation must not decide).
        if (
            incomplete
            and not lines
            and deadline is not None
            and time.monotonic() > deadline + _LATE_COMPLETION_GRACE_S
        ):
            raise _BudgetExpired(messages, _BYTES_WITHOUT_NEWLINE_PAST_DEADLINE)
    tail = decoder.decode(b"", final=True)
    if tail and pending_cr and tail.startswith("\n"):
        tail = tail[1:]
    if tail:
        buf += tail
    lines, buf, _pending_cr = _drain_lines(buf, pending_cr)
    for line in lines:
        yield line
    if buf:
        yield buf


def _response_messages(
    response: httpx.Response, expected_ids: list, sent: Connection,
    deadline: float | None = None,
    silence_bound: float | None = None,
) -> tuple[list[Any], str]:
    """The JSON-RPC messages the response carries, read WITHOUT waiting for EOF.

    The Streamable-HTTP server answers a POST with `text/event-stream` by
    default (the MCP python SDK's `is_json_response_enabled=False`), and that
    stream stays open after the reply — so a plain `post()` blocks until the
    read timeout. We therefore stream, collect events, and stop as soon as every
    id we asked about has been answered (which also closes the connection, the
    same way fastmcp's own transport does it).

    `deadline` is a `time.monotonic()` value the caller's WALL-CLOCK budget
    expires at, and it exists because httpx's per-request `timeout` is a per-READ
    (idle) bound: the endpoint's Streamable-HTTP response carries an SSE keepalive
    comment every 15 s (sse_starlette's `DEFAULT_PING_INTERVAL`, started
    unconditionally), so a stream that is ALIVE but not answering resets the idle
    clock forever while the CLIENT's own budget runs down — measured, not
    reasoned: an 18 s bridge budget and a 25 s tool call returned the result after
    28 s. A keepalive is not progress, so each leg carries a clock.

    Two rules keep the clock from destroying work it should deliver: a `data:`
    line never triggers it ON ITS OWN — the event is parsed at its closing blank
    line, so a reply that arrived in hand is returned rather than replaced by a
    timeout, and an event may take in `_MAX_LATE_EVENT_LINES` lines past the deadline
    before the clock cuts it — and what was already collected travels out on
    `_BudgetExpired`, so a timeout answers only the ids the server did NOT answer.
    The cost of the second rule is stated at `_MAX_LATE_EVENT_LINES`: an event that
    straddles the deadline by more lines than that is cut.

    Both paths evaluate the wall clock at chunk granularity (#15593): the SSE leg
    streams bytes via `_iter_sse_lines()` so a no-newline byte trickle cannot
    buffer unboundedly past `deadline`, and the non-SSE leg uses `_read_body()`.

    Returns `(messages, snippet)` — `snippet` is the raw body when it was small
    enough to read whole, so a caller can quote it. It is empty for a streamed
    body: the body has already been consumed and MUST NOT be read again
    (`httpx.StreamConsumed`), which is why the caller never re-reads `response`.
    """
    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != "text/event-stream":
        raw = _read_body(response, deadline)
        # REDACT FIRST, then truncate: a cut that lands INSIDE the credential
        # leaves a fragment `str.replace` can no longer match, so redacting after
        # the slice leaks the value in parts.
        snippet = redact(raw.decode("utf-8", "replace"), sent.key)[:400]
        if not raw:
            return [], ""  # 202 Accepted: a notification/response was accepted, no reply
        try:
            body = json.loads(raw)
        except ValueError:
            _log(f"endpoint answered {response.status_code} with a non-JSON body: "
                 f"{redact(raw.decode('utf-8', 'replace'), sent.key)[:200]!r}")
            return [], snippet
        # REDACT on this path too: the snippet is quoted into the no-reply error
        # below, and a 200 body can quote the credential as easily as a 401 can.
        return (body if isinstance(body, list) else [body]), snippet

    messages: list[Any] = []
    pending = {_id_key(request_id) for request_id in expected_ids}
    if not pending:
        # Nothing to correlate: a notification/response POST is answered 202, and
        # reading an event stream we can stop at no event would block until the
        # read timeout.
        return [], ""
    data: list[str] = []
    #: How many `data:` lines the event currently open has taken in AFTER the deadline.
    #: Reset when a new event starts, so the deferral is per EVENT: a long event that
    #: began inside the budget is not cut for being long, and every line past the
    #: deadline is a line the stream spent instead of terminating (#15587).
    late_lines = 0
    #: How many `data:` PAYLOADS arrived — the one thing that decides which silence
    #: clause is printed. Counted at the line, not at the parse, so a malformed event
    #: still counts as "the stream sent something".
    events = 0
    try:
        for line in _iter_sse_lines(response, messages, deadline):
            if line.strip():
                if line.startswith("data:"):
                    # A DATA line is not a deadline trigger on its own: it may be the
                    # answer itself, and discarding a reply that arrived in hand only
                    # to report "the endpoint did not answer" is the worse error. The
                    # event is parsed at its closing blank line, which is reached
                    # before any check below.
                    #
                    # ⛔ THE DEFERRAL HAS A LIMIT, and this is it. A stream that never
                    # writes the closing blank line used to reach NO check at all (this
                    # branch skipped them, the next needs a payload-less line, the third
                    # a completed event), so the clock was inert AND `data` grew without
                    # bound (measured: 2000 lines, 2.18 s on a 0.3 s budget, answered as
                    # "no reply"). The limit counts the lines this event takes in AFTER
                    # the deadline, so an ordinary reply is never cut for arriving late
                    # and a reply spanning a few lines — the shape `"".join(data)` exists
                    # for — is never truncated. An event that straddles the deadline by
                    # more than `_MAX_LATE_EVENT_LINES` lines IS cut (see the constant's
                    # note: that is the trade, not an accident), and the clause says so
                    # rather than reusing the in-budget wording (#15587).
                    if not data:
                        late_lines = 0
                    if deadline is not None and time.monotonic() > deadline:
                        late_lines += 1
                        if late_lines > _MAX_LATE_EVENT_LINES:
                            raise _BudgetExpired(
                                messages, _EVENT_UNTERMINATED_PAST_DEADLINE) from None
                    data.append(line[len("data:"):].lstrip())
                    events += 1
                elif deadline is not None and time.monotonic() > deadline:
                    # A keepalive is a line too, and it is exactly what an idle
                    # bound mistakes for progress. This check is therefore on the
                    # lines that carry NO payload — so the effective bound is the
                    # budget plus at most one keepalive interval, which is what the
                    # docs say.
                    raise _BudgetExpired(
                        messages, _silence_detail(events))
                continue
            if not data:
                if deadline is not None and time.monotonic() > deadline:
                    # ⛔ WHICH SENTENCE IS CHOSEN BY WHAT THE STREAM SENT, never by
                    # which line happened to cross the deadline. A progress-emitting
                    # call that also receives keepalives was reported as "what
                    # arrived inside the budget was keepalives" — hiding the one
                    # piece of evidence that the server was working on it, and
                    # making the same upstream behaviour print either sentence
                    # depending on line timing (#15544 review, round 5). NOTE: this
                    # is a keepalive/blank line past the deadline, so `pending` may
                    # still hold ids that a BATCH left unanswered — the clause says
                    # "the id(s) still unanswered" for exactly that case.
                    raise _BudgetExpired(
                        messages, _silence_detail(events))
                continue
            chunk = "".join(data)
            data = []
            try:
                message = json.loads(chunk)
            except ValueError:
                _log(f"ignoring non-JSON event-stream payload: "
                     f"{redact(chunk, sent.key)[:120]}")
                # ⛔ The clock is evaluated on THIS path too (#15587). This `continue`
                # used to jump over the post-ingestion check below, and the two other
                # checks sit on lines that carry NO payload — so a stream whose every
                # event was unparseable reached NO wall-clock check at all, and each
                # malformed line reset httpx's per-read bound: the loop ran unbounded
                # (measured still running at 6 s on a 0.2 s budget). A parse failure is
                # still traffic the stream SENT, so it is one more reason to look at
                # the clock, never a reason to skip it.
                if deadline is not None and time.monotonic() > deadline:
                    # `from None`: the parse failure is handled (it is logged above)
                    # and is not the CAUSE of the expiry — chaining it would hang a
                    # "invalid JSON" traceback off a wall-clock timeout.
                    # ⛔ NOT `_silence_detail(events)`: that sentence says the traffic
                    # arrived "inside the budget", and this raise is only reachable
                    # after the deadline, so it contradicted its own frame (#15591
                    # review, round 7).
                    raise _BudgetExpired(
                        messages, _UNPARSEABLE_EVENTS_PAST_DEADLINE) from None
                continue
            # FLATTEN at ingestion (#10727 review, P2): a JSON-RPC BATCH reply
            # arrives as a list in ONE event, while the non-SSE path above already
            # returns a flat list of messages. Appending the list would leave
            # `messages` mixing shapes, and every consumer below — the no-reply
            # guard, the `result` capture and `_emit` — reads per-message dicts.
            # Appending made a batch close `pending` (the loop two lines down
            # unwraps it) and then be declared "no JSON-RPC reply" with the answer
            # in hand. One shape out.
            messages.extend(message if isinstance(message, list) else [message])
            for item in (message if isinstance(message, list) else [message]):
                if isinstance(item, dict) and "id" in item:
                    pending.discard(_id_key(item["id"]))
            if not pending:
                break
            # ⛔ A stream that sends ONLY `data:` events — progress notifications, or
            # a server that never writes a keepalive line — reaches none of the
            # checks above (they are on lines that carry NO payload), so without
            # this the clock would never be evaluated and the claim "both legs are
            # wall clocks" would be false for exactly the long call it protects.
            # Evaluated AFTER ingestion, so a reply in hand still travels out on
            # `_BudgetExpired` instead of being replaced by a timeout.
            if deadline is not None and time.monotonic() > deadline:
                raise _BudgetExpired(messages, _EVENTS_WITHOUT_A_REPLY)
    except httpx.TimeoutException as exc:
        # The idle bound firing MID-STREAM: the events already collected are carried
        # out on the exception, because a timeout must never fabricate an error for
        # an id the server answered (see `_BudgetExpired`).
        raise _BudgetExpired(
            messages, f"the response stream timed out ({redact(str(exc), sent.key)})",
            silence_bound=silence_bound) from exc
    return messages, ""


def _refusal_message(status: int, body: str, sent: Connection) -> str:
    """The named, actionable message for an auth rejection.

    Two distinct states, never conflated: NO credential configured (a client
    fault, fixable without a restart) versus a credential that the server refused
    (a value fault). Classified from `sent` — what THIS request actually carried
    — never from a fresh resolution: a key rotated away between the send and the
    reply must not produce a claim about a request it was not on.
    """
    detail = f"HTTP {status}"
    if body.strip():
        # REDACT before quoting: a server may echo the key it rejected, and this
        # message is written to the harness's transcript and logs. Quoting is the
        # evidence; the VALUE is never part of it.
        detail += f": {redact(body.strip(), sent.key)[:400]}"
    if sent.key is None:
        return (
            f"{REFUSAL_CODE}: the Tortoise MCP endpoint rejected this request "
            f"({detail}) and NO credential resolved in the bridge (checked "
            f"{', '.join(sent.sources)}). The credential is read on EVERY request, "
            f"so writing {sent.sources[-1]} takes effect on the next call: no "
            f"bridge restart, no harness restart. (An exported variable is read "
            f"from the bridge's own environment, which is a snapshot of the "
            f"harness's at spawn — the credential FILE is the live source.)"
        )
    return (
        f"MCP auth rejected ({detail}). The bridge DID send a credential "
        f"resolved from {sent.source} — so the value itself was refused (expired, "
        f"revoked, or for another organization), not missing. Fix the credential "
        f"at its source; the next request picks it up without a restart."
    )


def _origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) for a URL — the ORIGIN, not the endpoint.

    Deliberately coarser than `mcp_client._same_endpoint`: the PATH may differ,
    because `/mcp` → `/mcp/` is the same-origin hop this bridge must keep
    following (#2864). `httpx.URL.port` fills in the scheme's default port, so
    `http://h` and `http://h:80` are one origin.
    """
    parsed = httpx.URL(url)
    return (parsed.scheme.lower(), parsed.host.lower(), parsed.port)


def _same_origin(a: str, b: str) -> bool:
    """True when two URLs share scheme, host and port (path ignored)."""
    try:
        return _origin(a) == _origin(b)
    except (httpx.InvalidURL, ValueError):  # malformed: never assume it is ours
        return False


def _redirect_target(url: str, location: str) -> str | None:
    """The absolute URL a `Location` header names, or None if unusable.

    Relative locations are resolved against the URL that was asked, which is what
    makes a same-origin `/mcp/` hop (a bare path) land on the right host.
    """
    location = (location or "").strip()
    if not location:
        return None
    try:
        return str(httpx.URL(url).join(location))
    except (httpx.InvalidURL, ValueError):
        return None


def _redirect_remedy(target: str, sent: Connection) -> str:
    """Advice that can work for the SOURCE the credential came from."""
    if sent.source and "/" in str(sent.source):
        # A FILE-sourced credential decides its OWN endpoint (co-source, #2369
        # D1.1), so "point TORTOISE_MCP_URL at it" is advice that cannot work: the
        # store's `api_url` wins and the operator repeats the failure forever.
        return (
            f"record {_store_base(target)} as `api_url` in {sent.source} — a stored "
            f"credential takes its endpoint from that same file — or run the bridge "
            f"from a directory whose store already names {target} (that store must "
            f"not be committed: a git-tracked store is IGNORED as repo-controlled, "
            f"#10796)."
        )
    return (
        f"point TORTOISE_MCP_URL at {target} directly so the credential goes out "
        f"on the first hop: the next request picks that up without a restart."
    )


def _redirect_refusal(
    response: httpx.Response, body: str, sent: Connection, target: str,
) -> str:
    """The named refusal for a CROSS-ORIGIN redirect the bridge refused to follow.

    A DISTINCT state, not a variant of the value fault: the credential resolved,
    it was simply never sent, so the value is not what got refused. Asserting
    otherwise is the #10605 defect in mirror image — a message that is accurate
    about the status and useless about the cause.

    AND: the refusal names the delivery that did NOT happen. Following the hop is
    what would have re-sent the JSON-RPC body to `target` (httpx re-issues 307/308
    with the same bytes); refusing it before the second request is what keeps the
    payload and the session headers off a foreign host.
    """
    final = redact(target, sent.key)
    detail = f"HTTP {response.status_code}"
    if body.strip():
        # REDACT FIRST, TRUNCATE SECOND — the order is the property (#1092).
        # Slicing first would cut a credential in half, and `str.replace` cannot
        # match a value it can no longer see whole, so up to `len(key) - 1`
        # characters would reach the harness transcript and the CI log. This site
        # is the reason the rule is stated as a rule and not as a habit: the
        # redirect refusal was added after every sibling site was repaired.
        detail += f": {redact(body.strip(), sent.key)[:400]}"
    return (
        f"{NOT_CARRIED_CODE}: the Tortoise MCP endpoint answered this request "
        f"({detail}) with a redirect to {final}, a DIFFERENT origin, so the bridge "
        f"DID NOT follow it: the JSON-RPC payload and the session headers are never "
        f"replayed to another host, and an Authorization header is deliberately not "
        f"carried across origins — the credential resolved from {sent.source} was "
        f"never sent to {final} and is not what was refused. Fix: "
        f"{_redirect_remedy(final, sent)}"
    )


def _method_redirect_refusal(
    response: httpx.Response, body: str, sent: Connection, target: str,
) -> str:
    """The refusal for a redirect that cannot carry a JSON-RPC POST (301/302/303).

    Not the credential class: nothing was refused, and on a same-origin hop the
    credential WOULD have been carried. Replaying the body on a "moved" status
    would also follow a policy the endpoint never stated — 307/308 is how a server
    says "same request, new URL" — so the hop is refused and named.
    """
    final = redact(target, sent.key)
    detail = f"HTTP {response.status_code}"
    if body.strip():
        # REDACT FIRST, TRUNCATE SECOND — the rule stated on `_redirect_refusal`.
        detail += f": {redact(body.strip(), sent.key)[:400]}"
    return (
        f"MCP endpoint answered {detail} with a redirect to {final}, which this "
        f"bridge does not follow: a JSON-RPC request is a POST, and only 307/308 "
        f"mean 'the same request, at another URL'. Nothing was re-sent. Fix: "
        f"{_redirect_remedy(final, sent)}"
    )


def _headers(connection: Connection, state: dict, payload: Any) -> dict[str, str]:
    """Per-request headers built from the credential resolved for THIS request."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if connection.key:  # a blank resolution is absent, never `Bearer ` + nothing
        headers["Authorization"] = f"Bearer {connection.key}"
    for header_name, header_value in connection.routing_headers:
        headers[header_name] = header_value
    # #8547: the hosted MCP capture door runs SERVER-side, so the host's
    # TORTOISE_CAPTURE must travel with the request as the client-config
    # consent assertion. The bridge is spawned by the harness with the user's
    # configured env, so reading it here is a HOST signal — never one the model
    # can set. Absent/falsy sends nothing, which the server reads as declined.
    from tortoise.capture_consent import (
        CAPTURE_CONSENT_HEADER,
        capture_consent_enabled,
    )
    if capture_consent_enabled():
        headers[CAPTURE_CONSENT_HEADER] = "1"
    # `initialize` STARTS a session: carrying a previous id would make the server
    # answer 404 for a session we just asked to replace, so the one recovery a
    # harness can perform would be permanently impossible.
    starting_session = isinstance(payload, dict) and payload.get("method") == "initialize"
    if state.get("session_id") and not starting_session:
        headers["Mcp-Session-Id"] = state["session_id"]
    if state.get("protocol_version") and not starting_session:
        headers["MCP-Protocol-Version"] = state["protocol_version"]
    return headers


def _inject_graph_argument(payload: Any, connection: Connection) -> Any:
    """Inject an explicit ``graph`` on eligible ``tools/call`` frames (#17318).

    Writes use only an explicit ``write_graph``; reads use only a lone
    ``read_graphs`` entry. Only when the tool is not in ``GRAPH_ARGUMENT_EXCLUDED``
    (#9340) and the caller omitted the argument; omitted-means-default-with-
    disclosure (#10084) is untouched when no project graph is set, and an
    explicitly supplied ``graph`` is never overwritten.
    """
    if isinstance(payload, list):
        return [_inject_graph_argument(item, connection) for item in payload]
    if not isinstance(payload, dict) or payload.get("method") != "tools/call":
        return payload
    params = payload.get("params")
    if not isinstance(params, dict):
        return payload
    tool_name = params.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return payload
    effective_name = tool_name
    if tool_name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        _inner = params.get("arguments")
        if isinstance(_inner, dict) and isinstance(_inner.get("name"), str):
            # Match mcp_v2._lookup_target before choosing the read or write graph.
            effective_name = _inner["name"].strip()
    if effective_name in _project_routing.GRAPH_ARGUMENT_EXCLUDED:
        return payload
    if effective_name in _project_routing.GRAPH_WRITE_TOOL_NAMES:
        graph = connection.project_graph
    else:
        graph = connection.project_read_graph
    if not graph:
        return payload
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict) or "graph" in arguments:
        return payload
    if tool_name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        _inner = arguments.get("arguments")
        if isinstance(_inner, dict) and "graph" in _inner:
            return payload
    new_arguments = dict(arguments)
    new_arguments["graph"] = graph
    new_params = dict(params)
    new_params["arguments"] = new_arguments
    new_payload = dict(payload)
    new_payload["params"] = new_params
    return new_payload


def _reset_session_on_identity_change(state: dict, connection: Connection) -> None:
    """Drop session/protocol handles when the endpoint or principal changes."""
    identity = (connection.url, connection.identity_hash())
    previous = state.get("_connection_identity")
    if previous is not None and previous != identity:
        state["session_id"] = None
        state["protocol_version"] = None
    state["_connection_identity"] = identity


def _redact_any(text: str, *keys: str | None) -> str:
    """Redact against every key that could have been on the wire."""
    for key in keys:
        text = redact(text, key)
    return text


def _redact_message(message: Any, key: str | None) -> Any:
    """`message` with any credential VALUE replaced, at any depth.

    A reply that ANSWERS the request id is relayed to stdout as-is, and a server
    is free to quote the key it rejected inside `error.message`. Every other path
    in this module redacts; this is the one that writes to the harness, so it is
    the one that matters most.
    """
    if not key:
        return message
    if isinstance(message, str):
        return redact(message, key)
    if isinstance(message, dict):
        return {k: _redact_message(v, key) for k, v in message.items()}
    if isinstance(message, list):
        return [_redact_message(item, key) for item in message]
    return message


def _protocol_version_from(result: Any) -> str | None:
    """The protocol version an `initialize` result negotiated, if this is one."""
    if isinstance(result, dict):
        version = result.get("protocolVersion")
        if isinstance(version, str) and version:
            return version
    return None


def _capture_protocol_version(messages: list[Any], state: dict) -> None:
    """Record the protocol version an `initialize` result negotiated.

    Called on EVERY path that relays a reply, including the partial-batch early
    return in `forward()`. That path bypasses the tail of the function, and
    without this call a batched `initialize` whose sibling id went unanswered
    would leave `state["protocol_version"]` unset for the rest of the session, so
    every later request would omit `MCP-Protocol-Version` and the server would
    fall back to its default revision. Idempotent — the tail calls it again.
    """
    for message in messages:
        if isinstance(message, dict) and "result" in message:
            version = _protocol_version_from(message["result"])
            if version:
                state["protocol_version"] = version


def forward(
    client: httpx.Client, state: dict, payload: Any,
    budgets: dict[str, float] | None = None,
) -> list[Any]:
    """Send one client message upstream and return the messages to write back.

    Sequential by design (see the module docstring): one request is fully
    answered before the next line is read, so responses cannot be reordered.

    The credential is resolved ONCE per forwarded message and used for that whole
    exchange — the header AND the refusal's evidence — so the two can never
    describe different resources.

    `budgets` is `resolve_budgets()`'s mapping, passed in so a session resolves it
    once; this message's own leg is chosen from its `method` (#15535).

    BOTH legs run on a WALL CLOCK, and each leg's budget is that clock as well as
    httpx's per-request bound: an idle bound alone never fires on the endpoint's
    shape (an open SSE stream with a keepalive every 15 s), so without the clock a
    hung request is never answered — and because this function is called from a
    SEQUENTIAL stdin loop, one hung request silences every later frame of the
    session. The LONG leg's default is derived from the client's own `callTool`
    budget (3600 s less the diagnostic margin), so a call the client is still
    waiting for is not cut here. ⛔ That is a real change from the old 120 s value,
    which was never a wall clock: it was httpx's per-READ bound, which the 15 s
    keepalive reset forever, so the pre-#15535 bridge did not truncate long calls.
    """
    if budgets is None:
        budgets = resolve_budgets()
    kind = _budget_kind(payload)
    budget = budgets[kind]
    deadline = time.monotonic() + budget
    expected_ids = _request_ids(payload)
    auth_retried = False
    connection = resolve_connection()
    if connection.denial:
        return _errors_for(payload, -32001, connection.denial)
    _reset_session_on_identity_change(state, connection)
    url = connection.url
    body = json.dumps(_inject_graph_argument(payload, connection)).encode()
    hops = 0
    #: The phase bound handed to httpx for the LAST attempt — `min(remaining, cap)`,
    #: not the cap alone. Tracked so an UNDELIVERED timeout can name the bound that
    #: fired instead of a cap that may never have applied (#15544 review).
    phase_bound = _MAX_PHASE_TIMEOUT_S
    #: The READ bound handed to httpx for the LAST attempt (short leg only); see the
    #: assignment inside the loop. `None` before any attempt, and on the call leg.
    read_bound: float | None = None
    try:
        while True:
            # The per-request bound is CUT FROM what REMAINS of the wall clock, so a
            # slow connect cannot leave a fresh full read budget behind it, and a
            # redirect hop cannot restart the clock. ⛔ httpx sets each PHASE to the
            # value handed in — connect, read, write and pool do not share it — so
            # the three short phases get `_MAX_PHASE_TIMEOUT_S` while `read` gets the
            # remainder. Handing the remainder to all four was measured-wrong: a
            # connect that consumed the leg, followed by a read of the same size,
            # put the bridge's named error outside the client's own window.
            #
            # ⛔ AND `read` IS CAPPED BY `_DIAGNOSIS_MARGIN`, not left at the
            # remainder (#15544 review F1, measured). httpx's read bound is
            # per-READ: it restarts from the LAST BYTE, not from the deadline. A
            # keepalive arriving one byte before the deadline therefore bought a
            # FRESH full budget of silence, so a stream that pinged until 39.9 s and
            # then went quiet was answered at ~79.9 s on a 40 s budget — past the
            # client's 60 s, which is Direction 1 (the bridge's named error
            # unreachable) exactly. The short leg's default already reserves this
            # margin (`_CLIENT_REQUEST_BUDGET - _DIAGNOSIS_MARGIN`), so the cap is
            # what makes that arithmetic TRUE instead of nominal: detection lands
            # within one keepalive interval + the write, as `_DEFAULT_HANDSHAKE_TIMEOUT`
            # documents. It caps SILENCE, never total time: the `tools/call` leg's
            # 3580 s budget is unchanged, and a live stream resets the bound on every
            # keepalive (the endpoint pings unconditionally every 15 s).
            remaining = max(deadline - time.monotonic(), _MIN_TIMEOUT_S)
            phase_bound = min(remaining, _MAX_PHASE_TIMEOUT_S)
            silence_cap = None if kind == "call" else _DIAGNOSIS_MARGIN
            phase_timeout = _phase_timeout(remaining, silence_cap)
            #: The READ bound this attempt was actually handed — `min(remaining, cap)`
            #: on the short leg — carried into a read timeout's message so it names the
            #: bound that fired instead of the constant cap (#15544 review). The call
            #: leg has no cap, so it passes `None` and its timeout names the budget,
            #: which is what its `read` bound is cut from.
            read_bound = phase_timeout.read if silence_cap is not None else None
            with client.stream(
                "POST", url, content=body, timeout=phase_timeout,
                headers=_headers(connection, state, payload),
            ) as response:
                session_id = response.headers.get("mcp-session-id")
                if session_id:
                    state["session_id"] = session_id

                if response.status_code in _REDIRECT_STATUSES:
                    # DECIDED HERE, BEFORE A SECOND REQUEST EXISTS. httpx with
                    # `follow_redirects=True` re-issues a 307/308 with the same
                    # body to whatever host the `Location` names (dropping only
                    # `Authorization`), which delivers the JSON-RPC payload and
                    # the session headers to a foreign origin and classifies the
                    # 401 it gets back AFTER the fact — the leak is the delivery,
                    # not the wording (#10727 review, P2; GHSA-5h93-6whr-6q8j).
                    # The client is built with `follow_redirects=False`, so this
                    # is the only place a hop can happen: same-origin 307/308 is
                    # followed, everything else is refused without being sent.
                    text = redact(
                        _read_body(response, deadline).decode("utf-8", "replace"),
                        connection.key)
                    target = _redirect_target(
                        url, response.headers.get("location", ""))
                    if target is None:
                        return _errors_for(
                            payload, -32603,
                            f"MCP endpoint answered HTTP {response.status_code} with "
                            f"no usable Location header — the bridge does not follow "
                            f"a redirect it cannot resolve. Nothing was re-sent.",
                        )
                    if response.status_code not in _METHOD_PRESERVING_REDIRECTS:
                        return _errors_for(
                            payload, -32603,
                            _method_redirect_refusal(
                                response, text, connection, target),
                        )
                    if not _same_origin(url, target):
                        return _errors_for(
                            payload, -32001,
                            _redirect_refusal(
                                response, text, connection, target),
                        )
                    if hops >= _MAX_REDIRECT_HOPS:
                        return _errors_for(
                            payload, -32603,
                            f"MCP endpoint answered {hops + 1} same-origin "
                            f"redirects in a row (last: {redact(target, connection.key)}) "
                            f"— refusing to follow a loop.",
                        )
                    hops += 1
                    url = target
                    continue

                if response.status_code in _AUTH_STATUSES:
                    rejected = _read_body(
                        response, deadline).decode("utf-8", "replace")
                    if (response.status_code == 401 and not auth_retried
                            and connection.credential_kind == "credential_command"):
                        auth_retried = True
                        with contextlib.suppress(Exception):
                            _credential_store.invalidate_credential_command(
                                connection.org_id)
                        connection = resolve_connection()
                        if connection.denial:
                            return _errors_for(payload, -32001, connection.denial)
                        _reset_session_on_identity_change(state, connection)
                        url = connection.url
                        body = json.dumps(_inject_graph_argument(
                            payload, connection)).encode()
                        hops = 0
                        continue
                    return _errors_for(
                        payload, -32001,
                        _refusal_message(response.status_code, rejected, connection),
                    )
                if response.status_code == 404 and state.get("session_id"):
                    expired = state["session_id"]
                    # CLEAR it: the recovery this message asks for is a fresh
                    # `initialize`, and a re-sent dead id would 404 forever.
                    state["session_id"] = None
                    state["protocol_version"] = None
                    return _errors_for(
                        payload, -32002,
                        f"HTTP 404 with Mcp-Session-Id {expired} — the MCP session "
                        f"expired or the endpoint moved. The bridge has dropped that id, "
                        f"so an `initialize` from the harness starts a fresh session.",
                    )
                if response.status_code >= 400:
                    return _errors_for(
                        payload, -32603,
                        f"MCP endpoint returned HTTP {response.status_code}: "
                        f"{redact(_read_body(response, deadline).decode('utf-8', 'replace'), connection.key)[:400]}",
                    )

                messages, snippet = _response_messages(
                    response, expected_ids, connection, deadline,
                    silence_bound=read_bound)
                missing = _unanswered(payload, messages)
                if missing:
                    # A request MUST be answered. A reply with no JSON-RPC message for
                    # it (odd status, unparseable body, an SSE stream carrying only a
                    # notification) would otherwise be written back as NOTHING — the
                    # harness waits forever and the bridge looks merely slow.
                    #
                    # The ANSWERED messages are kept, in order — `_partial_reply` is
                    # the ONE policy for that: whether the stream ended cleanly with an
                    # id missing or was cut by a budget, an id the server answered must
                    # never be reported as unanswered, and an id-less server
                    # notification must never lead the reply.
                    return _partial_reply(
                        payload, messages, -32603,
                        f"the MCP endpoint answered HTTP {response.status_code} with no "
                        f"JSON-RPC reply for id(s) {missing}"
                        + (f": {snippet[:300]}" if snippet.strip() else ""),
                        connection.key, state,
                    )
                break
    except _BudgetExpired as exc:
        # The replies received BEFORE the clock ran out are relayed: dropping them
        # would report "the endpoint did not answer" for an id it did answer, and a
        # client reading that retries a write that already completed.
        return _partial_reply(
            payload, exc.messages, -32603,
            _timeout_message(kind, budget, url, exc.detail, delivered=True,
                             silence_bound=exc.silence_bound),
            connection.key, state,
        )
    except httpx.TimeoutException as exc:
        # A BUDGET THE BRIDGE EXHAUSTED IS STILL A DIAGNOSIS, and it is the one
        # the harness cannot reconstruct: it either emits its own generic -32001
        # or waits out a budget an order of magnitude larger. Naming the leg, the
        # budget and the knob is what makes the next occurrence quotable (#15535).
        #
        # `ConnectTimeout`/`PoolTimeout` are `TimeoutException`s too, and nothing
        # was DELIVERED when they fire: calling a host that never accepted the
        # connection "the bridge's cap, the server may still be working" is the
        # inverse of this module's own complaint (a bridge timeout indistinguishable
        # from a dead endpoint), so the two get different messages.
        undelivered = isinstance(
            exc, (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.WriteTimeout))
        phase = (
            "connect" if isinstance(exc, httpx.ConnectTimeout)
            else "pool" if isinstance(exc, httpx.PoolTimeout)
            else "write"
        )
        return _errors_for(
            payload, -32603,
            _timeout_message(
                kind, budget, url, redact(str(exc), connection.key),
                delivered=not undelivered, phase=phase if undelivered else None,
                silence_bound=read_bound if not undelivered else None,
                phase_bound=phase_bound if undelivered else None),
        )
    except httpx.HTTPError as exc:
        return _errors_for(
            payload, -32603,
            f"MCP transport failure talking to {url}: {redact(str(exc), connection.key)}",
        )

    messages = [_redact_message(message, connection.key) for message in messages]
    _capture_protocol_version(messages, state)
    return messages


def _live_key() -> str | None:
    """The credential that resolves RIGHT NOW, or `None` if resolution fails.

    The FAULT path must not be able to fault. `resolve_connection()` is
    never-raise by construction — `_credential_paths()` swallows an unlocatable
    store, the store read/parse catches EVERY failure (including the
    `RecursionError` a deeply nested store raises), and every warning goes through
    `_warn` — but a handler that calls it unguarded is one future addition away
    from re-raising out of `main()`, and a bridge that dies with a traceback
    writes no JSON-RPC error, so the harness waits forever for an answer it will
    never get. Suppressing here costs a redaction key at worst; it never costs the
    frame.
    """
    try:
        return resolve_connection().key
    except Exception:  # the fault path must not raise
        return None


def main(argv: list[str] | None = None) -> int:
    """Run the bridge until stdin closes. Returns a process exit code."""
    connection = resolve_connection()
    state: dict[str, Any] = {"session_id": None, "protocol_version": None}
    budgets = resolve_budgets()
    _log(f"forwarding stdio → {connection.url}")
    if connection.denial:
        _log(f"credential/trust refusal: {connection.denial}")
    _log(
        f"credential: {connection.source}" if connection.key else
        f"credential: NONE configured (checked {', '.join(connection.sources)}) — "
        f"requests go out unauthenticated and a 401 becomes a named "
        f"{REFUSAL_CODE} refusal"
    )
    _log(f"budgets: handshake/enumeration {budgets['handshake']:g}s "
         f"({_KNOBS['handshake']}), tools/call {budgets['call']:g}s ({_KNOBS['call']})")
    if budgets["handshake"] >= _CLIENT_REQUEST_BUDGET:
        # The arithmetic an operator cannot otherwise see: at or above the client's
        # own budget the CLIENT gives up first, so the named timeout this bridge
        # would write is never read. Say so at startup rather than leaving it to be
        # rediscovered during an outage (#15535).
        _log(f"WARNING: handshake budget {budgets['handshake']:g}s is at or above the "
             f"smallest known client budget {_CLIENT_REQUEST_BUDGET:g}s — a stalled "
             f"handshake/enumeration is abandoned by the CLIENT first, so the "
             f"bridge's own named timeout will not reach it")

    # `follow_redirects=False` IS the security property, not a default: httpx
    # re-issues a cross-origin 307/308 with the SAME body and drops only
    # `Authorization`, so letting the client follow one delivers the JSON-RPC
    # payload and the session headers to whatever host the `Location` names
    # (GHSA-5h93-6whr-6q8j). `forward()` decides each hop itself — same-origin
    # 307/308 only — so the redirect the endpoint really needs (`/mcp` → `/mcp/`,
    # #2864) still works.
    #
    # The client's timeout is the LONG leg: `forward()` overrides it per message
    # with the leg that message belongs to (#15535), so this value only decides
    # what a request that somehow reached the client without one would use.
    with httpx.Client(timeout=budgets["call"], follow_redirects=False) as client:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except ValueError as exc:
                _emit({"jsonrpc": "2.0", "id": None,
                       "error": {"code": -32700,
                                 "message": f"Parse error: "
                                            f"{_redact_any(str(exc), connection.key)}"}})
                continue
            try:
                messages = forward(client, state, payload, budgets)
            except Exception as exc:
                # ANY internal fault is answered, not raised: a bridge that exits
                # on a bad frame leaves the harness waiting with no diagnosis, and
                # the exit is indistinguishable from a crash loop.
                # The START key and the LIVE one: a rotation between the
                # send and the fault means either could be in the text. The live
                # one comes from `_live_key()`, never from a bare
                # `resolve_connection()`: a fault handler that can itself fault
                # re-raises out of `main()`, and the frame it was supposed to
                # answer is answered with a traceback on stderr instead.
                detail = _redact_any(repr(exc), connection.key, _live_key())
                # REDACT FIRST, TRUNCATE SECOND — the sibling line below already
                # does. Slicing the raw stdin line first cut a credential that
                # straddled char 120 in half, and neither `redact` nor
                # `_redact_any` can match a value it can no longer see whole, so
                # up to `len(key) - 1` characters reached stderr.
                quoted = _redact_any(line.strip(), connection.key, _live_key())
                _log(f"internal failure forwarding {quoted[:120]!r}: "
                     f"{detail}")
                messages = _errors_for(
                    payload, -32603, f"MCP bridge internal failure: {detail}")
            for message in messages:
                _emit(message)
    _log("stdin closed — bridge exiting")
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
