"""Alert store — the per-incident lifecycle behind the dual-channel sink.

GitHub issue (agent-visible) + Telegram push (human-visible, absorbed #673),
with the R2 create-once object as the dedup LINEARIZATION POINT:

- ``open_incident`` attempts ``create_if_not_exists`` FIRST. The winner files
  the issue + pushes Telegram and backfills. A 412 loser ADOPTS the winner's
  object: if it carries an issue_number it skips; if it is a placeholder
  (winner died between create and backfill), the adopter becomes the filer via
  the GH-search fallback. The create-then-die window can never leave an
  incident permanently silent.
- Stable key per (kind, org): ``ops/alerts/{KIND}/{org-or-underscore}.json``
  — while the incident is open, repeats reuse it (one issue + one Telegram);
  recovery DELETES it (delete-to-resolve ⇒ a later recurrence is a new
  incident with a new issue number).
- **Alias set for subject-less incidents (#2844):** a platform-scoped incident
  is written by TWO implementations with two spellings — this store uses ``_``,
  the bash DR driver (``.github/scripts/registry-cron.sh``) uses ``global``.
  The R2 object is the dedup LINEARIZATION POINT, so two spellings would mean
  two linearization points: each writer wins its own create-once and files its
  own issue, and a resolve that deletes only one spelling strands the other as
  a stale sentinel carrying a closed issue's number. Every read and delete path
  therefore consults ``PLATFORM_ALIASES``. Subject-scoped incidents keep exactly
  one key — never a sibling subject's (#2375).
- **Reserved subject names (#3402):** `global` and `_` are also legal SUBJECT
  names, so a real subject spelled that way shares a key with the platform
  incident. The two are told apart by the sentinel BODY (``team_id``/``org_id``,
  written by this store and by ``migrate_incident_subject``; the driver's
  platform object carries the field EMPTY), and a reserved subject is WRITTEN
  under ``SUBJECT_ESCAPE`` so the open path has an object the platform sentinel
  does not occupy. Both directions skip the foreign sentinel on read AND delete
  (``_owns_state`` is the one predicate), and the CREATE path skips it too: a
  spelling occupied by another incident's object is never adopted or
  overwritten - the incident moves to its next spelling, and if every spelling is
  foreign the call raises rather than silently claiming DEDUP.
- ``resolve_incident`` closes the issue, pushes a "resolved" Telegram message,
  then deletes the dedup object (delete-to-resolve).
  ``resolve_incident_state`` is the same operation reporting WHICH fact it
  established (:class:`ResolveOutcome`: RESOLVED / ABSENT / SKIPPED_FRESH /
  SKIPPED_WINDOW) — the bool form stays for the callers that only branch on it
  (#3820 cycle-7).
  A close that FAILS is neither announced nor deleted-to-resolve: the failure
  is recorded on the sentinel, the incident stays OPEN, and the failure is
  propagated (``CloseCooldown`` once the bounded retry window is active) so a
  caller cannot read it as a clean resolution (#5143, ADR-011).
- ``incident_open`` is a read-only presence check on the same dedup object —
  no close, no delete — so a caller holding an armed alert window can ask
  whether the incident behind it still exists (#3820 cycle-9 P1). It consults
  the whole alias set, so a platform incident recorded under the legacy
  ``global.json`` spelling (#2844) still reads as on record.
- ``open_incident_state`` is the mirror image on the open side
  (:class:`OpenOutcome`: FILED / DEDUP / SUPPRESSED) — one read of the
  suppression predicate, so a caller that must report WHY nothing was filed
  cannot disagree with the decision the call made (#3820 cycle-8 P2-2).
- **Recovery hysteresis (#3146):** a clear requires ``KindSpec.resolve_streak``
  CONSECUTIVE healthy observations, counted on the incident's own sentinel
  (``healthy_streak``). An unhealthy observation resets the count at the dedup
  path. So a condition flapping around its threshold yields ONE incident per
  flap-suppression window instead of one open/close pair per cycle.
- Suppression: ``ops/suppression.json`` ``{kind: {until: ISO}}`` pauses a kind.
- Pending-push: a Telegram failure writes ``ops/pending-push/``; the daemon
  processes it on its next poll (``retry_pending``).

The store is decoupled from HTTP: the caller injects ``file_issue`` /
``close_issue`` / ``search_open`` / ``push_telegram`` callables (real impls in
``github_issue.py`` + ``telegram_push.py``), so tests use fakes and
MemoryStorage.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable  # noqa: UP035

# `KIND_OWNERS` and the four writer names are re-exported (callers and the
# cross-language contract test import them from HERE), so the writer names carry
# the re-export noqa rather than being deleted as unused.
from tortoise.hosted_coordination import CoordinationUnavailable, check_lease
from tortoise.incident_kinds import (
    KIND_OWNERS,
    WRITER_APP,  # noqa: F401 — re-exported
    WRITER_DRIVER,  # noqa: F401 — re-exported
    WRITER_UNSPECIFIED,
    WRITER_WATCHER,  # noqa: F401 — re-exported
    resolve_streak_for,
)
from tortoise.security import redact_for_publication

logger = logging.getLogger(__name__)

DEDUP_PREFIX = "ops/alerts/"
# #2844: the spellings of a SUBJECT-LESS (platform-scoped) sentinel, one per
# writer. The store writes the canonical first entry; the DR driver writes
# `global`. Both are read and both are deleted — see the module docstring.
PLATFORM_ALIASES = ("_", "global")

#: The suffix that re-keys a REAL subject whose name is a platform spelling
#: (#3402). `global` and `_` are legal subject names (`_validate_org_id` accepts
#: ``[A-Za-z0-9_-]``, and the reconcile path files `RESTORE_DRILL_FAILED` under
#: the literal subject `global`), but each one's subject key IS a platform
#: spelling — one object for two different incidents. ``_alias_states`` keeps
#: them from ADOPTING each other by reading the sentinel BODY; the open path
#: additionally needs an object the platform sentinel does not occupy, and this
#: is it. `#` is outside the id grammar (`_validate_org_id` /
#: `_validate_graph_id`) and outside the `{org}:{graph}` composition, so no
#: subject the product can produce spells this key. Nothing already in R2 is
#: orphaned: a pre-#3402 sentinel at the platform spelling is still READ for this
#: subject whenever its body names it (see ``_keys``).
SUBJECT_ESCAPE = "#subject"
_PENDING_PREFIX = "ops/pending-push/"
_SUPPRESSION_KEY = "ops/suppression.json"

#: The marker this store stamps on the recurrence record it posts when a DEDUPed
#: incident is observed STILL UNHEALTHY (#12243).
#:
#: ⛔ Deliberately NOT the bash driver's exact marker (`OCCURRENCE_MARKER`,
#: `.github/scripts/registry-cron.sh` → `<!-- dr-occurrence -->`). The driver
#: publishes a recurrence NUMBER that it derives by COUNTING its own marked
#: comments, so a second writer posting under the identical marker would inflate
#: a number the driver states as fact. The two markers share the `dr-occurrence`
#: prefix, so one `contains("dr-occurrence")` filter finds every recurrence
#: record whichever writer posted it, while the driver's exact-match count still
#: sees only its own.
OCCURRENCE_MARKER = "<!-- dr-occurrence store -->"
#: The sentinel field holding the UTC date of this store's LAST recurrence
#: record — a RATE BOUND, never a published count. The sentinel is shared with
#: the bash driver, which rewrites it, so any number kept there would be reset by
#: the other writer (the reason the driver counts from the issue: see
#: `registry-cron.sh`, "The count is read from the ISSUE … never from the R2 dedup
#: object"). Nothing in this module derives a recurrence number from this field.
_OCCURRENCE_DAY_FIELD = "last_occurrence_record"

FileIssue = Callable[[str, str], int]      # (title, body) -> issue number
CloseIssue = Callable[[int, str | None], None]
CommentIssue = Callable[[int, str], None]  # (issue number, body) -> None
SearchOpen = Callable[[str, str], list[int]]  # (kind, org_id) -> open issue numbers
PushTelegram = Callable[[str], None]
IssueOpen = Callable[[int], bool]           # (issue number) -> still open?

# ── Resolution authority (#2844 → #3127) ─────────────────────────────────────
# Single-writer principle: for each incident kind, exactly ONE writer's probes
# cover that kind's recovery condition, and only that writer may declare it
# recovered. A writer whose probe does NOT cover the failing dependency must
# never clear it, because "the condition stopped looking true to me" is not
# recovery: it hides a live fault AND leaves no sentinel, so the owner re-files
# on its next run — one duplicate issue + Telegram pair per cycle. Recovery is
# evidence-gated (recovery thresholds / "only the probe that covers the failing
# dependency may clear it" — see docs/adr/ADR-011).
#
# `R2_DOWN` is the case that forced this: the driver tests its OWN head-bucket
# preflight + `/status.storage_error` + a measured pool, while the watcher tests
# only its own reachability probe. That is TWO different failure modes and, since
# #3147, TWO kinds: `R2_DOWN` (the substrate does not answer a probe — owned by
# the WATCHER, whose own R2 read clears it on the next positive poll) and
# `R2_UNLISTABLE` (R2 answers but the pool cannot be listed, `R2_LIST_OK=0` —
# owned by the DRIVER, the only surface that measures the whole pool). Before the
# split the watcher could not distinguish them and so could not clear either,
# which is why ADR-011 had to refuse it the right to close `R2_DOWN` at all.
# Since #8422 the watcher CAN distinguish them — a bucket-level HEAD that answers
# while its own listing read fails is the listing tier, so it FILES
# `R2_UNLISTABLE` instead of mislabelling the fault as unreachability — but it
# still may not CLEAR it: the listing tier's recovery evidence is the driver's
# whole-pool measurement, which no watcher probe makes.
#
# ⛔ The MAP is declared ONCE, in `tortoise/incident_kinds.py` (#4780): each
# kind's `KindSpec.owner`. It is imported above (not restated) so existing
# importers and the cross-language contract test keep their names, and so
# "this kind's resolution authority" has one home to edit. A kind the registry
# declares with `WRITER_UNSPECIFIED` is therefore *deliberately* unspecified,
# not merely absent from the map.
#
# Mirrored in `.github/scripts/registry-cron.sh` (`kind_owner`); the two MUST
# agree — `test_kind_owner_contract_with_driver` pins them.


def kind_owner(kind: str) -> str:
    """The single writer whose probes cover recovery of ``kind``.

    Unlisted kinds return ``WRITER_UNSPECIFIED`` — anyone may clear them, which
    preserves the pre-#3127 behaviour where authority was never contested
    (``SIZE_GUARD_ABORT``, ``DATA_LOSS_CANDIDATE``, ``abuse_suspended``, ...).

    #4780: ``KIND_OWNERS`` is derived from the incident-kind registry, so a kind
    the registry declares with ``WRITER_UNSPECIFIED`` is *deliberately*
    unspecified rather than merely absent.
    """
    return KIND_OWNERS.get(kind, WRITER_UNSPECIFIED)


def _read_json(storage, key: str) -> dict[str, Any]:
    try:
        parsed = json.loads(storage.download(key))
        return parsed if isinstance(parsed, dict) else {}
    except (KeyError, ValueError):
        return {}


def _write_json(storage, key: str, data: dict[str, Any]) -> None:
    payload = json.dumps(data, indent=2).encode("utf-8")
    check_lease()
    storage.upload(key, payload, content_type="application/json")


def _parse_iso(value: Any) -> datetime | None:
    """Best-effort ISO parse — a corrupt/missing timestamp never raises (it simply
    means "no cooldown recorded").

    A naive stamp (written by an older revision) is read as UTC so the close
    cooldown's age arithmetic cannot raise ``TypeError``.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)  # noqa: UP017


def _streak_of(state: dict[str, Any]) -> int:
    """The consecutive-healthy count a sentinel carries (#3146); 0 when absent.

    ``healthy_streak`` is the one spelling both writers use. The driver's
    pre-generalization ``fresh_streak`` (the #4994 POOL_STALE field) is read as a
    fallback for one deploy cycle — an object written by the still-deployed
    driver must not read as "no count" and be cleared a window early.

    A PRESENT ``healthy_streak`` wins even when it is ``0``: the reset writes
    ``healthy_streak = 0``, and letting a leftover ``fresh_streak`` sibling
    override it would resurrect the pre-reset count and clear on a single
    healthy observation — the fabricated recovery the reset exists to prevent
    (review ISSUE 3). This matches the bash twin's
    ``(.healthy_streak // .fresh_streak) // 0``: ``0`` is not null, so it wins,
    and the legacy spelling is consulted only when the new one is ABSENT (or
    explicitly null). A negative count is never a real window, so it reads 0.
    """
    for field in ("healthy_streak", "fresh_streak"):
        if field not in state or state[field] is None:
            continue
        try:
            return max(0, int(state[field]))
        except (TypeError, ValueError):
            continue
    return 0


class CloseCooldown(RuntimeError):
    """Raised when a close is SKIPPED because a recent attempt failed (#5143).

    Not an error condition: the incident is simply still open and the caller
    must keep treating the subject as unresolved, retrying after the bounded
    backoff. Raised as a distinct type so a caller keeps the subject PENDING
    rather than reading a falsy return as "nothing was open", and so the
    containment layers can log it at INFO without a traceback.
    """


class ResolveOutcome(Enum):
    """The three facts a resolve attempt can establish (#3820 cycle-7).

    ``resolve_incident`` squashes these into ``bool`` for its existing
    callers. The analytics sink needs the distinction because its in-process
    state must be driven by WHICH fact holds, not by a guess about what a
    ``False`` meant.

    * ``RESOLVED``      — an incident was open and has been closed + deleted.
    * ``ABSENT``        — no incident to resolve.
    * ``SKIPPED_FRESH`` — an incident is ON RECORD and this attempt left it
                          untouched, for one of two reasons: it was filed
                          at/after the caller's ``before`` bound (fresh), or it
                          is owned by another writer whose probes cover its
                          recovery (#3127), so this caller may not clear it.
                          The caller must stay pending — but the outcome does
                          NOT establish that the incident is LIVE: the
                          authority refusal runs before (and independently of)
                          the issue's liveness, and ``_alias_states`` does not
                          consult the issue state, so a sentinel naming a
                          CLOSED issue is refused as ``SKIPPED_FRESH`` too.
    * ``SKIPPED_WINDOW`` — an incident is ON RECORD and the caller's healthy
                          observation was COUNTED but the recovery window is
                          not yet satisfied (#3146). The incident is still
                          open and the caller must stay PENDING, exactly as for
                          ``SKIPPED_FRESH``; the two are distinguished because
                          only this one establishes that the condition was
                          observed HEALTHY.
    """

    RESOLVED = "resolved"
    ABSENT = "absent"
    SKIPPED_FRESH = "skipped_fresh"
    SKIPPED_WINDOW = "skipped_window"


class OpenOutcome(Enum):
    """The three facts an open attempt can establish (#3820 cycle-8 P2-2).

    ``open_incident`` squashes these into ``bool`` for its existing callers.
    The analytics sink needs the distinction for the SAME reason it needs
    :class:`ResolveOutcome`: its in-process alert gate must be driven by WHICH
    fact holds — "an incident is on record" vs "the kind is paused, so nothing
    was created" — and reading a second, time-dependent predicate to guess it
    disagrees with the first under a concurrent pause withdrawal.

    * ``FILED``      — this call created the dedup object and/or became its
                       filer. An incident IS on record.
    * ``DEDUP``      — the dedup object already carried an issue number. An
                       incident IS on record (not this call's).
    * ``SUPPRESSED`` — ``kind`` is paused in ``ops/suppression.json``: no
                       issue and NO dedup object. Nothing is on record.
    """

    FILED = "filed"
    DEDUP = "dedup"
    SUPPRESSED = "suppressed"


# ── The alert path's OWN health (#3412) ─────────────────────────────────────
# The alert channel cannot report its own silence. `_become_filer`'s fail-closed
# branch (#3029) DEFERS a filing when the GitHub SEARCH fails — correct, a failed
# search is not "no incident" — and logs at ERROR, which nothing but a human
# tailing app logs ever reads. So a persistent search failure (the search API's
# own ~30 req/min quota exhausting under a per-graph incident burst) leaves the
# whole app-side alert path DEAF while every heartbeat stays healthy, and
# `ALERTER_DOWN` had no writer for exactly that reason (#3033).
#
# This is that writer's input: the deferral is recorded here, in the process
# that serves `/v1/internal/backups/status`, and published as `.alert_deferred`.
#
# ⛔ PROCESS-LOCAL, deliberately — three properties, each a decision:
#   * The counters live in the same memory as the `/status` reader. The hosted
#     app is ONE machine (`fly.toml`: `min_machines_running = 1` over a
#     single-attach volume), so there is no second process whose deferrals this
#     block could miss.
#   * NOT durable (no R2 write). The object store is one of the dependencies
#     whose failure this signal must not depend on, and a per-poll write would
#     put a write path in the channel being measured — a deferral recurs on every
#     poll while the search is down.
#   * A deploy resets it, so `last_at` is `None` on a fresh process. That is
#     published as `age_s: null`, which never FILES and is NOT by itself read as
#     "recovered" — which is why this block also publishes `uptime_s` (see
#     `_ALERT_PATH_BOOT_AT` below): the driver clears an incident on a null age
#     only once the process has been up a whole observation cycle having deferred
#     NOTHING (`count: 0`). Same device, same reason, as the #3944
#     analytics-heartbeat precedent.
_ALERT_PATH_LOCK = threading.Lock()

#: When this PROCESS booted. ``age_s`` is a last-DEFERRAL stamp, so a freshly
#: deployed process reports ``age_s: null`` whether its channel is healthy or
#: deaf — and the counters are per-process while the app redeploys on every push
#: that touches ``tortoise/**``, so a process that boots WHILE an `ALERTER_DOWN`
#: is open would otherwise strand that incident OPEN for ever: it never records a
#: deferral, so there is no age to age out. ``uptime_s`` is what lets the driver
#: tell "no deferral YET" (a cold start — change nothing) from "nothing has
#: needed filing for a whole observation cycle" (healthy — clear it). Same device
#: and same reason as ``_analytics_heartbeat_block``'s ``uptime_s``.
_ALERT_PATH_BOOT_AT = datetime.now(timezone.utc)  # noqa: UP017

#: How many watcher polls a deferral stays "recent". The window's DERIVATION, so
#: the published number and the cadence it exists to cover cannot disagree.
ALERT_DEFERRED_WINDOW_POLLS = 3

#: The window inside which a deferred filing means the alert path is CURRENTLY
#: degraded. Published on `/status` beside the counters so the driver compares
#: against the app's own number rather than a second copy that can drift — the
#: same reason `_analytics_heartbeat_block` publishes `silent_threshold_s`
#: (derived there as `3 * period`, for the same reason).
#:
#: The LIVE window is `ALERT_DEFERRED_WINDOW_POLLS * watcher_poll_seconds`, which
#: `alert_path_health` derives from the running config. This constant is the
#: FALLBACK for a caller that cannot supply the cadence — a `ConfigError`
#: deployment, or a direct SDK call — i.e. 3 x the 600 s default = 30 min.
#:
#: ⛔ Do NOT pin the published number to this constant and read the coverage as a
#: guarantee. `BACKUP_WATCHER_POLL_SECONDS` is operator-settable
#: (`backup_config.py`), so a fixed 1800 s stops covering the inter-recording gap
#: the moment that knob exceeds 600 s — and a deferral from a STILL-deaf channel
#: then ages past the window, which the driver reads as RECOVERY: it closes the
#: incident and deletes its dedup sentinel. Same shape as the watcher's grace
#: window, which `backup_watcher` states as a CONFIGURATION invariant, not a
#: guarantee (#15957 review).
ALERT_DEFERRED_WINDOW_S = 1800.0

#: Bound on the reported `kinds` map. `kind` reaches this module as a plain
#: string argument, so an unbounded map would be caller-supplied memory growth;
#: overflow folds into one shared entry, exactly like the telemetry marker cap.
_ALERT_DEFERRED_MAX_KINDS = 12
_ALERT_DEFERRED_OTHER = "+other"

_alert_deferred: dict[str, Any] = {
    "count": 0, "last_at": None, "kinds": {},
    "last_error": None, "last_error_status": None,
}


def record_deferred_filing(
    kind: str, *, error: BaseException | None = None, now: datetime | None = None,
) -> None:
    """Record that the alert path DEFERRED filing an incident (#3412).

    Called from the TWO branches of `AlertStore._become_filer` that defer — the
    failing SEARCH branch (#3029 fail-closed: a failed search is not "no
    incident") and the refused-CREATE branch (a search can succeed while every
    WRITE 403s, because `search` / `issues: write` / `Contents: write` are
    separately granted) — and never raises: this is a health sample taken while
    the alert channel is already broken, so it must not become a new failure mode
    of the caller. Both call sites record BEFORE their sentinel write, so a
    storage failure there cannot also swallow the signal.
    """
    stamp = now or datetime.now(timezone.utc)  # noqa: UP017
    with _ALERT_PATH_LOCK:
        _alert_deferred["count"] += 1
        _alert_deferred["last_at"] = stamp
        kinds: dict[str, int] = _alert_deferred["kinds"]
        if kind in kinds:
            kinds[kind] += 1
        elif len(kinds) < _ALERT_DEFERRED_MAX_KINDS:
            kinds[kind] = 1
        else:
            kinds[_ALERT_DEFERRED_OTHER] = kinds.get(_ALERT_DEFERRED_OTHER, 0) + 1
        # ONLY the exception's TYPE name. Its text is published into a public
        # GitHub issue body, and a GitHub error's text carries the request URL
        # and can carry credential fragments.
        #
        # ⛔ The TYPE NAME ALONE IS NOT WHAT TRIAGE NEEDS, and this comment used
        # to claim otherwise: `github_issue._request` wraps EVERY GitHub failure
        # into one type — `HTTPError` and `URLError` alike become
        # `GithubApiError` — so a 401 (expired PAT), a 403/429 (search quota) and
        # a transport failure all publish the SAME `last_error` string. The
        # datum that separates those remedies is the HTTP status, and it is the
        # `status` attribute the exception already carries (#15957 review).
        # Publishing it as an INT keeps the invariant above: a number cannot
        # carry a URL or a credential fragment.
        if error is not None:
            _alert_deferred["last_error"] = type(error).__name__
            status = getattr(error, "status", None)
            # ⛔ The PAIR is written together (#15957 review). Writing the status
            # only when it is an int let a status-less fault INHERIT the
            # previous one, so `/status` published `RuntimeError` beside `401`
            # and the driver filed the expired-PAT remedy for a JSON decode
            # error. `None` means "this fault carried no HTTP status" — and a
            # real producer does emit that shape (`github_issue._request` lets a
            # non-JSON 200 raise `JSONDecodeError`, and a missing `number` key
            # raises `KeyError`, both outside the HTTPError/URLError handlers).
            _alert_deferred["last_error_status"] = (
                status if isinstance(status, int) and not isinstance(status, bool) else None)


def alert_path_health(
    now: datetime | None = None,
    watcher_poll_seconds: float | None = None,
) -> dict[str, Any]:
    """The `.alert_deferred` block of `GET /v1/internal/backups/status` (#3412).

    ``count``/``last_at``/``kinds`` are since process start (see the module
    comment above for why that is the honest scope); ``age_s`` is the measurement
    the DR driver decides on, and ``window_s`` is this module's own answer to
    "how recent is still degraded", published so the two sides cannot drift.

    ``age_s`` is ``None`` until a deferral is recorded — there is no fabricated
    boot seed, and a clamp keeps a concurrent record from publishing a negative
    age (which the driver would read as nonsense).

    ``window_s`` is derived from the LIVE watcher cadence when the caller can
    supply it, because the window exists to exceed the inter-recording gap and
    that gap is the operator's ``BACKUP_WATCHER_POLL_SECONDS``, not a constant
    (#15957 review). An unusable cadence falls back to the declared default.
    """
    with _ALERT_PATH_LOCK:
        count = _alert_deferred["count"]
        last = _alert_deferred["last_at"]
        kinds = dict(_alert_deferred["kinds"])
        last_error = _alert_deferred["last_error"]
        last_error_status = _alert_deferred["last_error_status"]
    age_s = None
    ref = now or datetime.now(timezone.utc)  # noqa: UP017
    if last is not None:
        age_s = max(0.0, (ref - last).total_seconds())
    # A non-positive, non-numeric or absurd cadence is UNUSABLE, not a window of
    # 0: this number decides whether the driver FILES or RESOLVES, so bad input
    # falls back to the declared default — never to 0, which would read as
    # "never degraded" (the fail-open direction). A NaN/inf fails both bounds.
    window_s = ALERT_DEFERRED_WINDOW_S
    if watcher_poll_seconds is not None:
        try:
            poll = float(watcher_poll_seconds)
        except (TypeError, ValueError):
            poll = 0.0
        if 0 < poll <= 86400:
            window_s = ALERT_DEFERRED_WINDOW_POLLS * poll
    return {
        "count": count,
        "last_at": last.isoformat() if last is not None else None,
        "age_s": age_s,
        "kinds": kinds,
        "last_error": last_error,
        # The numeric discriminator the triage guidance actually keys on, for
        # the reason stated at the write site. `None` when the app never saw an
        # HTTP status (a non-GitHub fault, or no deferral yet) — unmeasured,
        # never "fine".
        "last_error_status": last_error_status,
        "window_s": window_s,
        # How long THIS process has been up. `age_s: null` is ambiguous on its
        # own — see `_ALERT_PATH_BOOT_AT` — and this is what resolves it.
        "uptime_s": max(0.0, (ref - _ALERT_PATH_BOOT_AT).total_seconds()),
    }


def reset_alert_path_health_for_tests() -> None:
    """Drop the process-wide counters — the alert-path twin of
    `alert_channel.reset_memory_storage_for_tests`.

    A test that forces a search failure would otherwise leave every later test
    in the same pytest process reading a non-empty `/status` block.
    """
    with _ALERT_PATH_LOCK:
        # ⛔ NO `.update(` here: `tools/sdk_privatise.py --check` ratchets on
        # untyped `.update(`/`.query(`/`.delete(` RECEIVERS and cannot tell a
        # dict from a graph client, so a dict `update` reads as new untyped
        # surface debt (measured: surface-guard red on this line).
        _alert_deferred["count"] = 0
        _alert_deferred["last_at"] = None
        _alert_deferred["kinds"] = {}
        _alert_deferred["last_error"] = None
        _alert_deferred["last_error_status"] = None


def incident_is_on_record(fact: OpenOutcome) -> bool:
    """True iff ``fact`` means an incident IS on record (#4781).

    The SINGLE source of the on-record rule — ``FILED`` and ``DEDUP`` each left
    the create-once object behind, so an incident exists; ``SUPPRESSED`` created
    nothing. It lives here, beside :class:`OpenOutcome`, because it is a pure
    function of the store's own fact and nothing else: both call sites already
    depend on this module, and the enum's docstring is where "on record" is
    defined. ``operator_alert.file_operator_incident`` and
    ``hosted_api._analytics_open_incident`` route through it instead of each
    writing ``is not SUPPRESSED`` (the duplicate rule that drifted in #3820,
    deduplicated in #4781).

    A total function of the enum, not a ``in (FILED, DEDUP)`` membership list,
    so a fourth fact added to :class:`OpenOutcome` is classified by the same
    rule and cannot be silently omitted from one of the copies.
    """
    return fact is not OpenOutcome.SUPPRESSED


class AlertStore:
    """Per-incident alert lifecycle over a BackupStorage (R2 create-once)."""

    def __init__(
        self,
        storage,
        *,
        file_issue: FileIssue,
        close_issue: CloseIssue,
        search_open: SearchOpen,
        push_telegram: PushTelegram,
        issue_open: IssueOpen | None = None,
        comment_issue: CommentIssue | None = None,
        default_writer: str = WRITER_UNSPECIFIED,
        repo: str,
        assignee: str | None = None,
        now: datetime | None = None,
        close_cooldown_min: float = 60.0,
    ) -> None:
        self._storage = storage
        self._file = file_issue
        self._close = close_issue
        # #12243: the recurrence record's ONE egress. Optional: absent means "no
        # comment channel configured", which is exactly the pre-#12243 behaviour
        # (DEDUP posts nothing), so every existing construction site — tests
        # included — keeps working unchanged.
        self._comment = comment_issue
        self._search = search_open
        self._push = push_telegram
        # #3127: authoritative per-issue state reader. Preferred over the
        # GH-search result: search is rate limited (~30/min) and matches titles
        # heuristically, so "absent from the results" is not proof of closure.
        # Absent → never distrust a sentinel (no re-filing on an unverifiable
        # sentinel), which keeps test/embedding callers unchanged.
        self._issue_open = issue_open
        # #3127: the writer this instance acts as. Declared once per construction
        # site (the watcher's store is built with writer="watcher") so every
        # resolve call inherits the authority check without a per-call argument.
        self._writer = default_writer
        self._repo = repo
        self._assignee = assignee
        self._now = now or (lambda: datetime.now(timezone.utc))  # noqa: UP017
        # #5143: bounded retry — a failed issue-close is left alone for this long
        # before it is attempted again (ADR-011: the next healthy run closes it).
        # One attempt per window also bounds the write burst: a permanently
        # failing close would otherwise be retried every poll (2 GitHub writes
        # each, plus a duplicate audit comment because the comment POST precedes
        # the state PATCH) with no cap.
        self._close_cooldown_min = close_cooldown_min

    def _clock(self) -> datetime:
        """Current time — evaluated per call so time-based suppression expires
        correctly on a long-lived store (review P2-6)."""
        return self._now() if callable(self._now) else self._now

    # ── helpers ─────────────────────────────────────────────────────────────
    def _keys(self, kind: str, org_id: str) -> tuple[str, ...]:
        """Every sentinel key that can hold THIS incident (#2844).

        Subject-scoped: exactly one key — never a sibling subject's, and never
        the platform-scoped sentinel (the #2375 subject-scoping invariant).
        Platform-scoped: one per writer spelling.

        The one subject that needs MORE than one key is a real subject whose
        NAME is a platform spelling (#3402): its own spelling belongs to the
        platform incident, so it is written under ``SUBJECT_ESCAPE`` and the
        platform spelling is read as well, for a sentinel this same real subject
        wrote before the escape existed.
        """
        if org_id:
            own = f"{DEDUP_PREFIX}{kind}/{org_id}.json"
            if org_id in PLATFORM_ALIASES:
                # #3402: this subject's OWN spelling is also the PLATFORM's, so
                # the store writes the escaped spelling and reads the platform
                # one too — that is where a pre-#3402 sentinel for this same
                # real subject lives, and orphaning it would file a duplicate.
                return (f"{DEDUP_PREFIX}{kind}/{org_id}{SUBJECT_ESCAPE}.json", own)
            return (own,)
        return tuple(f"{DEDUP_PREFIX}{kind}/{alias}.json" for alias in PLATFORM_ALIASES)

    def _key(self, kind: str, org_id: str) -> str:
        """The canonical key this store WRITES (the first alias)."""
        # NOTE: the subject is used verbatim (only an EMPTY one becomes "_"), so
        # the literal subject "global" is a DIFFERENT incident from the platform
        # "_" — the restore-drill path files exactly that, and a resolver asked to
        # clear a `global` object must pass "global", not "" (cycle-3 review P2).
        # Since #3402 that incident's WRITE key is the escaped spelling, because
        # the platform `global.json` spelling is the driver's legacy alias.
        return self._keys(kind, org_id)[0]

    @staticmethod
    def _owns_state(org_id: str, state: dict[str, Any]) -> bool:
        """Does this sentinel BODY belong to ``org_id``'s incident? (#3402)

        ONE authority for the body predicate. `_alias_states` (read/delete) and
        the create-once path (`open_incident_state`) must give the SAME answer —
        an object one of them skips and the other adopts is how the incident
        being fixed gets inverted: the create path would take (and then
        overwrite) another incident's sentinel, which on the platform side means
        never filing the platform incident at all.

        The rule:

        * the PLATFORM incident owns a sentinel that names NO subject — the field
          is absent (pre-#2844) or empty (`""`, what every writer stamps since
          #3402);
        * a RESERVED subject name (`global`/`_`) owns only a sentinel that names
          IT, because its spelling is also the platform's;
        * any other subject owns its own spelling outright — no other incident can
          spell it, so a sentinel there that predates the field is still its own.

        "Names" means a NON-EMPTY STRING (`_named`): a body carrying `team_id: 0`,
        `false`, `[]`, `{}` or `true` names nobody, so the platform owns it. The
        bash mirror (`body_subject`, driver case 67b) applies the same test —
        without it the two writers split on exactly the bodies a foreign or
        hand-edited writer produces.
        """
        if not state:
            # An EMPTY body claims nothing. Callers own the "absent" case (a
            # missing object is not a foreign claimant), so the predicate answers
            # "owns nothing" — the direction that cannot take another incident's
            # object by accident. The bash mirror answers the same (case 67b).
            return False

        def _named(value: object) -> str:
            # ONLY a non-empty STRING names a subject (#3402 review): a body
            # carrying `team_id: 0` / `false` / `[]` / `{}` names nobody, and so
            # does a non-string truthy value such as `true`.
            #
            # Python's `or` alone is NOT that rule, which is why this is spelled
            # out: it short-circuits on any TRUTHY value (`{"team_id": true,
            # "org_id": "x"}` would name `true` here and `x` in the driver) and
            # falls through on any FALSY one. The bash mirror (`body_subject`,
            # case 67b) applies the same string-only test, so the two writers
            # cannot disagree about one body.
            return value if isinstance(value, str) else ""

        body_subject = _named(state.get("team_id")) or _named(state.get("org_id"))
        if org_id == "":
            return not body_subject
        if org_id in PLATFORM_ALIASES:
            return body_subject == org_id
        return True

    def _alias_states(self, kind: str, org_id: str) -> list[tuple[str, dict[str, Any]]]:
        """Every sentinel that currently exists for this incident.

        The KEY alone cannot tell two incidents apart when a real subject is
        named a platform spelling, so the sentinel BODY decides (#3402) —
        `_owns_state` is that predicate, and this method is its only reader.
        Each direction SKIPS a foreign sentinel instead of adopting it — adoption
        is not the harmless half: `resolve_incident` deletes what this returns,
        so pre-fix a real subject named `global` closed the unrelated platform
        issue and deleted its sentinel.
        """
        out: list[tuple[str, dict[str, Any]]] = []
        for k in self._keys(kind, org_id):
            state = _read_json(self._storage, k)
            if not state:
                continue
            if not self._owns_state(org_id, state):
                continue
            out.append((k, state))
        return out

    def _suppressed(self, kind: str) -> bool:
        supp = _read_json(self._storage, _SUPPRESSION_KEY)
        until = supp.get(kind, {}).get("until")
        if not until:
            return False
        try:
            return self._clock() < datetime.fromisoformat(until)
        except ValueError:
            return False

    def _title(self, kind: str, org_id: str, detail: dict) -> str:
        org = f" — {org_id}" if org_id else ""
        age = detail.get("age") or detail.get("age_minutes") or ""
        return redact_for_publication(
            f"[DR] {kind}{org}" + (f" — last backup {age}" if age else ""))

    def _body(self, kind: str, org_id: str, detail: dict) -> str:
        # #3293: this body is filed as a PUBLIC GitHub issue, so the app-
        # controlled half of it — the ``detail`` dict, which callers fill from
        # exception text (``{"error": str(e)}``) — is scrubbed AT THIS BOUNDARY
        # rather than trusted to every caller. The bash DR drivers
        # (``.github/scripts/registry-cron.sh``) redact for the same reason; the
        # placement is deliberate ("the last point before publication, so a
        # future caller cannot" publish unredacted text). The static template
        # around the dump is not scrubbed — it is ours, not a caller's.
        #
        # ``redact_paths=False``: the detail LEANS on ``backup_key``, which is a
        # filesystem path (``backups/<team>/data/…/dump.enc``). The default
        # boundary's path rules would rewrite ``/team/data/…`` to ``/***`` and
        # destroy the one field triage needs (#3293 review). Credential SHAPES
        # are still scrubbed; only path interning is skipped.
        safe_detail = redact_for_publication(
            json.dumps(detail, indent=2), redact_paths=False)
        return (
            f"**Incident kind:** {kind}\n"
            f"**Team:** {redact_for_publication(org_id) or '(platform)'}\n"
            f"**Detail:** ```{safe_detail}```\n\n"
            f"Runbook: `docs/ops/registry-backup-dr.md` — triage table by kind."
        )

    def _telegram_text(self, kind: str, org_id: str, detail: dict, issue_number: int | None) -> str:
        org = f" ({org_id})" if org_id else ""
        issue = f" — issue #{issue_number}" if issue_number else ""
        # #14407: a caller may carry a SHORT, message-free context token into the
        # human text (``detail["context"]`` — e.g. ``rule=point_create count=600``
        # for an abuse incident). Before this, an alert routed through the store
        # lost the one line a triager needs, so callers kept a second, per-
        # detection push path alive to preserve it — the split that produced the
        # unattributable alerts this issue is about. The vocabulary is the
        # CALLER's obligation (a closed token set, never free text); this seam
        # only guarantees the same publication boundary as every other sink.
        context = detail.get("context")
        context = f" — {context}" if isinstance(context, str) and context.strip() else ""
        # #3293: same boundary rule as ``_body``. A detail IS carried today —
        # the caller's short ``context`` token above — and it is carried INTO the
        # scrub below, so a caller that puts something publication-unsafe in that
        # token is redacted here rather than published. The obligation not to put
        # free text there is the CALLER's (a closed vocabulary); this sink
        # guarantees the boundary, not the vocabulary.
        return redact_for_publication(f"🚨 DR alert: {kind}{org}{context}{issue}")

    # ── incident lifecycle ──────────────────────────────────────────────────
    def suppression_active(self, kind: str) -> bool:
        """Whether ``kind`` is currently paused (``ops/suppression.json``).

        A public, read-only view of the suppression gate ``open_incident``
        applies. It exists because ``open_incident``'s ``False`` return is
        AMBIGUOUS — a dedup hit (the object already exists) and a suppressed
        kind (no issue and no dedup object at all) both produce it — so a
        caller that must explain WHY nothing was filed asks the store instead
        of inferring a reason from the boolean (#3820 cycle-6 P2-1).

        Retained for compatibility, but a caller reporting the REASON should
        prefer :meth:`open_incident_state`: this predicate is time-dependent,
        so asking it at a SECOND instant can disagree with the decision
        ``open_incident`` already made (#3820 cycle-8 P2-2).
        """
        return self._suppressed(kind)

    def incident_open(self, kind: str, org_id: str = "") -> bool:
        """Whether a dedup object for ``(kind, org_id)`` is ON RECORD.

        A read-only PRESENCE check: no close, no delete, no GitHub/Telegram
        egress. It exists so a caller that must decide whether an armed window
        still has an incident behind it can ask the store instead of assuming
        one (#3820 cycle-9 P1). A placeholder (the winner died between create
        and backfill) counts as on record — the adopter will file it. Anything
        unreadable/absent is ``False``.

        Read across the whole ALIAS SET (#2844), so a platform incident the DR
        driver recorded under the legacy ``global.json`` spelling is still on
        record — a single-key read would report a live incident as absent.
        """
        return bool(self._alias_states(kind, org_id))

    def migrate_incident_subject(self, kind: str, new_subject: str,
                                 legacy_subject: str) -> bool:
        """Re-key a LIVE incident's dedup sentinel to a new subject (#14407).

        Abuse subjects became rule-scoped in #14407, so a pre-#14407 sentinel
        filed under the bare ``{org}`` spelling is invisible to the new
        ``{org}:{rule}`` key and the first recurrence would file a SECOND issue
        for one condition — the #2844 alias defect (two spellings, two
        create-once points, a resolve that strands one). One such incident is
        MEASURED on record (#10576), so this is a migration step.

        Adoption MOVES THE KEY, not the deduped thing: the scoped sentinel takes
        over the legacy incident's ``issue_number`` — so the scoped key becomes
        the one dedup linearisation point that every later
        ``open_incident_state`` and ``resolve_incident_state`` uses — and the
        legacy object is released WITHOUT closing its issue, which is live and
        continues under the new key. Moving the SUBJECT instead (what this call
        replaces) re-created the cross-rule coupling the scoped key exists to
        remove: a shared subject lets the first rule to fire own the record for
        the other rule's whole lifecycle, so one rule's clean window could close
        the other's incident.

        Never raises and never blocks the caller: returns ``False`` when there
        is nothing to move (no legacy object, no issue number, or the scoped key
        already holds one). The caller's fallback is to file under the scoped key
        — a duplicate issue is visible, a silently stranded sentinel is not.
        """
        try:
            new_key = self._key(kind, new_subject)
            # Read the legacy sentinel through the SAME body-discriminated alias
            # set the caller located it with (`incident_record`), never through
            # `_key()` alone (#3402 review): for a legacy subject whose NAME is a
            # platform spelling, the pre-#3402 object lives at the platform
            # spelling, which `_key()` no longer names — so a `_key()` read would
            # report "nothing to move" and the caller would file a duplicate.
            legacy_states = [
                (k, s) for k, s in self._alias_states(kind, legacy_subject)
                if s.get("issue_number")
            ]
            if not legacy_states:
                return False
            legacy_key, legacy = legacy_states[0]
            if new_key == legacy_key:
                return False
            number = legacy.get("issue_number")
            if _read_json(self._storage, new_key):
                return False
            state = dict(legacy)
            # The subject this sentinel serves is now the scoped one. Both spellings
            # are written because a sentinel from either writer version must stay
            # recognisable (see the platform-scoping guard in `_alias_states`).
            state["org_id"] = new_subject
            state["team_id"] = new_subject
            # ONE OWNER, or the legacy issue ends up claimed twice — the #2844
            # alias class this migration exists to remove, with the harm landing on
            # exactly the org #10576 describes: two rules of one org can fire
            # concurrently (the abuse pool is 4 workers; `_claim_notify` serialises
            # only the SAME rule), and two scoped sentinels naming ONE issue means
            # one rule's episode end closes the issue the other rule is tracked by
            # (`_issue_is_live` false → it re-files), i.e. a `✅` for a rule that is
            # still breaching.
            #
            # `create_if_not_exists` on the SCOPED key cannot serialise that: the
            # racers write DIFFERENT scoped keys from one shared legacy object, and
            # `delete` is idempotent on both substrates, so a read-then-delete
            # "claim check" lets both claim. The linearisation point is therefore a
            # per-ISSUE claim object, created once atomically: only the migrator
            # that creates it may move the sentinel (and no lock is needed, so no
            # R2 round trip is held under one).
            #
            # DECLARED RESIDUAL: the claim has no expiry — `create_if_not_exists`
            # has no conditional-expiry primitive — so a migrator killed between the
            # claim and its rollback/success (OOM or SIGKILL on the abuse pool is a
            # real event) leaves the claim behind and that issue can never be
            # migrated again. The harm is the documented fallback, never a mute: the
            # caller files under the scoped key (a visible duplicate) while the
            # legacy incident stays OPEN for the runbook's manual close.
            claim_key = f"ops/alerts/.migrating/{kind}/{number}.json"
            try:
                check_lease()
                won = self._storage.create_if_not_exists(
                    claim_key,
                    json.dumps({"subject": new_subject,
                                "legacy": legacy_subject}).encode())
            except CoordinationUnavailable:
                raise
            except Exception as e:  # noqa: BLE001, RUF100 — treat as not-won
                logger.warning("dedup: could not claim the migration of %s/%s "
                               "(%s) — the caller files under the new subject",
                               kind, legacy_subject, e)
                return False
            if not won:
                # Another migrator already owns this issue: nothing to move, and a
                # scoped sentinel here would be a second claim.
                return False
            try:
                check_lease()
                if not self._storage.create_if_not_exists(
                        new_key, json.dumps(state).encode()):
                    # Nothing of ours was created here (another writer owns the
                    # scoped key), so only the CLAIM is released: leaving it would
                    # permanently block any later migration of this issue number
                    # and strand the legacy sentinel — a permanent #2844 alias.
                    self._discard_migration(claim_key, kind, new_subject)
                    return False
                try:
                    check_lease()
                    self._storage.delete(legacy_key)
                except CoordinationUnavailable:
                    raise
                except Exception as e:  # noqa: BLE001, RUF100
                    raise RuntimeError(f"legacy release failed: {e}") from e
                # THE SUCCESS PATH RELEASES THE CLAIM TOO (#14407 review). The claim
                # has no expiry, so keeping it after a COMPLETED migration would leak
                # one object per migrated issue AND permanently block any later
                # migration of that issue number — the same permanent-#2844-alias
                # state the two branches above were fixed to avoid, reachable the
                # moment the legacy object reappears (an R2/DR restore brings back the
                # pre-migration `{org}.json`). A second attempt now finds a scoped key
                # already present and takes the "nothing of ours" branch above, which
                # is the correct, idempotent outcome.
                self._discard_migration(claim_key, kind, new_subject)
                return True
            except CoordinationUnavailable:
                raise
            except Exception as e:  # noqa: BLE001, RUF100
                # ROLL BACK everything this call created. Leaving the scoped key in
                # place (or the claim behind) would strand the incident under TWO
                # spellings — the legacy object is the adoption SOURCE, not inert.
                self._discard_migration(new_key, kind, new_subject)
                self._discard_migration(claim_key, kind, new_subject)
                logger.warning(
                    "dedup: %s/%s could not be moved to %s (%s) — the migration "
                    "was rolled back; the incident stays under its legacy spelling",
                    kind, legacy_subject, new_subject, e)
                return False
        except CoordinationUnavailable:
            raise
        except Exception as e:  # noqa: BLE001, RUF100 — adoption is best-effort
            logger.warning(
                "dedup: %s/%s could not be migrated to %s (%s) — the caller files "
                "under the new subject", kind, legacy_subject, new_subject, e)
            return False

    def _discard_migration(self, key: str, kind: str, subject: str) -> None:
        """Roll back a migration's scoped key (#14407) — best-effort, never raises.

        A migration that cannot release the legacy object must leave ONE claimant,
        not two: the scoped key is deleted so the incident stays under its legacy
        spelling until the next attempt.
        """
        try:
            check_lease()
            self._storage.delete(key)
        except CoordinationUnavailable:
            raise
        except Exception as e:  # noqa: BLE001, RUF100
            logger.warning(
                "dedup: %s/%s could not be rolled back (%s) — a second claimant "
                "for that issue may exist; check `open_subjects(%r)`",
                kind, subject, e, kind)

    def incident_record(self, kind: str, org_id: str = "") -> dict[str, Any]:
        """The sentinel this store tracks for ``(kind, org_id)``, or ``{}`` (#14407).

        A read-only view for a caller that must REFER to an incident it did not
        just create — the abuse path needs the issue number on the ``DEDUP``
        outcome so a bounded re-alarm can name the open incident instead of
        paging with no reference at all. Returning the same dict the dedup path
        reads keeps "what is on record" one answer; it is a snapshot, never an
        authority (nothing here may be written back).
        """
        states = self._alias_states(kind, org_id)
        return states[0][1] if states else {}

    def open_incident(self, kind: str, org_id: str = "", detail: dict | None = None,
                      writer: str | None = None) -> bool:
        """Open (or re-use) an incident. True if this call is the filer.

        The BOOL contract is preserved deliberately (#3820 cycle-8):
        ``backup_watcher.py`` and the drill endpoints branch on the boolean,
        and returning a truthy :class:`OpenOutcome` here would read every
        branch as success. The tri-state fact lives in
        :meth:`open_incident_state`; this is its ``is FILED``.
        """
        return (
            self.open_incident_state(kind, org_id, detail, writer) is OpenOutcome.FILED
        )

    def open_incident_state(self, kind: str, org_id: str = "",
                            detail: dict | None = None,
                            writer: str | None = None) -> OpenOutcome:
        """Open (or re-use) an incident, reporting WHICH fact was established.

        ONE read of the time-dependent suppression predicate, so the reason a
        caller is told cannot disagree with the decision this call made
        (#3820 cycle-8 P2-2): the previous shape had the caller re-ask
        ``suppression_active`` at a LATER instant, so a pause withdrawn in
        between reported a dedup hit for an incident that was never created —
        cycle-6 P2-1 re-created in the opposite window.

        Adoption is ALIAS-AWARE and evidence-gated (#2844 + #3127): a sibling
        spelling (the DR driver's legacy ``global.json``) may already hold this
        platform incident, so it is adopted rather than becoming a second
        create-once point — but only while its recorded issue is still OPEN
        (a sentinel naming a CLOSED issue is stale and is re-filed). An adopted
        or deduped incident is reported as :attr:`OpenOutcome.DEDUP`.

        #3146: this is the store's ONE choke point for "the condition is still
        true", so every DEDUP return RESETS the sentinel's ``healthy_streak``.
        Without the reset, alternating healthy/unhealthy readings would
        accumulate into a clear that was never consecutive — a flap that
        resolves on two readings that were never adjacent.
        """
        detail = detail or {}
        if self._suppressed(kind):
            return OpenOutcome.SUPPRESSED
        writer = self._writer if writer is None else writer
        key = self._key(kind, org_id)
        # #2844: one canonical sentinel per (kind, subject) — a sibling spelling
        # (the DR driver's legacy `global.json`) may already hold this incident,
        # so adopt it rather than becoming a second create-once point.
        # #3127: adoption is only valid while the recorded issue is still OPEN.
        # The sentinel is the dedup LOCK; the ISSUE's state is the authoritative
        # record of whether the incident is live. A sentinel holding a CLOSED
        # issue's number is stale — the #2844 defect itself, a manual close, or
        # a legacy cross-writer close — and trusting it swallows every
        # recurrence of a live fault (pre-fix `main` re-filed here). Clear it
        # and re-file.
        adopted = self._alias_states(kind, org_id)
        for sibling, state in adopted:
            number = state.get("issue_number")
            if number and self._issue_is_live(kind, org_id, number):
                logger.info(
                    "dedup: %s already tracked via %s (issue #%s) — no-op",
                    kind, sibling, number,
                )
                self._note_still_unhealthy(sibling, state)
                self._record_occurrence(sibling, state, kind, org_id)
                return OpenOutcome.DEDUP
        if adopted:
            self._forget(adopted, kind)
            # `key` may itself have just been dropped — fall through to create.
        placeholder = {
            "kind": kind,
            # The field the platform-scoping guard above reads (this PR), plus
            # the name main's deployed writer used for the same value — writing
            # both keeps a sentinel from either version recognisable.
            "team_id": org_id,
            "org_id": org_id,
            "detail": detail,
            "filed_at": self._clock().isoformat(),
            "issue_number": None,
            "telegram_pushed": False,
        }
        # #3402: the canonical spelling can be occupied by a DIFFERENT incident's
        # sentinel — a real subject named `_`/`global` wrote the PLATFORM's own
        # key before the escape existed (`_key("_")` used to be `_.json`, which
        # is `_key("")`). Adopting that object swallows one incident, and
        # backfilling it (`_become_filer` → `_write_json`) OVERWRITES the other's
        # sentinel; the create-once path must therefore apply the same body test
        # `_alias_states` does (`_owns_state`) and, when a spelling is someone
        # else's, use this incident's next one — the platform has two, and a
        # reserved subject's second is the platform's.
        created = False
        adopted: dict[str, Any] = {}
        # The spellings this incident may occupy, in priority order. The skip log
        # reports the ORDINAL and never the key or the kind: both flow from
        # `incident_kinds`/the subject, which CodeQL's clear-text-logging rule
        # treats as private data, and a log line is not worth an exempting
        # comment (the raise below still names the subject when every spelling is
        # foreign).
        spellings = self._keys(kind, org_id)
        for position, candidate in enumerate(spellings, start=1):
            check_lease()
            if self._storage.create_if_not_exists(
                    candidate, json.dumps(placeholder).encode()):
                key = candidate
                created = True
                break
            existing = _read_json(self._storage, candidate)
            if not existing or self._owns_state(org_id, existing):
                key = candidate
                adopted = existing
                break
            logger.error(
                "dedup: spelling %d of %d for this incident holds ANOTHER "
                "incident's sentinel (#3402) — leaving it untouched and trying "
                "the next spelling",
                position, len(spellings),
            )
        else:
            # Every spelling is occupied by a DIFFERENT incident's object. There
            # is no honest create-once point left, and overwriting one (or
            # silently claiming DEDUP on it) is exactly the corruption this
            # guard exists to prevent — so refuse LOUDLY instead.
            raise RuntimeError(
                f"dedup: every spelling of {kind}/{org_id or '_'} is occupied by "
                "another incident's sentinel (#3402) — refusing to adopt or "
                "overwrite it"
            )
        if created:
            # Re-check: the other writer may have won the race while we were
            # creating. If its sentinel recorded a LIVE issue it IS the filer —
            # drop ours rather than file a second issue.
            for sibling, state in self._alias_states(kind, org_id):
                if sibling == key:
                    continue
                number = state.get("issue_number")
                if number and self._issue_is_live(kind, org_id, number):
                    try:
                        check_lease()
                        self._storage.delete(key)
                    except CoordinationUnavailable:
                        raise
                    except Exception as e:
                        logger.warning("dedup: could not drop our own sentinel %s: %s", key, e)
                    self._note_still_unhealthy(sibling, state)
                    self._record_occurrence(sibling, state, kind, org_id)
                    return OpenOutcome.DEDUP
            self._become_filer(kind, org_id, detail, key, placeholder, writer)
            return OpenOutcome.FILED
        # 412 — adopt the winner's object; never double-file. It is THIS
        # incident's: `_owns_state` rejected every foreign occupant above.
        existing = adopted
        number = existing.get("issue_number")
        if number and self._issue_is_live(kind, org_id, number):
            # already filed and still live — nothing to do beyond the #3146
            # unhealthy-observation reset.
            self._note_still_unhealthy(key, existing)
            self._record_occurrence(key, existing, kind, org_id)
            return OpenOutcome.DEDUP
        # Placeholder (winner died mid-filing): become the filer via GH-search
        # fallback to avoid duplicates.
        # ...or a stale closed-issue sentinel (#3127). Either way the filer
        # becomes the CANONICAL key's holder, so the incident keeps ONE
        # linearization point. Backfilling into an adopted legacy spelling would
        # leave the canonical key free for the other writer's `r2_put_once` to
        # succeed on — two create-once points again. (`key` here is the spelling
        # this incident OWNS that the create-once point lives on.)
        self._become_filer(kind, org_id, detail, key, existing, writer)
        return OpenOutcome.FILED

    def _note_still_unhealthy(self, key: str, state: dict[str, Any]) -> None:
        """Zero the recovery window on an incident observed STILL UNHEALTHY (#3146).

        An unhealthy observation RESETS the consecutive count: without it,
        alternating readings accumulate into a clear that was never
        consecutive. Written only when a non-zero count is present, so a
        steady-unhealthy incident costs no extra object write.

        A write failure propagates (it is not swallowed): a reset that silently
        did not happen would leave a STALE HIGH count and let the next healthy
        poll clear an incident on non-consecutive readings — a fabricated
        recovery, the direction this whole mechanism exists to prevent. The
        caller's per-leg containment keeps it from escaping the poll
        (``backup_watcher._alert_leg``).
        """
        if _streak_of(state) > 0:
            self._set_healthy_streak(key, state, 0)

    def _record_occurrence(self, key: str, state: dict[str, Any],
                           kind: str, org_id: str) -> None:
        """Record that a DEDUPed incident was observed STILL UNHEALTHY (#12243).

        Every DEDUP return above resets the recovery window and posts NOTHING, so
        an incident re-observed on every sweep was indistinguishable on GitHub
        from one that fired once and went quiet — #3907's *"a dedupe that hides
        the escalation converts noisy into blind"*, fixed on the bash driver
        (``registry-cron.sh`` → ``gh_record_occurrence``) and never on this side
        of the same lifecycle. Measured cost (#12136 triage): 21 open
        ``[DR] DATA_LOSS_CANDIDATE`` issues, ages 23-29 days, **zero comments
        each** — the fleet's only visibility into "21 of 92 graphs have had no
        archive for 3+ weeks".

        ADDITIVE ONLY, like its bash twin: it comments and logs, and it NEVER
        changes the incident lifecycle — no close, no delete, no re-file, and no
        change to the outcome the caller returns. A failed comment is logged and
        swallowed: the incident is already LOUD without it, and letting it
        propagate would turn a failed COMMENT into a failed POLL.

        BOUNDED to one ATTEMPT per incident per UTC day
        (:data:`_OCCURRENCE_DAY_FIELD`), claimed BEFORE the post: this runs inside
        the sweep loop for every open incident, so a channel that fails
        persistently must not re-POST every poll. The bound is the store's own
        write, in the only place it may trust one; the record itself carries no
        running number — see :data:`OCCURRENCE_MARKER` for why.

        BEST-EFFORT, in BOTH directions, and each is bounded:

        * **Silence (lost record).** The day is claimed before the post, so a post
          that fails costs that UTC day's record for that incident — the claim
          landed, and it is the claim that bounds the attempts. A claim that
          cannot be WRITTEN costs only that observation: nothing is posted while
          the write keeps failing, and the first poll after it recovers records.
          Both are the price of the attempt bound below; the alternative is an
          unbounded storm.
        * **Over-report.** The day is a field on a sentinel object shared with the
          bash driver, which rewrites it with an unconditional GET->PUT (no ETag
          guard), so a lost update can re-record once later in the day, and two
          live writer processes can each post once. Bounded and cosmetic.

        What it is NEVER allowed to do is burst: a post happens only when the
        day's claim was actually written, so neither a failing comment channel nor
        a failing sentinel write can produce one post per poll.
        """
        if self._comment is None:
            return
        number = state.get("issue_number")
        if not number:
            return
        # ONE reading of the clock for both the bound and the stamp it records: a
        # second reading could straddle UTC midnight and stamp tomorrow's time
        # under today's day.
        now = self._clock()
        day = now.date().isoformat()
        if state.get(_OCCURRENCE_DAY_FIELD) == day:
            return
        # ⛔ The day is claimed BEFORE the post, not after: the bound must cap
        # ATTEMPTS. `open_incident_state` runs once per incident per POLL, so a
        # channel that fails PERSISTENTLY — a locked issue (403), a
        # deleted/transferred one (404), a token without `issues: write`, a
        # secondary rate limit — never clears, and stamping only on success would
        # re-POST on every poll forever, on the same credential the incident
        # FILING needs (a starved search makes the store refuse to file, #3029).
        # That is the write-burst hazard #5143 already bounded on the close path
        # (`_close_cooldown_min`), so it is bounded here the same way. The cost is
        # one lost record when a post fails transiently; the alternative is an
        # unbounded storm.
        #
        # ⛔ AND THE CLAIM IS A PRECONDITION OF THE POST, not merely a stamp: if it
        # cannot be written (a partial R2 outage, a read-capable but
        # write-refused credential) then no record is posted at all. Posting
        # anyway would fail open in the mirror direction — an unwritten bound,
        # re-entered once per poll, is the same unbounded burst the channel-failure
        # rule above exists to prevent. A missed record is bounded; a burst is not.
        if not self._set_occurrence_day(key, state, day):
            return
        # #3293: the issue comment is a PUBLIC publication sink, so the
        # caller-supplied half is scrubbed AT THIS BOUNDARY exactly as `_title`
        # and `_body` scrub it — a future caller cannot publish unredacted text
        # through this sink.
        label = redact_for_publication(f"[DR] {kind} — {org_id or '_'}")
        body = (
            f"🔁 **Observed again** — `{label}` was still unhealthy at "
            f"`{now.isoformat()}`. This incident is "
            "already tracked by this issue, so no duplicate was filed.\n\n"
            f"{OCCURRENCE_MARKER}"
        )
        try:
            check_lease()
            self._comment(int(number), body)
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning(
                "dedup: recurrence record on issue #%s FAILED (%s) — the incident "
                "is still on record and still LOUD; this UTC day's record is not "
                "retried (the bound caps ATTEMPTS, so a persistently failing "
                "channel costs one post a day, never one a poll)", number, e,
            )
            return

    def _set_occurrence_day(self, key: str, state: dict[str, Any], day: str) -> bool:
        """Compare-and-set the recurrence-record day on a sentinel (#12243).

        Returns True only when the day was actually WRITTEN — the caller posts on
        that answer alone, because an unwritten bound re-entered once per poll is
        an unbounded comment burst (see :meth:`_record_occurrence`).

        Same discipline as :meth:`_set_healthy_streak`, for the same reason: the
        caller's ``state`` is a snapshot taken earlier in the call, so a BLIND
        write would clobber a sentinel another writer re-filed in between (a NEW
        ``issue_number``) and orphan that open issue. Written only when the
        object still matches the snapshot, and not at all when it disappeared
        (resolved under us).

        Never raises: it ANSWERS instead. Every refusal is logged — a re-file or a
        failed write at WARNING, a resolved sentinel at INFO — and costs this
        observation's record, never the poll.
        """
        try:
            current = _read_json(self._storage, key)
            if not current:
                logger.info(
                    "recurrence record: %s is gone (resolved under us) — nothing "
                    "to record", key,
                )
                return False
            if (current.get("issue_number") != state.get("issue_number")
                    or current.get("filed_at") != state.get("filed_at")):
                logger.warning(
                    "recurrence record: %s changed while we were recording it — "
                    "leaving it alone (the other writer re-filed)", key,
                )
                return False
            current[_OCCURRENCE_DAY_FIELD] = day
            _write_json(self._storage, key, current)
            return True
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning("recurrence record: could not bound %s for %s: %s", key, day, e)
            return False

    def _set_healthy_streak(self, key: str, state: dict[str, Any], value: int) -> None:
        """Compare-and-set ``healthy_streak`` on a sentinel (#3146).

        The caller's ``state`` is a snapshot taken earlier in the call, so a
        BLIND write of it would clobber a sentinel another writer re-filed in
        between (a NEW issue_number) and orphan that open issue — the #3030
        class the resolve path's delete guard and ``_forget`` both protect
        against. The value is therefore written only when the object still
        matches the snapshot, and not at all when it disappeared (resolved
        under us — there is nothing left to count).
        """
        current = _read_json(self._storage, key)
        if not current:
            return
        if (current.get("issue_number") != state.get("issue_number")
                or current.get("filed_at") != state.get("filed_at")):
            logger.warning(
                "recovery window: %s changed while we were checking it — "
                "leaving it alone (the other writer re-filed)", key,
            )
            return
        current["healthy_streak"] = value
        _write_json(self._storage, key, current)

    def _forget(self, adopted: list[tuple[str, dict[str, Any]]], kind: str) -> None:
        """Best-effort delete of stale / unbackfilled sentinels.

        Never raises: one failed delete must not abort the poll, and a sentinel
        left behind is only a duplicate-report risk (the next poll re-checks),
        never a swallowed one.
        """
        for sibling, state in adopted:
            try:
                # Compare-and-delete: another writer may have re-filed (and
                # backfilled a DIFFERENT issue number) during the GitHub round
                # trips above. Deleting its fresh sentinel would file a third
                # issue for one condition — the #2844 defect in the recovery
                # path — so only delete the exact object we read.
                current = _read_json(self._storage, sibling)
                if current and (
                    current.get("issue_number") != state.get("issue_number")
                    or current.get("filed_at") != state.get("filed_at")
                ):
                    logger.warning(
                        "dedup: %s changed while we were checking it — leaving it"
                        " alone (the other writer re-filed)", sibling,
                    )
                    continue
                check_lease()
                self._storage.delete(sibling)
                logger.warning(
                    "dedup: dropped stale sentinel %s for %s (recorded issue #%s "
                    "is not open) — re-filing",
                    sibling, kind, state.get("issue_number"),
                )
            except CoordinationUnavailable:
                raise
            except Exception as e:
                logger.warning("dedup: could not drop stale sentinel %s: %s", sibling, e)

    def _issue_is_live(self, kind: str, org_id: str, number: Any) -> bool:
        """Is the sentinel's recorded issue still OPEN? (#3127)

        Distrusting a sentinel requires POSITIVE evidence of closure — never the
        absence of a search hit. A state read that fails, or a non-numeric
        ``issue_number``, is treated as OPEN: refusing to adopt on a blip is the
        duplicate-issue defect #2844 exists to fix, whereas adopting a stale
        sentinel is the silent-outage defect #3127 exists to fix. Prefer the
        failure that pages.
        """
        try:
            parsed = int(number)
        except (TypeError, ValueError):
            logger.warning("dedup: %s sentinel has a non-numeric issue_number %r", kind, number)
            return True
        if self._issue_open is None:
            return True  # no state reader injected — never re-file unverified
        try:
            return bool(self._issue_open(parsed))
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning(
                "dedup: issue-state read failed for %s #%s (%s) — trusting the "
                "sentinel; an API blip must not re-file a live incident",
                kind, parsed, e,
            )
            return True

    def _become_filer(
        self, kind, org_id, detail, key, state, writer: str = WRITER_UNSPECIFIED,
    ) -> bool:
        issue_number = None
        filed_here = False
        try:
            # Subject-scoped search (#2313 Task 4): the query must match the
            # incident's OWN title (kind + org/graph subject). A kind-only
            # search lets a same-kind incident of a DIFFERENT subject adopt
            # this one's issue number — and recovery would then close the
            # other subject's issue (silent-loss cross-talk).
            hits = self._search(kind, org_id)  # GH-search fallback dedup
            if hits:
                issue_number = hits[0]
        except CoordinationUnavailable:
            raise
        except Exception as e:
            # #3029 fail-closed: a FAILED search is not an empty search. Filing
            # here would create a duplicate issue for an incident that may
            # already be tracked (the search is the only dedup left when the
            # create-once object is a placeholder). Leave the placeholder in
            # place — it carries no issue_number, so the next poll re-enters this
            # branch and retries; nothing is lost, only delayed.
            #
            # ERROR level, not warning (#3029 review): nothing human-visible
            # fires on this branch, so while it persists the ENTIRE app-side alert
            # path is deaf. A persistent search failure (e.g. the search quota
            # exhausting under a per-graph burst) must at least be visible in the
            # logs. That follow-up SHIPPED as #3412: the deferral is recorded on
            # `/status.alert_deferred` below and the DR driver files it as
            # `ALERTER_DOWN` — this branch no longer has only the log to show for
            # itself.
            logger.error(
                "incident search failed for %s/%s (%s): %s — filing DEFERRED "
                "(a failed search is not 'no incident'; the whole alert path is "
                "deaf until the search recovers)",
                kind, org_id or "global", type(e).__name__, e,
            )
            # #3412: the same event on the surface an operator (and the DR
            # driver) can actually READ. The ERROR line above is invisible to
            # anything not tailing app logs, which is why ALERTER_DOWN had no
            # writer (#3033). Recorded BEFORE the sentinel write, so a storage
            # failure on the line below cannot swallow the health signal too.
            record_deferred_filing(kind, error=e, now=self._clock())
            _write_json(self._storage, key, state)
            return False
        if issue_number is None:
            try:
                check_lease()
                issue_number = self._file(
                    self._title(kind, org_id, detail), self._body(kind, org_id, detail)
                )
                filed_here = issue_number is not None
            except CoordinationUnavailable:
                raise
            except Exception as e:
                logger.warning("incident filing failed for %s: %s — will adopt on next poll", kind, e)
                # #3412: this is ALSO a deferred filing, and it is the half a
                # SEARCH-only signal cannot see. `search`, `issues: write` and
                # `Contents: write` are SEPARATELY granted on a fine-grained
                # token (#10930), so a credential that can still search while
                # every write 403s leaves the app unable to file ANYTHING — with
                # a healthy search and (before this) a `/status.alert_deferred`
                # byte-identical to a healthy path, so the driver filed nothing.
                # The runbook row and the filed body's triage paragraph both
                # promise this auth class IS covered (`last_error` on an
                # AUTH/401/403 means the PAT lost its scope); recording only the
                # search arm made that promise false (#15957 review).
                #
                # Recorded next to the warning, for the sibling arm's reason:
                # before the sentinel write, so a storage failure cannot swallow
                # the health signal too.
                record_deferred_filing(kind, error=e, now=self._clock())
        state["issue_number"] = issue_number
        state["detail"] = detail
        # Diagnostic only: which writer filed this issue. It is NOT an authority
        # token — `resolve_incident` decides by KIND_OWNERS, never by this field
        # (see its docstring for why the provenance exception was removed).
        if filed_here and writer != WRITER_UNSPECIFIED:
            state["writer"] = writer
        _write_json(self._storage, key, state)
        # Announce whenever this call ends up holding the issue number. The
        # ANNOUNCEMENT STATE MACHINE (a persisted announcement flag with
        # resume-on-adoption) is deliberately NOT here: review rounds 3 and 4
        # each found P1s inside it — a flag that suppressed a genuine
        # recurrence, a gate that left an incident filed but never shown, a
        # clause that let an adopter claim provenance, and a hard-coded flag in
        # bash that marked an outage as announced. Until that is designed on its
        # own terms (issue #3338), prefer the failure that pages: an adopted
        # issue can be announced twice — noise — rather than not at all.
        if issue_number is not None:
            self._push_with_pending(key, self._telegram_text(kind, org_id, detail, issue_number))
            state["telegram_pushed"] = True
            _write_json(self._storage, key, state)
        return True

    def open_subjects(self, kind: str, *, strict: bool = False) -> set[str]:
        """The subjects with an OPEN dedup object for ``kind`` (#3030 review).

        One LIST instead of an R2 read per candidate: the sweep endpoint must not
        issue a GET per graph per run just to discover that nothing is open — at a
        few thousand graphs that adds minutes to a request held under the sweep
        lock. Returns the raw key segments.

        It returns dedup-KEY segments, of which there are three shapes (#3030
        cycle-3 review): a live incident (a truthy ``issue_number``), a
        **placeholder** (filing was deferred on a failed search — no issue yet),
        and a **tombstone** (a successful close whose delete failed —
        ``resolve_failed_at`` set, no ``issue_number``). All three are "open" for
        the purpose of resolution: clearing a placeholder or tombstone is exactly
        what a caller wants, and ``resolve_incident`` handles all three. A caller
        that reports what it cleared should not call these "incidents closed" —
        only the live shape closes an issue.

        Key-shape caveat: the segments are the SPELLINGS this store writes, and
        which spellings an incident can occupy is ``_keys``'s table, not the
        caller's (#3402). A platform subject occupies ``_`` and the driver's
        legacy ``global``; a REAL subject named ``global``/``_`` occupies
        ``{name}#subject`` (and reads the platform spelling as a legacy alias).
        So a caller must never compare its own SUBJECT against these segments —
        ask :meth:`is_open_in_listing` instead, which consults ``_keys``.

        Fails SAFE: a listing error returns the empty set, so nothing is resolved
        on a read the caller could not perform. With ``strict=True`` it re-raises
        instead, for a caller that must distinguish "nothing open" from "could not
        look" in its own report (the sweep endpoint does — a silent empty set made
        an R2 LIST outage read as a clean run).
        """
        prefix = f"{DEDUP_PREFIX}{kind}/"
        try:
            keys = self._storage.list(prefix)
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning(
                "open_subjects(%s) list failed: %s — resolving nothing this run", kind, e
            )
            if strict:
                raise
            return set()
        return {
            k[len(prefix):-len(".json")]
            for k in keys
            if k.startswith(prefix) and k.endswith(".json")
        }

    def is_open_in_listing(self, kind: str, org_id: str = "",
                           segments: set[str] | frozenset[str] = frozenset()) -> bool:
        """Does THIS incident hold an open object among an ``open_subjects`` listing?

        The matching question belongs here, not to the caller (#3402): the
        listing reports raw key SEGMENTS, and the spelling table that decides
        which segments an incident can occupy is ``_keys()``'s. A caller that
        compares its own SUBJECT against those segments gets the identity wrong
        for exactly the reserved names — a real subject named ``global`` files
        ``global#subject.json``, so ``"global" in segments`` is ``False`` and
        the incident is unreachable through the listing forever (alert rot: it
        never clears, and because it stays open every recurrence DEDUPs, so a
        recurring fault never re-pages). ``_keys()`` is the one authority for
        both sides of the comparison.
        """
        prefix = f"{DEDUP_PREFIX}{kind}/"
        return any(
            k[len(prefix):-len(".json")] in segments
            for k in self._keys(kind, org_id)
        )

    def resolve_incident_state(self, kind: str, org_id: str = "",
                               *, before: datetime | None = None,
                               writer: str | None = None) -> ResolveOutcome:
        """Close + delete-to-resolve across EVERY spelling, reporting WHICH fact
        was established.

        The tri-state sibling of ``resolve_incident`` (#3820 cycle-7). The
        bool conflates three different situations, so a caller that must act
        on WHY (the analytics sink's process state) cannot be driven by it
        without guessing — and that guess is what re-absorbed a fresh
        incident episode four cycles running. Same read / ``before`` compare /
        close / delete as ``resolve_incident``, which now delegates here.

        ``before`` bounds WHICH incident may be resolved: when set, an incident
        whose ``filed_at`` is at or after ``before`` is left untouched and
        reported as ``SKIPPED_FRESH`` (an incident IS open — it is simply not
        the one this attempt may close). The #3820 startup resolve passes the
        instant it decided to resolve, so a FRESH incident that opens while
        the resolve is in flight is never swept away. The state carries
        ``filed_at`` from ``open_incident``; an absent/unparseable stamp cannot
        be compared, so it is treated as predating the bound and resolved (the
        pre-``filed_at`` behaviour).

        Ordering matters (#3029/#3031 review): the issue close must SUCCEED
        before we announce a resolution and delete the dedup object. A
        swallowed close failure would push "✅ DR resolved", delete the object,
        and leave the issue open — so the next poll re-files, adopts the
        still-open issue, and pushes "🚨 DR alert" again: a ✅/🚨 flip every
        poll and a false all-clear in the channel whose whole job is
        truthfulness.

        So a failed close **RAISES** (cycle-2 review P1): nothing is announced
        and nothing is deleted, and the caller must treat the subject as still
        open. A raise is not an ``ABSENT`` result — ``ABSENT`` unambiguously
        means "nothing was open", the ordinary case, which must NOT be
        confused with failure (a caller that retried on every falsy return
        would spin forever). Callers that iterate a shrunken universe therefore
        keep a subject whose close RAISED pending for the next poll (see
        ``backup_watcher._resolve_vanished_graphs``), and the failure is
        recorded (``close_failed_at``/``close_failures``) so the retry backs
        off for ``close_cooldown_min`` instead of hammering GitHub.

        #2844: deleting only the key this store spells stranded the DR driver's
        `global.json` carrying a CLOSED issue's number. The driver's `file_alert`
        412 branch reads that object, sees a non-open issue, finds no open issue
        and files a fresh one — a resolved incident pages again. The whole
        ALIAS SET is therefore resolved, and each spelling is compare-and-deleted
        rather than merely dropped.

        If both writers filed before the alias fix shipped, the incident has two
        issues; both are closed, or the orphan outlives its sentinel and can
        never be resolved by any surface (#3030).

        #3127 resolution authority: only the kind's OWNER (the writer whose
        probes cover its recovery condition) may clear it. A caller that does
        not own the kind refuses: its evidence does not cover the failing
        dependency, so the "recovery" may be false and the owner re-files on its
        next run (one duplicate pair per cycle). The sentinel is left intact.
        The refusal is reported as ``SKIPPED_FRESH`` — an incident is ON RECORD
        and this attempt left it untouched, which is exactly the fact the caller
        must act on. The outcome does NOT assert liveness: this authority check
        runs before the issue state is consulted, so a refused sentinel naming a
        CLOSED issue is reported ``SKIPPED_FRESH`` too (the caller must still
        stay pending — nothing was resolved — but it must not read the outcome
        as proof of a live incident). Declaring no writer keeps the historical
        behaviour for callers outside the DR watcher/driver pair.

        There is deliberately NO provenance exception. Three review rounds
        found three ways a self-asserted "filed by" note went wrong — stamped by
        an adopter, surviving a placeholder that was never filed, outliving the
        issue it described — each letting a non-owner clear a kind it has no
        evidence about. Authority is decided by KIND_OWNERS alone; the `writer`
        field is diagnostic only.

        #5143 / ADR-011: a close that did NOT happen is not a resolution. If
        ``close_issue`` fails, the failure is recorded on the sentinel
        (``close_failed_at`` / ``close_failures``), nothing is announced, the
        object is NOT deleted, and the exception propagates so the caller keeps
        the subject pending. A retry inside ``close_cooldown_min`` is SKIPPED and
        raises :class:`CloseCooldown` (still open, backing off). ADR-011: "A blip
        must not re-file; a permanent failure must not be silent" and "the
        incident stays open with no writer able to close it. That is correct
        rather than a defect … The driver's next healthy run closes it."

        #3146: recovery is an explicit HYSTERESIS condition, not "the alert
        condition stopped looking true". This call counts one healthy
        observation and reports ``SKIPPED_WINDOW`` until
        ``KindSpec.resolve_streak`` consecutive ones have been seen; the count
        lives on the sentinel and is reset by an unhealthy observation at the
        open path. ``SKIPPED_WINDOW`` and ``SKIPPED_FRESH`` both leave the
        incident ON RECORD, so every caller must stay pending for either — the
        new value is separate only because it additionally establishes that the
        condition was observed HEALTHY.
        """
        states = self._alias_states(kind, org_id)
        if not states:
            return ResolveOutcome.ABSENT
        if before is not None:
            for _, state in states:
                filed_at = state.get("filed_at")
                if not filed_at:
                    continue
                try:
                    if datetime.fromisoformat(filed_at) >= before:
                        return ResolveOutcome.SKIPPED_FRESH
                except (TypeError, ValueError):
                    pass  # an uncomparable stamp falls through to resolve
        writer = self._writer if writer is None else writer
        if writer != WRITER_UNSPECIFIED:
            owner = kind_owner(kind)
            if owner != WRITER_UNSPECIFIED and owner != writer:
                logger.warning(
                    "resolution refused: %s is owned by the %s but %s is clearing "
                    "it — that writer's probes do not cover this kind's recovery "
                    "condition (#3127)",
                    kind, owner, writer,
                )
                return ResolveOutcome.SKIPPED_FRESH
        # #3146: RECOVERY HYSTERESIS. Every call here is ONE healthy
        # observation of the condition, so the incident's own sentinel carries a
        # counter of CONSECUTIVE healthy observations, and the clear happens only
        # once the declared window is reached. Without it, a condition flapping
        # around its threshold produces an open/close pair per cycle — one issue
        # and one Telegram pair each time. The semantics are a COUNT, not elapsed
        # time: the two writers poll on different cadences, so a count is the only
        # cadence-neutral reading and it needs no clock.
        #
        # The counter rides on the incident's own record (a field beside
        # ``issue_number``), so it is created with the incident and deleted with
        # it by delete-to-resolve. A separate state object could be stranded and
        # would then immediately clear a freshly re-filed recurrence.
        #
        # The increment is persisted ONLY while the window is unsatisfied. Once
        # it is satisfied the attempt proceeds, and a close that fails leaves the
        # persisted count at ``window - 1`` so the next healthy poll retries it
        # rather than starting a fresh window. An unhealthy observation resets the
        # count at the open path (see ``_note_still_unhealthy``), so the readings
        # counted here are genuinely consecutive.
        window = resolve_streak_for(kind)
        if window > 1:
            streak_key, streak_state = states[0]
            streak = max((_streak_of(state) for _, state in states), default=0) + 1
            if streak < window:
                self._set_healthy_streak(streak_key, streak_state, streak)
                logger.info(
                    "recovery window: %s healthy observation %d/%d — not "
                    "resolving yet (a single healthy poll must not clear an "
                    "incident; #3146)",
                    kind, streak, window,
                )
                return ResolveOutcome.SKIPPED_WINDOW
        # Bounded retry (#5143, final-cycle review P1): skip the attempt while a
        # recent close failure is cooling down, so a GitHub outage cannot make
        # every poll hammer the close endpoint. Raise the dedicated type so
        # callers keep the subject PENDING (a plain False would read as "nothing
        # open" and retire it). The marker is written to the sentinel that
        # carried the failed issue, so the newest across the alias set bounds the
        # attempt.
        failed_at = max(
            (t for t in (_parse_iso(s.get("close_failed_at")) for _, s in states)
             if t is not None),
            default=None,
        )
        if failed_at is not None:
            age_min = (self._clock() - failed_at).total_seconds() / 60.0
            if age_min < self._close_cooldown_min:
                raise CloseCooldown(
                    f"{kind}: last close attempt failed "
                    f"{age_min:.0f} min ago — retrying after "
                    f"{self._close_cooldown_min:.0f} min"
                    + (f" ({org_id})" if org_id else "")
                )
        numbers: list[int] = []
        for _, state in states:
            try:
                number = int(state.get("issue_number"))
            except (TypeError, ValueError):
                # A corrupt sentinel must not abort the poll — raising here would
                # skip the heartbeat write and retry_pending on every cycle.
                logger.warning(
                    "dedup: %s sentinel has a non-numeric issue_number %r — "
                    "skipping its close", kind, state.get("issue_number"),
                )
                continue
            if number not in numbers:
                numbers.append(number)
        for number in numbers:
            try:
                check_lease()
                self._close(number, "Resolved — condition cleared.")
            except CoordinationUnavailable:
                raise
            except Exception as e:
                # The close did NOT happen. Record the failure (so the retry backs
                # off) and RE-RAISE — the whole fix (#5143): nothing is announced
                # and nothing is deleted, so the incident stays OPEN until its
                # close is OBSERVED. This is ADR-011's "a blip must not re-file; a
                # permanent failure must not be silent" (and the runbook's
                # close-then-delete order: delete-to-resolve must never precede a
                # successful close). Pre-fix, this warned and fell through to the
                # push + delete, reporting RESOLVED for a still-open issue.
                for fkey, fstate in states:
                    if str(fstate.get("issue_number")) == str(number):
                        fstate["close_failed_at"] = self._clock().isoformat()
                        fstate["close_failures"] = (
                            int(fstate.get("close_failures") or 0) + 1
                        )
                        try:
                            _write_json(self._storage, fkey, fstate)
                        except CoordinationUnavailable:
                            raise
                        except Exception:
                            logger.exception(
                                "could not record a close failure for %s", fkey,
                            )
                logger.warning(
                    "issue close failed for %s #%s: %s — leaving the incident OPEN "
                    "(no resolution announced, sentinel kept); retrying after "
                    "%.0f min",
                    kind, number, e, self._close_cooldown_min,
                )
                raise
        if numbers:
            if len(numbers) > 1:
                logger.warning(
                    "incident %s carries %d issues (%s) — both spellings filed "
                    "before the #2844 alias fix; closing all",
                    kind, len(numbers), ", ".join(f"#{n}" for n in numbers),
                )
            # #3293: a FOURTH publication sink in the same class as the alert
            # push — a Telegram message (and the pending-push R2 object it is
            # retried from). ``org_id`` is the app-controlled subject, so it
            # must pass the SAME boundary as ``_title``/``_telegram_text``; the
            # PR's invariant is only true if every sink is routed through it.
            self._push_with_pending(
                states[0][0],
                redact_for_publication(
                    f"✅ DR resolved: {kind}"
                    + (f" ({org_id})" if org_id else "")
                    + " — issue " + ", ".join(f"#{n}" for n in numbers)
                ),
            )
        # delete-to-resolve across the whole alias set: a surviving spelling
        # would adopt the next recurrence (the #2796 class). Best-effort, and
        # compare-and-delete exactly like `_forget`: the closes and the push
        # above are GitHub round trips, and a writer that re-files this incident
        # with a NEW issue number during them would have its fresh sentinel
        # deleted — orphaning an open issue that no sentinel names (the #3030
        # class) and re-filing a duplicate on the next detection (#2844).
        for key, seen in states:
            try:
                current = _read_json(self._storage, key)
                if current and (
                    current.get("issue_number") != seen.get("issue_number")
                    or current.get("filed_at") != seen.get("filed_at")
                ):
                    logger.warning(
                        "dedup: %s was re-filed while resolving — leaving the new "
                        "sentinel in place (its issue stays open)", key,
                    )
                    continue
                check_lease()
                self._storage.delete(key)
            except CoordinationUnavailable:
                raise
            except Exception as e:
                # The close succeeded but the object survived carrying a live
                # issue_number. Left as-is, the next recurrence would be adopted
                # by an issue that is already CLOSED and silently swallowed (the
                # #2796/#2844 class). Clear the number so a recurrence re-files,
                # and report loudly rather than pretending the resolution was
                # clean (final-cycle review).
                seen.pop("issue_number", None)
                seen["resolve_failed_at"] = self._clock().isoformat()
                try:
                    _write_json(self._storage, key, seen)
                except CoordinationUnavailable:
                    raise
                except Exception:
                    logger.exception(
                        "could not delete NOR rewrite %s after a successful "
                        "close — a recurrence may be adopted by the "
                        "already-closed issue",
                        key,
                    )
                logger.error(
                    "dedup object %s could not be deleted after a successful "
                    "close: %s — cleared its issue_number so a recurrence "
                    "re-files", key, e,
                )
        return ResolveOutcome.RESOLVED

    def resolve_incident(self, kind: str, org_id: str = "",
                         *, before: datetime | None = None,
                         writer: str | None = None) -> bool:
        """Close + delete-to-resolve. True if an incident was open, False if not.

        The BOOL contract is preserved deliberately (#3820 cycle-7): the
        callers (``backup_watcher.py``, ``hosted_api.py``,
        ``test_alert_store.py``) branch on ``if store.resolve_incident(...)``,
        and returning a truthy :class:`ResolveOutcome` from here would silently
        make ``SKIPPED_FRESH`` and ``ABSENT`` read as success. The tri-state
        fact lives in :meth:`resolve_incident_state`; this is its
        ``is RESOLVED``.

        ``before`` bounds WHICH incident may be resolved, and a failed close
        RAISES rather than reporting a clean resolution — see
        :meth:`resolve_incident_state`, which owns both semantics.
        """
        return (
            self.resolve_incident_state(kind, org_id, before=before, writer=writer)
            is ResolveOutcome.RESOLVED
        )

    def _push_with_pending(self, key: str, text: str) -> None:
        """Push Telegram; on failure park a pending-push for the daemon to retry."""
        try:
            check_lease()
            self._push(text)
        except CoordinationUnavailable:
            raise
        except Exception as e:
            logger.warning("telegram push failed (%s): %s — pending-push parked", key, e)
            digest = hashlib.sha256(key.encode()).hexdigest()[:16]
            _write_json(
                self._storage,
                f"{_PENDING_PREFIX}{digest}.json",
                {"key": key, "text": text, "created_at": self._clock().isoformat()},
            )

    def retry_pending(self) -> int:
        """Retry parked pushes (daemon calls this each poll). Returns count sent.

        Safety gates (#673 review P2):
        - **TTL**: pending pushes older than PENDING_TTL_HOURS are silently
          discarded — a stale push from a long-resolved incident must never
          fire and confuse a human.
        - **Incident check**: before retrying, the referenced dedup object
          must still exist (the incident is still open).  If it was deleted
          (incident resolved), discard the pending push — do not resurrect a
          stale alert.
        """
        PENDING_TTL_HOURS = 24
        sent = 0
        now = self._clock()
        for k in self._storage.list(_PENDING_PREFIX):
            state = _read_json(self._storage, k)
            text = state.get("text")
            if not text:
                check_lease()
                self._storage.delete(k)
                continue
            # TTL gate: skip & delete pushes older than the TTL window.
            created_str = state.get("created_at")
            if created_str:
                try:
                    created = datetime.fromisoformat(created_str)
                    age_hours = (now - created).total_seconds() / 3600
                    if age_hours > PENDING_TTL_HOURS:
                        logger.warning(
                            "pending push TTL expired (%.1fh > %dh) — discarding: %s",
                            age_hours, PENDING_TTL_HOURS, k,
                        )
                        check_lease()
                        self._storage.delete(k)
                        continue
                except ValueError:
                    pass  # unparseable timestamp — keep retrying
            # Incident check: the dedup key MUST still exist; if gone,
            # the incident was resolved and we must NOT resurrect it.
            incident_key = state.get("key")
            if incident_key:
                existing = _read_json(self._storage, incident_key)
                if not existing:
                    logger.warning(
                        "pending push discarded — incident already resolved: "
                        "pending=%s incident=%s", k, incident_key,
                    )
                    check_lease()
                    self._storage.delete(k)
                    continue
            try:
                check_lease()
                self._push(text)
                check_lease()
                self._storage.delete(k)
                sent += 1
            except CoordinationUnavailable:
                raise
            except Exception as e:
                logger.warning("pending push retry failed (%s): %s", k, e)
        return sent
