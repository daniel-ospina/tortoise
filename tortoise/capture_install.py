"""Install the per-harness CAPTURE seam (#3808).

Why this exists
---------------
The capture hook is deliberately fail-open (``2>/dev/null || exit 0``): a
missing or mistyped install files no sessions and reports no error.  This
module installs the seam itself — ``tortoise install claude`` writes the
session-start/session-end scripts plus their merged registration, and
``tortoise install pi`` writes the capture extension — so the product never
depends on a hand-copied script or a hand-merged settings fragment.

What it installs, per harness
-----------------------------
``claude``
    ``tortoise/claude-hooks/session-start.sh`` + ``session-end.sh`` +
    ``session-turn.sh`` into ``<root>/.claude/hooks/`` (mode 0755), and
    **merges** — never overwrites — the ``SessionStart`` / ``SessionEnd`` /
    ``UserPromptSubmit`` registrations into ``<root>/.claude/settings.json``,
    carrying the load-bearing ``timeout`` values (60 / 60 / 30) from
    #3754/#3801/#3963.  ``session-turn.sh`` is the cheap per-turn spool: capture
    used to happen only at ``SessionEnd``, which is cancelled at its ~1.5 s
    default and does not fire at all on a kill, so an interrupted session filed
    nothing.  Unrelated settings keys, other events, and the user's own hooks in
    those events are preserved.

``pi``
    ``tortoise/pi-hooks/tortoise-capture.ts`` into
    ``<home>/.pi/agent/extensions/tortoise-capture.ts`` AND, in the SAME run,
    ``tortoise/pi-hooks/tortoise-volunteer.ts`` into
    ``<home>/.pi/agent/extensions/tortoise-volunteer.ts`` — the per-turn READ
    seam, graded with the capture half as ONE contract number (#2119) — after
    the non-destructive legacy guard from #3713 (see below).

``codex``
    ``tortoise/codex-hooks/session-end.sh`` into ``<codex_home>/hooks/``
    (mode 0755), and **merges** — never overwrites — the ``SessionEnd``
    registration into ``<codex_home>/hooks.json``. ``<codex_home>`` is
    ``$CODEX_HOME`` when set, else ``~/.codex``. This is deliberately
    HOME-scoped, not project-scoped: **verified live against Codex CLI
    0.154.0 (#3818), ``$CODEX_HOME/hooks.json`` is the only hook source the
    CLI reads** — a project-local ``<repo>/.codex/hooks.json`` (the file the
    read-hook installer writes) and ``<repo>/.codex/config.toml [hooks]``
    both fire nothing, with or without project trust. The registered command
    is the script's absolute path, because Codex runs it from the session's
    cwd.

``cursor``
    ``tortoise/cursor-hooks/session-end.sh`` into ``~/.cursor/hooks/``
    (mode 0755), and **merges** the ``sessionEnd`` registration into
    ``~/.cursor/hooks.json``.  The root is the HOME-scoped ``.cursor`` dir —
    ``CursorHooksService`` resolves ``pathService.userHome() / ".cursor" /
    "hooks.json"`` and Cursor has NO config-dir env var (verified: ``CURSOR_HOME``
    appears nowhere in Cursor 3.20.21's bundle), while a project-local
    ``<repo>/.cursor/hooks.json`` is gated on workspace trust.  Cursor's entry
    is a FLAT ``{"command": …, "timeout": …}`` script object — its own
    validator rejects a nested matcher group and invalidates the WHOLE config.
    ``sessionEnd`` is IDE-only: Cursor's docs state cloud agents have no
    editor-lifetime session boundary.

    #2122 adds a SECOND Cursor script: ``session-start.sh`` into the same
    ``~/.cursor/hooks/``, merged as the ``sessionStart`` registration.  That is
    Cursor's ONE documented push seam (output contract
    ``{"additional_context": …}`` — snake_case), and it carries the
    cold-context digest the Claude seam injects at ``SessionStart``.  Cursor's
    per-turn event (``beforeSubmitPrompt``) can observe/block a prompt but has
    no injection field, so the shared per-turn reflex is NOT registered for
    Cursor — the seam claims only what the harness documents.

Idempotent by construction — this is also the upgrade path
----------------------------------------------------------
Every target is compared before it is written: a script/extension whose bytes
already match the shipped artifact is not rewritten at all (so a second run
leaves the mtime untouched), and the settings file is only rewritten when the
merged document actually differs from what is on disk.  Re-running the install
is therefore a clean no-op, and re-running it after the shipped artifact
changes is the upgrade.

Fail loudly
-----------
An install that cannot write its hook must never report success.  Every
failure path returns a populated :attr:`InstallResult.error` (non-empty
stderr + non-zero exit at the CLI): a missing shipped artifact, a symlinked
target that escapes the install root, an unparsable/invalid ``settings.json``
(never clobbered), an unwritable directory, a destination that is not a
regular file, a foreign artifact at a hook/extension path (refused, never
clobbered).  A differing copy that DOES look like ours is preserved as
``<name>.bak`` before the shipped bytes replace it — the same rule
``tortoise hooks upgrade`` applies.  Writes are atomic (temp file +
``os.replace``) so a failed write cannot leave a half-written
``settings.json`` behind.  **ANY** failure inside the install — a write-time
``OSError`` (an immutable target, ``EROFS``/``ENOSPC``/``EDQUOT``, a directory
that lost its mode), a ``RecursionError`` from ``json.loads`` on a deeply
nested document, a ``RuntimeError`` from a symlink loop, or an unenumerated
member a future path adds — is caught at the :func:`install_capture` boundary
and returned as a populated ``error`` — never raised out of the module into a
CLI traceback — because a failure that escapes the seam is exactly the
half-install (scripts on disk, no registration) this module exists to prevent.
The boundary is ONE catch-all with an explicit ``MemoryError`` re-raise (the
refusal message itself allocates), deliberately not an ``except (A, B, ...)``
tuple: a finite enumeration is refutable by the next member it omits, which is
how ``TypeError`` (#3987) and ``UnicodeDecodeError`` (#3988) escaped the read
half's previous ``(OSError, RuntimeError)`` tuple.

Relationship to ``tortoise/hook_install.py`` (PR #3866)
-------------------------------------------------------
#3866 adds the **drift/repair** path — ``tortoise hooks status|upgrade`` — over
a ``HarnessLayout`` registry, and versions the contract with a
``tortoise-hook-version: N`` marker inside each shipped artifact (``#`` for a
shell hook, ``//`` for the Pi TypeScript extension, #4680).  This module
deliberately does **not** re-declare any of that: it installs the shipped
artifacts *verbatim* (no marker is injected, no version constant is declared)
and emits exactly the settings shape #3866's ``_entry_command_dicts`` /
``_invokes_script`` classify as ours — a matcher entry whose ``hooks`` array
holds ``{"type": "command", "command": ".claude/hooks/<name>", "timeout": 60}``.
The artifact a **layout** install produces is therefore one
``tortoise hooks status`` reads as current, and a stale layout install is
repaired by ``tortoise hooks upgrade`` — #3808 is the mechanism
#3795/#3801 operate through.  There is one version contract, and it lives in
the shipped artifact: the shell half in ``HARNESS_LAYOUTS`` (that status/
upgrade pair), and the Pi artifact half in
``hook_install.ARTIFACT_CONTRACTS["pi"]`` — which those two
commands CANNOT reach, because both resolve through ``get_layout`` and reject
``pi`` outright (#5351).  Pi's installed seam is graded by ``tortoise doctor``
and by ``session verify`` through the same contract, and it is repaired by
``tortoise install pi`` (plus ``hook_install.detect_artifact_install`` for the
read side).  Because the Pi seam is a COPY, not a link into the package, the
installer also **asserts** the copy it claims: :func:`assert_seam_target`
resolves the path Pi will load and compares its sha256 with the shipped
artifact's, failing loudly with both paths named rather than reporting
``installed …`` over an older generation (#10241).

Because the two modules answer the same question — "is this entry ours?" —
:func:`_is_our_script_command` here **delegates** to #3866's
:func:`tortoise.hook_install._invokes_script` rather than re-implementing it:
one classifier, two callers, so the surfaces cannot drift apart.  The earlier
hand-mirrored copy diverged from #3866 on 10 of 21 command forms — it appended
a duplicate registration for ``/bin/sh .claude/hooks/session-end.sh`` (the hook
then ran twice) and reported ``sudo -u <hook>`` as ours, the fail-open shape
#3808 exists to close.  A foreign path that merely shares our basename, a hook
named only as an argument (``cat .claude/hooks/session-end.sh``), a flat
event-level ``{type, command}`` (which Claude Code ignores), and a handler
missing its ``type`` are all **not** ours in both modules; treating any of them
as ours would leave a project capturing nothing while reporting a successful
install.

The *merge orchestration* is the one half deliberately NOT delegated (#3915).
#3808 preferred delegating it to #3866's
:func:`tortoise.hook_install._merge_settings`, but that function has no refusal
arm for a ``"hooks"`` that is present and is neither a JSON object nor
``null`` (a ``null`` or an absent ``"hooks"`` is coerced identically by both
modules, and so is not delegation-blocking): it REPLACES the user's value with
``{}`` and merges into the replacement, where
:func:`merge_capture_hooks` raises and :func:`install_capture` turns that into
the documented refusal with the user's bytes untouched — the same
never-clobber contract ``test_claude_install_refuses_to_clobber_invalid_settings``
pins for unparsable JSON.  Delegating would route both harnesses through the
clobbering arm, so the classifier, the entry-shape reader and the two
predicates are shared and the merge is pinned to #3866 by
``test_non_dict_hooks_is_refused_by_both_modules_and_blocks_merge_delegation``
instead.

The same one-definition rule governs whether a hook is *runnable*: this
module's exec-bit repair asks :func:`tortoise.hook_install._has_owner_exec_bit`
— the predicate ``detect_install``/``upgrade_install`` use — instead of
spelling the mask a second time.  A separate ``st_mode & 0o111`` test on each
side made ``0o601``/``0o410`` (a non-owner exec bit is the only exec bit) read
as installed to ``status``/``upgrade`` while this installer repaired it
(#4000 R33).

One intentional difference: #3866 refuses *any* symlink below the install root,
while :func:`_symlink_escape` refuses only those that leave it — a symlink whose
target is inside the project is replaced by a real file rather than refused.
That is never a silent loss (the hook still runs), and #3866's ``status`` reads
the resulting regular file as current.  The carve-out is for the **leaf** (the
script / settings file itself), which ``_atomic_bytes`` swaps for a regular
file.  A symlinked intermediate **directory** (``.claude`` / ``.claude/hooks``
→ an in-root dir) is refused instead: it cannot be replaced by a regular file,
and #3866's ``status`` reports any symlink below the install root as
``symlinked-install`` while ``upgrade`` refuses it — so accepting one would
print "installed" for a state the repair path will not touch.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from tortoise import hermes_config, hook_install

#: Where the shipped artifacts live, resolved from this package (so a
#: site-packages/wheel install resolves them — they are declared in
#: ``[tool.setuptools.package-data]``).  Same resolution rule as
#: ``__main__._cmd_install_hooks`` for ``volunteer-turn.sh``.
PACKAGE_DIR = Path(__file__).resolve().parent

# ── OpenClaw (#2120) — a plugin DIRECTORY, not a single artifact ─────────
#: The plugin directory name (= the manifest ``id``) and the entry file
#: ``package.json#openclaw.extensions`` declares.  BOTH are DERIVED from
#: ``hook_install``'s artifact contract: the version detector must inspect
#: exactly the file the installer writes, so writer and reader read ONE
#: declaration (#4680).
OPENCLAW_PLUGIN_DIRNAME = hook_install.OPENCLAW_PLUGIN_DIRNAME
OPENCLAW_ENTRY_NAME = hook_install.OPENCLAW_ENTRY_NAME

#: The plugin's own test suite.  Shipped in the repo, never installed: it is a
#: development gate, not part of the seam.
OPENCLAW_TEST_NAME = "index.test.mjs"

#: The Hermes plugin's entry module + manifest, DERIVED from the same artifact
#: contract that registers the seam's install root (#15545 stage 2). The
#: installer writes BOTH files; the contract grades the entry.
HERMES_PLUGIN_DIRNAME = hook_install.HERMES_PLUGIN_DIRNAME
HERMES_ENTRY_NAME = hook_install.HERMES_ENTRY_NAME
#: The manifest Hermes reads to discover the plugin (``plugin.yaml``).
HERMES_MANIFEST_NAME = "plugin.yaml"

#: OpenClaw's config document, beside the state directory.
OPENCLAW_CONFIG_NAME = "openclaw.json"

#: The in-repo artifact each harness's capture seam installs.  Mirrors
#: ``HARNESS_CAPTURE_SEAM`` in ``website/apps/dashboard/src/harnesses.js`` and
#: the dashboard's ``harnesses.test.js`` pins the two together.
CAPTURE_SEAM: dict[str, str] = {
    "claude": "tortoise/claude-hooks/session-end.sh",
    "codex": "tortoise/codex-hooks/session-end.sh",
    "cursor": "tortoise/cursor-hooks/session-end.sh",
    "pi": "tortoise/pi-hooks/tortoise-capture.ts",
    # #2120: OpenClaw has NO shell-hook surface, so this seam is the plugin
    # ENTRY file — the artifact the version contract grades, and the file a
    # `tortoise install --harness openclaw` puts under
    # ``~/.openclaw/extensions/tortoise/``.
    "openclaw": f"tortoise/openclaw-plugin/{OPENCLAW_ENTRY_NAME}",
    # #15545 stage 2: Hermes' seam is a native Python plugin DIRECTORY, so this
    # is the plugin's ENTRY module — the file Hermes imports and therefore the
    # file the version contract grades. Derived from ``hook_install``'s artifact
    # contract so the detector and the installer cannot name different files
    # (#4680), exactly as the OpenClaw entry above is.
    "hermes": f"tortoise/hermes-plugin/{HERMES_ENTRY_NAME}",
    # #15607 stage 2: Antigravity's seam is a pair of SHELL hooks registered from
    # its own ``hooks.json`` — so the declared artifact is the CAPTURE half's
    # script, exactly as ``cursor`` above declares its session-end script and
    # not the pair. The install-probe half (``session-start.sh``) rides the same
    # generation.
    "antigravity": "tortoise/antigravity-hooks/session-end.sh",
}

#: The per-hook budget #3754 established and #3801 identified as the
#: load-bearing half of the contract: Claude Code cancels a SessionEnd hook at
#: its 1.5 s default, the budget rises to the highest per-hook timeout, and 60
#: is the documented ceiling.  Must stay equal to the value the dashboard
#: block emits (pinned by ``tests/test_capture_install.py``).
CLAUDE_TIMEOUT = 60

#: The cheaper per-turn budget.  The turn hook spools the transcript locally
#: (no network round-trip), so it does not need SessionEnd's 60 s; the
#: dashboard emits this value too.
CLAUDE_PER_TURN_TIMEOUT = 30

#: Claude Code capture hooks as ``(script, event, timeout)`` — THIS is the
#: single source of truth.  ``CLAUDE_SCRIPTS`` is DERIVED from it, so the files
#: the installer COPIES and the registrations it MERGES can never name
#: different sets of scripts.
#:
#: They once did (#3971 merge): ``hook_install._claude_layout()`` carried
#: ``session-turn.sh`` (added with the per-turn spool) while this module kept a
#: separately-maintained ``CLAUDE_SCRIPTS`` pair, so the installer placed TWO
#: scripts and ``detect_install`` demanded THREE — an install that reports
#: ``missing-script: session-turn.sh`` immediately after installing, with the
#: drift guard unable to say why.
#: Claude Code hooks as ``(script, event, timeout)`` — DERIVED from
#: ``hook_install.get_layout("claude").scripts`` so the layout, copy list,
#: registration merge, and drift detector can never disagree (#3971, #15816).
CLAUDE_CAPTURE_HOOKS: tuple[tuple[str, str, int], ...] = tuple(
    (s.name, s.event, s.timeout)
    for s in hook_install.get_layout("claude").scripts
    if s.timeout is not None
)

#: Claude Code hook scripts → ``.claude/hooks/`` (derived; see above).
CLAUDE_SCRIPTS: tuple[str, ...] = tuple(
    name for name, _, _ in CLAUDE_CAPTURE_HOOKS)

#: Codex's shipped capture hook (one script) and the event it registers.
CODEX_SCRIPT_NAME = "tortoise-session-end.sh"
CODEX_EVENT = "SessionEnd"

#: Cursor's shipped capture hook (one script) and the event it registers.
#: Cursor's `sessionEnd` is an IDE-only event (see the shipped hook's header):
#: cloud agents have no editor-lifetime session boundary.
CURSOR_SCRIPT_NAME = "tortoise-session-end.sh"
CURSOR_EVENT = "sessionEnd"

#: #2122: Cursor's shipped sessionStart INJECTION hook and the event it
#: registers.  `sessionStart` is Cursor's ONE push seam — the per-turn
#: `beforeSubmitPrompt` event has no injection field — and its output contract
#: is `{"additional_context": <digest>}` (snake_case).  Declared beside the
#: capture half so the two script/event pairs a Cursor install writes cannot
#: drift apart (#3971).
CURSOR_SESSION_START_SCRIPT_NAME = "tortoise-session-start.sh"
CURSOR_SESSION_START_EVENT = "sessionStart"

#: Codex hook registrations live in ``$CODEX_HOME/hooks.json`` — the ONE hook
#: source Codex CLI 0.154.0 actually reads (verified live, #3818): neither the
#: project-local ``<repo>/.codex/hooks.json`` nor ``<repo>/.codex/config.toml
#: [hooks]`` fires, with or without project trust. ``$CODEX_HOME`` is the
#: environment override (default ``~/.codex``).
CODEX_REGISTRATION_FILE = "hooks.json"
CODEX_HOOKS_SUBDIR = "hooks"

#: Cursor hook registrations live in ``~/.cursor/hooks.json`` — the ONE
#: user-scoped hook source Cursor 3.20.21 reads (``CursorHooksService`` joins
#: ``pathService.userHome() / ".cursor" / "hooks.json"``; verified against the
#: installed bundle, #3819).  Unlike Codex there is NO config-dir env var —
#: ``CURSOR_HOME`` does not exist in the app bundle.
CURSOR_REGISTRATION_FILE = "hooks.json"
CURSOR_HOOKS_SUBDIR = "hooks"

#: ``CLAUDE_TIMEOUT`` / ``CLAUDE_PER_TURN_TIMEOUT`` are declared beside
#: ``CLAUDE_CAPTURE_HOOKS`` above — one block, so each budget and the script it
#: belongs to cannot drift apart.

#: The extension name Pi auto-discovers under ``~/.pi/agent/extensions/``.
#: DERIVED from the install-contract registry: the seam's NAME and its version
#: contract are one fact, and the drift detector must inspect exactly the file
#: the installer writes.  Two independent literals could disagree, which would
#: leave the detector checking a path the installer never produced (#4680).
#: Evaluated at import: safe today because ``hook_install`` never imports this
#: module at module level — if that ever changes, this line becomes an
#: ImportError rather than a test failure, so keep the dependency one-way.
PI_EXTENSION_NAME = hook_install.ARTIFACT_CONTRACTS["pi"].install_name

#: Pi's per-turn READ extension (#2119), written by the SAME install run beside
#: the capture artifact.  Derived for the same #4680 reason as the line above:
#: the installer, the ``--uninstall`` verb and the drift detector must all name
#: the file the contract declares, or one of them edits a path nobody wrote.
PI_VOLUNTEER_EXTENSION_NAME = (
    hook_install.ARTIFACT_CONTRACTS["pi"].volunteer_source.name)

#: The legacy agent-infra extension directory name (#3713).  Pi's loader does
#: no basename dedupe, so ``tortoise-capture.ts`` and
#: ``tortoise-capture/index.ts`` are TWO extensions that both POST the same
#: ``session_id``.
LEGACY_PI_DIRNAME = "tortoise-capture"

#: Where the legacy entry is moved when disabled.  ⛔ THE DOT PREFIX RETIRES
#: NOTHING: Pi's ``discoverExtensionsInDir`` applies NO dot-prefix filter (the
#: loader contains no ``startsWith(".")`` at all) and resolves EVERY
#: subdirectory through ``resolveExtensionEntries``, so a dot-prefixed
#: directory is still LOADED.  This constant is only the non-destructive
#: DESTINATION of the rename; what actually stops the producer loading is the
#: entry point being retired INSIDE it (``index.ts`` → ``index.ts.disabled``),
#: which the installer does once the replacement seam is verified (#14342).
PI_DISABLED_DIRNAME = ".tortoise-capture.disabled"

#: The OTHER producer agent-infra installs (#3512, #3713's sibling): a
#: top-level ``extensions/reflect-hook.ts`` whose only handler is the
#: ``session_shutdown`` capture. It writes ONE record per quit session into
#: ``~/.tortoise/session-events/<day>.jsonl`` BEFORE its network attempt — for
#: EVERY session, whether or not the egress gate is open — and then POSTs the
#: same ``/v1/sessions`` body. So a box carrying both producers stores every
#: session TWICE, in two substrates, and drains both.
#:
#: MEASURED on the reference box (2026-11-25): 265/265 sessions in the capture
#: spool were ALSO in ``session-events/``, turn-for-turn identical except for
#: the truncation marker (the spool annotates a 5 000-char cut, reflect-hook
#: hard-slices). The four fields only reflect-hook records
#: (``metadata.team/projectRoot/prs/charCount``) are dropped by the drain at
#: filing time — see ``session_events_drain``'s payload builder — so nothing is
#: filed from them.
PI_SECOND_PRODUCER_NAME = "reflect-hook.ts"

#: Where the second producer is moved when disabled. NOT a loadable name: Pi's
#: loader takes top-level ``*.ts`` / ``*.js`` (``dist/core/extensions/loader.js``),
#: so ``<stem>.ts.disabled`` is skipped while the file itself lives on — the
#: same non-destructive contract as the legacy guard above.
#:
#: ⛔ DERIVED FROM THE NAME, NOT SPELLED OUT (#14342 round 25, finding 1).
#: :func:`_retire_pi_entry` produces its rename target from the PATH
#: (``f"{path.name}.disabled"``), so a hand-spelled ``"reflect-hook.ts.disabled"``
#: would be a SECOND derivation of one fact — and the drift is destructive, not
#: cosmetic. MEASURED with the two spellings disagreeing: a box holding a
#: preserved ``reflect-hook.ts.disabled`` plus a farm-recreated live
#: ``reflect-hook.ts`` returned ``ok=True``, the preserved bytes became the live
#: copy's, and the live copy was unlinked — a refusal turned into silent
#: destruction of the only preserved copy, reported GREEN. Deriving it here
#: makes the guards and the mutation read the same name by construction.
PI_SECOND_PRODUCER_DISABLED_NAME = f"{PI_SECOND_PRODUCER_NAME}.disabled"

#: ⛔ THE SAME PRODUCER UNDER THE OTHER NAME PI LOADS (#14342 round 19,
#: finding 6). Pi's ``isExtensionFile`` accepts ``*.ts`` **or** ``*.js``, so a
#: ``reflect-hook.js`` beside the seam is the second capture producer — and the
#: guard, which is name-exact on ``reflect-hook.ts``, never looked at it.
#: MEASURED: with ``reflect-hook.js`` present, ``install_capture("pi")``
#: returned ``ok=True`` with ``actions`` naming only the seam and the ``.js``
#: copy untouched — a GREEN install with TWO producers registered, which is
#: precisely the failure this guard exists to report. Any other loadable suffix
#: belongs here too; the check is driven off this tuple, never off a second
#: name test.
PI_SECOND_PRODUCER_OTHER_NAMES = ("reflect-hook.js",)

# ── #3516 §B / #3515 piece 12 — the client-timestamp floor ───────────────
# The store-proven check pairs with a FLOOR: the matched record's
# CLIENT-recorded instant must be strictly after the install, less a skew
# tolerance. The client value is the floor's input, NOT the server's
# ``capturedAt``: the server stamps the INGEST transaction time, so draining
# the pre-existing spool after an install would give every stale row
# ``capturedAt = now > install`` and the floor could only ever pass — it would
# exclude nothing it is about.
#
# The tolerance is ±5 minutes because the two sides are genuinely DIFFERENT
# CLOCKS (client vs server), and a client clock behind by MORE than the
# tolerance is rejected WITH A RECORDED REASON — never silently accepted.
FLOOR_SKEW_TOLERANCE_S = 300.0

#: The only ``client_captured_at_source`` value that can never count as a
#: floor pass. The backfill/import lane admits a record with no client
#: timestamp by DISABLING the floor for that turn — an honest gap, not a
#: silent pass (piece 12).
FLOOR_SOURCE_UNKNOWN = "unknown"

#: Verdicts. ``DISABLED`` is deliberately NOT a pass: a floor a run cannot
#: evaluate must never read as a floor that passed, which is the whole
#: falsifiability property the ``..._source`` sibling exists to preserve.
VERDICT_PASSED = "passed"
VERDICT_FAILED = "failed"
VERDICT_DISABLED = "disabled"


def install_at_unix(value) -> float | None:
    """Coerce an ``install_probe_{harness}`` state value to unix seconds.

    The probe endpoint records ``datetime.now(UTC).isoformat()`` — an ISO-8601
    **STRING** — so a caller wiring the floor to the recorded artifact must
    convert first. This is that conversion, named rather than left implicit,
    because passing the ISO string straight in as ``install_at`` raises
    ``TypeError: unsupported operand type(s) for -: 'str' and 'float'``.

    An absent or unparseable value returns ``None``, which the floor reports as
    DISABLED — never as a FAILURE, and never as a pass. A value that is present
    but is not a reading must therefore also return ``None``, which is why a
    non-finite number and a NAIVE datetime are both refused below.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        # `bool` first: it is an `int` subclass, so `True` would coerce to the
        # epoch-adjacent instant `1.0` — a clock reading that is not one.
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            # `float(10**400)` raises, and this function's contract is "present
            # but not a reading -> None", so raising would break it.
            return None
        # `json`/pydantic both admit `inf`/`nan`. Returning them would let the
        # floor compare them — a verdict computed from a non-reading. Absent is
        # the honest answer.
        return number if math.isfinite(number) else None
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # A NAIVE datetime is read as LOCAL time by `.timestamp()`, shifting the
        # floor by this box's UTC offset — measured 5 h here, two orders of
        # magnitude past the 300 s tolerance, so it silently flips the verdict.
        # The probe always writes an aware value (`datetime.now(UTC).isoformat()`).
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def client_capture_floor_verdict(
    client_captured_at: float | None,
    client_captured_at_source: str | None,
    install_at: float | None,
    *,
    tolerance: float = FLOOR_SKEW_TOLERANCE_S,
) -> tuple[str, str]:
    """The store-proven timestamp floor (#3516 §B, #3515 piece 12).

    Returns ``(verdict, reason)`` with verdict in
    {``VERDICT_PASSED``, ``VERDICT_FAILED``, ``VERDICT_DISABLED``}. The reason
    is always a real string so a rejection can never be silent.

    ``client_captured_at`` is unix seconds. ``install_at`` is ALSO unix
    seconds — NOT the raw ``install_probe_{harness}`` state value, which is an
    ISO-8601 string; pass that through :func:`install_at_unix` first. A
    ``client_captured_at_source`` of ``None`` is deliberately NOT disabled: it
    is the in-process recorder's shape (piece 12's row 1 — "none, the recorder
    always has a clock"), and only the explicit ``'unknown'`` marks an admitted
    backfill gap that must not count as a pass.
    """
    if client_captured_at is None:
        return VERDICT_DISABLED, (
            "no client_captured_at recorded — the floor cannot be evaluated")
    # A non-finite client instant is not a reading either: `inf` would PASS every
    # finite floor and `nan` would fail every one, both on a value that is not a
    # clock. The writers refuse these; a direct caller must not slip past — and
    # must not crash either, because `math.isfinite(10**400)` RAISES and a string
    # raises TypeError. A `bool` is an `int` subclass, so `isfinite` accepts it and
    # `True` would be compared as the instant `1.0` — the same trap the boundary
    # validator refuses.
    try:
        _client_is_finite = (
            not isinstance(client_captured_at, bool)
            and math.isfinite(client_captured_at))
    except (OverflowError, TypeError):
        _client_is_finite = False
    if not _client_is_finite:
        return VERDICT_DISABLED, (
            f"client_captured_at {client_captured_at!r} is not a finite instant — "
            "the floor cannot be evaluated")
    if client_captured_at_source == FLOOR_SOURCE_UNKNOWN:
        return VERDICT_DISABLED, (
            "client_captured_at_source is 'unknown' — an admitted backfill gap, "
            "which can never be counted as a floor pass")
    if install_at is None:
        return VERDICT_DISABLED, (
            "no install probe recorded for this harness — the floor cannot be "
            "evaluated")
    # A recorded-but-UNUSABLE probe is not an ABSENT one. The reason string is the
    # only signal a refused capture carries, so misattributing the cause here (the
    # round-5 review caught it) would send a reader looking for a missing probe
    # when the probe exists and is malformed.
    if isinstance(install_at, bool):
        return VERDICT_DISABLED, (
            f"install_at is a {type(install_at).__name__}, not a unix timestamp "
            "— the recorded probe value is unusable, so the floor cannot be "
            "evaluated")
    # A non-finite install time is not an observation either: `inf` makes the
    # floor unreachable and `nan` makes every comparison false.
    try:
        _install_is_finite = math.isfinite(install_at)
    except (OverflowError, TypeError):
        _install_is_finite = False
    if not _install_is_finite:
        return VERDICT_DISABLED, (
            f"install_at {install_at!r} is not a finite instant — the floor "
            "cannot be evaluated")
    # An install time at or before the epoch is not an observation: it is the
    # ABSENT encoding, and it would yield `floor = -tolerance`, which every client
    # clock passes — a floor-pass on the absence of a floor.
    #
    # Deliberately NOT extended to `install_at - tolerance <= 0`: a small but
    # POSITIVE install time means the capture genuinely happened after the
    # install, and PASS is the correct answer for that input — the floor's job is
    # to reject a capture that PREDATES the install, not to validate the probe.
    # Extending it would also destroy `tolerance=inf`, the only way to express
    # "the floor is deleted" (see `test_floor_mutation_control`).
    if install_at <= 0:
        return VERDICT_DISABLED, (
            f"install_at {install_at:.3f} is at or before the epoch — not a "
            "recorded install time, so the floor cannot be evaluated")
    floor = install_at - tolerance
    if client_captured_at > floor:
        return VERDICT_PASSED, (
            f"client_captured_at {client_captured_at:.3f} > install "
            f"{install_at:.3f} − tolerance {tolerance:.0f}")
    behind = floor - client_captured_at
    return VERDICT_FAILED, (
        f"client clock is {behind:.1f}s behind the install floor "
        f"(client_captured_at {client_captured_at:.3f} <= install "
        f"{install_at:.3f} − tolerance {tolerance:.0f}) — rejected")


@dataclass(frozen=True)
class InstallResult:
    """The outcome of one :func:`install_capture` call.

    ``error`` non-empty means the install did not complete and the caller must
    fail loudly (non-zero exit, message on stderr).  ``changed`` False with no
    ``error`` means re-running was a clean no-op — the state on disk is already
    the installed state.

    ``actions`` MAY be non-empty WHEN ``error`` IS SET (#10241).  They name the
    writes that LANDED before the failure — a ``.bak`` holding the user's own
    seam, a legacy extension renamed to ``.tortoise-capture.disabled/`` — and
    the caller MUST print them beside the failure, not instead of it: a user
    told only ``FAILED`` cannot find the backup, and one of those writes has
    already changed what the harness loads.  Never return a fresh result to
    hide them, and never describe a result with actions as "nothing happened".

    This is a CONTRACT, not a convenience: two CLI renderers shipped the same
    defect by short-circuiting on ``not result.ok`` before printing the actions
    (``tortoise install`` and ``hooks upgrade``), so a future consumer of these
    results is expected to render them rather than re-derive the rule.
    """

    harness: str
    changed: bool = False
    actions: tuple[str, ...] = ()
    error: str = ""
    #: Which artifact(s) THIS run WROTE (or, for
    #: :func:`remove_capture`, REMOVED), by INSTALL NAME
    #: (``tortoise-capture.ts`` / ``tortoise-volunteer.ts``). ``changed`` stays the union, because most
    #: callers only ask "did anything happen" — but Pi installs TWO artifacts
    #: from one call, so a caller that names one of them in a user-facing
    #: sentence must ask about that artifact, not about the union (#11584
    #: review finding 1: the summary printed "Pi capture extension installed."
    #: for a run that wrote only the read seam).
    #:
    #: ⛔ EMPTY UNDER ``--dry-run``, by contract: `changed` keeps its
    #: would-change meaning there (a dry run reports what it *would* do), while
    #: this field answers only "what did this run WRITE" — nothing. A caller
    #: that prints an "installed" sentence must therefore key on THIS field and
    #: get silence for a dry run, rather than relying on its own `dry_run`
    #: check (which was the only guard until #11584 review round 9).
    changed_artifacts: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.error


def _atomic_bytes(dst: Path, data: bytes, mode: int) -> None:
    """Replace ``dst`` with ``data`` atomically, setting ``mode``.

    A fresh same-dir temp + ``os.replace`` swaps the directory entry rather
    than writing through the existing inode, so a hard-linked or symlinked
    target is replaced instead of being written through, and a crash mid-write
    cannot leave a truncated artifact behind.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst.parent), prefix=dst.name + ".", suffix=".tortoise-tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _is_regular_unchanged(dst: Path, data: bytes) -> bool:
    """True when ``dst`` is a regular file whose bytes already equal ``data``.

    A symlink or a non-regular file is never "unchanged" — it must be replaced
    (the symlink itself, not its target) or refused, never silently accepted.
    """
    if dst.is_symlink() or not dst.is_file():
        return False
    try:
        return dst.read_bytes() == data
    except OSError:
        return False


def _refuse_non_regular(dst: Path) -> str:
    """Refusal when ``dst`` exists and is not a regular file, else ``""``.

    A directory / FIFO / socket at a script path must be refused with the
    documented populated :attr:`InstallResult.error`, never written through and
    never surfaced as a bare ``OSError`` traceback out of
    :func:`_atomic_bytes`.  A symlink is not refused here (it is replaced — the
    link, not its target); a path that does not exist is fine.
    """
    if dst.is_symlink() or not dst.exists():
        return ""
    if dst.is_file():
        return ""
    return (f"Refusing: {dst} exists but is not a regular file — move it "
            "aside and re-run")


def hermes_backup_path(plugin_dir: Path, name: str) -> Path:
    """Where a differing Hermes plugin file is preserved: NEXT TO the directory.

    ``plugin_dir.parent / "<dir>-<name>.bak[.N]"``. ⛔ Deliberately not inside:
    Hermes discovers everything under ``plugins/<dir>/`` and this installer's own
    ownership test wants ``__init__.py`` there, so an in-directory backup leaves a
    directory that no verb recognises and none will clear (see
    :func:`_install_hermes`).
    """
    base = plugin_dir.parent / f"{plugin_dir.name}-{name}"
    candidate = base.with_suffix(base.suffix + ".bak")
    n = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = base.with_suffix(base.suffix + f".bak.{n}")
        n += 1
    return candidate


def _backup_path(dst: Path) -> Path:
    """The ``<name>.bak`` path a differing install target is preserved to.

    Mirrors :func:`tortoise.hook_install.upgrade_install`: the first free
    ``<name>.bak``, then ``<name>.bak.N``.  A dangling symlink at a candidate
    name is skipped (``exists()`` is False for it, but it would be followed),
    so the backup never writes through a planted link.
    """
    candidate = dst.with_suffix(dst.suffix + ".bak")
    n = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = dst.with_suffix(dst.suffix + f".bak.{n}")
        n += 1
    return candidate


def _foreign_install_refusal(dst: Path, data: bytes) -> str:
    """Refusal when ``dst`` is a differing file that is not a Tortoise artifact.

    The sibling ``hook_install.upgrade_install`` refuses the same file rather
    than silently deactivating another product's hook.  A file whose bytes
    already match the shipped artifact is never foreign (and is handled as an
    unchanged install); a symlink is not inspected here — it is replaced, not
    written through.  Returns ``""`` when ``dst`` is missing, matches, is a
    symlink, or looks like one of ours.
    """
    if dst.is_symlink() or not dst.is_file():
        return ""
    if _is_regular_unchanged(dst, data):
        return ""
    if hook_install._looks_like_our_script(dst):
        return ""
    return (f"Refusing: {dst} exists but does not look like a Tortoise "
            "artifact — move it aside and re-run, so a foreign file is not "
            "silently replaced")


def _symlink_escape(root: Path, target: Path, *, label: str) -> str:
    """Refusal message when any component of ``target`` under ``root`` escapes.

    A repo/config symlink must not write through to a real file elsewhere
    (``.claude/settings.json`` → ``~/.claude/settings.json``).  Resolved paths
    are compared on both sides, so a root reached via a symlinked alias
    (macOS ``/tmp`` → ``/private/tmp``, a git worktree) is not a false
    positive.  Returns ``""`` when the path is safe.

    The in-root carve-out applies to the **leaf** only.  A symlinked
    intermediate directory (``.claude/hooks`` → an in-root directory) is
    refused even though it stays inside the root: the install would write
    through it and report success, while #3866's ``detect_install`` reports
    ``symlinked-install`` and ``upgrade_install`` refuses the same tree — an
    install the repair path cannot maintain is not an install.  A leaf
    symlink (``.claude/hooks/session-end.sh`` → an in-root file) IS accepted:
    ``_atomic_bytes`` replaces the link with a regular file, so the resulting
    state is one ``status`` reads as current.

    A symlink LOOP (``Path.resolve()`` raises ``RuntimeError`` on Py3.12, not
    ``OSError``) is returned as this same refusal message rather than
    escaping ``install_capture`` as a traceback (#3808 R17).
    """
    try:
        root_r = root.resolve()
    except (OSError, RuntimeError) as e:
        # Py3.12 ``Path.resolve()`` raises ``RuntimeError`` (deliberately, not
        # ``OSError``) on a symlink cycle; the module promises a populated
        # result, so a cyclic root is a refusal, never a traceback.
        return (f"{root} is a symlink that cannot be resolved "
                f"({e.__class__.__name__}: {e}) — "
                f"the {label} contains a symlink loop. Fix the symlink chain "
                "and re-run.")
    try:
        rel_parts = target.relative_to(root).parts
    except ValueError:
        rel_parts = target.parts  # target outside root — fall back to leaf
    cur = root
    for index, part in enumerate(rel_parts):
        cur = cur / part
        if not cur.is_symlink():
            continue
        try:
            resolved = cur.resolve()
        except (OSError, RuntimeError) as e:
            return (
                f"{cur} is a symlink that cannot be resolved "
                f"({e.__class__.__name__}: {e}) — "
                f"a symlink loop in the {label}. Fix the symlink chain "
                "(unlink the cyclic link first) and re-run."
            )
        if resolved != root_r and root_r not in resolved.parents:
            return (
                f"{cur} resolves to {resolved} — outside the {label} "
                f"{root_r}. Symlinked configs are not touched (unlink the "
                "symlink first)."
            )
        if index != len(rel_parts) - 1:
            return (
                f"{cur} is a symlink to {resolved}, inside the {label} "
                f"{root_r} — a symlinked hooks directory is not an install "
                "`tortoise hooks status` reads as current (and `tortoise "
                "hooks upgrade` refuses it), so nothing is written through "
                "it. Replace the symlink with a real directory and re-run."
            )
    return ""


def _preflight_probe(dirs: list[Path]) -> str:
    """The WRITE-FREE half of the pre-flight: could ``dirs`` be installed to?

    Every target must be creatable-or-usable as found: any existing component
    at the target must already be a directory, an existing target must itself
    be writable, and the nearest existing ancestor of a not-yet-existing
    target must be writable (else the real run's ``mkdir`` fails).  Nothing is
    created or modified, so ``--dry-run`` runs it too (#3808 R25): a dry run
    over an impossible install (``.claude/hooks`` is a file) must refuse with
    a non-zero exit exactly as the real run does, instead of printing
    ``[dry-run] would install …`` and exiting 0.

    Returns ``""`` on success, a refusal message otherwise.
    """
    for d in dirs:
        anc = d
        while not anc.exists() and not anc.is_symlink() and anc != anc.parent:
            anc = anc.parent
        if not anc.is_dir():
            return (f"cannot install into {d}: {anc} is not a directory "
                    f"(move it aside or pass an explicit install root)")
        # A not-yet-existing target is created under ``anc``; a dangling
        # symlink is left as the target itself (``mkdir`` would raise).
        probe = d if (d.exists() or d.is_symlink()) else anc
        if not os.access(probe, os.W_OK):
            return f"cannot install into {d}: directory is not writable"
    return ""


def _preflight_writable(dirs: list[Path]) -> str:
    """Create ``dirs`` and prove each is writable *before* the first write.

    A half-install that reports success is the failure mode this exists to
    prevent: an unwritable hooks dir must abort the whole install before a
    script or a settings entry is written, not after.  Returns ``""`` on
    success, a refusal message otherwise.

    ``_preflight_probe`` runs first so a refusal that needs no write (an
    impossible path) is identical under ``--dry-run`` and a real run; the
    ``mkdir`` below is the only write this function performs.
    """
    refusal = _preflight_probe(dirs)
    if refusal:
        return refusal
    for d in dirs:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return f"cannot create {d}: {e.__class__.__name__}: {e}"
        if not os.access(d, os.W_OK):
            return f"cannot install into {d}: directory is not writable"
    return ""


def _is_our_script_command(command: str, script_name: str,
                           hooks_dir: str, root: Path) -> bool:
    """True when ``command`` EXECUTES this project's hook ``script_name``.

    Delegates to :func:`tortoise.hook_install._invokes_script` — the ONE
    classifier the drift/repair path (``tortoise hooks status|upgrade``) also
    uses.  A second copy here, however carefully mirrored, drifted from it on
    10 of 21 command forms (``/bin/sh <hook>`` was appended a SECOND
    registration, so the hook ran twice; ``sudo -u <hook>`` was read as ours,
    which is the fail-open shape that stamps a timeout with no real
    registration).  Delegation enforces the contract structurally: one
    function, two callers, no copy to diverge.

    Confinement to the install is provided by ``hook_install`` itself — a
    token resolving to a DIFFERENT file (a vendored
    ``vendor/.claude/hooks/session-end.sh``, an absolute path outside
    ``root``) is somebody else's hook, and a ``$VAR`` token
    (``$CLAUDE_PROJECT_DIR/.claude/hooks/…``, the form Claude Code documents)
    is resolved against ``root`` only when the variable IS the project root
    (``$CLAUDE_PROJECT_DIR`` / ``$PWD``); any other variable is foreign.  The
    old directory-suffix fallback judged ``$OTHER_PROJECT/.claude/hooks/…``
    ours, which stamped the timeout on a foreign entry and never registered
    the real one — a silent no-capture (#3864 residual 1).
    """
    return hook_install._invokes_script(command, script_name, hooks_dir, root)


def _our_command_dicts(entry: object, script_name: str, hooks_dir: str,
                       root: Path) -> list[dict]:
    """Every child command dict of ``entry`` that runs our ``script_name``.

    DELEGATES to :func:`tortoise.hook_install._entry_command_dicts` — the ONE
    entry-shape reader the drift/repair path also uses.  This was a
    hand-mirrored copy, and a copy is exactly the drift this module already
    paid for on the tokenizer side: tightening the shape gate here (or there)
    left the other surface reading a flat event-level ``{type, command}`` —
    which Claude Code silently IGNORES — as a live registration, so the
    install reported success while the project captured nothing.  One
    function, two callers: the entry-shape contract (an entry needs a
    ``hooks`` ARRAY of properly typed child commands) cannot diverge between
    the installer and ``tortoise hooks status|upgrade``.  ALL children are
    inspected, never just the first: ours may sit behind a foreign hook in the
    same array, and one left untimed is cancelled at Claude Code's 1.5 s
    default.
    """
    return hook_install._entry_command_dicts(entry, script_name, hooks_dir, root)


def _stale_volunteer_command_dicts(
    entry: object,
    script_name: str,
    harness_arg: str,
    *,
    flat: bool = False,
) -> list[dict]:
    """Return nested/flat command dicts pointing at a stale/moved
    ``volunteer-turn.sh`` path for ``harness_arg`` (e.g.
    ``/old/vanished/path/volunteer-turn.sh codex``), so reinstall repairs them
    in place rather than appending a duplicate entry (#15816)."""
    if script_name != "volunteer-turn.sh":
        return []
    candidates: list[dict] = []
    if flat:
        if isinstance(entry, dict):
            candidates = [entry]
    elif isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
        candidates = [h for h in entry["hooks"] if isinstance(h, dict)]
    matched: list[dict] = []
    for h in candidates:
        cmd = h.get("command")
        if not isinstance(cmd, str):
            continue
        tokens = hook_install._split_command(cmd)
        if not tokens or not hook_install._command_is_simple(tokens):
            continue
        raw_args = [tok for tok, _q, _l in tokens]
        head = raw_args[0]
        if not (head == "volunteer-turn.sh" or head.endswith("/volunteer-turn.sh")):
            continue
        if len(raw_args) == 1 or (len(raw_args) >= 2 and raw_args[-1] == harness_arg):
            matched.append(h)
    return matched


def merge_capture_hooks(data: dict, *, timeout: int | None = None,
                        hooks_dir: str = ".claude/hooks",
                        root: str | os.PathLike[str] = ".",
                        include_inject: bool = True) -> dict:
    """Merge the Claude hook registrations into ``settings.json``, in place.

    Derived from ``hook_install.get_layout("claude").scripts`` (#15816).
    When ``include_inject=False`` (e.g. ``tortoise record on``), optional
    ``capability == "inject"`` specs are skipped unless already registered.
    """
    root_path = Path(root)
    layout = hook_install.get_layout("claude")
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
        data["hooks"] = hooks
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not a JSON object')
    for spec in layout.scripts:
        script_name = spec.name
        event = spec.event
        script_timeout = spec.timeout if spec.timeout is not None else CLAUDE_TIMEOUT
        effective = script_timeout if timeout is None else timeout
        base_cmd = f"{hooks_dir}/{script_name}"
        if spec.command_args:
            import shlex as _shlex
            cmd_str = " ".join([base_cmd, *(_shlex.quote(a) for a in spec.command_args)])
        else:
            cmd_str = base_cmd
        entries = hooks.get(event)
        if entries is None:
            if not include_inject and spec.capability == "inject":
                continue
            entries = []
            hooks[event] = entries
        if not isinstance(entries, list):
            raise ValueError(f'"{event}" entries are not a list')
        registered: list[dict] = []
        for entry in entries:
            registered.extend(
                _our_command_dicts(entry, script_name, hooks_dir, root_path))
        if not registered and spec.name == "volunteer-turn.sh":
            stale_matches: list[dict] = []
            for entry in entries:
                stale_matches.extend(
                    _stale_volunteer_command_dicts(entry, script_name, "claude"))
            if stale_matches:
                for existing in stale_matches:
                    existing["command"] = cmd_str
                    current = existing.get("timeout")
                    if (not hook_install._is_timeout_budget(current)
                            or current < effective):
                        existing["timeout"] = effective
                    existing.setdefault("type", "command")
                continue
        if registered:
            # Ours already: repair timeout (never downgrade) and missing
            # command_args via the shared _split_command()-guarded helper.
            for existing in registered:
                current = existing.get("timeout")
                if (not hook_install._is_timeout_budget(current)
                        or current < effective):
                    existing["timeout"] = effective
                repaired = hook_install._repair_command_args(
                    existing.get("command", ""), spec)
                if repaired is not None:
                    existing["command"] = repaired
                existing.setdefault("type", "command")
            continue
        if not include_inject and spec.capability == "inject":
            continue
        entries.append({
            "matcher": "",
            "hooks": [{
                "type": "command",
                "command": cmd_str,
                "timeout": effective,
            }],
        })
    return data


def _load_settings(path: Path) -> tuple[dict | None, str]:
    """Read+parse ``settings.json``; ``({}, "")`` when absent.

    Returns ``(None, refusal)`` for anything that must not be clobbered:
    invalid JSON, invalid UTF-8, an unreadable file, or a non-object top level.
    """
    if not path.exists():
        return {}, ""
    if not path.is_file():
        return None, f"{path} exists but is not a regular file — refusing to touch it"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        return None, f"cannot read {path}: {e.__class__.__name__}: {e}"
    except UnicodeDecodeError as e:
        return None, (f"{path} is not valid UTF-8 ({e}) — refusing to touch it. "
                      "Merge manually.")
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        return None, (f"{path} exists but is not valid JSON ({e}) — refusing to "
                      "touch it. Merge manually.")
    if not isinstance(parsed, dict):
        return None, (f"{path} exists but its top level is not a JSON object — "
                      "refusing to touch it. Merge manually.")
    return parsed, ""


def codex_home(home: Path) -> Path:
    """Resolve Codex's config root: ``$CODEX_HOME`` when set, else ``~/.codex``.

    Codex honors ``CODEX_HOME`` for its whole config/auth tree, so an install
    that ignored it would register the hook in a file Codex never reads on
    every non-default setup. ``home`` is the user home (injectable for tests).

    DELEGATES to :func:`tortoise.hook_install.default_root` — the ONE resolver
    ``tortoise hooks status|upgrade`` also uses, so the installer and the CLI
    can never disagree about where Codex's hooks live (#3818).
    """
    return hook_install.default_root(
        hook_install.get_layout("codex"), home)


def cursor_home(home: Path) -> Path:
    """Resolve Cursor's config root: ``~/.cursor`` (no env override).

    Cursor resolves its hook source as
    ``pathService.userHome() / ".cursor" / "hooks.json"`` (verified against
    Cursor 3.20.21's bundle, #3819) and has NO config-dir env var — unlike
    Codex's ``CODEX_HOME``, ``CURSOR_HOME`` does not exist.  ``home`` is the
    user home (injectable for tests).

    DELEGATES to :func:`tortoise.hook_install.default_root` — the ONE resolver
    ``tortoise hooks status|upgrade`` also uses, so the installer and the CLI
    can never disagree about where Cursor's hooks live.
    """
    return hook_install.default_root(
        hook_install.get_layout("cursor"), home)


def grok_home(home: Path) -> Path:
    """Resolve Grok Build CLI's config root: ``$GROK_HOME`` when set, else ``~/.grok``.

    DELEGATES to :func:`tortoise.hook_install.grok_home` — the ONE resolver
    ``tortoise hooks status|upgrade`` and ``tortoise install cursor`` share
    (#17287).
    """
    return hook_install.grok_home(home)


def antigravity_home(home: Path) -> Path:
    """Resolve Antigravity's GLOBAL config root: ``~/.gemini/config``.

    Antigravity documents no environment override for this directory (the CLI
    and the standalone IDE both read ``~/.gemini/config/mcp_config.json`` and
    ``~/.gemini/config/hooks.json``), so unlike Codex there is no env var to
    honour. ``home`` is the user home (injectable for tests).

    DELEGATES to :func:`tortoise.hook_install.default_root` — the ONE resolver
    ``tortoise hooks status|upgrade`` and ``session verify`` also use, so the
    installer and the readers can never disagree about where the seam lives.

    For repo-only hooks, use :func:`antigravity_workspace_root` via
    ``scope="workspace"`` (#16017).
    """
    return hook_install.default_root(
        hook_install.get_layout("antigravity"), home)


def antigravity_workspace_root(workspace: Path) -> Path:
    """Resolve Antigravity's WORKSPACE config root: ``<workspace>/.agents``.

    #16017: workspace-scoped Antigravity hooks live in
    ``<workspace>/.agents/hooks.json`` with scripts under
    ``<workspace>/.agents/hooks/``, firing only inside that repository without
    touching ``~/.gemini/config/hooks.json``.

    The resolution itself lives in :func:`hook_install.workspace_scope_root`, so
    the installer, ``tortoise hooks status|upgrade`` and ``session verify`` — the
    readers a workspace install is inspected with — cannot disagree about where
    a ``--dir`` seam lives.
    """
    return hook_install.workspace_scope_root(
        hook_install.get_layout("antigravity"), Path(workspace))


def _workspace_dir_refusal(harness: str, scope: str | None,
                           root: str | os.PathLike[str],
                           home: Path | None) -> str | None:
    """Refuse a ``--scope workspace`` whose ``--dir`` IS Antigravity's global root.

    ``--dir`` names a WORKSPACE; ``~/.gemini/config`` is the harness's own
    ``$HOME``-scoped root, and a reader round-trips it (``hook_install.
    explicit_dir_root``). A WRITER must not: resolving it to
    ``~/.gemini/config/.agents`` invents a seam no client reads, and NOT
    resolving it installs the machine-wide recorder for a user who asked for a
    repo-only one (#16054 review round 6, P1). Refuse, and name the verb that
    does what they meant.
    """
    if scope != "workspace" or harness != "antigravity":
        return None
    # ⛔ `Path.home()` IS INSIDE THE GUARD. Evaluated at the call site it raised
    # `RuntimeError: Could not determine home directory.` straight through
    # `record on|off --scope workspace` on a LITERAL `$HOME` (`'~'`, `'~/x'`),
    # i.e. a traceback where every sibling resolution reports an InstallResult —
    # the raise-set `default_root` documents and this module's catch-all exists
    # for. (A RELATIVE `$HOME` does not raise; it resolves cwd-relative, #16110.)
    try:
        layout = hook_install.get_layout("antigravity")
        global_root = hook_install.default_root(
            layout, Path(home) if home is not None else Path.home()).resolve()
        # ⛔ The `--dir` VALUE is a raise site for the same reason, and it is a
        # SEPARATE one: `--dir '~someone/repo'` names a user `expanduser`
        # cannot resolve, so it raises even though `$HOME` is perfectly fine —
        # the `Path.home()` guard above succeeds and never fires, and the
        # traceback came straight out of `record on|off --scope workspace`
        # (#16102 review round 4, P2).
        given = Path(root).expanduser().resolve()
    except Exception:
        return None
    # `<global root>/.agents` is the same mistake one level down — `install
    # antigravity` strips it, so `record on|off --scope workspace` must refuse it
    # rather than write a seam no client reads (#16054 review round 8).
    seam = (given.parent if layout.workspace_subdir is not None
            and given.name == layout.workspace_subdir else given)
    if seam != global_root:
        return None
    return (f"--dir {root} is Antigravity's GLOBAL config root "
            f"({global_root}), not a workspace. `--scope workspace` needs the "
            "repository directory (`--dir <repo>`, which resolves to "
            "<repo>/.agents); to write the global seam use `--scope global` "
            "or omit --dir.")


def _scope_refusal(harness: str, scope: str | None) -> str | None:
    """Why ``scope`` cannot be honoured for ``harness``, else ``None``.

    ``scope`` is the PER-ROOT selector these two functions honour — ``global``
    or ``workspace`` — and ``None`` keeps the harness's own default. ``both`` is
    a CLI-level convenience that ``_cmd_install_antigravity`` EXPANDS into one
    call per root, so accepting it here silently did the GLOBAL half only: a
    ``remove_capture(..., scope="both")`` reported success while a workspace
    seam stayed installed (#16054 review, P2). Refusing it keeps the wording
    honest instead of silently answering a different question.
    """
    if scope is None:
        return None
    if harness != "antigravity":
        # The `--dir` advice is CLAUDE's only: the HOME-scoped seams (codex,
        # cursor, pi, …) ignore `--dir`, and printing it there is an instruction
        # that cannot work — the same defect the `record` no-op arm refuses
        # (#16054 review round 7, P2).
        hint = " (for claude, pass --dir <project>)" if harness == "claude" else ""
        return (f"--scope {scope!r} is only supported for antigravity"
                f"{hint}")
    if scope not in ("global", "workspace"):
        return (f"invalid scope {scope!r} for antigravity (expected 'global' or "
                "'workspace' — 'both' is the CLI's per-root expansion)")
    return None


def pi_home(home: Path) -> Path:
    """Resolve Pi's extension root: ``~/.pi/agent/extensions``.

    Pi has NO ``HarnessLayout`` (its seam is not a scripted hook, so
    ``hook_install.default_root`` cannot answer for it), so the directory is
    part of the artifact contract in ``hook_install`` — the
    ``ARTIFACT_CONTRACTS["pi"].root_relpath`` field — which this delegates to,
    so the contract, the installer, ``session verify`` and ``doctor`` all read
    ONE declaration of where the seam lives (#4680).
    """
    root = hook_install.artifact_root("pi", Path(home))
    if root is None:  # pragma: no cover - "pi" is a registered contract
        raise RuntimeError(
            "'pi' is missing from hook_install.ARTIFACT_CONTRACTS")
    return root


def _refuse_if_pi_agent_dir_is_unresolvable() -> None:
    """Refuse the pi CAPTURE install when `PI_CODING_AGENT_DIR` is un-creditable.

    ⛔ THE MCP HALF ALREADY REFUSES THESE SHAPES; the capture half must not green
    them (#14904 review round, P2). `mcp_selfcheck._pi_agent_dir` answers
    ``Path.home()/".pi"/"agent"`` when `_pi_agent_dir_is_known()` is False — a
    shape pi resolves by ITS own rules (`~user`, a relative value, and a `file:`
    value pi will not or cannot convert), none of which this code reproduces — and
    `active_loaders` therefore credits NO
    pi loader, so `tortoise onboard --harness pi` refuses the MCP write. Measured
    before this guard, with `PI_CODING_AGENT_DIR='~weird'`: the MCP step refused
    correctly while `install_capture("pi")` reported ``changed=True`` and wrote
    ``tortoise-capture.ts`` / ``tortoise-volunteer.ts`` into the DEFAULT agent dir
    — a seam pi does not load, reported as installed, beside a correct refusal.

    ⛔ CALLED UNCONDITIONALLY, and the refusal covers `--dir` too (rounds 2 and 3). A
    supplied `home` is NOT evidence about where pi looks: `hooks upgrade`'s
    no-`--dir` path passes `artifact_home(root)`, which for an un-creditable shape IS
    `Path.home()`, so scoping the guard to `home is None` skipped it on the very
    target it exists to refuse and `hooks upgrade` printed an unqualified success
    over a directory pi never loads. The message states that `--dir` does not help,
    because the only `--dir` this CLI accepts ends in `.pi/agent/extensions`.

    A POPULATED error, never a traceback: `install_capture`'s catch-all turns this
    into ``InstallResult.error`` and a non-zero exit.
    """
    from tortoise import mcp_selfcheck

    if mcp_selfcheck._pi_agent_dir_is_known():
        return
    # ⛔ ONE CAUSE, ONE DECLARATION (round 29, P2). This sentence used to say pi "resolves
    # this shape by its own rules", which is FALSE for the `file:` values `_pi_agent_dir`
    # now refuses: pi RAISES on those (`getAgentDir()` → `fileURLToPath` TypeError), so one
    # `onboard` run printed "pi has no agent directory at all" from the MCP half and "a
    # shape pi resolves by its own rules" from this half — the two-contradicting-diagnoses
    # defect `pi_agent_dir_unresolvable` exists to remove. Ask that one declaration.
    unresolvable = mcp_selfcheck.pi_agent_dir_unresolvable()
    raise RuntimeError(
        f"{unresolvable}. NOTHING was written: the capture extension would land in a "
        "directory pi never loads. `--dir` does not help — the only directory this "
        "command accepts is derived from the same default, which pi does not read here. "
        "Use an absolute path, `~`, a `~/…` value or a well-formed `file:///abs/path` URL.")


def _merge_capture_hooks(data: dict, *, script_name: str, event: str,
                         command: str, root: str | os.PathLike[str],
                         hooks_dir: str, flat: bool,
                         container: str = "hooks",
                         cursor_contract: bool = False,
                         rearm_disabled_hook: bool = True,
                         windows_command: str | None = None) -> dict:
    """Shared merge for a HOME-scoped harness's capture registration.

    ONE implementation for Codex, Cursor and Antigravity: only ``flat``, the
    container key and the event/script names differ, and a per-harness copy is
    exactly the sibling divergence #4024 paid four review cycles for.

    ``container`` is the document's top-level key holding the event map
    (``hook_install.HarnessLayout.hook_container``): ``"hooks"`` for the
    Codex/Cursor documents, our hook's NAME for Antigravity's hook-name-keyed
    ``hooks.json``.  ``rearm_disabled_hook`` is the caller's ownership verdict
    for a container that carries ``"enabled": false`` — it must be ``False``
    when the container holds a handler we did not write (see the call site).
    ``cursor_contract`` selects the two file-format rules that
    are CURSOR's, not the flat shape's — the positive-integer ``version`` and
    the whole-document structural refusal.  ⛔ Declared separately because a
    flat-handler document is not necessarily Cursor's: writing ``version`` into
    Antigravity's file would define a hook named "version".

    Merge, never overwrite: every unrelated key, every other event, and any
    foreign hook already registered under ``event`` survive untouched (a
    foreign hook is *appended after*, never replaced). An existing
    registration of ours is repaired in place to the current ``command`` —
    these harnesses resolve the command string relative to their own cwd, so a
    relative or stale-path registration is a silent no-capture; the absolute
    path the installer emits is the fix.

    ``flat`` emits Cursor's flat script object (``{"command": …}``); the
    default emits the nested matcher-group shape Codex 0.154.0 accepts
    (``[{hooks: [{type: "command", command: …}]}]`` — the same shape
    ``hook_install._entry_command_dicts`` reads; a flat event-level
    ``{type, command}`` is silently ignored by Codex).

    Raises :class:`ValueError` for a shape that cannot be merged safely.
    """
    root_path = Path(root)
    if cursor_contract:
        # Cursor's `hooks.json` REQUIRES a positive-integer `version`; without
        # it Cursor rejects the WHOLE file and loads NO hooks (verified live:
        # Cursor 3.20.21 logs `Invalid user config: Config version must be a
        # number`).  Set it when absent/invalid; never overwrite a valid value.
        version = data.get("version")
        if not hook_install._is_positive_int_value(version):
            data["version"] = 1
    hooks = data.get(container)
    if hooks is None:
        hooks = {}
        data[container] = hooks
    if not isinstance(hooks, dict):
        raise ValueError(f'"{container}" is not a JSON object')
    if (container != "hooks" and hooks.get("enabled") is False
            and rearm_disabled_hook):
        # ⛔ A NAMED hook definition can be switched off WITHOUT being removed
        # (`"enabled": false`, docs antigravity.google/docs/hooks). Present but
        # never run is indistinguishable from installed to every reader, so an
        # install/re-arm must switch it back on — otherwise the action lines
        # report a merge over a seam the harness will not execute, and the
        # `settings-hook-disabled` drift finding can never converge.
        # ⛔ AND ONLY WHEN THE CONTAINER HOLDS NOTHING BUT OUR HANDLERS. The flag
        # is a property of the hook NAME: a user's own hook called `tortoise`
        # shares it, and the merge APPENDS beside a foreign handler rather than
        # replacing it, so flipping the definition on would start a script
        # Tortoise never wrote. The caller decides (`rearm_disabled_hook`) because
        # only it holds the whole layout — every script, not just this one.
        hooks["enabled"] = True
    entries = hooks.get(event)
    if entries is None:
        entries = []
        hooks[event] = entries
    if not isinstance(entries, list):
        raise ValueError(f'"{event}" entries are not a list')
    if cursor_contract:
        # Cursor's validator rejects the WHOLE document — after which NO hook
        # fires — on an unknown event key, a non-list event, or any entry it
        # cannot parse.  Refuse loudly rather than append beside a broken
        # entry and report success (#3819).  (The version key is set above,
        # and structure is checked independently of it so a bad version can
        # never mask a structural defect.)
        refusal = hook_install._flat_structure_refusal(data)
        if refusal:
            raise ValueError(f"hooks.json {refusal}")
    registered: list[dict] = []
    for entry in entries:
        registered.extend(hook_install._entry_command_dicts(
            entry, script_name, hooks_dir, root_path, flat=flat))
    if not registered and script_name == "volunteer-turn.sh":
        harness_arg = command.split()[-1] if command.split() else ""
        for entry in entries:
            registered.extend(_stale_volunteer_command_dicts(
                entry, script_name, harness_arg, flat=flat))
    if registered:
        for existing in registered:
            existing["command"] = command
            if windows_command is not None:
                existing["commandWindows"] = windows_command
            if not flat:
                existing.setdefault("type", "command")
        return data
    if flat:
        entries.append({"command": command})
    else:
        inner = {"type": "command", "command": command}
        if windows_command is not None:
            inner["commandWindows"] = windows_command
        entries.append({"hooks": [inner]})
    return data


def merge_codex_capture_hooks(data: dict, *, command: str,
                              root: str | os.PathLike[str] = ".",
                              hooks_dir: str = CODEX_HOOKS_SUBDIR) -> dict:
    """Merge the Codex ``SessionEnd`` capture registration into a
    ``hooks.json`` document, in place, and return it.

    Thin wrapper over :func:`_merge_capture_hooks` (``flat=False``); see there
    for the merge/repair contract and the entry shape.
    """
    return _merge_capture_hooks(
        data, script_name=CODEX_SCRIPT_NAME, event=CODEX_EVENT,
        command=command, root=root, hooks_dir=hooks_dir, flat=False)


def merge_cursor_capture_hooks(data: dict, *, command: str,
                               root: str | os.PathLike[str] = ".",
                               hooks_dir: str = CURSOR_HOOKS_SUBDIR) -> dict:
    """Merge the Cursor ``sessionEnd`` capture registration into a
    ``hooks.json`` document, in place, and return it.

    Thin wrapper over :func:`_merge_capture_hooks` (``flat=True``).  Cursor's
    entry is a FLAT script object: its own validator rejects a nested
    ``{hooks: [...]}`` entry, which invalidates the WHOLE ``hooks.json`` and
    silently disables every Cursor hook (#3819).
    """
    return _merge_capture_hooks(
        data, script_name=CURSOR_SCRIPT_NAME, event=CURSOR_EVENT,
        command=command, root=root, hooks_dir=hooks_dir, flat=True,
        cursor_contract=True)


def _install_home_scoped(harness: str, home: Path, *,
                         dry_run: bool,
                         introduce_read_seam: bool = True,
                         enable_capture: bool = True,
                         target_root: Path | None = None,
                         record_src_dir: bool = False,
                         record_src_dir_home: Path | None = None) -> InstallResult:
    """Install a HOME-scoped (or workspace-override) hook seam described by its HarnessLayout.

    ONE implementation for every layout-based harness (Codex #3818, Cursor
    #3819, Antigravity #15607/#16017): the layout supplies the root env var,
    hooks dir, registration file, entry shape, and shipped scripts, so the seams
    cannot drift. ``target_root`` overrides ``default_root(layout, home)`` for
    workspace-scoped installs such as Antigravity ``<workspace>/.agents``.

    When ``introduce_read_seam=False`` (e.g. ``tortoise record on``), optional
    ``capability == "inject"`` scripts are refreshed if already installed on
    disk but never newly introduced (#15816).
    """
    layout = hook_install.get_layout(harness)
    root = target_root if target_root is not None else hook_install.default_root(layout, home)
    hooks_dir = layout.hooks_root(root)
    settings_path = layout.settings_path(root)
    assert settings_path is not None  # every HOME-scoped layout declares one

    companion_root: Path | None = None
    tx_state_dir: Path | None = None
    tx_target_lock: Path | None = None
    if layout.companion is not None:
        try:
            companion_root = hook_install._companion_root(layout, root, home)
        except ValueError as e:
            return InstallResult(harness, error=f"Refusing: {e}")
        if companion_root is not None:
            overlap = hook_install._companion_overlap_refusal(
                layout, root, companion_root, home=home,
            )
            if overlap:
                return InstallResult(harness, error=f"Refusing: {overlap}")
            recorded_overlap = hook_install._recorded_companion_overlap_refusal(
                layout, root, companion_root, home,
            )
            if recorded_overlap:
                return InstallResult(harness, error=f"Refusing: {recorded_overlap}")
            tx_state_dir, lock_err = hook_install._preflight_companion_tx_lock(home)
            if lock_err is not None:
                return InstallResult(harness, error=f"Refusing: {lock_err}")
            tx_target_lock, target_lock_err = (
                hook_install._resolve_companion_target_lock_path(
                    companion_root, create=True,
                )
            )
            if target_lock_err is not None:
                return InstallResult(harness, error=f"Refusing: {target_lock_err}")

    if not dry_run:
        pre_result = _install_home_scoped_locked(
            harness, home, layout, root, hooks_dir, settings_path,
            dry_run=True,
            introduce_read_seam=introduce_read_seam,
            enable_capture=enable_capture,
            companion_root=companion_root,
            record_src_dir=record_src_dir,
            record_src_dir_home=record_src_dir_home,
        )
        if pre_result.error:
            return pre_result

    lock_specs: list[tuple[Path, bool]] = []
    if not dry_run:
        if tx_state_dir is not None:
            lock_specs.append(
                (tx_state_dir / hook_install.COMPANION_ROOTS_LOCK_RELPATH.name, True)
            )
        if tx_target_lock is not None:
            lock_specs.append((tx_target_lock, True))
    with contextlib.ExitStack() as tx_stack:
        if lock_specs:
            try:
                tx_stack.enter_context(hook_install._companion_tx_locks(lock_specs))
            except OSError as e:
                return InstallResult(harness, error=(
                    f"Refusing: cannot lock companion root in {companion_root or tx_state_dir} "
                    f"({e.__class__.__name__}: {e})"))
        return _install_home_scoped_locked(
            harness, home, layout, root, hooks_dir, settings_path,
            dry_run=dry_run,
            introduce_read_seam=introduce_read_seam,
            enable_capture=enable_capture,
            companion_root=companion_root,
            record_src_dir=record_src_dir,
            record_src_dir_home=record_src_dir_home,
        )


def _install_home_scoped_locked(
    harness: str,
    home: Path,
    layout: hook_install.HarnessLayout,
    root: Path,
    hooks_dir: Path,
    settings_path: Path,
    *,
    dry_run: bool,
    introduce_read_seam: bool,
    enable_capture: bool,
    companion_root: Path | None,
    record_src_dir: bool = False,
    record_src_dir_home: Path | None = None,
) -> InstallResult:
    """Body of :func:`_install_home_scoped`, executed under the companion ledger lock."""
    # Filter inject-only scripts when introduce_read_seam=False and absent.
    active_specs = [
        spec for spec in layout.scripts
        if introduce_read_seam
        or spec.capability != "inject"
        or (hooks_dir / spec.name).exists()
    ]

    # Resolve every payload BEFORE any check or write, so a broken package
    # fails the whole install with nothing on disk.  A spec with a Windows
    # companion (#16781) contributes BOTH artifacts; the companion is
    # referenced from the SAME handler via Codex's `commandWindows`.
    payloads: list[tuple[hook_install.HookScriptSpec, str, bytes, bool]] = []
    for spec in active_specs:
        src = spec.source
        if not src.is_file():
            return InstallResult(harness, error=(
                f"shipped capture hook not found at {src} — this install is "
                "incomplete (broken package?). Reinstall tortoise."))
        payloads.append((spec, spec.name, src.read_bytes(), True))
        if spec.windows_source is not None and spec.windows_name:
            wsrc = spec.windows_source
            if not wsrc.is_file():
                return InstallResult(harness, error=(
                    f"shipped Windows capture hook not found at {wsrc} — this "
                    "install is incomplete (broken package?). Reinstall "
                    "tortoise."))
            payloads.append((spec, spec.windows_name, wsrc.read_bytes(), False))

    for _spec, name, payload, _primary in payloads:
        dst = hooks_dir / name
        for target in (dst, settings_path):
            escape = _symlink_escape(
                root, target, label=f"{harness} config dir")
            if escape:
                return InstallResult(harness, error=f"Refusing: {escape}")
        non_regular = _refuse_non_regular(dst)
        if non_regular:
            return InstallResult(harness, error=non_regular)
        foreign = _foreign_install_refusal(dst, payload)
        if foreign:
            return InstallResult(harness, error=foreign)

    data, refusal = _load_settings(settings_path)
    if refusal:
        return InstallResult(harness, error=f"Refusing: {refusal}")
    if data is None:  # unreachable (a refusal is set whenever data is None)
        return InstallResult(harness, error=(
            f"Refusing: {settings_path} could not be read — refusing to touch "
            "it. Merge manually."))
    before = json.dumps(data, sort_keys=True)
    #: Whether a disabled hook definition may be switched back on. Computed from
    #: the WHOLE layout (every script this seam installs), because the container's
    #: handlers may be our OTHER half (Antigravity's `Stop` + `SessionStart` share
    #: one container) and a per-spec check would call our own sibling foreign.
    _container = data.get(layout.hook_container)
    rearm_ok = (layout.hook_container == "hooks"
                or hook_install._named_container_is_all_ours(
                    layout, _container, root))
    declined_rearm = (layout.hook_container != "hooks"
                      and isinstance(_container, dict)
                      and _container.get("enabled") is False
                      and not rearm_ok)
    for spec, _name, _payload, primary in payloads:
        if not primary:
            continue
        command = hook_install._spec_command(layout, spec, root)
        try:
            _merge_capture_hooks(
                data, script_name=spec.name, event=spec.event,
                command=command, root=root, hooks_dir=layout.hooks_dir,
                flat=layout.flat_entry,
                container=layout.hook_container,
                cursor_contract=layout.flat_entry_cursor_contract,
                rearm_disabled_hook=rearm_ok,
                windows_command=hook_install._spec_windows_command(
                    layout, spec, root))
        except ValueError as e:
            return InstallResult(harness, error=(
                f"Refusing: {settings_path} has {e} — refusing to touch it. "
                "Merge manually."))

    comp_path = (
        layout.companion.registration_path(companion_root)
        if layout.companion is not None and companion_root is not None
        else None
    )
    comp_data: dict | None = None
    comp_before = ""
    comp_hardlinked = False
    comp_wrong_case_name: str | None = None
    if companion_root is not None and comp_path is not None and layout.companion is not None:
        comp_state, comp_detail = hook_install._companion_path_state(companion_root, comp_path)
        if comp_state == "symlink":
            return InstallResult(harness, error=(
                f"Refusing: {comp_detail} is a symlink — Grok Build rejects "
                "symlinked hook paths (unlink it first, or point $GROK_HOME "
                "at the real directory)."))
        if comp_state == "non_dir_ancestor":
            return InstallResult(harness, error=(
                f"Refusing: cannot write {comp_path.parent}: {comp_detail} "
                "is not a directory."))
        if comp_state == "error":
            return InstallResult(harness, error=f"Refusing: {comp_detail}")
        disc_state, disc_detail = hook_install._companion_dir_discoverability(
            comp_path, file_present=(comp_state == "present"),
        )
        if disc_state == "unreadable":
            return InstallResult(harness, error=f"Refusing: {disc_detail}")
        if disc_state == "duplicate":
            return InstallResult(
                harness,
                error=f"Refusing: {hook_install._companion_duplicate_message(comp_path, disc_detail)}",
            )
        if disc_state == "wrong_case":
            comp_wrong_case_name = disc_detail
        comp_load_path = (
            comp_path.parent / comp_wrong_case_name
            if comp_wrong_case_name is not None
            else comp_path
        )
        if comp_state == "present":
            escape = _symlink_escape(
                companion_root, comp_path, label=f"{harness} Grok hooks dir")
            if escape:
                return InstallResult(harness, error=f"Refusing: {escape}")
        if comp_wrong_case_name is not None:
            leaf = hook_install._companion_leaf_refusal(comp_load_path)
            if leaf is not None:
                return InstallResult(harness, error=f"Refusing: {leaf[1]}")
        if comp_state == "present" or comp_wrong_case_name is not None:
            non_regular = _refuse_non_regular(comp_load_path)
            if non_regular:
                return InstallResult(harness, error=non_regular)
            try:
                comp_st = os.lstat(comp_load_path)
            except OSError as e:
                return InstallResult(harness, error=(
                    f"Refusing: cannot inspect {comp_load_path} "
                    f"({e.__class__.__name__}: {e})."))
            if stat.S_ISREG(comp_st.st_mode) and comp_st.st_nlink > 1:
                extra_dirs, extra_files, unreadable_sources = (
                    hook_install._known_companion_hooks_sources(layout, root, home)
                )
                sib_aliases = hook_install._companion_discoverable_hardlink_aliases(
                    comp_load_path,
                    comp_st,
                    extra_dirs=extra_dirs,
                    extra_files=extra_files,
                    unreadable_sources=unreadable_sources,
                )
                if sib_aliases:
                    return InstallResult(harness, error=(
                        f"Refusing: {comp_load_path} shares a hard-link inode with "
                        f"discoverable Grok hook file(s) {', '.join(sib_aliases)} — "
                        f"rewriting {comp_load_path.name} would leave those alias(es) "
                        "active; unlink or remove them manually, then re-run."))
                comp_hardlinked = True
        comp_data, comp_refusal, _comp_kind = hook_install._load_grok_settings(comp_load_path)
        if comp_refusal:
            return InstallResult(harness, error=f"Refusing: {comp_refusal}")
        if comp_data is None:
            return InstallResult(harness, error=(
                f"Refusing: {comp_path} could not be read — refusing to touch "
                "it. Merge manually."))
        grok_refusal = hook_install._grok_matcher_group_refusal(comp_data)
        if grok_refusal:
            return InstallResult(harness, error=(
                f"Refusing: {comp_path} {grok_refusal} — refusing to touch "
                "it. Fix it manually."))
        if (
            comp_wrong_case_name is not None
            and not hook_install._is_grok_discoverable_json_name(comp_wrong_case_name)
            and hook_install._companion_has_foreign_handlers(
                layout, comp_data, root, comp_path,
            )
        ):
            return InstallResult(harness, error=(
                f"Refusing: {comp_path.parent / comp_wrong_case_name} uses "
                "non-canonical filename casing and holds handlers Tortoise did "
                f"not write — renaming it to {comp_path.name!r} would make "
                "them discoverable by Grok Build. Move the foreign entries to "
                "a separate file, then re-run."))
        comp_before = json.dumps(comp_data, sort_keys=True, allow_nan=False)
        skip_missing = frozenset(
            spec.name for spec in layout.scripts if spec not in active_specs
        )
        comp_merge_actions: list[str] = []
        try:
            hook_install._merge_companion_settings(
                layout, comp_data, comp_merge_actions, root, comp_path,
                skip_missing_specs=skip_missing,
            )
        except ValueError as e:
            return InstallResult(harness, error=f"Refusing: {e}")

    # Secondary companion roots and discoverable copies that reference our
    # scripts are states removal refuses; status/install/upgrade must agree.
    if layout.companion is not None and companion_root is not None:
        for _cf in hook_install._secondary_companion_findings(
            layout, root, companion_root, home=home,
        ):
            if _cf.blocking:
                return InstallResult(harness, error=f"Refusing: {_cf.detail}")

    probe_dirs = [hooks_dir, settings_path.parent]
    if comp_path is not None:
        probe_dirs.append(comp_path.parent)
    unwritable = _preflight_probe(probe_dirs)
    if unwritable:
        return InstallResult(harness, error=f"Refusing: {unwritable}")

    # Validate companion-root ledger BEFORE `_preflight_writable` calls mkdir,
    # so a bad/unwritable ledger refuses with zero directories created.
    record_default_root: Path | None = None
    ledger_needs_record = False
    ledger_wrote = False
    should_record_companion = (
        layout.companion is not None
        and companion_root is not None
        and comp_path is not None
        and comp_data is not None
    )
    if should_record_companion and layout.companion is not None and companion_root is not None:
        try:
            default_home = Path(home).expanduser()
        except (RuntimeError, OSError, UnicodeEncodeError, ValueError) as e:
            return InstallResult(
                harness, error=f"Refusing: cannot resolve home {home!r} ({e})",
            )
        with contextlib.suppress(OSError, RuntimeError):
            default_home = default_home.resolve(strict=True)
        record_default_root = default_home / layout.companion.root_home_default
        ledger_needs_record, record_err = hook_install._preflight_record_companion_root(
            home,
            companion_root,
            record_default_root,
        )
        if record_err is not None:
            return InstallResult(harness, error=f"Refusing: {record_err}")

    if not dry_run:
        unwritable = _preflight_writable(probe_dirs)
        if unwritable:
            return InstallResult(harness, error=f"Refusing: {unwritable}")
        if should_record_companion and companion_root is not None:
            ledger_wrote, record_err = hook_install._record_companion_root(
                home,
                companion_root,
                record_default_root,
            )
            if record_err is not None:
                return InstallResult(harness, error=f"Refusing: {record_err}")

    actions: list[str] = []
    changed = False
    if dry_run and ledger_needs_record and companion_root is not None:
        actions.append(
            f"[dry-run] would record companion root {companion_root} in "
            f"{home / hook_install.COMPANION_ROOTS_RELPATH}"
        )
        changed = True
    elif ledger_wrote and companion_root is not None:
        actions.append(
            f"recorded companion root {companion_root} in "
            f"{home / hook_install.COMPANION_ROOTS_RELPATH}"
        )
        changed = True
    for _spec, name, payload, _primary in payloads:
        changed = _install_script(
            hooks_dir / name, payload, dry_run=dry_run,
            actions=actions) or changed

    if declined_rearm:
        # ⛔ THE DECLINE IS REPORTED, NOT SWALLOWED. The seam IS installed (our
        # handlers are merged beside the foreign one), but the definition stays
        # switched OFF because switching it on would start a script Tortoise did
        # not write — so "installed" and "will run" differ here and the run has to
        # say which one it achieved. A `--dry-run` says the same thing in the
        # conditional, because nothing was written: the past tense on a file this
        # run never touched is the #15626 review's finding.
        verb = "[dry-run] would leave" if dry_run else "⚠️ left"
        merged = "would be merged" if dry_run else "are merged"
        actions.append(
            f"{verb} the {layout.hook_container!r} hook switched off in "
            f"{settings_path} — it also holds a handler Tortoise did not write, "
            "so switching the definition on would start that script too. Our "
            f"handlers {merged} beside it; re-enable the hook yourself if you "
            "want both to run")

    if before != json.dumps(data, sort_keys=True):
        events = "/".join(dict.fromkeys(
            spec.event for spec, _n, _p, primary in payloads if primary))
        repaired_verb = "Repaired/merged" if "volunteer-turn.sh" in before else "merged"
        if dry_run:
            actions.append(f"[dry-run] would merge the {events} hook "
                           f"registrations into {settings_path}")
        else:
            _atomic_bytes(settings_path,
                          (json.dumps(data, indent=2) + "\n").encode("utf-8"),
                          0o644 if not settings_path.exists()
                          else settings_path.stat().st_mode & 0o777)
            actions.append(f"{repaired_verb} the {events} hook registrations into "
                           f"{settings_path}")
        changed = True

    if (
        layout.companion is not None
        and comp_data is not None
        and comp_path is not None
        and (
            comp_before != json.dumps(comp_data, sort_keys=True, allow_nan=False)
            or comp_hardlinked
            or comp_wrong_case_name is not None
            or not comp_path.exists()
        )
    ):
        comp_events = "/".join(dict.fromkeys(
            ev
            for spec, _n, _p, primary in payloads
            if primary and (ev := layout.companion.event_for(spec.event)) is not None
        ))
        if dry_run:
            actions.extend(f"[dry-run] {a}" for a in comp_merge_actions)
            if comp_wrong_case_name is not None:
                actions.append(
                    f"[dry-run] would rename {comp_path.parent / comp_wrong_case_name} "
                    f"→ {comp_path} (Grok Build discovery requires lowercase '.json')"
                )
            actions.append(
                f"[dry-run] would merge the {comp_events} Grok Build hook "
                f"registrations into {comp_path}")
        else:
            comp_path.parent.mkdir(parents=True, exist_ok=True)
            # Rename BEFORE writing the merge: the reverse order lets the
            # rename overwrite the merged bytes on a case-sensitive FS.
            if comp_wrong_case_name is not None:
                os.rename(comp_path.parent / comp_wrong_case_name, comp_path)
                actions.append(
                    f"renamed {comp_path.parent / comp_wrong_case_name} → {comp_path} "
                    "(Grok Build discovery requires lowercase '.json')"
                )
            _atomic_bytes(
                comp_path,
                (json.dumps(comp_data, indent=2, allow_nan=False) + "\n").encode("utf-8"),
                0o644 if not comp_path.exists()
                else comp_path.stat().st_mode & 0o777,
            )
            actions.extend(comp_merge_actions)
            actions.append(
                f"merged the {comp_events} Grok Build hook registrations into "
                f"{comp_path}")
        changed = True

    # #16781: a "both" seam (Cursor sessionStart) survives `record off` with
    # `capture.harnesses.<h>=false`; re-arm capture on install / `record on`.
    if enable_capture and any(spec.capability == "both" for spec in active_specs):
        from tortoise import inject_settings as _ins
        sp = home / ".tortoise" / "settings.json"
        if not _ins.get_capture_enabled(harness, settings_path=sp):
            if dry_run:
                actions.append(f"[dry-run] would re-enable {harness} capture in {sp}")
            else:
                _ins.set_capture_enabled(harness, True, settings_path=sp)
                actions.append(f"re-enabled {harness} capture in {sp}")
            changed = True

    if record_src_dir and not dry_run:
        hook_install.record_hook_src_dir_for_install(
            harness, root=root, home=record_src_dir_home)

    return InstallResult(harness, changed=changed, actions=tuple(actions))


def _install_script(dst: Path, payload: bytes, *, dry_run: bool,
                    actions: list[str]) -> bool:
    """Write/repair one hook script at ``dst``; return whether it changed.

    Shared by the Claude and Codex halves so the two seams cannot drift:

    * bytes already current ⇒ no write, but an unchanged script that lost its
      OWNER exec bit is repaired — Claude Code / Codex execute the hook
      directly, and the fail-open script swallows the permission error, so a
      `cp`-without-`chmod` hook files nothing while the install reports
      success. The predicate is the ONE ``hook_install._has_owner_exec_bit``
      ``status``/``upgrade`` also use (a non-owner exec bit is not enough,
      #4000).
    * a differing copy that passed the ownership guard is a stale/edited
      Tortoise hook — preserved as ``<name>.bak`` before the shipped bytes
      replace it (exactly as ``tortoise hooks upgrade`` does).
    """
    if _is_regular_unchanged(dst, payload):
        if (not hook_install._artifact_requires_exec_bit(dst.name)
                or hook_install._has_owner_exec_bit(dst.stat().st_mode)):
            return False
        repaired = (dst.stat().st_mode & 0o777) | stat.S_IXUSR
        if dry_run:
            actions.append(f"[dry-run] would restore the exec bit on {dst} "
                           f"(mode {repaired:o})")
        else:
            os.chmod(dst, repaired)
            actions.append(f"restored the exec bit on {dst} "
                           f"(mode {repaired:o})")
        return True
    mode = 0o755
    if dst.exists() and dst.is_file() and not dst.is_symlink():
        mode = (dst.stat().st_mode & 0o777) | 0o111
        backup = _backup_path(dst)
        if dry_run:
            actions.append(f"[dry-run] would back up {dst} → {backup}")
        else:
            _atomic_bytes(backup, dst.read_bytes(), 0o600)
            actions.append(f"backed up {dst} → {backup}")
    if dry_run:
        actions.append(f"[dry-run] would install {dst} (mode {mode:o})")
    else:
        _atomic_bytes(dst, payload, mode)
        actions.append(f"installed {dst}")
    return True


def _install_claude(root: Path, *, dry_run: bool,
                    introduce_read_seam: bool = True,
                    enable_capture: bool = True,
                    home: Path | None = None) -> InstallResult:
    harness = "claude"
    layout = hook_install.get_layout("claude")
    hooks_dir = root / ".claude" / "hooks"
    settings_path = root / ".claude" / "settings.json"
    active_specs = [
        spec for spec in layout.scripts
        if introduce_read_seam
        or spec.capability != "inject"
        or (hooks_dir / spec.name).exists()
    ]
    active_names = [spec.name for spec in active_specs]
    targets = [hooks_dir / name for name in active_names]

    # Every shipped artifact must resolve before anything is touched — a
    # wheel that lost package-data must fail here, not install half a seam.
    payloads: dict[str, bytes] = {}
    for name in active_names:
        src = PACKAGE_DIR / "claude-hooks" / name
        if not src.is_file():
            return InstallResult(harness, error=(
                f"shipped capture hook not found at {src} — this install is "
                "incomplete (broken package?). Reinstall tortoise."))
        payloads[name] = src.read_bytes()

    for target in [*targets, settings_path]:
        escape = _symlink_escape(root, target, label="install dir")
        if escape:
            return InstallResult(harness, error=f"Refusing: {escape}")
    for name in active_names:
        non_regular = _refuse_non_regular(hooks_dir / name)
        if non_regular:
            return InstallResult(harness, error=non_regular)
    for name in active_names:
        foreign = _foreign_install_refusal(hooks_dir / name, payloads[name])
        if foreign:
            return InstallResult(harness, error=foreign)

    data, refusal = _load_settings(settings_path)
    if refusal:
        return InstallResult(harness, error=f"Refusing: {refusal}")
    if data is None:
        return InstallResult(harness, error=(
            f"Refusing: {settings_path} could not be read — refusing to touch "
            "it. Merge manually."))
    before = json.dumps(data, sort_keys=True)
    try:
        merge_capture_hooks(data, root=root, include_inject=introduce_read_seam)
    except ValueError as e:
        return InstallResult(harness, error=(
            f"Refusing: {settings_path} has {e} — refusing to touch it. "
            "Merge manually."))

    actions: list[str] = []
    changed = False
    unwritable = _preflight_probe([hooks_dir, settings_path.parent])
    if not unwritable and not dry_run:
        unwritable = _preflight_writable([hooks_dir, settings_path.parent])
    if unwritable:
        return InstallResult(harness, error=f"Refusing: {unwritable}")

    for name in active_names:
        if _install_script(hooks_dir / name, payloads[name],
                           dry_run=dry_run, actions=actions):
            changed = True

    if before != json.dumps(data, sort_keys=True):
        if dry_run:
            actions.append(f"[dry-run] would merge SessionStart + SessionEnd "
                           f"capture hooks into {settings_path}")
        else:
            _atomic_bytes(settings_path, (json.dumps(data, indent=2) + "\n").encode("utf-8"),
                          0o644 if not settings_path.exists()
                          else settings_path.stat().st_mode & 0o777)
            actions.append(f"merged SessionStart + SessionEnd capture hooks "
                           f"(timeout {CLAUDE_TIMEOUT}s) into {settings_path}")
        changed = True

    # #15816: if `record off --harness claude` previously disabled capture on
    # `session-start.sh`, re-arm capture.harnesses.claude=True on install/record on.
    if enable_capture:
        from tortoise import inject_settings as _ins
        sp = (Path(home) / ".tortoise" / "settings.json") if home is not None else _ins.default_settings_path()
        if not _ins.get_capture_enabled("claude", settings_path=sp):
            if dry_run:
                actions.append(f"[dry-run] would re-enable Claude capture in {sp}")
            else:
                _ins.set_capture_enabled("claude", True, settings_path=sp)
                actions.append(f"re-enabled Claude capture in {sp}")
            changed = True

    return InstallResult(harness, changed=changed, actions=tuple(actions))


def legacy_extension_obstacle(harness: str,
                              root: str | os.PathLike[str]) -> str:
    """The refusal awaiting a repair of ``harness``'s artifact seam at ``root``.

    Returns a human-readable sentence when :func:`install_capture` would
    REFUSE the install, and ``""`` when it would not.  The condition is a
    COLLISION no finding kind expresses: a REAL legacy extension directory is
    already disabled at :data:`PI_DISABLED_DIRNAME`, and the installer will not
    overwrite the previous backup — so `tortoise install pi` refuses.  The
    detector's legacy blind spot is #3713; this predicate exists only so a hint
    never names a command that refuses.

    Declared HERE, once, because BOTH surfaces that recommend a repair consult
    it (``tortoise hooks status`` for the artifact seams, ``tortoise doctor``
    for both classes): a copy in each caller drifts, and the drifted copy tells
    the user to run a command that refuses — the same argument that put
    ``hook_install.MANUAL_FIX_KINDS`` in one place (#5351).  The sentence is
    the caller's to render when it has none of its own (``doctor`` uses it as
    the whole hint), so a reworded refusal cannot leave a stale copy behind.

    The INSTALLER keeps its own, more detailed refusal message: this predicate
    is a MIRROR of that condition, and a mirror is the one thing that can
    drift, so
    ``test_pi_legacy_obstacle_matches_the_installers_own_refusal`` drives both
    over the shape space (no legacy entry / a renameable one / its backup name
    taken / a regular FILE at its name with the backup taken / a symlinked
    entry, with and without the backup name taken / a SYMLINK at the backup
    name that Pi still loads) and pins them together.

    A symlinked legacy entry is deliberately NOT a collision: the installer
    unlinks it (the checkout it points at is untouched) and never reaches the
    refusal, so calling it one would withhold a command that works.

    ⛔ THIS DOCSTRING IS NOT A COMPLETENESS CLAIM (#14695 review). It mirrors the
    refusals listed above and NOT every arm the installer has: a
    manifest-declared directory producer with no retired name yet, and an
    UNREADABLE-``package.json`` directory, both refuse while this returns ``""``.
    Those are disclosed, with their shapes, in ``tortoise/pi-hooks/README.md``
    under "Residuals this guard does NOT close" — read that list (or re-derive
    from the arms below) before quoting this predicate as full coverage; a
    hand-maintained count is exactly what drifted it the three times rounds
    20/24/25 fixed.
    """
    if harness != "pi":
        return ""
    root_path = Path(root)
    legacy = root_path / LEGACY_PI_DIRNAME
    legacy_disabled = root_path / PI_DISABLED_DIRNAME
    if (legacy.is_dir() and not legacy.is_symlink()
            and (legacy_disabled.exists() or legacy_disabled.is_symlink())):
        return (f"a legacy capture extension is already disabled at "
                f"{PI_DISABLED_DIRNAME} — move one aside")
    # #14342 round 9, finding 4: the STICKIEST refusal the installer has — a
    # SYMLINK at the disabled name that still resolves to a directory with an
    # entry point. `_retire_pi_entry` renames the LINK, and a suffixed link to a
    # directory is still loaded, so the installer refuses before mutating and
    # refuses again on EVERY re-run. An unmirrored refusal is a hint that names
    # a command which refuses forever, which is what this predicate exists to
    # prevent (:func:`legacy_extension_obstacle`) — named, not numbered: a line
    # range cannot be kept honest by hand (#14342 round 22, finding 6).
    if legacy_disabled.is_symlink() and _pi_entry_is_loadable(legacy_disabled):
        return (f"the disabled capture extension at {PI_DISABLED_DIRNAME} is a "
                f"SYMLINK Pi still loads — move it out of the extensions "
                f"directory")
    # #14342: the SECOND producer has its own collision, and the install refuses
    # it on the same condition the installer does — both names present with
    # DIFFERENT bytes. A re-created copy with identical bytes is re-asserted by
    # the installer (the farm re-materializes this file), so it is NOT an
    # obstacle and naming it here would withhold a command that works.
    active = root_path / PI_SECOND_PRODUCER_NAME
    retired = root_path / PI_SECOND_PRODUCER_DISABLED_NAME
    # ⛔ THE SAME PRODUCER UNDER THE OTHER NAME PI LOADS (#14342 round 20,
    # finding 5). The installer refuses a loadable `reflect-hook.js`
    # (`PI_SECOND_PRODUCER_OTHER_NAMES`), so a hint that stays silent about it
    # names a command that refuses — the drift this predicate exists to stop.
    for other_name in PI_SECOND_PRODUCER_OTHER_NAMES:
        if _pi_entry_is_loadable(root_path / other_name):
            # ⛔ A GUESS IS NOT A MEASUREMENT (#14342 round 21, finding 4). The
            # installer's own receipt says "could not be VERIFIED — it may still
            # register" on exactly this branch, so a hint asserting "is
            # registered" would have two surfaces of one guard contradict each
            # other on the same shape.
            if _pi_loadability_is_guessed(root_path / other_name):
                return (f"a second copy of the second capture producer could "
                        f"not be VERIFIED at {other_name} — it may still "
                        f"register; move it out of the extensions directory")
            return (f"a second copy of the second capture producer is "
                    f"registered at {other_name} — move it out of the "
                    f"extensions directory")
    # ⛔ A SYMLINK TO AN INDEX-BEARING DIRECTORY IS A REFUSAL THIS MIRROR DID
    # NOT EXPRESS (#14695 review round 2, finding 1). The installer renames the
    # LINK and then refuses, because a NON-suffixed `<name>.disabled` link
    # resolves through `resolveExtensionEntries` and Pi registers the target's
    # `index.ts` — so `tortoise install pi` fails on EVERY run, and it MUTATES
    # on each one. This predicate answered '' for that shape: exactly the
    # silent-over-a-refusing-verb drift it exists to stop. MEASURED before the
    # arm: hint '', real `ok=False` with the link already renamed aside.
    #
    # Gated on `not lexists(retired)`: once a retired name exists, the arms below
    # already answer for it. The loadability test is the SAME computation the
    # `--dry-run` makes post-mutation (`_disable_pi_second_producer`), so the two
    # surfaces cannot drift: an INERT target (no manifest entry, no index) is
    # still retired silently by the installer and must stay silent here.
    if (not os.path.lexists(retired) and active.is_symlink()
            and active.is_dir()):
        _link_entries, _link_unreadable = _pi_manifest_entries(active)
        if _link_unreadable:
            # A guess is not a measurement (same rule the arms above keep).
            return (f"the second capture producer at {PI_SECOND_PRODUCER_NAME} "
                    f"is a symlink to a directory whose package.json cannot be "
                    f"read — it may register through the link, and the "
                    f"install refuses; move it out of the extensions "
                    f"directory")
        if ((_link_entries and any(os.path.exists(active / name)
                                   for name in _link_entries))
                or os.path.exists(active / "index.ts")
                or os.path.exists(active / "index.js")):
            return (f"the second capture producer at {PI_SECOND_PRODUCER_NAME} "
                    f"is a SYMLINK to a directory Pi resolves through its "
                    f"entry point — the install renames the link and then "
                    f"still refuses on every run; move it out of the "
                    f"extensions directory")
    # ⛔ THE RETIRED NAME IS GUARD STATE, NOT A BY-PRODUCT OF THIS RUN —
    # mirrored here (#14342 round 24, finding 2). The installer re-reads
    # `retired` on EVERY run and refuses when Pi still loads it (the
    # retired-name arm in `_disable_pi_second_producer`), guard
    # state that does not depend on `active` existing. The mirror's arm was
    # gated on `lexists(active)`, so on a box that carries ONLY the retired
    # name it was SILENT while `tortoise install pi` refused. MEASURED on the
    # shape this repo's own removed dashboard snippet produced (it renamed a
    # `reflect-hook.ts` DIRECTORY to `reflect-hook.ts.disabled`): the installer
    # answers ok=False ("every session is captured twice") and this predicate
    # answered ''. A hint that stays silent about a verb that refuses is the
    # drift this predicate exists to stop.
    if _pi_entry_is_loadable(retired):
        if _pi_loadability_is_guessed(retired):
            return (f"a disabled copy of the second capture producer at "
                    f"{PI_SECOND_PRODUCER_DISABLED_NAME} could not be "
                    f"VERIFIED — it may still register; move it out of the "
                    f"extensions directory")
        return (f"the disabled copy of the second capture producer at "
                f"{PI_SECOND_PRODUCER_DISABLED_NAME} is still an extension Pi "
                f"loads — move it out of the extensions directory")
    if (os.path.lexists(active) and os.path.lexists(retired)
            and _pi_entry_is_loadable(active)):
        # ⛔ MIRROR THE INSTALLER'S PREDICATE, NOT A DIGEST (#14342 round 25,
        # finding 2). `_sha256_file` FOLLOWS a link, so a `retired` that IS a
        # link to the live producer yields two equal digests read from ONE file
        # — the hint answered "" while the installer refused at its
        # `retired.is_symlink() or not retired.is_file()` guard. Two surfaces of
        # one guard disagreeing is the drift this predicate exists to stop, and
        # it landed on the very shape the installer's own comment calls the
        # hazard. Ask the same question the installer asks, first.
        if retired.is_symlink() or not retired.is_file():
            return (f"the disabled copy of the second capture producer at "
                    f"{PI_SECOND_PRODUCER_DISABLED_NAME} is not a regular file "
                    f"(a symlink or a directory) — the install refuses rather "
                    f"than overwrite it; move one aside")
        live = _sha256_file(active) if active.is_file() else None
        kept = _sha256_file(retired)
        if live is None or live != kept:
            return (f"the second capture producer is registered AND its "
                    f"disabled copy already exists at "
                    f"{PI_SECOND_PRODUCER_DISABLED_NAME} — move one aside")
    return ""


def _sha256_file(path: Path) -> str | None:
    """The sha256 hex digest of ``path``, or ``None`` when it is unreadable.

    ``None`` is a first-class answer, never an exception: this feeds an
    ASSERTION about a user-editable file (``~/.pi/agent/extensions/…``), and a
    digest reader that raised would turn a reported divergence into a
    traceback — the same contract ``hook_install.read_hook_version`` keeps.

    The ``is_file`` gate is that contract's OTHER half and is load-bearing:
    ``open()`` on a FIFO or a socket BLOCKS until a writer appears, so a reader
    with no regular-file guard can hang the caller instead of answering
    (``read_hook_version`` carries the same gate for the same reason, and
    ``detect_artifact_install`` reports a non-regular artifact WITHOUT reading
    it).  Here it is the TOCTOU backstop: :func:`assert_seam_target` already
    refuses a non-regular path it resolved, but the entry can be swapped
    between that stat and this open.  A directory is refused here too, for a
    duller reason — ``open`` raises ``IsADirectoryError`` on POSIX and
    ``PermissionError`` on Windows, i.e. an OSError the caller would otherwise
    have to tell apart.

    Read in chunks so a large refactor of the seam cannot make this allocate
    the whole artifact twice.
    """
    try:
        if not path.is_file():
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _install_guard(harness: str, home: Path) -> tuple[Path, str]:
    """The root and label the seam INSTALLER's symlink guard is scoped to.

    ONE declaration with THREE consumers — ``_install_pi``, ``_install_openclaw``
    and the remedy text in :func:`assert_seam_target` — because a remedy is only
    as good as the repair it hands out, and a re-derived guard root hands out a
    command that FAILS (#5351: "the other one recommends a command that fails").

    The roots are NOT the same, which is why this cannot be one constant: Pi
    guards the install home, OpenClaw guards its STATE directory
    (``$OPENCLAW_STATE_DIR``, else ``~/.openclaw``).  The difference is load-
    bearing — "I linked the installed plugin at the copy in my repo", the
    ordinary shape, puts the target under ``$HOME`` but outside ``~/.openclaw``:
    a ``$HOME``-scoped guard ACCEPTS it and the message would then promise
    ``tortoise install openclaw`` replaces it, while ``_install_openclaw``
    refuses exactly that leaf through this same root.

    KNOWN LIMITATION for ``openclaw`` — this root models the ENTRY leaf only.
    ``_install_openclaw`` runs the same guard over TWO paths (the entry AND
    ``openclaw.json``), so a shape whose ``openclaw.json`` escapes the state
    dir is refused by the installer while this declaration accepts the entry
    and the remedy says nothing about the settings file.  Nothing wires the
    assertion for OpenClaw yet, so the shape is latent rather than wrong
    today; the settings half is tracked in #10332.  Pi has ONE guarded path,
    so this limitation does not reach it.
    """
    if harness == "openclaw":
        # The plugin directory is ``<state>/extensions/tortoise``, so the state
        # directory the installer guards is its parent's parent (#2120).
        # ENTRY leaf only — see the KNOWN LIMITATION above (#10332).
        return (openclaw_home(home).parents[1], "OpenClaw state dir")
    if harness == "hermes":
        # The plugin directory is ``<hermes home>/plugins/tortoise-volunteer``,
        # so the STATE directory both install targets hang off is the guard
        # root. Guarding it rather than ``$HOME`` keeps the refusal exactly as
        # broad as the seam: a plugin dir symlinked out of ``$HERMES_HOME`` is
        # refused, and so is a link to a repo copy under ``$HOME`` — writing
        # through it would edit the checkout (#15545).
        return (hermes_home(home), "Hermes state dir")
    # ⛔ A bare FILESYSTEM ANCHOR is not an install home. `artifact_home` returns it
    # whenever the contract's relpath is ABSOLUTE — the only base that inverts an
    # absolute relpath — and guarding at `/` DISABLES this guard's own containment test:
    # every absolute target has `/` among its parents, so `_symlink_escape` can never
    # refuse. Measured (#14904 review round 9): with
    # `PI_CODING_AGENT_DIR=<home>/custom/agent` and the artifact a symlink pointing
    # outside the seam, the pre-fix guard refused with "Symlinked configs are not
    # touched"; the anchor-scoped guard answered "" and replaced the user's link with a
    # regular file without saying so.
    return (hook_install.artifact_install_scope(harness, home), "install home")


def assert_seam_target(harness: str,
                       *,
                       home: str | os.PathLike[str] | None = None,
                       require_present: bool = False,
                       ) -> str:
    """``""`` when the file ``harness`` LOADS is the file this repo SHIPS.

    #10241: the Pi seam is installed by COPYING a file (``_install_pi`` →
    ``_atomic_bytes``), deliberately — a symlink into ``site-packages`` would
    dangle and lose capture entirely when an upgrade moves the package (see
    ``docs/architecture/PI-CAPTURE-ARCHITECTURE.md`` §7).  The cost of a copy
    is that the installed file is a SNAPSHOT of whatever generation was
    current when it was copied, so it can stay at generation 14 while the repo
    ships 15 and capture with older logic.  Nothing asserted otherwise: the
    installer reported ``installed …`` from its own write INTENT and never
    re-read what landed, and the only comparison anywhere
    (``hook_install.detect_artifact_install``) has to be asked for by hand and
    names the installed path without naming the shipped one.

    This is that missing assertion, and it asks the question the ISSUE asks —
    is the file the runtime will LOAD the file the repo SHIPS — which is not
    the same question as "is the path we wrote the path we meant":

    * the loaded path is RESOLVED through symlinks first, because a symlinked
      install is graded on the bytes at its target (that is what Pi loads);
    * the comparison is BYTES (sha256), not the ``tortoise-hook-version``
      marker.  The marker is a proxy: the seam bumps it on a PROSE-only edit
      precisely because the byte comparison is what a reader trusts (seam
      generation 4 records why), so the digest is the ground truth here.  The
      marker is still read to say which WAY the bytes differ, so an install
      from a NEWER CLI is not accused of running "older or locally edited"
      logic and told to downgrade (`detect_artifact_install` draws the same
      `ahead-artifact` distinction, and it is not a defect there either).

    Returns a loud sentence naming BOTH paths — the loaded path (plus the path
    it resolves to, when resolving changes it) and the shipped artifact — with
    BOTH digests, when they differ.  ``require_present`` decides what ABSENCE
    means: ``False`` (the read-side default) answers ``""`` because
    ``missing-artifact`` already owns absence; ``True`` is for the INSTALLER,
    which has just written the file, so absence is this install's failure.

    Never raises and never blocks: an unsearchable path, a symlink loop and a
    non-regular file (FIFO/socket/directory) each get a sentence instead of a
    traceback or a hang.  Presence is decided by an errno-discriminating stat
    and following by a SECOND one, because pathlib folds ``EACCES`` into
    ``False`` (differently per Python version) and ``resolve()`` breaks a
    symlink cycle instead of raising — either swallow reports an unloadable
    seam as clean.

    KNOWN LIMITATION, the same one ``hook_install.detect_artifact_install``
    records: this grades the contract's ONE artifact.  Pi also loads a legacy
    ``tortoise-capture/index.ts`` as a SECOND extension, which is #3713's
    duplicate-producer ruling (open) — do not read ``""`` here as "the whole
    Pi seam is healthy".

    ``home`` defaults to the running user's home, matching
    :func:`install_capture`; every path comes from
    ``hook_install.ARTIFACT_CONTRACTS[harness]``, so this cannot name a
    different artifact than the installer writes (#4680).
    """
    contract = hook_install.ARTIFACT_CONTRACTS.get(harness)
    if contract is None:
        return ""  # no artifact seam for this harness — nothing to assert
    shipped = contract.source
    root = hook_install.artifact_root(
        harness, Path(home) if home is not None else Path.home())
    if root is None:  # pragma: no cover - registry membership is checked above
        return ""
    loaded = root / contract.install_name
    # Presence is decided by an errno-DISCRIMINATING stat, never by pathlib's
    # `exists()`/`is_symlink()`: `exists()` SWALLOWS EACCES into `False` (and
    # what `is_symlink()` does with it CHANGED between Python versions), so
    # neither can be trusted to tell "absent" from "unreadable" — and
    # "unreadable" read as "absent" is clean on the read side and a false "the
    # copy did not land" under `require_present=True`.
    try:
        os.lstat(loaded)
        present = True
    except FileNotFoundError:
        present = False
    except OSError as e:
        # EACCES/EPERM on an ancestor, ENOTDIR, ENAMETOOLONG: the harness
        # cannot load this path at all.  "Absent" would be a false claim.
        return (f"the capture extension {harness} loads cannot be inspected: "
                f"{loaded} → {e.__class__.__name__}: {e}. Fix the directory "
                f"permissions, then re-run `tortoise install {harness}`.")
    if not present:
        if require_present:
            # The installer just claimed it wrote this path.
            return (
                f"the {harness} capture seam was not written: {loaded} does "
                f"not exist after the install — the copy of the shipped "
                f"{shipped} did not land, so nothing will capture. Re-run "
                f"`tortoise install {harness}`."
            )
        return ""  # absent, not divergent: `missing-artifact` owns that
    # FOLLOWING the entry is its own stat, and it is the one that distinguishes
    # the two states `resolve()` cannot: a symlink CYCLE (ELOOP) and a BROKEN
    # link (ENOENT after a successful lstat).  `Path.resolve()` is non-strict
    # and realpath breaks a cycle rather than raising, so without this stat a
    # loop was reported as "a broken symlink" naming a path that DOES exist.
    try:
        os.stat(loaded)
    except FileNotFoundError:
        resolved = loaded.resolve()
        return (
            f"the file {harness} LOADS is a broken symlink: {loaded} → "
            f"{resolved}, which does not exist. Remove or re-point it, then "
            f"re-run `tortoise install {harness}`."
        )
    except OSError as e:
        if e.errno == errno.ELOOP:
            return (
                f"the file {harness} LOADS is a symlink LOOP: {loaded} cannot "
                f"be followed to a real file, so nothing can load. Remove the "
                f"loop, then re-run `tortoise install {harness}`."
            )
        return (f"the capture extension {harness} loads cannot be resolved: "
                f"{loaded} → {e.__class__.__name__}: {e}. Fix the path, then "
                f"re-run `tortoise install {harness}`.")
    resolved = loaded.resolve()
    # This stat needs its own `except`: `Path.is_file()` RE-RAISES every
    # `OSError` outside pathlib's ignored set (ENOENT/ENOTDIR/EBADF/ELOOP), so
    # an EACCES arrives as a `PermissionError` — measured on this repo's 3.12
    # pin, where `is_file()` under a mode-000 directory raises even though the
    # `resolve()` one line above hands back a path for it (non-strict
    # `realpath` swallows what the predicate re-raises).  The predicates'
    # error handling has changed across releases; an explicit errno-
    # discriminating stat is the only version-stable answer, which is why
    # `hook_install._read_hook_version` guards its `is_file()` the same way
    # (`test_read_hook_version_returns_none_for_a_non_searchable_parent`).
    # The reachable window is a TOCTOU race — the `os.stat(loaded)` above
    # already followed this path — but a caller (`doctor`, the startup check)
    # must get a verdict, never a traceback.
    try:
        regular = resolved.is_file()
    except OSError as e:
        return (f"the capture extension {harness} loads cannot be inspected: "
                f"{resolved} → {e.__class__.__name__}: {e}. Fix that path, "
                f"then re-run `tortoise install {harness}`.")
    if not regular:
        # A directory / FIFO / socket is not divisible into bytes, and READING
        # a FIFO would block — report it without hashing, exactly as
        # `detect_artifact_install` does for the same path.
        return (
            f"the file {harness} LOADS is not a regular file: {loaded} → "
            f"{resolved}. Move it aside, then re-run "
            f"`tortoise install {harness}`."
        )
    loaded_digest = _sha256_file(resolved)
    shipped_digest = _sha256_file(shipped)
    if shipped_digest is None:
        # A shipped artifact that cannot be read is a REPO defect pinned by
        # tests, never this install's problem — the same posture
        # `detect_artifact_install` takes for an unmarkered shipped seam.
        return ""
    if loaded_digest is None:
        # Unreadable, and no digest was computed — so the byte verdict below
        # would be a claim the code cannot support ("differs" from a hash that
        # does not exist). This is the state `detect_artifact_install` reports
        # as `not-readable`, and its remedy is the same one.
        return (
            f"the file {harness} LOADS is not readable: {loaded} → {resolved}. "
            f"chmod it so the seam can load, then re-run "
            f"`tortoise install {harness}`."
        )
    if loaded_digest == shipped_digest:
        return ""
    via = "" if resolved == loaded else f" (which resolves to {resolved})"
    if not hook_install._looks_like_our_script(resolved):
        # Not ours at all: the installer REFUSES this exact state
        # (`_foreign_install_refusal`), so "re-run the installer to replace it"
        # would send the user into a dead end — and accuse them of editing a
        # file they never wrote. Same sniff, same remedy as the detector's
        # `foreign-artifact` (#4680: one ownership rule, not a second copy).
        return (
            f"the file {harness} LOADS is not a Tortoise seam: {loaded}{via}, "
            f"sha256 {loaded_digest}, differs from the shipped {shipped}, "
            f"sha256 {shipped_digest}. Move it aside, then re-run "
            f"`tortoise install {harness}` to install ours."
        )
    # ── the REMEDY has to be a step the INSTALLER ACCEPTS ────────────────
    # A divergence message is only as good as the repair it hands out, and for
    # a symlinked seam the plain "re-run the installer" repair REFUSES:
    # `_install_pi` runs `_symlink_escape` BEFORE any write, and that guard
    # rejects a leaf link resolving outside the install home (and a symlinked
    # intermediate directory).  That is the ordinary "I symlinked the
    # installed extension to the copy in my repo" shape, and it is pinned as a
    # refusal elsewhere in this suite — so recommending the installer alone
    # drops the one step that unblocks it (`unlink`).  This is the error
    # `hook_install.is_manual_fix` calls the expensive one: "the other one
    # recommends a command that fails" (#5351).
    #
    # The guard is the INSTALLER's OWN, called here rather than re-derived, so
    # the message and the refusal cannot drift (#4680: one declaration,
    # consumers derive — the same rule `__main__._artifact_detail_would_refuse`
    # applies to rendered findings).  Its text already names the user's step,
    # so this reuses it instead of authoring a second copy of the advice.
    # Its ROOT is per-harness and comes from the same declaration the installers
    # read (`_install_guard`): `$HOME` for Pi, the OpenClaw STATE directory for
    # OpenClaw — reusing Pi's root for the sibling harness would accept a link
    # `_install_openclaw` refuses and hand out a command that fails.
    guard_root, guard_label = _install_guard(
        harness, Path(home) if home is not None else Path.home())
    refused = _symlink_escape(guard_root, loaded, label=guard_label)
    # `via` is NOT the test for this: a symlinked ANCESTOR (macOS `/tmp` →
    # `/private/tmp`) sets `via` while the installer accepts the install, and a
    # symlinked leaf that resolves INSIDE the home is accepted too (the atomic
    # write replaces the link).
    install_step = (
        f"{refused} Then re-run `tortoise install {harness}`" if refused
        else f"Re-run `tortoise install {harness}`")
    found = hook_install.read_hook_version(resolved)
    expected = hook_install.read_hook_version(shipped)
    if found is not None and expected is not None and found > expected:
        # NEWER than this CLI ships. Still "not the file this repo ships" —
        # still worth naming both paths — but the advice is inverted: running
        # the installer here DOWNGRADES a working seam, so do not tell the
        # user it is capturing with older logic.
        return (
            f"the file {harness} LOADS is not the file this repo SHIPS: "
            f"{loaded}{via}, sha256 {loaded_digest}, differs "
            f"from the shipped {shipped}, sha256 {shipped_digest} — the "
            f"installed seam is generation {found}, NEWER than this CLI's "
            f"{expected}, so it captures with newer logic and "
            + (f"`tortoise install {harness}` cannot reach it as things "
               f"stand: {refused}" if refused
               else f"`tortoise install {harness}` would replace it with "
                    f"{expected}.")
        )
    return (
        f"the file {harness} LOADS is not the file this repo SHIPS: "
        f"{loaded}{via}, sha256 {loaded_digest}, differs from "
        f"the shipped {shipped}, sha256 {shipped_digest} — the installed "
        f"capture seam would run older or locally edited logic. "
        f"{install_step} to replace it."
    )


def startup_seam_report(*, home: str | os.PathLike[str] | None = None,
                        harnesses: tuple[str, ...] | None = None,
                        ) -> list[str]:
    """The READ side of :func:`assert_seam_target`: one sentence per seam
    this machine would LOAD which is not the seam this repo SHIPS.

    SCOPE: a READ-side surface — its callers are the drain's line and
    `tortoise session health`. It is NOT the session-start surface §7/§9 of
    ``docs/architecture/PI-CAPTURE-ARCHITECTURE.md`` record as unbuilt, and must
    not be read as closing that criterion.

    #6388 (part 2) / #10241 — the measured divergence: on the reference box the
    installed seam was generation 14 (149,736 B) against a shipped generation 15
    (152,752 B), because it was installed by an OLDER CLI and **no install ran on
    that machine since**.  Install-time verification cannot observe that state by
    construction — it grades a write THIS process just performed — so the
    divergence was reported only by an EXPLICIT read-side check (`hooks status`,
    `doctor`) and never at session start; a re-run of the installer before
    #10241 did not even report it, it silently ERASED it.  A session that starts
    on such a box captures with the old bytes and says nothing, which is
    precisely the silence #6388 was filed for.

    This is NOT a second predicate for the same rule (#1178).  It asks the one
    question :func:`assert_seam_target` already answers — is the file the
    harness LOADS (:func:`resolved <Path.resolve>` through symlinks, sha256)
    the file we SHIP — and only changes WHO ASKS IT and WHEN: the read side
    (``require_present=False``, so an absent seam stays ``missing-artifact``'s
    answer) instead of the installer's write path.  The harness list defaults to
    ``hook_install.ARTIFACT_CONTRACTS``, so a newly registered artifact seam is
    asserted on the read side with no edit here — and one derivation of "where the
    seam lives" (#4680), never a literal ``"pi"``.

    REPORT-ONLY, by the same posture as the assert it delegates to: it never
    raises and never blocks, and it returns sentences instead of a verdict so a
    caller can attach them to whatever read-side surface it owns.  It therefore
    does not take the fail-loud-vs-warn decision §7/§9 of
    ``docs/architecture/PI-CAPTURE-ARCHITECTURE.md`` reserve for the owner: warn
    is the branch this repo's capture seams already take on the READ side (a capture path that
    refuses to start would lose every turn to report a stale copy); the
    installer's own failure is unaffected, and only a session-start surface
    would have to take the decision.
    """
    names = harnesses if harnesses is not None else tuple(
        hook_install.ARTIFACT_CONTRACTS)
    sentences: list[str] = []
    for harness in names:
        try:
            divergence = assert_seam_target(harness, home=home,
                                           require_present=False)
        except Exception as e:  # pragma: no cover - assert_seam_target does
            # not raise by design; a read-side report must not be the one place
            # that turns a seam inspection into a failed session start.
            sentences.append(
                f"the {harness} capture seam could not be inspected: "
                f"{e.__class__.__name__}: {e}")
            continue
        if divergence:
            sentences.append(divergence)
    return sentences


def _install_pi_volunteer_artifact(
        ext_dir: Path, home: Path, *, dry_run: bool) -> tuple[bool, list[str], str]:
    """Write Pi's per-turn READ extension beside the capture one (#2119).

    Returns ``(changed, actions, error)`` — the same triple ``_install_pi``
    accumulates, so a caller reports both artifacts of the seam as one install.

    Every guard the capture artifact gets, this one gets, from the SAME
    helpers: the symlink-escape check against the install home, the
    non-regular refusal, the ownership refusal before any write, the write-free
    probe (so ``--dry-run`` and a real run agree on an impossible home), the
    backup of a differing copy that IS ours, and an atomic write.  A second
    artifact with weaker guards would be the path a hostile or broken shape
    slips through, and it would be invisible because the capture half passed.

    The verification is a BYTE comparison against the shipped source after the
    write — the installer must not claim an artifact it did not land (#10241).
    ``assert_seam_target`` still grades the capture artifact only; this is that
    assertion's peer for the read half, assessed here because the read half is
    OPTIONAL on disk (a capture-only install has no file to assert).
    """
    src = hook_install.ARTIFACT_CONTRACTS["pi"].volunteer_source
    if src is None or not src.is_file():
        return False, [], (
            f"shipped Pi read seam not found at {src} — this install is "
            "incomplete (broken package?). Reinstall tortoise.")
    dst = ext_dir / PI_VOLUNTEER_EXTENSION_NAME
    payload = src.read_bytes()

    guard_root, guard_label = _install_guard("pi", home)
    escape = _symlink_escape(guard_root, dst, label=guard_label)
    if escape:
        return False, [], f"Refusing: {escape}"
    non_regular = _refuse_non_regular(dst)
    if non_regular:
        return False, [], non_regular
    foreign = _foreign_install_refusal(dst, payload)
    if foreign:
        return False, [], foreign
    unwritable = _preflight_probe([ext_dir])
    if not unwritable and not dry_run:
        unwritable = _preflight_writable([ext_dir])
    if unwritable:
        return False, [], f"Refusing: {unwritable}"

    actions: list[str] = []
    changed = False
    try:
        if not _is_regular_unchanged(dst, payload):
            if dst.exists() and dst.is_file() and not dst.is_symlink():
                # A differing copy that passed the ownership guard is a stale
                # or locally edited Tortoise extension — preserve it first.
                backup = _backup_path(dst)
                if dry_run:
                    actions.append(f"[dry-run] would back up {dst} → {backup}")
                else:
                    _atomic_bytes(backup, dst.read_bytes(), 0o600)
                    actions.append(f"backed up {dst} → {backup}")
            if dry_run:
                actions.append(f"[dry-run] would install {dst} "
                               "(per-turn read seam)")
            else:
                _atomic_bytes(dst, payload, 0o644)
                actions.append(f"installed {dst} (per-turn read seam)")
            changed = True
    except OSError as e:
        state = (f"the per-turn read seam is NOT fully installed, and the "
                 f"{len(actions)} action(s) above DID land."
                 if actions else
                 "the per-turn read seam is NOT installed — nothing was "
                 "written.")
        return changed, actions, (
            f"install failed at "
            f"{getattr(e, 'filename', None) or dst}: "
            f"{e.__class__.__name__}: {e} — {state} Re-run once the cause is "
            "fixed; `tortoise hooks status` reports what is on disk.")

    if not dry_run:
        try:
            landed = dst.read_bytes()
        except OSError as e:
            return changed, actions, (
                f"the per-turn read seam could not be re-read after the "
                f"write: {dst} → {e.__class__.__name__}: {e}")
        if landed != payload:
            return changed, actions, (
                f"the per-turn read seam at {dst} does not match the shipped "
                f"{src} after the write — something else is writing this path")
    return changed, actions, ""


def _pi_manifest_entries(path: Path) -> tuple[list[str] | None, str | None]:
    """The ``pi.extensions`` entries Pi's own manifest reader would ACCEPT.

    ONE reader for both halves of the guard (:func:`_pi_entry_is_loadable` and
    :func:`_retire_pi_entry`), because Pi's rule is subtle enough that two
    implementations of it disagree — and when they did, the installer retired a
    producer and then asserted it was still live, forever (#14342 review round
    4, finding 1).

    Returns ``(entries, error)``:

    * ``([...], None)`` — ``pi.extensions`` is an ARRAY and EVERY element is a
      string, which is ``readPiManifest``'s shape test
      (``entries.every(e => typeof e === "string")``). This is a declaration
      Pi would consider; whether any entry RESOLVES is the caller's question.
    * ``(None, None)`` — nothing Pi would consider: no ``package.json``, or one
      it IGNORES (a JSON syntax error makes ``readPiManifest`` return null, and
      a wrong-shaped ``pi.extensions`` is dropped field-wise) — so the loader
      falls through to ``index.ts`` / ``index.js``. An ignored manifest is not
      a declaration and not an obstacle.
    * ``(None, "<reason>")`` — the file exists but cannot be READ, so no
      assumption is safe. Deliberately NOT conflated with the ignored case:
      Pi fails open on unparseable JSON and this installer must not read an
      I/O failure as the same thing.
    """
    manifest = path / "package.json"
    if not manifest.is_file():
        return None, None
    try:
        # `utf-8-sig`: Pi's `readPiManifest` strips a BOM, so a BOM-ed manifest
        # is READABLE to the loader — failing on it here would refuse over a
        # manifest Pi understands.
        declared = json.loads(manifest.read_text("utf-8-sig"))
    except ValueError:
        return None, None  # Pi's `catch { return null }` — it falls through
    except OSError as e:
        return None, f"{manifest}: {e.__class__.__name__}: {e}"
    pi_section = declared.get("pi") if isinstance(declared, dict) else None
    entries = pi_section.get("extensions") if isinstance(pi_section, dict) else None
    if isinstance(entries, list) and all(isinstance(name, str) for name in entries):
        return list(entries), None
    return None, None


def _pi_entry_is_loadable(path: Path) -> bool:
    """Does Pi's loader REGISTER anything at ``path``?

    The rule is Pi's own (``dist/core/extensions/loader.js``), and it is
    narrower AND wider than a name test:

    * a direct entry is loaded iff its name ENDS WITH ``.ts`` / ``.js``
      (``isExtensionFile``) — so ``<stem>.ts.disabled`` is NOT loaded;
    * **every** subdirectory is resolved through ``resolveExtensionEntries``:
      a ``package.json`` with ``pi.extensions``, else ``index.ts`` /
      ``index.js``. There is **NO dot-prefix filter** anywhere in
      ``discoverExtensionsInDir``, so ``.tortoise-capture.disabled/index.ts``
      is a LOADED extension.

    That second half is why this predicate exists as code: the #3713 guard
    renamed a legacy extension directory to a DOT-prefixed name and treated it
    as retired, while Pi kept loading it — a guard that leaves both producers
    registered is the duplication it was written to remove (#14342).

    ABSENT ⇒ ``False``; UNREADABLE ⇒ ``True``. The asymmetry is deliberate: an
    absent path registers nothing, while a path this reader cannot read may
    register anything, and a retired entry that might still load must fail
    closed (:func:`_assert_pi_entry_not_loadable`).

    ⛔ A ``*.ts`` / ``*.js`` SYMLINK TO A DIRECTORY IS RESOLVED BY **NODE**, NOT
    BY ``resolveExtensionEntries`` (#14342 round 20, finding 1 — MEASURED). Pi
    pushes such a path as a direct entry (``isFile() || isSymbolicLink()``) and
    the loader then resolves it the way node resolves a directory: the
    ``package.json`` ``main`` field first, else ``index.ts`` / ``index.js``.
    ``main`` is NOT in ``resolveExtensionEntries``' vocabulary, so modelling only
    the manifest-else-index rule reported a `main`-resolving producer as NOT
    loadable — and the install then went GREEN with two live producers (real Pi
    registered ``['reflect-hook.js', 'tortoise-capture.ts', 'tortoise-volunteer.ts']``
    on exactly that tree). Only the SYMLINK takes this path: a real directory
    named `foo.ts` is not a direct entry at all, so it keeps the
    ``resolveExtensionEntries`` rule.

    ⛔ AND THIS IS DELIBERATELY **CONSERVATIVE**, NOT A MODEL OF NODE. Hand-
    modelling node's resolution here was tried three times and produced a NEW
    under-count each time (`main` absent → index fallback; extensionless `main`
    → `.js` appended; `main` → a directory). Every one of those is the LENIENT
    direction, i.e. `install_capture` reporting GREEN over two live producers
    (#14342 rounds 20-21, two of them P0). The guard's ONE job is never to
    certify that state, so the answer is not a better model — it is a rule that
    cannot under-count: **a suffix-named symlink to a NON-EMPTY directory is
    treated as loadable.** Measured against real Pi, every non-empty target
    either registers (via `main`, `main + '.js'`, an index, or a subdirectory
    `main`) or is one of the shapes Pi ignores — and Pi ignoring it costs only a
    refusal, which is the safe direction and is already a documented residual.
    An EMPTY target registers nothing, so it is the one case answered ``False``.
    """
    try:
        if not os.path.lexists(path):
            return False
        if path.is_dir():
            if path.is_symlink() and path.name.endswith((".ts", ".js")):
                # Conservative, never a model — see the docstring. A non-empty
                # target MAY register; an empty one cannot.
                return any(True for _ in path.iterdir())
            entries, unreadable = _pi_manifest_entries(path)
            if unreadable:
                return True  # may declare entries; never guess it away
            # `resolveExtensionEntries` takes the manifest branch only when it
            # is NON-EMPTY *after filtering to entries that RESOLVE* — so a
            # manifest naming only missing files contributes no entry point and
            # Pi falls through to index.ts/index.js.  Modelling "the array is
            # non-empty" instead leaves this predicate disagreeing with
            # `_retire_pi_entry` (which models the filter), and the two halves
            # of one guard then report a retired producer as still live
            # forever (#14342 review round 4, finding 1).
            if entries and any(os.path.exists(path / name) for name in entries):
                return True
            # ⛔ `exists`, NOT `is_file` — PI USES `fs.existsSync` (#14342 round
            # 22, finding 1). A DIRECTORY named `index.ts` (containing its own
            # `index.js`) is a producer Pi registers, and `is_file()` counted it
            # as nothing: `ok=True` over two live producers, measured on the
            # first run, a re-run, and the legacy rename path.
            return (os.path.exists(path / "index.ts")
                    or os.path.exists(path / "index.js"))
        return path.name.endswith(".ts") or path.name.endswith(".js")
    except OSError:
        return True


def _retire_pi_entry(path: Path, *, dry_run: bool = False,
                     renamed: list[Path] | None = None) -> str | None:
    """Make ``path`` unloadable WITHOUT destroying it. Returns an error or None.

    Retires in place, by the loader's own rule, so the file bytes never leave
    the extensions directory and a user can rename them back:

    * a ``*.ts`` / ``*.js`` entry is renamed to ``<name>.disabled``;
    * a directory's ``index.ts`` / ``index.js`` is renamed to
      ``<index>.disabled`` (the directory may stay where it is: with no entry
      point, ``resolveExtensionEntries`` returns null);
    * a directory declaring ``pi.extensions`` in ``package.json`` is REFUSED —
      retiring that shape means editing the manifest, which is the user's file,
      not this installer's.

    ``dry_run=True`` answers "what WOULD this do" without mutating: every
    refusal condition below is evaluated by the same code that performs the
    retirement, so a preview cannot claim a plan the real run refuses, and
    cannot omit a step the real run performs (#14342 round 9, finding 3).

    ``renamed`` is an OUT-PARAMETER naming every entry this run ACTUALLY MOVED
    (#14695 review round 2, finding 2). The reorder below makes every REFUSAL
    leave an untouched disk, but the renames themselves can still raise inside
    the ``except OSError`` arm — whose own comment names "an immutable target",
    a PER-FILE condition that can hit the second entry and not the first — so
    the returned error alone cannot tell a caller whether the disk changed.
    Only real renames append: ``dry_run`` moves nothing and appends nothing.
    """
    try:
        # ⛔ A SYMLINK IS RETIRED BY RENAMING THE LINK, NEVER BY EDITING THROUGH
        # IT: `path.is_dir()` follows the link, so the directory branch below
        # would rename files inside someone else's checkout (an agent-infra
        # working tree) while the installer's scope is `~/.pi/agent/extensions`.
        if path.is_symlink():
            produced = path.with_name(f"{path.name}.disabled")
            if os.path.lexists(produced):
                # `Path.rename` OVERWRITES on POSIX: renaming the link over an
                # existing retired copy destroys it silently, inside an install
                # that may still report success. The directory branch below and
                # the second producer's collision arm both refuse this; the
                # symlink branch must not be the one that deletes.
                return (f"{produced} already exists — retiring {path} would "
                        f"overwrite preserved bytes")
            if not dry_run:
                path.rename(produced)
                if renamed is not None:
                    renamed.append(path)
            return None
        if path.is_dir():
            entries, unreadable = _pi_manifest_entries(path)
            if unreadable:
                return (f"{path} carries an unreadable package.json — its "
                        "declared entries cannot be verified, so it is not "
                        "retired by this installer. Move it aside by hand.")
            if entries is not None:
                # Only entries Pi itself would HONOUR can be obstacles: the
                # same filtered-for-resolvable rule `resolveExtensionEntries`
                # applies. A mixed-type array is not a manifest at all to Pi
                # (`readPiManifest` requires every element to be a string), so
                # refusing over it would leave a loaded `index.ts` in place
                # while the install blamed a manifest the loader ignores.
                declared_present = [name for name in entries
                                    if os.path.exists(path / name)]
                if declared_present:
                    return (f"{path} declares `pi.extensions` in package.json, "
                            "renaming its files would leave that manifest "
                            "pointing at nothing. Move the directory aside by "
                            "hand.")
            # ⛔ CHECK EVERY COLLISION BEFORE RENAMING ANY ENTRY (#14695 review
            # round 1, P2). This loop used to interleave check-and-rename per
            # name: with `index.ts` present and an existing `index.js.disabled`
            # it renamed `index.ts` and THEN refused on `index.js`. The
            # retirement lands on disk while the caller returns
            # `(False, [], msg)`, so no action names it — the #10241 "a failure
            # that reports zero actions over a modified disk" doctrine this
            # module enforces everywhere else, skipped by the one branch that
            # can retire MORE THAN ONE entry. Reproduced on both the second
            # producer's plane and the legacy plane, which share this function.
            #
            # The fix is the ORDER, not a partial receipt: with no rename
            # performed until every refusal has been cleared, a refusal always
            # describes an untouched disk, so a receipt is never owed for work
            # that happened.
            entries_to_retire: list[Path] = []
            for name in ("index.ts", "index.js"):
                entry = path / name
                # ⛔ `exists`, NOT `is_file` — PI USES `fs.existsSync` (#14342
                # round 23, finding 2). A DIRECTORY named `index.ts` IS the
                # entry point Pi resolves, and `is_file()` skipped it: the
                # receipt then claimed "(index.ts/index.js → *.disabled)" over
                # an untouched disk, and `--dry-run` reported `ok=True` where
                # the real run refused — the two moods disagreeing.
                # `is_symlink()` stays in the test because a DANGLING link has
                # no target but is still a name to retire.
                if os.path.exists(entry) or entry.is_symlink():
                    preserved = path / f"{name}.disabled"
                    if os.path.lexists(preserved):
                        # `Path.rename` OVERWRITES on POSIX: renaming over a
                        # preserved copy would destroy it silently, in an
                        # install that reports success. Refuse instead — the
                        # same asymmetry the second producer's collision arm
                        # already has.
                        return (f"{preserved} already exists — retiring "
                                f"{entry} would overwrite preserved bytes")
                    entries_to_retire.append(entry)
            if not dry_run:
                landed_here: list[Path] = []
                for entry in entries_to_retire:
                    try:
                        entry.rename(path / f"{entry.name}.disabled")
                    except OSError as e:
                        # ⛔ A HALF-LANDED DIRECTORY MUST NAME WHAT LANDED
                        # (#14695 review round 2, finding 2). The reorder above
                        # makes a REFUSAL leave an untouched disk; an OSError
                        # on the SECOND rename is a different event, and it
                        # left the first entry renamed while the caller
                        # reported `actions=()`. MEASURED with `Path.rename`
                        # failing on `index.js`: `index.ts.disabled` existed and
                        # the receipt named only the seam.
                        #
                        # ⛔ AND NOTHING-LANDED IS NOT A PARTLY-RETIRED
                        # DIRECTORY (#14695 review round 3). The FIRST rename
                        # can raise on a PER-FILE condition too (an immutable
                        # `index.ts`, EROFS mid-run), and a single-entry
                        # producer has no second rename to reach the landed
                        # arm at all — yet the shared message still said "this
                        # directory is PARTLY retired; move the rest aside by
                        # hand" over a disk nothing had touched, and the
                        # caller relayed it verbatim. MEASURED before the fix:
                        # `landed=[]`, `index.ts` still present, and the install
                        # reported PARTLY retired. A receipt may not describe a
                        # state it did not measure — the same rule the
                        # unreadable-manifest arms above are written to keep.
                        if not landed_here:
                            return (f"{entry}: {e.__class__.__name__}: {e} — "
                                    f"nothing was retired (files preserved, "
                                    f"this directory is UNTOUCHED); move it "
                                    f"out of the extensions directory by "
                                    f"hand")
                        landed_names = ", ".join(
                            p.name for p in landed_here)
                        return (f"{entry}: {e.__class__.__name__}: {e} — but "
                                f"{landed_names} had ALREADY been renamed "
                                f"aside (files preserved), so this directory "
                                f"is PARTLY retired; move the rest aside by "
                                f"hand")
                    landed_here.append(entry)
                    if renamed is not None:
                        renamed.append(entry)
            return None
        # ⛔ THE PLAIN-FILE BRANCH MUST REFUSE LIKE ITS SIBLINGS (#14342 round
        # 25, finding 1). The symlink branch above and the directory-entry
        # branch below both refuse when the produced name already exists; this
        # one called `path.rename(...)` straight through, and `Path.rename`
        # OVERWRITES on POSIX — so it was the one branch that could silently
        # destroy a preserved copy inside an install that reports success.
        # MEASURED: with the caller's guard and this target disagreeing, the
        # preserved file's bytes were replaced by the live copy's and the result
        # was `ok=True`. The guard is what makes the two spellings impossible to
        # drift destructively. Evaluated OUTSIDE `if not dry_run`, exactly like
        # the symlink branch, so a preview cannot plan a rename the real run
        # refuses.
        produced = path.with_name(f"{path.name}.disabled")
        if os.path.lexists(produced):
            return (f"{produced} already exists — retiring {path} would "
                    f"overwrite preserved bytes")
        if not dry_run:
            path.rename(produced)
            if renamed is not None:
                renamed.append(path)
        return None
    except OSError as e:  # ENOSPC, EROFS, EDQUOT, an immutable target
        return f"{path}: {e.__class__.__name__}: {e}"


def _pi_retirement_unverifiable(path: Path) -> bool:
    """Would :func:`_retire_pi_entry` refuse because it could not MEASURE?

    One refusal arm answers "I could not read this shape" rather than "I read
    it and it registers": an unreadable ``package.json``
    (:func:`_pi_manifest_entries` returning a reason). ``_pi_entry_is_loadable``
    deliberately fails CLOSED on that shape — "a path this reader cannot read
    may register anything" — so the retirement is skipped, not asserted.

    ⛔ The receipt must not inherit the fail-closed GUESS as a measurement
    (#14342 round 16, finding 1). Measured on disk: an unreadable manifest with
    no ``index.ts`` registers exactly ONE producer, while both wrappers below
    reported "TWO producers are registered". This predicate is what lets an
    arm say "could not be verified" instead — it is the SAME reader
    (:func:`_pi_manifest_entries`) that produced the refusal, so the sentence
    and the branch cannot drift apart.

    Deliberately narrow: it answers only the unreadable-manifest question. An
    ``OSError`` outside that reader (ENOSPC, EROFS) is a failed WRITE whose
    message already names an OS condition, and every other refusal arm fired on
    a measured fact.
    """
    try:
        if path.is_symlink() or not path.is_dir():
            return False
    except OSError:
        return False
    _entries, unreadable = _pi_manifest_entries(path)
    return bool(unreadable)


def _pi_loadability_is_guessed(path: Path) -> bool:
    """Did :func:`_pi_entry_is_loadable` answer from a NON-MEASUREMENT branch?

    Two branches of that predicate are deliberate non-measurements:

    * the UNREADABLE manifest — "a path this reader cannot read may register
      anything" (fail closed);
    * the CONSERVATIVE suffix-named-symlink rule — ANY non-empty target answers
      True, which is a refusal-safe assumption, not a reading of Pi's rule
      (#14342 round 22, finding 4). Pi ignores some of those targets, so
      reporting the answer as "is registered" states a fact nobody measured.

    Both must word every receipt that consumes them as "could not be VERIFIED
    — it may still register", and name no mechanism and no count. Say less,
    never more than was measured.

    The read FOLLOWS a symlink, because ``_pi_entry_is_loadable`` does.
    """
    try:
        if not path.exists():  # follows the link; False for a dangling one
            return False
        target = Path(os.path.realpath(path))
        if not target.is_dir():
            return False
        if (path.is_symlink()
                and path.name.endswith((".ts", ".js"))):
            return True  # the conservative branch — always a guess
    except OSError:
        return False
    _entries, unreadable = _pi_manifest_entries(target)
    return bool(unreadable)


def _duplication_consequence(*, dry_run: bool, unverified: bool = False,
                             subject: str = "the second producer") -> str:
    """What is (or may be) REGISTERED — stated only as far as it was MEASURED.

    ⛔ ONE helper, so a new call site cannot reintroduce the assertion. The two
    ``_retire_pi_entry`` refusal arms used to hard-code "TWO producers are
    registered" / "both producers stay registered"; on the unreadable-manifest
    branch no code path in it had established that, and the receipt stated the
    fail-closed guess as a fact — the same class as the byte comparison this
    PR's parent commit removed (#14342 round 16, finding 1).

    ⛔ ``subject`` is a PARAMETER, not a constant (#14342 round 17, finding 2):
    the legacy arms reach their refusal BEFORE the second producer is read at
    all, so naming it there attributes an unverified state to a path the run
    never touched — and on a legacy-only box, one that does not exist.

    A COMPLETE sentence (capitalised, terminal period), so a call site cannot
    splice a lowercase fragment onto an interpolated message and leave a
    consequence whose antecedent was deleted.
    """
    if unverified:
        # ⛔ CAPITALISE AT THE SENTENCE BOUNDARY — the contract this helper's own
        # docstring states (#14342 round 18, finding 2). Every call site splices
        # this after ". ", so an un-capitalised subject emitted
        # "… by hand. the second producer could not be VERIFIED …": the double
        # period was removed and a lower-case sentence start put in its place.
        what = subject[:1].upper() + subject[1:]
        return (f"{what} could not be VERIFIED, so it may still register and "
                "every session could be captured twice.")
    if dry_run:
        return ("Both producers would stay registered and every session would "
                "be captured twice.")
    return ("Both producers are registered and every session is captured "
            "twice.")


def _sentence(text: str) -> str:
    """``text`` terminated by exactly ONE period — never two.

    The wrappers interpolate ``_retire_pi_entry``'s message, which already ends
    in a period ("… Move it aside by hand."), and then appended their own: the
    receipt read ``hand.. TWO producers…`` (#14342 round 16, finding 1).
    """
    return text.rstrip(". ") + "."


def _both_producers_clause(*, dry_run: bool) -> str:
    """The consequence clause, in the mood the RUN is in.

    ``--dry-run`` writes nothing, so a preview saying "both producers STAY
    registered" describes a disk it never touched — the same false-report class
    as claiming a write that did not happen (#14342 rounds 11-12). ONE helper,
    so every receipt speaks in the same mood and a new call site cannot pick the
    wrong one by accident.
    """
    return ("so both producers WOULD stay registered and every session would "
            "be captured twice"
            if dry_run else
            "so both producers stay registered and every session is captured "
            "twice")


def _seam_state_clause(*, dry_run: bool, wrote: bool) -> str:
    """What the seam's state IS, attributed to the run that produced it.

    ⛔ KEYED ON THE WRITE, NOT ON THE MODE. A real run whose seam is already
    current skips the write (`_is_regular_unchanged`) and still reaches these
    refusals, so saying "the capture seam WAS installed" reports an event the
    run did not perform — beside its own `actions=()` and
    `changed_artifacts=()` (#14342 round 13). The same helper serves
    `--dry-run`, where the seam merely WOULD be there and nothing is written.
    """
    if dry_run:
        return "The capture seam WOULD be in place"
    if wrote:
        return "The capture seam is in place (see the actions above)"
    return "The capture seam was ALREADY in place"


#: The post-retirement ACTION line's clauses.
#:
#: ⛔ TWO OF THEM, because the assertion that produces the error beside this
#: action has two epistemics (#14342 round 23, finding 1). A previous cut
#: hard-coded the measured one and justified it as unreachable — that claim was
#: FALSE (a suffix-named symlink is renamed to a NON-SUFFIXED SYMLINK TO A
#: DIRECTORY, and with an unreadable `package.json` the guess is exactly what
#: the error reports), so the action asserted "STILL an extension Pi loads"
#: beside an error saying "could not be VERIFIED", over a shape where real Pi
#: registers nothing. Both clauses are now selected from the SAME predicates
#: that produced the error, so the two cannot diverge.
_GUESSED_LOADED = ("whether it is still loaded COULD NOT be verified — it may "
                   "still register")
_STILL_LOADED = "it is STILL an extension Pi loads"


def _assert_pi_entry_not_loadable(path: Path) -> str | None:
    """Fail closed when the retirement did not achieve what it claims.

    ⛔ AND SAY WHICH IT IS (#14342 round 19, finding 3). `_pi_entry_is_loadable`
    answers True for an UNREADABLE entry by design, so this assertion — which is
    itself the guard's proof — reported that guess as "is STILL an extension Pi
    loads — the guard renamed it into a shape the loader registers, so both
    capture producers stay live". Measured on a `.disabled` link whose target's
    `package.json` is unreadable: Pi registers NOTHING, so the sentence named a
    state and a cause the predicate never established.
    """
    if not _pi_entry_is_loadable(path):
        return None
    if _pi_loadability_is_guessed(path):
        return (f"{path} could not be VERIFIED — the guard renamed it into a "
                "shape Pi MAY still register (the entry's package.json cannot "
                "be read), so this box may run both capture producers")
    return (f"{path} is STILL an extension Pi loads — the guard renamed it "
            "into a shape the loader registers, so both capture producers "
            "stay live")


def _disable_pi_second_producer(
        ext_dir: Path, *, dry_run: bool,
        seam_written: bool) -> tuple[bool, list[str], str | None]:
    """Disable agent-infra's ``reflect-hook.ts`` — the other capture producer.

    Returns ``(changed, actions, error)``. NON-DESTRUCTIVE: the entry is
    RETIRED in place (:func:`_retire_pi_entry`), so its bytes survive and a
    user can put it back. Never a recursive delete.

    ⛔ NAME-EXACT IS NOT THE SAME AS LOADABLE (#14342 round 19, finding 6). This
    guard retires ``reflect-hook.ts``; Pi also loads ``reflect-hook.js``, and a
    box carrying that one was reported GREEN with two producers registered. The
    sibling names are checked FIRST, and a loadable one refuses — the installer
    does not silently retire a file whose bytes it did not choose to, but it
    must never call that install a success.

    Absent = nothing to do (never installed, or already retired). The FARM
    re-materializes this producer from agent-infra's ``manifest.json``, so the
    collision case is the steady state rather than an accident: a re-created
    copy whose bytes are IDENTICAL to the retired one is re-asserted (the
    bytes already survive at the retired path, so removing the live duplicate
    destroys nothing), and only a copy that DIFFERS is a refusal. Refusing on
    every farm sync would make ``tortoise install pi`` permanently red on
    exactly the boxes this guard targets, while the duplication stayed live.

    ``dry_run`` selects the PREVIEW: nothing is written, so every action is
    phrased in the subjunctive and no line claims a mutation. ``seam_written``
    is the other plane's truth — whether THIS run copied the capture seam
    (:func:`_seam_state_clause`) — and is KEYWORD-ONLY WITHOUT A DEFAULT so a
    call site cannot silently regain the wrong sentence (#14342 round 14).
    """
    active = ext_dir / PI_SECOND_PRODUCER_NAME
    # ⛔ ONE FACT, ONE DERIVATION (#14342 round 24, finding 1). This was an
    # f-string re-derivation of a name that already has a constant, which
    # `legacy_extension_obstacle` already reads. Two derivations drift: change
    # one and the installer keeps renaming to the OLD name while the predicate
    # reports a collision at a path that no longer exists — a phantom "move one
    # aside" on a converged box. (And the drift is destructive if it is the
    # DUPLICATE backstop that stops matching: see
    # `PI_SECOND_PRODUCER_DISABLED_NAME`, which is now derived from the name
    # for exactly this reason.)
    retired = ext_dir / PI_SECOND_PRODUCER_DISABLED_NAME
    # ⛔ THE RECEIPT MUST NOT CLAIM A WRITE THIS RUN DID NOT MAKE. Every refusal
    # below runs AFTER `_install_pi` handled the seam, so the same InstallResult
    # may carry `actions=('installed …')` and
    # `changed_artifacts=('tortoise-capture.ts',)` — saying "nothing was touched"
    # beside those is the #10241 report shape this module forbids (#14342 round
    # 10, finding 3). The clause is derived from the WRITE, not the mode, so a
    # no-op run does not claim a write it skipped and a preview does not claim
    # one it never made (#14342 round 13).
    seam_state = _seam_state_clause(dry_run=dry_run, wrote=seam_written)
    # ⛔ NAME-EXACT IS NOT LOADABLE (#14342 round 19, finding 6). Pi's
    # `isExtensionFile` accepts `*.ts` OR `*.js`, so `reflect-hook.js` is the
    # same producer under a name this guard never looked at — MEASURED: with it
    # present the install returned `ok=True`, `actions` naming only the seam,
    # and the `.js` copy untouched, i.e. GREEN with two producers registered.
    # Refuse rather than retire: these are not the bytes this installer chose to
    # displace, and editing them would be a different mutation than the one the
    # README documents. Fails CLOSED, so the duplication is reported, never
    # certified.
    for other_name in PI_SECOND_PRODUCER_OTHER_NAMES:
        other = ext_dir / other_name
        if not _pi_entry_is_loadable(other):
            continue
        # ⛔ A GUESS IS NOT A MEASUREMENT here either (#14342 round 19, finding
        # 2): `_pi_entry_is_loadable` answers True for an unreadable entry by
        # design, so the count may not be asserted on that branch.
        if _pi_loadability_is_guessed(other):
            return False, [], (
                # ⛔ OPEN WITH `seam_state`, NEVER WITH THE LITERAL "is installed"
                # (#14342 round 20, finding 3): under `--dry-run` the literal
                # claimed a write the same sentence then denied, and the clause
                # that exists for exactly this was appended later.
                f"{seam_state}, but {other} could not be "
                f"VERIFIED — Pi loads `{other_name}` exactly as it loads "
                f"`{PI_SECOND_PRODUCER_NAME}`, so it may still register as a "
                f"second producer and every session could be captured twice. "
                f"Move {other} out of the extensions directory "
                f"by hand and re-run.")
        return False, [], (
            f"{seam_state}, but a second copy of the second "
            f"capture producer is registered at {other}: Pi loads "
            f"`{other_name}` exactly as it loads `{PI_SECOND_PRODUCER_NAME}`, "
            f"and this installer only retires the `{PI_SECOND_PRODUCER_NAME}` "
            f"name. {_duplication_consequence(dry_run=dry_run)} "
            f"Move {other} out of the extensions directory by hand and "
            f"re-run.")
    # ⛔ THE RETIRED NAME IS GUARD STATE, NOT A BY-PRODUCT OF THIS RUN. A
    # refusal that fires only in the run that performed the rename is not a
    # guard: run 1 renamed a SYMLINK TO A DIRECTORY and refused (a suffixed
    # symlink is still resolved through its index file), and run 2 — the
    # natural response to a failed install — found `active` absent, answered
    # "nothing to do", and reported a GREEN install with two producers live.
    # So `retired` is re-read on EVERY run, exactly as the legacy arm re-reads
    # its own disabled name (#14342 review, final round finding 1).
    if _pi_entry_is_loadable(retired):
        # ⛔ A GUESS IS NOT A MEASUREMENT, and the two branches must not share
        # one sentence (#14342 round 17, finding 1). `_pi_entry_is_loadable`
        # answers True for an UNREADABLE entry by design, so the measured branch
        # below may name a cause and the guessed one may not: on a directory
        # whose package.json cannot be read, Pi's own reader throws and falls
        # through to a missing index — it registers NOTHING, while "resolved
        # through `resolveExtensionEntries` under ANY name" claims otherwise.
        if _pi_loadability_is_guessed(retired):
            return False, [], (
                f"cannot disable the second capture producer: {retired} could "
                f"not be VERIFIED — it may still register, so every session "
                f"could be captured twice. {seam_state}. Move it out of the "
                "extensions directory by hand and re-run.")
        return False, [], (
            f"cannot disable the second capture producer: {retired} is still "
            "an extension Pi loads — a suffixed DIRECTORY, or a link to one, "
            "is resolved through `resolveExtensionEntries` under ANY name — "
            f"{_both_producers_clause(dry_run=dry_run)}. {seam_state}. Move it "
            "out of the extensions directory by hand and re-run.")
    if not os.path.lexists(active):
        return False, [], None
    if not _pi_entry_is_loadable(active):
        # Something is there, but Pi does not register it — nothing to disable.
        return False, [], None
    if os.path.lexists(retired):
        # ⛔ THE PRESERVATION TARGET MUST BE A REAL, DISTINCT FILE BEFORE ANY
        # DELETE IS JUSTIFIED. `_sha256_file` FOLLOWS symlinks, so a `retired`
        # that is a LINK TO `active` yields two equal digests read from ONE
        # file — and unlinking `active` then destroys the only copy while the
        # receipt claims the bytes are preserved (measured: the surviving
        # `retired` resolved to nothing). A symlink here is not exotic in this
        # fleet (agent-infra's `cell-install.sh` harnesses dangling links at
        # extension names), so this is refused, never guessed at.
        if retired.is_symlink() or not retired.is_file():
            return False, [], (
                f"cannot disable the second capture producer {active}: "
                f"{retired} exists and is not a regular file (a symlink or a "
                "directory), so it is not a preservation copy this installer "
                "can verify — a link here may resolve to the live producer "
                "itself, and renaming or removing either could destroy the "
                f"only copy. It was not modified. {seam_state} — move one "
                "aside by hand; this refuses on every re-run until you do.")
        live_digest = _sha256_file(active) if active.is_file() else None
        retired_digest = _sha256_file(retired)
        if live_digest is None or retired_digest is None:
            # ⛔ NO COMPARISON RAN, SO THE RECEIPT MAY NOT CLAIM ONE. `active`
            # here is a DIRECTORY producer (a real directory, or a link to one
            # — both loadable, and its entry point retired inside it), or one
            # of the two paths is unreadable, so at most one digest exists.
            # Saying the retired copy "holds DIFFERENT bytes" reports a
            # comparison the code cannot support — the same class `_install_pi`
            # already refuses for an unreadable seam (#14342 round 15, note 4).
            # Both paths exist and the remedy is unchanged; the sentence says
            # what was actually measured.
            unmeasured = active if live_digest is None else retired
            why = ("is a directory, so its entry point is not a file to digest"
                   if not unmeasured.is_file() else "could not be read")
            return False, [], (
                f"cannot disable the second capture producer {active}: "
                f"{retired} already exists and {unmeasured} {why} — the two "
                "were NOT compared. Move one of them aside and re-run. Both "
                "would otherwise stay registered, so every session would be "
                "captured twice (~/.tortoise/capture-spool and "
                "~/.tortoise/session-events).")
        if live_digest != retired_digest:
            return False, [], (
                f"cannot disable the second capture producer {active}: "
                f"{retired} already exists and holds DIFFERENT bytes. Move one "
                "of them aside and re-run. The live copy would otherwise stay "
                "registered beside the seam, so every session would be captured "
                "twice (~/.tortoise/capture-spool and "
                "~/.tortoise/session-events).")
        if dry_run:
            return True, [f"[dry-run] would re-assert the retirement of {active} "
                          f"(an identical copy of {retired})"], None
        try:
            active.unlink()
        except OSError as e:
            return False, [], (
                f"the capture seam is installed, but the re-created duplicate "
                f"{active} could not be removed: {e.__class__.__name__}: {e}. "
                f"Two producers are registered; the bytes are preserved at "
                f"{retired}.")
        return True, [
            f"re-asserted the disabled second capture producer: removed a "
            f"re-created copy of {active} (identical bytes preserved at "
            f"{retired})"], None
    if dry_run:
        # ⛔ THE PREVIEW IS DERIVED FROM THE CODE THAT DOES IT. Round 8 added the
        # missing line but not the SHAPE: this arm reported "retire {active} →
        # {retired}" for a DIRECTORY producer, which the real run retires in
        # place and never renames, and it reported success for shapes the real
        # run REFUSES (a manifest-declared directory) — a dry-run false PASS on
        # the plane whose whole job is previewing the real run (#14342 round 9,
        # finding 3).
        planned = _retire_pi_entry(active, dry_run=True)
        if planned:
            # ⛔ THIS ARM ONLY EVER RUNS UNDER `--dry-run` (the real run's refusal
            # is the `_retire_pi_entry` error below), so it must not read as the
            # past-tense receipt: the same install wrote nothing and carries
            # `changed_artifacts=()`. `seam_state` exists for exactly this and was
            # skipped here (#14342 round 11, finding 1).
            return False, [], (
                f"{seam_state}, but the second capture producer could not be "
                f"disabled ({active}): {_sentence(planned)} "
                f"{_duplication_consequence(
                    dry_run=True,
                    unverified=_pi_retirement_unverifiable(active))}")
        if active.is_symlink() and active.is_dir():
            # Model the post-mutation predicate here — and model it CORRECTLY:
            # the renamed name is `reflect-hook.ts.disabled`, which is
            # NON-SUFFIXED, so Pi resolves it through `resolveExtensionEntries`
            # (manifest, else index) and `main` is no longer read (#14342 round
            # 21, finding 3). Asking `_pi_loadability_is_guessed(retired)` about
            # a path that does not exist under `--dry-run` answered False and
            # produced a refusal for a shape the real run completes GREEN.
            _post_entries, _post_unreadable = _pi_manifest_entries(active)
            # `exists`, not `is_file` — Pi uses `fs.existsSync`, and a
            # DIRECTORY named `index.ts` is a producer it registers (#14342
            # round 22, finding 1).
            _post_loadable = bool(
                _post_unreadable
                or (_post_entries and any(os.path.exists(active / name)
                                          for name in _post_entries))
                or os.path.exists(active / "index.ts")
                or os.path.exists(active / "index.js"))
            if not _post_loadable:
                return True, [f"[dry-run] would retire {active} \u2192 {retired}"], None
            # ⛔ A GUESS IS NOT A MEASUREMENT, ON THIS BRANCH TOO (#14342 round
            # 22, finding 2). When the manifest cannot be READ, the real run
            # says "could not be VERIFIED — it MAY still register"; asserting
            # the mechanism AND the count here made the preview contradict both
            # the real run and real Pi (which registers nothing on that shape).
            if _post_unreadable:
                return False, [], (
                    f"{seam_state}, but the second capture producer could not "
                    f"be disabled ({active}): renaming the link to {retired} "
                    f"COULD NOT be verified — it may still register, so this "
                    f"box may run both producers. Nothing was written (a dry "
                    f"run); move {active} out of the extensions directory by "
                    f"hand and re-run.")
            return False, [], (
                f"{seam_state}, but the second capture producer could not be "
                f"disabled ({active}): renaming the link to {retired} leaves a "
                f"non-suffixed SYMLINK to a directory that Pi still resolves "
                f"through `resolveExtensionEntries` (its `package.json` "
                f"manifest, else its index file) — so both producers would "
                f"stay registered. Nothing was written (a dry run); move "
                f"{active} out of the extensions directory by hand and re-run.")
        if active.is_dir() and not active.is_symlink():
            return True, [f"[dry-run] would retire the entry point inside "
                          f"{active} (index.ts/index.js → *.disabled; the "
                          f"directory stays in place — a suffixed directory is "
                          f"still LOADED)"], None
        return True, [f"[dry-run] would retire {active} → {retired}"], None
    # ⛔ WHICH PATH THE RETIREMENT ACTUALLY PRODUCES DEPENDS ON THE SHAPE, so
    # read it BEFORE the mutation: a FILE is renamed to ``retired``, while a
    # DIRECTORY keeps its own name and has its entry point retired INSIDE it
    # (renaming the directory to ``reflect-hook.ts.disabled`` retires nothing —
    # a suffixed directory is still resolved through its index file).
    was_directory = active.is_dir() and not active.is_symlink()
    landed: list[Path] = []
    error = _retire_pi_entry(active, renamed=landed)
    if error:
        # ⛔ A RENAME THAT LANDED BEFORE THE FAILURE MUST REACH THE RECEIPT
        # (#14695 review round 2, finding 2). ``InstallResult`` requires it: a
        # user told only FAILED cannot find what moved.
        landed_actions = [
            f"retired {moved.name} inside {active} (files preserved) — "
            f"but the second capture producer could not be fully retired"
            for moved in landed]
        return bool(landed), landed_actions, (
            f"the capture seam is installed, but the second capture producer "
            f"could not be disabled ({active}): {_sentence(error)} "
            f"{_duplication_consequence(
                dry_run=False,
                unverified=_pi_retirement_unverifiable(active))}")
    # ⛔ ASSERT ON THE PATH THE LOADER CONSULTS, NOT ON THE PATH THE FILE SHAPE
    # HAPPENS TO PRODUCE. ``retired`` is NEVER CREATED for the directory shape
    # (the directory keeps its name), so asserting on it alone was INERT on
    # precisely the shape that needed checking — a fail-closed guard that could
    # not fire (#14342 review round 2, finding 3). ``active`` is
    # loadable-iff-broken for BOTH shapes: a file was renamed away, a directory
    # lost its entry point. ``retired`` is checked too WHEN THE RENAME CREATED
    # IT, because a retired name can still be a loaded shape (a link to a
    # directory resolves through `resolveExtensionEntries` like any other), and
    # reporting success over that is the duplication this guard exists to
    # remove.
    still = _assert_pi_entry_not_loadable(active)
    if still is None and os.path.lexists(retired):
        still = _assert_pi_entry_not_loadable(retired)
    if still:
        # #10241's doctrine, applied to a failure AFTER the mutation: the
        # rename DID land, so the receipt says what landed. A failure that
        # reports zero actions over a modified disk is the report that doctrine
        # exists to prevent (#14342 review, final round finding 3).
        # ⛔ ONE RESULT, ONE EPISTEMIC STATE (#14342 round 23, finding 1). The
        # clause is asked of the SAME paths the assertion above asked, so the
        # action and the error cannot contradict each other. A previous cut
        # hard-coded the measured clause and justified it as unreachable — that
        # was WRONG: a suffix-named SYMLINK to a directory is renamed to
        # `reflect-hook.ts.disabled`, which is a non-suffixed SYMLINK TO A
        # DIRECTORY (not a plain file), and with an unreadable `package.json`
        # the guess is exactly what the error reports.
        _guessed = _pi_loadability_is_guessed(retired)
        if not _guessed and was_directory:
            _guessed = _pi_loadability_is_guessed(active)
        _clause = (_GUESSED_LOADED if _guessed else _STILL_LOADED)
        landed = (f"retired the entry point inside {active} (index.ts/index.js "
                  f"→ *.disabled) — but {_clause}"
                  if was_directory else
                  f"retired {active} → {retired} — but {_clause}")
        return True, [landed], still
    if was_directory:
        detail = (f"retired the entry point inside {active} (index.ts/index.js "
                  f"→ *.disabled; the directory stays in place — a suffixed "
                  f"directory is still LOADED)")
    else:
        detail = f"retired {active} → {retired}"
    return True, [
        f"disabled the second capture producer: {detail} "
        "(files preserved; it wrote ~/.tortoise/session-events/)"], None


def _install_pi(
        home: Path, *, dry_run: bool,
        introduce_read_seam: bool = True) -> InstallResult:
    """Install the Pi capture extension, and optionally the per-turn read seam.

    ``introduce_read_seam=False`` makes this the REPAIR path: the read seam is
    refreshed when it is already on disk, but never introduced.  Installing the
    read seam is the W4 opt-in for #2119, so a caller whose job is to *fix* an
    install (``tortoise hooks upgrade``) must not be able to turn the capability
    on — see `_upgrade_artifact_seam` in ``tortoise/__main__.py``, which routes
    through this same installer and would otherwise reinstate a seam the user
    explicitly removed with ``tortoise install pi --uninstall``, without saying
    so.
    """
    harness = "pi"
    ext_dir = pi_home(home)
    dst = ext_dir / PI_EXTENSION_NAME
    legacy = ext_dir / LEGACY_PI_DIRNAME
    legacy_disabled = ext_dir / PI_DISABLED_DIRNAME

    # The shipped artifact comes from the SAME declaration the assertion
    # compares against (``ARTIFACT_CONTRACTS['pi'].source``), never a second
    # ``PACKAGE_DIR`` derivation: two derivations of "the shipped artifact"
    # would mean the installer writes artifact A while the assert demands
    # artifact B, and the failure is asymmetric (a moved contract source
    # makes the assert FAIL-OPEN via an unreadable digest, while a moved
    # ``PACKAGE_DIR`` makes every install fail naming two paths for one
    # logical artifact).  #4680's rule is one declaration, consumers derive.
    src = hook_install.ARTIFACT_CONTRACTS[harness].source
    if not src.is_file():
        return InstallResult(harness, error=(
            f"shipped capture extension not found at {src} — this install is "
            "incomplete (broken package?). Reinstall tortoise."))
    payload = src.read_bytes()

    guard_root, guard_label = _install_guard(harness, home)
    escape = _symlink_escape(guard_root, dst, label=guard_label)
    if escape:
        return InstallResult(harness, error=f"Refusing: {escape}")
    non_regular = _refuse_non_regular(dst)
    if non_regular:
        return InstallResult(harness, error=non_regular)
    # Ownership guard, mirroring the claude half and
    # ``hook_install.upgrade_install``: a differing, foreign extension at this
    # path is never silently replaced.  It is refused BEFORE the legacy
    # disable below, so a refusal leaves the whole home untouched.
    foreign = _foreign_install_refusal(dst, payload)
    if foreign:
        return InstallResult(harness, error=foreign)

    actions: list[str] = []
    changed = False
    # ⛔ TWO FLAGS, NOT ONE, AND NEITHER IS `changed` (#11584 review round 8).
    # `changed` unions THREE things — a legacy-extension disable, the capture
    # artifact write, and the read-seam write — so neither artifact's own
    # verdict can be recovered from it:
    #   * keying the capture flag off `changed` (round 7) captured the legacy
    #     disable, which mutates Pi's capture BEHAVIOUR without writing
    #     `tortoise-capture.ts` at all — so `install pi` over a byte-identical
    #     capture file printed "Pi capture extension installed." on the #3713
    #     legacy path, the same #3808 R13 over-claim one level down;
    #   * and `changed` is True before any artifact write on some paths, so a
    #     field built from it disagrees with the actions on the error returns.
    # These are set at the WRITE and read through `_written()` below, so every
    # return — success and error alike — reports the same, true set.
    capture_written = False
    read_seam_written = False

    def _written() -> tuple[str, ...]:
        """The artifacts THIS run WROTE, by install name."""
        return tuple(
            name for name, did_write in (
                (PI_EXTENSION_NAME, capture_written),
                (PI_VOLUNTEER_EXTENSION_NAME, read_seam_written),
            ) if did_write
        )

    # Same split as ``_install_claude`` (#3808 R25): the write-free probe runs
    # under ``--dry-run`` too, so the two halves agree on an impossible home.
    unwritable = _preflight_probe([ext_dir])
    if not unwritable and not dry_run:
        unwritable = _preflight_writable([ext_dir])
    if unwritable:
        return InstallResult(harness, error=f"Refusing: {unwritable}")

    # #3713: disable a pre-existing agent-infra extension first — Pi loads a
    # top-level tortoise-capture.ts AND tortoise-capture/index.ts as two
    # extensions, and both POST the same session_id. NON-DESTRUCTIVE: unlink a
    # symlink (the checkout it points at is untouched) or rename a real
    # directory aside to PI_DISABLED_DIRNAME. The dot prefix retires nothing
    # (Pi has no dot-prefix filter) — the entry point inside that directory is
    # what gets retired, after the replacement is verified. Never a recursive
    # delete.
    #
    # The whole mutation block is wrapped so a WRITE-TIME failure (ENOSPC,
    # EROFS, EDQUOT, an immutable target) reports the actions that DID land
    # (#10241 review): by the time the seam write can fail, this run may
    # already have renamed the user's legacy extension aside and backed up
    # their own seam, and Pi's capture behaviour has changed. Letting the
    # OSError escape to `install_capture`'s catch-all would return a fresh
    # result with `actions=()`, i.e. exactly the "told only FAILED while the
    # machine was modified" report the caller now prints actions to prevent.
    try:
        if legacy.is_symlink():
            # ⛔ DEFERRED TO AFTER THE VERIFICATION (#14342 review cycle 3).
            # Unlinking this symlink is the step that ACTUALLY stops the legacy
            # producer loading — unlike the directory rename, which stops
            # nothing because a dot-prefixed directory is still loaded. Doing
            # it here, before the seam write, left a box with ZERO capture
            # producers when that write failed (measured: ENOSPC on a fresh
            # home). The link is left in place until a verified replacement
            # exists; the deferred block below (in this function, after the
            # verified seam write) is what runs it.
            if dry_run:
                actions.append(
                    f"[dry-run] would unlink legacy extension {legacy}")
                changed = True
        elif legacy.is_dir():
            if legacy_disabled.exists() or legacy_disabled.is_symlink():
                return InstallResult(harness, changed=changed,
                                     actions=tuple(actions),
                                     changed_artifacts=_written(), error=(
                                         f"cannot disable the legacy extension "
                                         f"{legacy}: {legacy_disabled} already "
                                         "exists. Move one of them aside and "
                                         "re-run."))
            if dry_run:
                actions.append(
                    f"[dry-run] would rename {legacy} → {legacy_disabled}")
            else:
                legacy.rename(legacy_disabled)
                actions.append(
                    f"disabled legacy capture extension: renamed {legacy} "
                    f"→ {legacy_disabled} (files preserved)")
            changed = True

        if not _is_regular_unchanged(dst, payload):
            if dst.exists() and dst.is_file() and not dst.is_symlink():
                # A differing copy that passed the ownership guard is a stale
                # or locally edited Tortoise extension — preserve it before the
                # shipped bytes replace it (mirrors ``tortoise hooks upgrade``).
                backup = _backup_path(dst)
                if dry_run:
                    actions.append(f"[dry-run] would back up {dst} → {backup}")
                else:
                    _atomic_bytes(backup, dst.read_bytes(), 0o600)
                    actions.append(f"backed up {dst} → {backup}")
            if dry_run:
                actions.append(f"[dry-run] would install {dst}")
            else:
                _atomic_bytes(dst, payload, 0o644)
                actions.append(f"installed {dst}")
                # ⛔ INSIDE the non-dry-run arm, and that placement IS the
                # contract (#11584 review round 9). `changed` keeps its
                # would-change meaning under `--dry-run` (callers render the
                # action lines from it), but `changed_artifacts` answers "what
                # did this run WRITE", and a dry run writes nothing — so
                # setting it here reports two artifacts on a virgin HOME where
                # the extensions directory does not even exist. A legacy
                # disable above likewise sets `changed` but NOT this.
                capture_written = True
            changed = True
    except OSError as e:
        # A write-time failure on a VIRGIN home lands NOTHING — the seam
        # write is the first mutation such a run attempts — so the count
        # clause is emitted only when it is true. "…is NOT fully installed,
        # and the 0 action(s) above DID land" is a sentence about nothing, in
        # the one message whose whole job is to never claim more than it can
        # support (#10241 review).
        state = (f"the capture seam is NOT fully installed, and the "
                 f"{len(actions)} action(s) above DID land."
                 if actions else
                 "the capture seam is NOT installed — nothing was written.")
        return InstallResult(harness, changed=changed,
                             actions=tuple(actions),
                             changed_artifacts=_written(), error=(
                                 f"install failed at "
                                 f"{getattr(e, 'filename', None) or dst}: "
                                 f"{e.__class__.__name__}: {e} — {state} "
                                 "Re-run once the cause is fixed; "
                                 "`tortoise hooks status` reports what is on "
                                 "disk."))

    # #10241: success is CLAIMED here, so it is VERIFIED here — the installer
    # re-reads the file Pi will load, resolved through any symlink, and refuses
    # to report an install whose bytes are not the bytes it shipped. Runs on
    # the NO-OP path too, because "already current — nothing to do" is equally
    # a claim about the file on disk. A dry run wrote nothing, so it can assert
    # nothing; the action lines already say what WOULD happen.
    #
    # ``require_present=True``: the write above claimed this path, so ABSENCE
    # is this install's failure — not the "another check owns it" case the
    # read-side callers get.
    if not dry_run:
        divergence = assert_seam_target(harness, home=home,
                                       require_present=True)
        if divergence:
            return InstallResult(harness, changed=changed,
                                 actions=tuple(actions),
                                 changed_artifacts=_written(), error=divergence)

    # ⛔ #14342, AND ONLY NOW: THE RENAME ABOVE RETIRES NOTHING. Pi's
    # `discoverExtensionsInDir` applies NO dot-prefix filter — every
    # subdirectory is resolved through `resolveExtensionEntries`, so
    # `.tortoise-capture.disabled/index.ts` was a LOADED extension and the
    # #3713 guard left both producers registered, which is the duplication it
    # exists to remove. The ENTRY POINT is retired here, by the loader's own
    # rule, and asserted.
    #
    # ⛔ AND HERE — not in the rename block above — BECAUSE OF THE ORDERING
    # RULE (#14342 review): retiring the old producer before the replacement is
    # verified would leave a box with NO producer at all if the seam write
    # failed, which is strictly worse than the duplication. A bare rename is
    # safe to do early precisely BECAUSE the dot directory still loads; the
    # step that actually stops capture is this one, so it comes after the
    # proof. It also HEALS a box carrying a dot directory from an older install.
    # The legacy SYMLINK is retired here for the same reason (and the same
    # ordering rule): unlinking it is what stops it loading.
    if not dry_run and legacy.is_symlink():
        try:
            legacy.unlink()
        except OSError as e:
            return InstallResult(harness, changed=changed,
                                 actions=tuple(actions),
                                 changed_artifacts=_written(), error=(
                                     f"the capture seam is installed, but the "
                                     f"legacy extension symlink {legacy} could "
                                     f"not be removed: {e.__class__.__name__}: "
                                     f"{e}. Two producers are registered until "
                                     f"it is."))
        actions.append(f"disabled legacy capture extension: unlinked {legacy} "
                       f"(symlink target untouched)")
        changed = True

    if dry_run and legacy.is_dir() and not legacy.is_symlink():
        # The rename above is only PLANNED under `--dry-run`, so the disabled
        # name does not exist yet and reading it reported nothing to retire —
        # a dry run that omitted the very step the real run performs, which is
        # the one that actually stops the producer (#14342 review round 8,
        # finding 3). Read the SOURCE the real run would rename FROM.
        legacy_retirable = _pi_entry_is_loadable(legacy)
    else:
        legacy_retirable = _pi_entry_is_loadable(legacy_disabled) if (
            os.path.lexists(legacy_disabled)) else False
    if legacy_retirable:
        if legacy_disabled.is_symlink():
            # ⛔ A LINK TO A DIRECTORY IS NOT RETIRED BY RENAMING IT, and the
            # assertion used to read the path the rename started FROM — gone
            # after the rename, so "not loadable" — and the install reported
            # "retired the legacy extension's entry point" while Pi kept
            # loading the renamed link (`.disabled.disabled` is still resolved
            # through `resolveExtensionEntries`). Refuse BEFORE any mutation OF
            # THIS ENTRY: the link is never renamed, so every re-run reads the
            # same shape and refuses again instead of going green (#14342 round
            # 8 finding 1). The SEAM was already written above — that ordering
            # is the PR's safety property — so the receipt must say what
            # landed: a refusal claiming "nothing was touched" while its own
            # `actions` name an install is the report shape #10241 exists to
            # prevent (#14342 round 9, finding 2).
            # Refused, not converged: unlinking would destroy a link the
            # installer did not create, and the sibling arm above already
            # documents the one link it does unlink.
            # ⛔ THE LOADABILITY HALF OF THIS SENTENCE IS ALSO A GUESS SOMETIMES
            # (#14342 round 17, finding 1). The SYMLINK-to-a-directory half is
            # measured, but "Pi resolves a symlinked subdirectory through its
            # index file" presumes the target could be READ: a target whose
            # `package.json` is unreadable makes Pi's reader throw and fall
            # through to a missing index, registering nothing. One sentence for
            # both would name a cause the code never established.
            _guessed = _pi_loadability_is_guessed(legacy_disabled)
            return InstallResult(harness, changed=changed,
                                 actions=tuple(actions),
                                 changed_artifacts=_written(), error=(
                                     f"the legacy capture extension "
                                     f"{legacy_disabled} is a SYMLINK to a "
                                     f"directory, and "
                                     + ("its package.json cannot be read, so "
                                        "whether Pi still registers it COULD "
                                        "NOT be verified — it may still load, "
                                        "so every session could be captured "
                                        "twice"
                                        if _guessed else
                                        f"Pi resolves a symlinked "
                                        f"subdirectory through "
                                        f"`resolveExtensionEntries` (its "
                                        f"`package.json` manifest, else its "
                                        f"index file) under ANY suffixed name "
                                        f"— renaming it retires nothing, "
                                        f"{_both_producers_clause(dry_run=dry_run)}")
                                     + ". "
                                     # ⛔ "THIS BOX NOW RUNS BOTH PRODUCERS" is
                                     # the SAME claim one clause later: it presumes
                                     # the retired name registers, which is exactly
                                     # what the guessed branch above could not
                                     # establish. A refusal that says "could not be
                                     # verified" and then asserts the count has
                                     # re-broken its own sentence.
                                     + (f"The capture seam at {dst} WOULD be "
                                        f"installed, so this box may run both "
                                        f"producers; nothing was written."
                                        if _guessed and dry_run else
                                        (f"The capture seam at {dst} WOULD be "
                                         f"installed, so this box would run "
                                         f"BOTH producers; nothing was written."
                                         if dry_run else
                                         (f"The capture seam at {dst} WAS "
                                          f"installed, so this box may run "
                                          f"both producers."
                                          if _guessed and capture_written else
                                          (f"The capture seam at {dst} WAS "
                                           f"installed, so this box now runs "
                                           f"BOTH producers."
                                           if capture_written else
                                           f"The capture seam at {dst} was "
                                           f"ALREADY in place, so this box may "
                                           f"run both producers."
                                           if _guessed else
                                           f"The capture seam at {dst} was "
                                           f"ALREADY in place, so this box now "
                                           f"runs BOTH producers."))))
                                     + f" The link was not renamed and the "
                                       f"checkout it points at is untouched. "
                                       f"Move {legacy_disabled} out of the "
                                       f"extensions directory by hand and "
                                       f"re-run."))
        if dry_run:
            # Preview the REAL run's refusal, from the same predicate: a
            # plan that says "ok" for a shape the real run refuses is a
            # dry-run false PASS on the one shape the operator is previewing
            # BECAUSE it looks broken (#14342 round 9, finding 3).
            # ⛔ AGAINST THE PATH THE REAL RUN RETIRES FROM. Under `--dry-run`
            # the rename is only PLANNED, so `legacy_disabled` does not exist:
            # asking about it fell through every branch and answered "no
            # refusal" — a vacuous preview on exactly the shape round 8 asked
            # for (#14342 round 10, finding 1). The rename preserves the
            # directory's contents, so the SOURCE answers every refusal the
            # destination would.
            # Which path depends on whether the RENAME is planned: on the fresh
            # directory shape the real run renames the source aside and retires
            # inside the destination; on the upgrade shape there is no source
            # and the destination is already on disk.
            plan_path = (legacy if (legacy.is_dir() and not legacy.is_symlink()
                                    and not os.path.lexists(legacy_disabled))
                         else legacy_disabled)
            planned = _retire_pi_entry(plan_path, dry_run=True)
            if planned:
                # ⛔ THIS ARM IS A PREVIEW: nothing was written, and on the
                # fresh-directory shape the path just evaluated is `legacy` —
                # `legacy_disabled` does not exist yet, so naming it would tell
                # the operator to move a directory that is not there. Mode-blind
                # wording was round 10's finding 4, one arm over
                # (#14342 round 11, finding 2).
                return InstallResult(harness, changed=changed,
                                     actions=tuple(actions),
                                     changed_artifacts=_written(), error=(
                                         f"the legacy capture extension at "
                                         f"{plan_path} could not be retired "
                                         f"({_sentence(planned)}). "
                                         f"{_duplication_consequence(
                                             dry_run=True,
                                             unverified=_pi_retirement_unverifiable(
                                                 plan_path),
                                             subject="the legacy capture "
                                                     "extension")} A real run "
                                         f"would refuse the same way. Nothing was "
                                         f"written (a dry run). Move "
                                         f"{plan_path} out of the extensions "
                                         f"directory by hand and re-run."))
            actions.append(
                f"[dry-run] would retire the entry point inside "
                f"{legacy_disabled} (Pi still loads it)")
            changed = True
        else:
            legacy_renamed: list[Path] = []
            legacy_error = _retire_pi_entry(legacy_disabled,
                                            renamed=legacy_renamed)
            retired_landed = legacy_error is None
            if retired_landed:
                legacy_error = _assert_pi_entry_not_loadable(legacy_disabled)
            if legacy_error:
                # #10241: a rename that LANDED is reported even when the
                # assertion then fails — the disk changed, so a receipt with
                # no action lines would hide it (#14342 review, final round
                # finding 3).
                # ⛔ AND A RENAME THAT LANDED BEFORE AN OSError IS THE SAME
                # FACT (#14695 review round 2, finding 2): `retired_landed` is
                # False there, but `legacy_renamed` is not empty.
                if retired_landed:
                    actions.append(
                        f"retired the legacy extension's entry point inside "
                        f"{legacy_disabled} (files preserved) — but Pi STILL "
                        f"loads it")
                    changed = True
                else:
                    for moved in legacy_renamed:
                        actions.append(
                            f"retired {moved.name} inside {legacy_disabled} "
                            f"(files preserved) — but the legacy extension "
                            f"could not be fully retired")
                        changed = True
                # ⛔ AN UNVERIFIABLE REFUSAL MUST NOT REPORT A MEASUREMENT
                # (#14342 round 16, finding 1). `legacy_error` here is one of
                # two DIFFERENT things: `_retire_pi_entry`'s message (which can
                # be "I could not read this") or `_assert_pi_entry_not_loadable`'s
                # (which measured that the entry STILL loads). Only the first
                # leaves the registration unknown, and only when the rename did
                # not land — a landed rename followed by a failed assertion is a
                # measurement of exactly one thing: it still loads.
                _unverified = (not retired_landed
                               and _pi_retirement_unverifiable(legacy_disabled))
                return InstallResult(harness, changed=changed,
                                     actions=tuple(actions),
                                     changed_artifacts=_written(), error=(
                                         f"the legacy capture extension at "
                                         f"{legacy_disabled} could not be "
                                         f"retired ({_sentence(legacy_error)}). "
                                         f"{_duplication_consequence(
                                             dry_run=False,
                                             unverified=_unverified,
                                             subject="the legacy capture "
                                                     "extension")} Move "
                                         f"{legacy_disabled} out of the "
                                         f"extensions directory by hand and "
                                         f"re-run."))
            actions.append(
                f"retired the legacy extension's entry point inside "
                f"{legacy_disabled} (a dot-prefixed directory is still LOADED "
                f"by Pi; files preserved)")
            changed = True

    # #3512 / the one-producer invariant: agent-infra installs a SECOND capture
    # producer (``reflect-hook.ts``) that writes every quit session to
    # ``~/.tortoise/session-events/`` as well. Left alongside this seam, one
    # session is stored twice and filed twice; the whole point of the install
    # is ONE capture path.
    #
    # ⛔ ORDERING IS THE SAFETY PROPERTY, not a style choice: this runs AFTER
    # ``assert_seam_target`` verified the replacement is on disk. Disabling the
    # other producer first would open a window with NO producer at all — capture
    # silently stops, which is the failure this guard must never introduce.
    second_changed, second_actions, second_error = _disable_pi_second_producer(
        ext_dir, dry_run=dry_run, seam_written=capture_written)
    changed = changed or second_changed
    actions.extend(second_actions)
    if second_error:
        # A capture seam that installed while BOTH producers stay registered is
        # not a success: it is the duplication this guard exists to remove,
        # reported green. Fail closed and say what landed (#10241's doctrine).
        return InstallResult(harness, changed=changed, actions=tuple(actions),
                             changed_artifacts=_written(), error=second_error)

    # (#2119) The seam's SECOND artifact — the per-turn READ extension. Written
    # after the capture half is verified, so a refused/failed capture install
    # never leaves a read seam behind (the read half alone injects context and
    # files nothing: a user would see memory appearing and never learn that
    # capture is broken). Its guards and its post-write byte check live in
    # `_install_pi_volunteer_artifact`, deliberately the same ones.
    # ``introduce_read_seam=False`` (the repair path) still REFRESHES a seam
    # that is already installed — a stale copy is drift and repairing drift is
    # exactly what this caller exists for — but it never creates one.  Absence
    # is not reported as drift by `detect_artifact_install`, so skipping here
    # leaves ``hooks status`` consistent with what ``hooks upgrade`` will do: a
    # capture-only install stays capture-only until the user opts in.
    # ⛔ ``lexists``, NOT ``is_file``: the gate asks "is there anything at this
    # path?", because the shapes where ``is_file()`` is False are exactly the
    # broken ones the repair exists to diagnose. With ``is_file()`` a broken
    # symlink, a directory or a FIFO left the gate closed, so the artifact
    # installer never ran, ``result.actions`` was empty and this function
    # printed "already current — nothing to do" and exited 0 — while
    # `detect_artifact_install` still reported a blocking `not-a-regular-file`
    # for that same path. A silent false SUCCESS over a blocking finding, and a
    # regression from the pre-gate behaviour (a valid-but-broken symlink was
    # repaired; a directory produced the documented loud refusal). Present in
    # any shape => let `_install_pi_volunteer_artifact` apply its guards, which
    # is where those shapes are classified.
    read_seam_present = os.path.lexists(ext_dir / PI_VOLUNTEER_EXTENSION_NAME)
    if introduce_read_seam or read_seam_present:
        v_changed, v_actions, v_error = _install_pi_volunteer_artifact(
            ext_dir, home, dry_run=dry_run)
        changed = changed or v_changed
        # Same rule as `capture_written`: a dry run writes nothing, so the
        # read seam half must not be reported as written (#11584 review round 9).
        read_seam_written = v_changed and not dry_run
        actions.extend(v_actions)
        if v_error:
            return InstallResult(harness, changed=changed,
                                 actions=tuple(actions),
                                 changed_artifacts=_written(), error=v_error)

    return InstallResult(harness, changed=changed, actions=tuple(actions),
                         changed_artifacts=_written())


def openclaw_home(home: Path) -> Path:
    """Resolve OpenClaw's plugin directory: ``~/.openclaw/extensions/tortoise``.

    OpenClaw has NO ``HarnessLayout`` (its seam is an in-process plugin, not a
    scripted hook), so the directory is part of the artifact contract in
    ``hook_install`` — ``ARTIFACT_CONTRACTS["openclaw"].root_relpath`` — which
    this delegates to, so the contract, the installer, ``session verify`` and
    ``doctor`` all read ONE declaration of where the seam lives (#4680).

    The returned path IS the plugin directory (OpenClaw's shared
    ``extensions`` parent holds every plugin, so the seam's own root is the
    one carrying our entry file); the OpenClaw state directory — where
    ``openclaw.json`` lives — is its parent's parent.

    ``OPENCLAW_STATE_DIR`` relocates the whole state tree, so the contract's
    ``root_env`` resolves through it — an install that ignored the override
    would write where OpenClaw never looks and report success (#2120).
    """
    root = hook_install.artifact_root("openclaw", Path(home))
    if root is None:  # pragma: no cover - "openclaw" is a registered contract
        raise RuntimeError(
            "'openclaw' is missing from hook_install.ARTIFACT_CONTRACTS")
    return root


def _merge_openclaw_plugin(data: dict) -> list[str]:
    """Merge ``plugins.entries.tortoise.enabled = true`` into ``openclaw.json``.

    Merge, never overwrite: every unrelated key, every other plugin entry and
    any existing config block survive untouched, and a second call is a no-op.
    Returns the extra actions the merge performed (the ``plugins.allow``
    repair), so the caller reports them instead of silently widening access.

    Two security-relevant branches, both keyed on OpenClaw's own rules
    (``docs/plugins/manage-plugins.md``):

    * A ``plugins.deny`` entry for ``tortoise`` is AUTHORITATIVE — the product
      refuses to load the plugin however we write ``enabled``.  Writing the
      entry anyway would install a plugin that can never run and report
      success, so this RAISES: the caller refuses and says what to remove.
    * An existing RESTRICTIVE ``plugins.allow`` list is widened with
      ``tortoise``, mirroring what the Gateway itself does when a plugin is
      enabled through the CLI.  A missing ``tortoise`` there is the other
      silent-inert path — discovered, configured, and never loaded.

    Raises :class:`ValueError` for a shape that cannot be merged safely.
    """
    actions: list[str] = []
    plugins = data.get("plugins")
    if plugins is None:
        plugins = {}
        data["plugins"] = plugins
    if not isinstance(plugins, dict):
        raise ValueError('"plugins" is not a JSON object')
    deny = plugins.get("deny")
    if isinstance(deny, list) and OPENCLAW_PLUGIN_DIRNAME in deny:
        raise ValueError(
            f'a plugins.deny entry for "{OPENCLAW_PLUGIN_DIRNAME}" is '
            "authoritative — remove it from plugins.deny first, then re-run")
    entries = plugins.get("entries")
    if entries is None:
        entries = {}
        plugins["entries"] = entries
    if not isinstance(entries, dict):
        raise ValueError('"plugins.entries" is not a JSON object')
    entry = entries.get(OPENCLAW_PLUGIN_DIRNAME)
    if entry is None:
        entry = {}
        entries[OPENCLAW_PLUGIN_DIRNAME] = entry
    if not isinstance(entry, dict):
        raise ValueError(
            f'"plugins.entries.{OPENCLAW_PLUGIN_DIRNAME}" is not a JSON object')
    entry["enabled"] = True
    allow = plugins.get("allow")
    if isinstance(allow, list) and allow and OPENCLAW_PLUGIN_DIRNAME not in allow:
        allow.append(OPENCLAW_PLUGIN_DIRNAME)
        actions.append(
            f"added {OPENCLAW_PLUGIN_DIRNAME!r} to the restrictive "
            "plugins.allow list (without it the plugin is discovered and "
            "never loaded)")
    return actions


def _openclaw_plugin_payloads(src_dir: Path) -> dict[str, bytes]:
    """Every shipped plugin file, minus the seam's own test suite.

    DERIVED from the package directory rather than re-listed here: a file
    added to the plugin but forgotten in a hard-coded tuple would be silently
    missing from every install, which is the drift class the Pi seam's
    ``LEGACY_PI_DIRNAME`` comment records.  ``tests/test_openclaw_seam.py``
    pins the shipped set so an unintended new file is noticed.
    """
    payloads: dict[str, bytes] = {}
    for path in sorted(src_dir.iterdir()):
        if not path.is_file() or path.name == OPENCLAW_TEST_NAME:
            continue
        payloads[path.name] = path.read_bytes()
    return payloads


def _install_openclaw(home: Path, *, dry_run: bool,
                      enable_capture: bool = True) -> InstallResult:
    """Install/upgrade the OpenClaw plugin seam (#2120).

    Two halves, both inside ONE already-guarded call site:

    * the plugin DIRECTORY, copied to ``~/.openclaw/extensions/tortoise/`` —
      OpenClaw's documented global discovery path, which needs no managed
      install record and therefore no ``openclaw`` CLI on the machine; and
    * the ``plugins.entries.tortoise.enabled`` enablement in
      ``~/.openclaw/openclaw.json`` — discovered is not loaded.
    """
    harness = "openclaw"
    plugin_dir = openclaw_home(home)
    # ``~/.openclaw/extensions/tortoise`` ⇒ state dir is its parent's parent.
    state = plugin_dir.parents[1]
    settings_path = state / OPENCLAW_CONFIG_NAME
    src_dir = PACKAGE_DIR / "openclaw-plugin"
    if not src_dir.is_dir():
        return InstallResult(harness, error=(
            f"shipped capture plugin not found at {src_dir} — this install is "
            "incomplete (broken package?). Reinstall tortoise."))
    payloads = _openclaw_plugin_payloads(src_dir)
    if OPENCLAW_ENTRY_NAME not in payloads:
        return InstallResult(harness, error=(
            f"shipped capture plugin at {src_dir} has no "
            f"{OPENCLAW_ENTRY_NAME} — this install is incomplete (broken "
            "package?). Reinstall tortoise."))

    entry_dst = plugin_dir / OPENCLAW_ENTRY_NAME
    guard_root, guard_label = _install_guard(harness, home)
    for target in (entry_dst, settings_path):
        escape = _symlink_escape(guard_root, target, label=guard_label)
        if escape:
            return InstallResult(harness, error=f"Refusing: {escape}")
    non_regular = _refuse_non_regular(entry_dst)
    if non_regular:
        return InstallResult(harness, error=non_regular)
    # Ownership guard on the CONTRACT file, mirroring `_install_pi`: a
    # differing, foreign entry at this path is never silently replaced.
    foreign = _foreign_install_refusal(entry_dst, payloads[OPENCLAW_ENTRY_NAME])
    if foreign:
        return InstallResult(harness, error=foreign)
    if plugin_dir.exists() and not plugin_dir.is_dir():
        return InstallResult(harness, error=(
            f"Refusing: {plugin_dir} exists but is not a directory — move it "
            "aside and re-run"))

    data, refusal = _load_settings(settings_path)
    if refusal:
        return InstallResult(harness, error=f"Refusing: {refusal}")
    if data is None:  # unreachable (a refusal is set whenever data is None)
        return InstallResult(harness, error=(
            f"Refusing: {settings_path} could not be read — refusing to touch "
            "it. Merge manually."))
    before = json.dumps(data, sort_keys=True)
    try:
        merge_actions = _merge_openclaw_plugin(data)
    except ValueError as e:
        return InstallResult(harness, error=(
            f"Refusing: {settings_path} has {e}. Merge manually."))

    unwritable = _preflight_probe([plugin_dir, settings_path.parent])
    if not unwritable and not dry_run:
        unwritable = _preflight_writable([plugin_dir, settings_path.parent])
    if unwritable:
        return InstallResult(harness, error=f"Refusing: {unwritable}")

    actions: list[str] = []
    changed = False
    for name, payload in payloads.items():
        dst = plugin_dir / name
        if _is_regular_unchanged(dst, payload):
            continue
        if dst.exists() and dst.is_file() and not dst.is_symlink():
            # A differing copy that passed the guard is a stale or locally
            # edited Tortoise file — preserve it before the shipped bytes
            # replace it (mirrors `_install_pi`).
            backup = _backup_path(dst)
            if dry_run:
                actions.append(f"[dry-run] would back up {dst} → {backup}")
            else:
                _atomic_bytes(backup, dst.read_bytes(), 0o600)
                actions.append(f"backed up {dst} → {backup}")
        if dry_run:
            actions.append(f"[dry-run] would install {dst}")
        else:
            _atomic_bytes(dst, payload, 0o644)
            actions.append(f"installed {dst}")
        changed = True

    if before != json.dumps(data, sort_keys=True):
        if dry_run:
            actions.append(f"[dry-run] would enable the tortoise plugin in "
                           f"{settings_path}")
        else:
            _atomic_bytes(settings_path,
                          (json.dumps(data, indent=2) + "\n").encode("utf-8"),
                          0o644 if not settings_path.exists()
                          else settings_path.stat().st_mode & 0o777)
            actions.append(f"enabled the tortoise plugin in {settings_path}")
        changed = True
    actions.extend(merge_actions)
    if enable_capture:
        from tortoise import inject_settings as _ins
        sp = Path(home) / ".tortoise" / "settings.json"
        if not _ins.get_capture_enabled("openclaw", settings_path=sp):
            if dry_run:
                actions.append(f"[dry-run] would re-enable OpenClaw capture in {sp}")
            else:
                _ins.set_capture_enabled("openclaw", True, settings_path=sp)
                actions.append(f"re-enabled OpenClaw capture in {sp}")
            changed = True

    return InstallResult(harness, changed=changed, actions=tuple(actions))


def hermes_home(home: Path) -> Path:
    """Hermes' state directory: ``$HERMES_HOME``, else ``<home>/.hermes``.

    DELEGATED to ``tortoise/hermes_config.py``, which owns this rule for the
    read-hook installer, the ``.env`` and the plugin root alike (#15545). The
    capture installer must not carry a second spelling of it — an install that
    resolved a different directory than the config write would put the plugin
    where Hermes never looks and report success (the #2120 lesson, applied to
    Hermes).
    """
    return hermes_config.hermes_home(home)


def hermes_plugin_dir(home: Path) -> Path:
    """``<hermes home>/plugins/tortoise-volunteer`` — the seam's install root.

    Resolved through ``hook_install``'s artifact contract (the same one the
    version detector and ``hooks status`` read), and pinned equal to
    ``hermes_config.plugin_root`` — the declaration the read-hook installer
    writes to. Two spellings of "where the plugin lives" is the drift class
    #4680 exists to remove, so the equality is a test, not a comment.
    """
    root = hook_install.artifact_root("hermes", Path(home))
    if root is None:  # pragma: no cover - "hermes" is a registered contract
        raise RuntimeError(
            "'hermes' is missing from hook_install.ARTIFACT_CONTRACTS")
    return root


def _hermes_plugin_payloads(src_dir: Path) -> dict[str, bytes]:
    """Every shipped plugin file: ``plugin.yaml`` + ``__init__.py``.

    DERIVED from the package directory (the OpenClaw rule) so a file added to
    the plugin is not silently missing from every install, with the one
    exclusion that is not source: ``__pycache__`` byte-code written by a
    previous import of the shipped copy.
    """
    payloads: dict[str, bytes] = {}
    for path in sorted(src_dir.iterdir()):
        if not path.is_file() or path.suffix == ".pyc":
            continue
        payloads[path.name] = path.read_bytes()
    return payloads


def _install_hermes(home: Path, *, dry_run: bool,
                    enable_capture: bool = True) -> InstallResult:
    """Install/upgrade the Hermes plugin seam (#15545 stage 2).

    A PLUGIN-KIND layout, the same abstraction ``_install_pi`` and
    ``_install_openclaw`` use: a directory of shipped artifacts rather than a
    script plus a registration file, so there is no ``HarnessLayout`` and the
    install root comes from the artifact contract (the no-fake-layout ruling on
    ``hook_install.get_layout_optional``).

    Two halves, both owned elsewhere:

    * the plugin DIRECTORY, copied to ``<hermes home>/plugins/
      tortoise-volunteer/`` — Hermes' global discovery path, which loads with
      no further opt-in; and
    * the ``mcp_servers.tortoise`` entry, DELEGATED to
      ``hermes_config.install_mcp_entry`` — the module stage 1 built for it.
      Re-implementing the merge here would be the second implementation of
      "is this entry ours?" that ``hermes_config``'s docstring forbids.

    Capture only needs the plugin; the MCP entry is written with it so
    ``tortoise record on --harness hermes`` leaves a working install rather
    than a half one (tools without capture, or capture without tools).
    """
    harness = "hermes"
    plugin_dir = hermes_plugin_dir(home)
    src_dir = PACKAGE_DIR / "hermes-plugin"
    if not src_dir.is_dir():
        return InstallResult(harness, error=(
            f"shipped capture plugin not found at {src_dir} — this install is "
            "incomplete (broken package?). Reinstall tortoise."))
    payloads = _hermes_plugin_payloads(src_dir)
    if HERMES_ENTRY_NAME not in payloads:
        return InstallResult(harness, error=(
            f"shipped capture plugin at {src_dir} has no {HERMES_ENTRY_NAME} — "
            "this install is incomplete (broken package?). Reinstall tortoise."))

    entry_dst = plugin_dir / HERMES_ENTRY_NAME
    guard_root, guard_label = _install_guard(harness, home)
    for target in (plugin_dir, entry_dst):
        escape = _symlink_escape(guard_root, target, label=guard_label)
        if escape:
            return InstallResult(harness, error=f"Refusing: {escape}")
    non_regular = _refuse_non_regular(entry_dst)
    if non_regular:
        return InstallResult(harness, error=non_regular)
    foreign = _foreign_install_refusal(entry_dst, payloads[HERMES_ENTRY_NAME])
    if foreign:
        return InstallResult(harness, error=foreign)
    if plugin_dir.exists() and not plugin_dir.is_dir():
        return InstallResult(harness, error=(
            f"Refusing: {plugin_dir} exists but is not a directory — move it "
            "aside and re-run"))
    # A directory at OUR path with no entry module is not provably ours — the
    # same ownership rule `tortoise install hermes` applies (the marker lives in
    # `__init__.py`), so a stray `tortoise-volunteer/` is never adopted by
    # dropping files into it.
    if plugin_dir.is_dir() and not entry_dst.exists():
        return InstallResult(harness, error=(
            f"Refusing: {plugin_dir} already exists and carries no "
            f"{HERMES_ENTRY_NAME} — it is not provably the Tortoise plugin. "
            "Move it aside and re-run"))

    unwritable = _preflight_probe([plugin_dir])
    if not unwritable and not dry_run:
        unwritable = _preflight_writable([plugin_dir])
    if unwritable:
        return InstallResult(harness, error=f"Refusing: {unwritable}")

    actions: list[str] = []
    changed = False
    for name in sorted(payloads):
        dst = plugin_dir / name
        payload = payloads[name]
        if _is_regular_unchanged(dst, payload):
            continue
        if dst.exists() and dst.is_file() and not dst.is_symlink():
            # A differing copy that passed the guard is a stale or locally
            # edited Tortoise file — preserve it before the shipped bytes
            # replace it (mirrors `_install_pi`/`_install_openclaw`).
            #
            # ⛔ THE BACKUP GOES OUTSIDE THE DISCOVERED DIRECTORY. Hermes loads
            # `plugins/<dir>/`, and the plugin's OWNERSHIP test is "this directory
            # holds `__init__.py`" — so a `<name>.bak` written inside it leaves a
            # directory that is neither ours (no entry module) nor empty, after
            # `record off` deletes only the two shipped names. Measured on the
            # 0.1.0 → 0.2.0 bump every existing install gets: `record on` (backs
            # up) → `record off` (leaves the residue) → `record on` REFUSED "not
            # provably the Tortoise plugin", and neither `install hermes` nor
            # `--uninstall` would clear it. Siblings live next to the directory,
            # where nothing discovers them.
            backup = hermes_backup_path(plugin_dir, name)
            if dry_run:
                actions.append(f"[dry-run] would back up {dst} → {backup}")
            else:
                _atomic_bytes(backup, dst.read_bytes(), 0o600)
                actions.append(f"backed up {dst} → {backup}")
        if dry_run:
            actions.append(f"[dry-run] would install {dst}")
        else:
            _atomic_bytes(dst, payload, 0o644)
            actions.append(f"installed {dst}")
        changed = True

    # The tool surface, through the module that owns the merge. A refusal here
    # is reported as the install's error rather than swallowed: the plugin
    # without the entry is a seam that files sessions but gives the agent no
    # tools, and the user must know which half is missing.
    entry = hermes_config.install_mcp_entry(home=home, dry_run=dry_run)
    actions.extend(entry.actions)
    changed = changed or entry.changed
    if not entry.ok:
        # ⛔ NAME THE HALF THAT LANDED — AND NAME IT IN THE MOOD THE RUN IS IN.
        # "Refusing: <reason>" alone described a verb that refused everything,
        # when the plugin files above were already written: a HALF-installed seam
        # whose `record on` reported one word about an unrelated-sounding refusal.
        # The sentence is keyed on `dry_run` because a dry run writes NOTHING and
        # reporting "IS installed" there is the same defect inverted — a message
        # that names a state must BE that state.
        if dry_run:
            halves = ("the capture half WOULD be installed, but the Tortoise "
                      "TOOLS would not be: "
                      f"mcp_servers.{hermes_config.MCP_SERVER_NAME} would not be "
                      "written")
        else:
            halves = ("the capture half IS installed, but the Tortoise TOOLS "
                      "are not: "
                      f"mcp_servers.{hermes_config.MCP_SERVER_NAME} was not "
                      "written")
        # ⛔ NO COMMAND AS THE REMEDY. The common trigger of this arm is a foreign
        # `mcp_servers.tortoise` entry, which `install hermes --uninstall` REFUSES
        # as well (`_entry_is_ours`) — naming it sent the user to a command that
        # cannot clear the blocker and re-fails identically. The refusal in
        # `entry.refusal` already names what this particular one needs.
        # ⛔ AND IT IS COMPOSED, NOT CONCATENATED: six refusal arms in
        # `hermes_config` (the write failures AND the `_read` failure) carried no
        # sentence terminator, so `f"{refusal} The seam …"` produced `…
        # half-written Hermes install The seam is NOT fully installed` — two
        # sentences fused at the exact seam this message exists to explain.
        # Normalised here rather than in six literals, so a NEW arm cannot
        # reintroduce it.
        refusal = entry.refusal.rstrip()
        if not refusal.endswith((".", "!", "?")):
            refusal += "."
        # ⛔ AND NO SECOND INSTRUCTION: each `install_mcp_entry` refusal carries
        # this run's own next step ("Rename or remove it, then re-run", "fix the
        # file and re-run"), so appending one made the message stutter — "… then
        # re-run. The seam is NOT fully installed; … then re-run."
        return InstallResult(
            harness, changed=changed, actions=tuple(actions),
            error=(f"{halves} — {refusal} The seam is NOT fully installed."))

    if enable_capture:
        from tortoise import inject_settings as _ins
        sp = Path(home) / ".tortoise" / "settings.json"
        if not _ins.get_capture_enabled("hermes", settings_path=sp):
            if dry_run:
                actions.append(f"[dry-run] would re-enable Hermes capture in {sp}")
            else:
                _ins.set_capture_enabled("hermes", True, settings_path=sp)
                actions.append(f"re-enabled Hermes capture in {sp}")
            changed = True

    return InstallResult(harness, changed=changed, actions=tuple(actions))


def _remove_hermes(home: Path, *, dry_run: bool) -> InstallResult:
    """Stop capture for Hermes by removing OUR plugin directory files.

    The ``mcp_servers.tortoise`` entry is NOT removed: stopping capture is not
    disconnecting Tortoise, and the copied sentence the product shows promises
    exactly that. Disconnecting is ``tortoise install hermes --uninstall``,
    which owns the entry.
    """
    harness = "hermes"
    plugin_dir = hermes_plugin_dir(home)
    guard_root, guard_label = _install_guard(harness, home)
    actions: list[str] = []
    changed = False
    shipped = _hermes_plugin_payloads(PACKAGE_DIR / "hermes-plugin")
    try:
        escape = _symlink_escape(guard_root, plugin_dir, label=guard_label)
        if escape:
            return InstallResult(harness, error=f"Refusing: {escape}")
        removed: list[str] = []
        # The directory is ours when its ENTRY MODULE is (that is the ownership
        # test every verb uses), and that proof carries to the sibling manifest —
        # see `owner_proof` in :func:`_remove_artifact`.
        entry_dst = plugin_dir / HERMES_ENTRY_NAME
        dir_is_ours = entry_dst.is_file() and (
            (shipped.get(HERMES_ENTRY_NAME) is not None
             and entry_dst.read_bytes() == shipped[HERMES_ENTRY_NAME])
            or hook_install._looks_like_our_script(entry_dst))
        for name in (HERMES_MANIFEST_NAME, HERMES_ENTRY_NAME):
            dst = plugin_dir / name
            did = _remove_artifact(
                dst, shipped.get(name), dry_run=dry_run, actions=actions,
                backup_to=hermes_backup_path(plugin_dir, name),
                owner_proof=dir_is_ours and name == HERMES_MANIFEST_NAME)
            changed = did or changed
            if did and not dry_run:
                removed.append(name)
        # ⛔ OUR OWN BACKUP RESIDUE IS NOT "FILES WE DID NOT WRITE". An earlier
        # version of this installer backed differing copies up INSIDE the plugin
        # directory, and the sentence below then claimed the leftover `.bak`s were
        # foreign while refusing to clear them — a directory no verb could restore
        # (the ownership test wants `__init__.py`, and the `.bak` of it is the only
        # file carrying the marker). Unlink exactly the shapes `_backup_path` can
        # produce for our two shipped names, then let the `rmdir` decide.
        entry_residue_proven = False
        if plugin_dir.is_dir():
            for name in (HERMES_MANIFEST_NAME, HERMES_ENTRY_NAME):
                for residue in sorted(plugin_dir.glob(f"{name}.bak*")):
                    if not (residue.is_file() and not residue.is_symlink()):
                        continue
                    # ⛔ PROVE ITEM BY ITEM, NEVER FROM A BLOCK-LEVEL FLAG. The
                    # directory may be FOREIGN (both artifacts just refused as
                    # "not a Tortoise artifact"), and in that state the sweep used
                    # to delete a user's own `<name>.bak` with no backup while
                    # printing a provenance claim the same run had just denied —
                    # and the deletion bought nothing, because the artifacts were
                    # left and the `rmdir` could not succeed. A `.bak` is ours only
                    # if its BYTES say so.
                    if not _hermes_residue_is_ours(residue, shipped.get(name)):
                        actions.append(
                            f"left {residue} in place — its contents are not "
                            "provably a copy of ours")
                        continue
                    if name == HERMES_ENTRY_NAME:
                        # Second ownership proof for the cache below: a `.bak` of
                        # the ENTRY module that is provably OURS means the only
                        # `__init__.py` ever beside it was the ours one.
                        entry_residue_proven = True
                    if dry_run:
                        actions.append(
                            f"[dry-run] would remove {residue} (backup "
                            "residue from an older installer)")
                        continue
                    try:
                        residue.unlink()
                        actions.append(
                            f"removed {residue} (backup residue from an "
                            "older installer)")
                    except OSError:
                        pass
        # ⛔ `__pycache__` IS OURS TOO, AND IT IS THE ONE HERMES ITSELF CREATES.
        # The plugin is IMPORTED by the harness, so the interpreter writes
        # `__pycache__/__init__.cpython-*.pyc` into the discovered directory —
        # ours by this file's own account ("byte-code written by a previous import
        # of the shipped copy"), and the sibling verb deletes it unconditionally
        # (`tortoise install hermes --uninstall`). Leaving it meant the SAME
        # three-verb dead end as the in-directory `.bak`: `record on` refuses a
        # directory with no `__init__.py`, `install hermes` refuses to adopt it,
        # and `--uninstall` refuses to delete it — while still stripping the MCP
        # entry. Measured: one import of the shipped plugin reproduces it.
        cache = plugin_dir / "__pycache__"
        # ⛔ ONE PREDICATE FOR BOTH ARMS. `shutil.rmtree` REFUSES a symlink and
        # `ignore_errors=True` swallows the refusal, so the dry run promised a
        # removal the real arm cannot perform — the third time this file's
        # prediction/behaviour rule was broken by a guard that only one arm had.
        if cache.is_symlink():
            # ⛔ UNLINK THE LINK, NEVER FOLLOW IT — the rule `_remove_artifact`
            # already applies to the two artifacts. Leaving it produced an honest
            # sentence and the same un-clearable directory: `record on` refuses a
            # directory with no `__init__.py`, `install hermes` refuses to adopt
            # it, and `--uninstall` refuses to delete it. ⛔ But a link is unlinked
            # only while the directory is still ours: inside a FOREIGN directory it
            # is somebody else's link, and deleting it is the same unrecoverable
            # write the sweep above was just fixed for.
            if plugin_dir.is_dir() and dir_is_ours:
                if dry_run:
                    actions.append(
                        f"[dry-run] would unlink {cache} (the file it points at "
                        "is untouched)")
                else:
                    try:
                        cache.unlink()
                        actions.append(
                            f"unlinked {cache} (the file it pointed at is "
                            "untouched)")
                    except OSError:
                        actions.append(
                            f"could not unlink {cache} — {plugin_dir} will stay "
                            "in place")
        elif (plugin_dir.is_dir() and cache.is_dir()
              and _hermes_cache_is_ours(
                  cache,
                  # ⛔ ONLY IN THE STRANDED STATE. `entry_residue_proven` says the
                  # `.bak` is OUR entry module; it says nothing about a LIVE
                  # `__init__.py` beside it. A user who forked the plugin and kept
                  # our bytes as `.bak` gets both artifacts refused as foreign by
                  # the lines above — and the cache then went, under a sentence
                  # ("byte-code written by a previous import of the shipped copy")
                  # that the same run had just contradicted. Credit the residue
                  # proof only when there is no live entry module to contradict it.
                  ours_proven=dir_is_ours
                  or (entry_residue_proven and not entry_dst.exists()))):
            if dry_run:
                actions.append(
                    f"[dry-run] would remove {cache} (byte-code written by a "
                    "previous import of the shipped copy)")
            else:
                shutil.rmtree(cache, ignore_errors=True)
                if cache.exists():
                    actions.append(
                        f"could not remove {cache} — {plugin_dir} will stay in "
                        "place")
                else:
                    actions.append(
                        f"removed {cache} (byte-code written by a previous "
                        "import of the shipped copy)")
        if plugin_dir.is_dir() and not dry_run:
            try:
                plugin_dir.rmdir()
                actions.append(f"removed the empty plugin directory {plugin_dir}")
                changed = True
            except OSError:
                actions.append(
                    f"left {plugin_dir} in place — it still holds files this "
                    "verb did not write")
    except MemoryError:
        raise
    except Exception as e:
        return _remove_failed(harness, e, actions=tuple(actions))
    return InstallResult(harness, changed=changed, actions=tuple(actions),
                         changed_artifacts=tuple(removed))


def _install_failed(harness: str, e: Exception) -> InstallResult:
    """The populated failure result for ANY failure inside the install.

    The install runs behind ONE catch-all (see :func:`install_capture`), so
    this is not keyed to a write-time ``OSError``: a ``RecursionError`` from
    ``json.loads`` on a deeply nested ``settings.json`` (#3999), a
    ``RuntimeError`` from a symlink loop, a ``TypeError`` from a wrong-shape
    document, a ``UnicodeDecodeError`` from a non-UTF-8 one, or anything
    unenumerated a future read/parse/pre-flight/write path adds are all routed
    here.  Keying the boundary to one class is exactly the defect that let
    those members escape (a finite ``except (A, B, ...)`` tuple is refutable by
    the next unenumerated member).

    ``where`` is the failing filename when the exception carries one (every
    ``OSError`` does) and the install target otherwise.  ``NOT fully
    installed`` is load-bearing: the capture hook is fail-open, so a
    half-install files no sessions and says nothing — this string is the ONLY
    signal that the seam is incomplete.
    """
    where = getattr(e, "filename", None) or "the install target"
    return InstallResult(harness, error=(
        f"install failed at {where}: {e.__class__.__name__}: {e} — the capture "
        "seam is NOT fully installed. Re-run once the cause is fixed; "
        "`tortoise hooks status` reports what is on disk."))


def _remove_failed(harness: str, e: Exception,
                   actions: tuple[str, ...] = ()) -> InstallResult:
    """The populated failure result for ANY failure inside a REMOVAL.

    The sibling of :func:`_install_failed`, and separate for a reason that is
    not cosmetic (#14907 stage 5 review, P2): reusing the install wording made
    `tortoise record off` report "the capture seam is NOT fully installed" about
    a run whose direction is the opposite — a half-REMOVED seam is not a
    half-installed one, and the two need opposite next steps.

    ``where`` is the failing filename when the exception carries one (every
    ``OSError`` does), else the target. ``NOT fully removed`` is load-bearing in
    the same way the install string is: a removal that stops half-way leaves a
    recorder the user believes is gone, and this string is the only signal.
    """
    where = getattr(e, "filename", None) or "the removal target"
    return InstallResult(harness, actions=actions, error=(
        f"stop failed at {where}: {e.__class__.__name__}: {e} — the recorder is "
        "NOT fully removed; whatever this run already deleted is listed above. "
        "Re-run once the cause is fixed; `tortoise hooks status` reports what "
        "is on disk."))


def install_capture(
    harness: str,
    *,
    root: str | os.PathLike[str] = ".",
    home: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
    introduce_read_seam: bool = True,
    enable_capture: bool = True,
    scope: str | None = None,
) -> InstallResult:
    """Install (or upgrade) the capture seam for ``harness``.

    ``enable_capture=False`` (used by ``hooks upgrade``) refreshes artifacts
    without re-enabling ``capture.harnesses.<h>`` if the user ran
    ``tortoise record off`` (#15816).
    """
    if harness not in CAPTURE_SEAM:
        known = ", ".join(sorted(CAPTURE_SEAM))
        return InstallResult(harness, error=(
            f"no capture seam for harness {harness!r} (known: {known})"))
    refusal = _scope_refusal(harness, scope)
    if refusal is not None:
        return InstallResult(harness, error=refusal)
    refusal = _workspace_dir_refusal(harness, scope, root, home)
    if refusal is not None:
        return InstallResult(harness, error=refusal)
    # ⛔ THE ROOT EXPANSION IS A RAISE SITE, so it sits inside a boundary like
    # every other resolution here: `Path(root).expanduser()` raises on a
    # LITERAL `$HOME` (`'~'`, `'~/x'`) and on a `~user` it cannot resolve
    # (`~nosuchuser/repo`), and uncaught it turned `record on --scope workspace
    # --dir …` into a traceback instead of an InstallResult (#16098/#16102
    # review). ⚠️ A RELATIVE `$HOME` does NOT raise — it expands to a
    # cwd-relative path and passes silently, which is its own defect (#16110).
    try:
        ag_target_root = (
            antigravity_workspace_root(Path(root))
            if harness == "antigravity" and scope == "workspace"
            else None
        )
    except MemoryError:
        raise
    except Exception as e:
        return _install_failed(harness, e)
    if harness == "claude":
        try:
            result = _install_claude(
                Path(root), dry_run=dry_run,
                introduce_read_seam=introduce_read_seam,
                enable_capture=enable_capture,
                home=Path(home) if home is not None else None)
        except MemoryError:
            raise
        except Exception as e:
            return _install_failed(harness, e)
    elif harness in ("codex", "cursor", "antigravity"):
        try:
            result = _install_home_scoped(
                harness,
                Path(home) if home is not None else Path.home(),
                dry_run=dry_run,
                introduce_read_seam=introduce_read_seam,
                enable_capture=enable_capture,
                target_root=ag_target_root,
                record_src_dir=True,
                record_src_dir_home=Path(home) if home is not None else None)
        except MemoryError:
            raise
        except Exception as e:
            return _install_failed(harness, e)
    elif harness == "openclaw":
        try:
            result = _install_openclaw(
                Path(home) if home is not None else Path.home(),
                dry_run=dry_run,
                enable_capture=enable_capture)
        except MemoryError:
            raise
        except Exception as e:
            return _install_failed(harness, e)
    elif harness == "hermes":
        try:
            result = _install_hermes(
                Path(home) if home is not None else Path.home(),
                dry_run=dry_run,
                enable_capture=enable_capture)
        except MemoryError:
            raise
        except Exception as e:
            return _install_failed(harness, e)
    else:
        try:
            # ⛔ UNCONDITIONAL, because on an un-creditable `PI_CODING_AGENT_DIR`
            # EVERY reachable target is the default agent dir (#14904 review rounds 2
            # and 3). Round 2 scoped this to `home is None` — reading a supplied
            # `home` as "the caller knows where pi looks". It does not: the caller's
            # `--dir` must end in `.pi/agent/extensions` to get past the CLI's own
            # guard, and `hooks upgrade` on the NO-`--dir` path passes
            # `artifact_home(root)`, which for these shapes IS `Path.home()`. So the
            # scoped version skipped the guard on the env-derived default target and
            # `hooks upgrade` printed `✅ pi capture seam upgraded` over a directory
            # pi never loads — the false PASS this PR exists to close, one command
            # over, with the MCP half refusing on the same box.
            #
            # A `--dir` therefore does not repair this either, and the message says
            # so rather than leaving the reader to wonder why their explicit target
            # was refused.
            _refuse_if_pi_agent_dir_is_unresolvable()
            result = _install_pi(
                Path(home) if home is not None else Path.home(),
                dry_run=dry_run,
                introduce_read_seam=introduce_read_seam)
        except MemoryError:
            raise  # resource exhaustion is not a refusal; the handler allocates
        except Exception as e:
            return _install_failed(harness, e)

    # Record where this install came FROM, so the INSTALLED hook can resolve
    # its module dir instead of falling through to its own silent no-op — from
    # `~/.codex/hooks/`, `$(dirname "$0")/../..` is `$HOME`, not a checkout
    # (#4314). Best-effort and only after a successful real write: a dry run or
    # a refusal leaves no record to be misread.  The ONE need-based rule
    # (``record_hook_src_dir_for_install``) writes it only when the installed
    # hook cannot resolve `../..` on its own — the SAME condition the hook
    # reads it under — so it fixes the Codex/Cursor HOME installs and a Claude
    # project install, while a repo-scoped `--dir` whose `../..` IS a checkout
    # writes nothing (#4110, #4314).
    if result.ok and not dry_run and harness not in ("codex", "cursor", "antigravity"):
        resolved_home = Path(home) if home is not None else Path.home()
        # A harness with no shell-hook layout (`pi` — a TypeScript extension,
        # not a `session-end.sh`) has no hooks_dir for the `../..` fallback to
        # be derived from, so the pre-ruling `get_layout` call raised and the
        # whole install crashed (the no-fake-layout ruling; recorded on
        # #4680).  Only a layout-bearing harness has a non-trivial
        # `default_root`; for the others the record is skipped by
        # `record_hook_src_dir_for_install` itself.
        _layout = hook_install.get_layout_optional(harness)
        if _layout is None or harness == "claude":
            effective_root = Path(root)
        elif ag_target_root is not None:
            effective_root = ag_target_root
        else:
            effective_root = hook_install.default_root(_layout, resolved_home)
        # Best-effort and unable to fail the install: a record-write raise
        # (``OSError``, ``UnicodeDecodeError``, …) must never turn a landed
        # install into a traceback (#3999, #4314).
        hook_install.record_hook_src_dir_for_install(
            harness, root=effective_root,
            home=Path(home) if home is not None else None)
    return result


# ── `tortoise record on|off --harness <h>` — the per-machine recorder (#14907)
#
# WHY THIS EXISTS.  #14907's Settings → Memory sources turns the per-harness
# rows from STATUSES into ACTIONS: each row states one plain state word and
# offers the one real action, as a sentence the user hands to their agent.  The
# "stop" action has to name a function the CLI actually has, or the product
# ships instructions that fail — the exact defect class #14907 removes.  Until
# this, `install --uninstall` removed only the per-turn READ hook and printed
# manual `rm` instructions for the capture seam, so there was no way to stop
# recording on one machine.
#
# WHAT "THE SWITCH" IS.  Turning recording off for ONE harness is a LOCAL act
# (the Organization switch is the server-side stop, and it is a different
# thing): the recorder is not installed on that machine, or the per-machine
# consent opt-in (`TORTOISE_CAPTURE`) is not exported.  There is no other local
# store, so this module does not invent one — `remove_capture` is the
# merge-inverse of `install_capture`, and the presence of the artifacts IS the
# per-machine switch.  Idempotent in both directions: stopping an
# already-stopped machine writes nothing and reports the no-op.

#: The harnesses `tortoise record` can start and stop on THIS machine.
#:
#: A seam belongs here iff its capture artifacts can be removed by us.  The
#: four below are the seams with a recorder (``CAPTURE_SEAM``) minus
#: ``openclaw``, whose stop path is OpenClaw's own plugin manager
#: (``openclaw plugins uninstall tortoise``) rather than a file set we wrote —
#: the same reason `install --uninstall` already prints a manual instruction for
#: it instead of editing the plugin.  ``codexDesktop`` is not a harness: it is a
#: wizard LEAF that installs the ``codex`` recorder, so it stops with
#: ``--harness codex`` and the CLI does not grow a second name for one seam.
RECORD_SEAMS: frozenset[str] = frozenset({"claude", "codex", "cursor", "pi",
                                         "hermes", "openclaw", "antigravity"})

#: Seams whose capture is gated on the per-machine consent opt-in IN ADDITION
#: to the recorder being installed (`tortoise/capture_consent.py`).  ``pi`` and
#: ``openclaw`` are NOT here: installing that extension IS the opt-in (nothing
#: further gates it), which is why `record on` prints the opt-in line for these
#: three and stays silent for the others.
#:
#: The three are checked against the shipped artifacts, not asserted: the
#: claude hooks read ``TORTOISE_CAPTURE`` in bash, and the codex/cursor hooks
#: shell out to `tortoise sessions import`, whose consent gate is
#: ``capture_consent.capture_consent_enabled`` in ``_cmd_sessions_import``
#: (which records the durable notice through ``record_capture_declined``). ⛔ NOT
#: `session capture`, whose primitive gate is ``capture_declined_reason``: the
#: codex hook says in capitals that switching to it would be a no-op
#: (``tortoise/codex-hooks/session-end.sh`` — measured, `session capture` parses
#: 0 turns of a codex transcript, `sessions import` reaches the server), so the
#: first reader to verify that spelling would find the reason evaporate and
#: delete a correct entry. Pinned by ``tests/test_record_verb.py`` (the opt-in
#: line appears for exactly these).
CONSENT_GATED_SEAMS: frozenset[str] = frozenset({"claude", "codex", "cursor",
                                                "antigravity"})


def _remove_capture_registration(data: dict, *, script_name: str, event: str,
                                 root: Path, hooks_dir: str,
                                 flat: bool, container: str = "hooks") -> bool:
    """Remove ONLY our handler(s) for ``script_name`` from ``event``.

    The merge-inverse of :func:`_merge_capture_hooks` (and, for Claude, of
    :func:`merge_capture_hooks`), sharing the ONE entry-shape reader
    (``hook_install._entry_command_dicts``) with it: whatever the installer
    classified as ours is exactly what stops being ours here, so a foreign
    hook in the same event, or a foreign sibling inside the SAME matcher
    group, survives untouched.  Returns whether anything was removed.

    Two shapes, because the two file formats differ:

    * nested (Claude/Codex) — drop our child command dict from the entry's
      ``hooks`` array; drop the ENTRY only when nothing else was left in it
      (deleting a foreign hook's wrapper would delete the foreign hook);
    * flat (Cursor) — the entry IS the command dict, so our entry is dropped.

    An event whose list we emptied is dropped from ``hooks`` rather than left
    as ``[]``: an empty event list is a shape we never wrote.

    ``container`` is the document's top-level key for the event map
    (``HarnessLayout.hook_container``): ``"hooks"`` everywhere except
    Antigravity's hook-name-keyed ``hooks.json``, where ours lives under the
    hook's NAME. ⛔ When our event list empties and nothing else is left under
    that container, the CONTAINER goes too: a document holding only
    ``{"tortoise": {}}`` is a hook definition with no events, which Antigravity
    has no reason to accept.
    """
    hooks = data.get(container)
    if hooks is None:
        return False           # no hooks block at all: nothing of ours to remove
    if not isinstance(hooks, dict):
        # ⛔ REFUSE, DO NOT SKIP (#14907 stage 5 review round 6, P2). The
        # installer refuses this shape loudly (`_merge_capture_hooks` raises
        # `'"hooks" is not a JSON object'`); returning False here made
        # `_remove_layout_seam` see no settings diff, delete the SCRIPTS anyway,
        # and leave a registration pointing at a deleted file — the exact state
        # the "registrations first, artifacts second" order exists to prevent.
        raise ValueError(f'"{container}" is not a JSON object')
    entries = hooks.get(event)
    if entries is None:
        return False           # this event has no registrations of ours
    if not isinstance(entries, list):
        raise ValueError(f'"{event}" entries are not a list')
    kept: list = []
    removed = False
    for entry in entries:
        ours = hook_install._entry_command_dicts(
            entry, script_name, hooks_dir, root, flat=flat)
        if not ours:
            kept.append(entry)
            continue
        if flat:
            removed = True
            continue
        children = entry.get("hooks")
        remaining = ([child for child in children
                      if not any(child is mine for mine in ours)]
                     if isinstance(children, list) else None)
        if remaining:
            kept.append({**entry, "hooks": remaining})
        # `remaining` empty or unreadable but `ours` non-empty cannot happen
        # for the nested shape (`ours` comes from `children`); the entry is
        # dropped either way, which is the fail-closed direction for a
        # removal: no registration of ours survives.
        removed = True
    if not removed:
        return False
    if kept:
        hooks[event] = kept
    else:
        hooks.pop(event, None)
    if container != "hooks":
        # ⛔ `enabled: true` IS OURS TO TAKE BACK, AND `false` IS NOT. The
        # installer only writes the key when every handler in the container was
        # ours (see `_merge_capture_hooks`), and `true` is the field's documented
        # DEFAULT — so deleting it restores exactly the pre-install meaning while
        # ensuring the key cannot outlive the handlers that justified it (a user
        # may have added their own handlers after we wrote it). A `false` was
        # never written by us (the install declines to re-arm a container holding
        # a foreign handler) and is left untouched.
        if hooks.get("enabled") is True:
            hooks.pop("enabled", None)
        if not hooks:
            # An empty definition is not a document we ever wrote: drop the name.
            data.pop(container, None)
    return True


def _remove_artifact(dst: Path, shipped: bytes | None, *,
                     dry_run: bool, actions: list[str],
                     backup_to: Path | None = None,
                     owner_proof: bool = False) -> bool:
    """Delete ONE installed artifact, and only when it is ours.

    Returns whether a removal actually changed something.  The guards mirror
    the installer's, in the direction that matters for a DELETE:

    * a SYMLINK is unlinked — the link, never its target (the checkout a dev
      install points at is not ours to delete, #3713's rule);
    * a regular file is deleted when its bytes match the shipped artifact or
      it otherwise looks like ours (``hook_install._looks_like_our_script``),
      which covers the stale generation that most needs removing;
    * a differing file that does NOT look like ours is LEFT IN PLACE with a
      note, never deleted — a foreign artifact at our path is somebody else's
      work, and silently deleting it is worse than leaving a recorder we did
      not write;
    * a directory / FIFO / socket at the path is left in place with a note
      (never a recursive delete).
    """
    if not dst.exists() and not dst.is_symlink():
        return False
    if dst.is_symlink():
        if dry_run:
            actions.append(f"[dry-run] would unlink {dst} (the file it points "
                           "at is untouched)")
        else:
            dst.unlink()
            actions.append(f"unlinked {dst} (the file it pointed at is "
                           "untouched)")
        return True
    if not dst.is_file():
        actions.append(f"left {dst} in place — it is not a regular file, so "
                       "it is not a recorder this verb wrote")
        return False
    # ⛔ THE SNIFF IS UNCONDITIONAL, and it must be: `shipped is None` means only
    # that the SHIPPED copy could not be read from disk (a broken package, or a
    # test with no checkout), never that the installed file is ours. Gating the
    # guard on `shipped is not None` made the whole ownership check disappear in
    # that case and DELETED a wholly foreign file — measured on
    # `_remove_artifact(p, None, ...)` against a script that says "not tortoise
    # at all" — which is the opposite of this function's contract and of what
    # the served onboarding skill promises the agent. Sound ownership is
    # therefore: bytes match the shipped artifact, OR the file looks like ours.
    unchanged = shipped is not None and dst.read_bytes() == shipped
    # ⛔ `owner_proof`: THE CALLER HAS ALREADY PROVEN THE CONTAINER IS OURS.
    # `_looks_like_our_script` reads CODE signatures (“from tortoise”,
    # “TORTOISE_API_KEY” …), which a YAML MANIFEST CANNOT CARRY — so a stale
    # `plugin.yaml` from an older release failed the sniff, was left in place, and
    # stranded the directory in the same three-verb dead end as the `.bak` and
    # `__pycache__` residue. For a directory-shaped seam the directory's own entry
    # module is the ownership proof AND the install side already treats the
    # manifest that way (it is the one file `_foreign_install_refusal` is not
    # applied to). A genuinely foreign directory proves nothing, so its manifest
    # is still left alone.
    if not unchanged and not owner_proof and not hook_install._looks_like_our_script(dst):
        actions.append(f"left {dst} in place — it does not look like a "
                       "Tortoise artifact, so it was not deleted")
        return False
    if dry_run:
        actions.append(f"[dry-run] would delete {dst}")
        return True
    if not unchanged:
        # ⛔ A LOCALLY EDITED TORTOISE ARTIFACT IS BACKED UP, NOT VAPORISED
        # (#14907 stage 5 review round 5, P2). `_install_script` treats a
        # differing file that passed the ownership guard as USER WORK and
        # preserves it as `<name>.bak`; a delete that skipped that would be the
        # only verb in the module that destroys such a file irrecoverably —
        # exactly the asymmetry a user cannot see until it matters.
        # ⛔ `backup_to` LETS A DIRECTORY-SHAPED SEAM PRESERVE OUTSIDE ITS OWN
        # DISCOVERED DIRECTORY. Hermes' removal sweeps `<name>.bak*` residue out of
        # `plugins/<dir>/` (our own, from an older installer) — so a backup written
        # THERE by this very call was swept in the same run: `record off` printed
        # "backed up …" and then "removed … (backup residue)", destroying the
        # user's local edit while claiming to preserve it. The one-file seams keep
        # the in-directory default.
        backup = backup_to if backup_to is not None else _backup_path(dst)
        _atomic_bytes(backup, dst.read_bytes(), 0o600)
        actions.append(f"backed up {dst} → {backup}")
    dst.unlink()
    actions.append(f"deleted {dst}")
    return True


def _hermes_residue_is_ours(path: Path, shipped: bytes | None) -> bool:
    """Whether a leftover ``<name>.bak`` is provably a copy of OUR artifact.

    ⛔ PROVENANCE FROM BYTES, NOT FROM THE DIRECTORY'S STATE. The sweep that clears
    old in-directory backups runs over a directory that may be FOREIGN (both
    artifacts having just been refused as "not a Tortoise artifact"); a
    block-level "the directory is ours" flag is the wrong gate in both directions
    — it deletes a user's own backup in the foreign case, and it refuses to clear
    the residue that STRANDS the directory in the case this cleanup exists for (a
    directory holding only `__init__.py.bak`, where no entry module is left to
    prove anything). Reads land either as the shipped bytes or as something that
    looks like our code; a YAML manifest is matched by its own name marker, since
    the code-signature sniff cannot see one.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if shipped is not None and data == shipped:
        return True
    # A YAML manifest carries no code signature, so it is matched by its own name
    # marker. Names are `plugin.yaml.bak`, `.bak.1`, … — match the PREFIX, not
    # `Path.stem` (which is `plugin.yaml.bak` for the second one).
    if path.name.startswith(HERMES_MANIFEST_NAME + ".bak"):
        return b"tortoise-volunteer" in data
    try:
        return hook_install._looks_like_our_script(path)
    except OSError:
        return False


def _hermes_cache_is_ours(cache: Path, *, ours_proven: bool) -> bool:
    """Whether a ``__pycache__`` is byte-code compiled from OUR entry module.

    ⛔ A FILENAME IS NOT A PROVENANCE. `__init__.cpython-*.pyc` is exactly what ANY
    Python plugin at `plugins/tortoise-volunteer` produces from its own
    `__init__.py` — so a name-only test recursed into a FOREIGN directory (whose
    two artifacts the same run had just refused as "not a Tortoise artifact") and
    deleted the user's plugin, irrecoverably when the byte-code was the only copy
    left, under a sentence claiming it was ours. The `.bak` arm beside this one was
    given a bytes test for the same reason, one round earlier.

    ⛔ AND THE BYTES CANNOT PROVE IT EITHER: a `.pyc` embeds its source PATH, so
    bytecode compiled from a FOREIGN `__init__.py` at `plugins/tortoise-volunteer/`
    contains "tortoise-volunteer" whatever it imports — measured. So the proof is
    about the directory's OTHER contents, not the cache:

    * the directory is ours RIGHT NOW (our entry module is there), or
    * we have just cleared a `<ENTRY>.bak` that is provably OUR entry module —
      then the only `__init__.py` that ever lived beside it was the ours one whose
      bytes we had, and `__init__.*.pyc` is its byte-code.

    A foreign directory proves neither, so its cache is left alone — including a
    directory whose ONLY remaining content is a foreign `__pycache__`, which is the
    one shape where deleting it would destroy the user's only copy.
    """
    if not ours_proven:
        return False
    try:
        entries = sorted(cache.iterdir())
    except OSError:
        return False
    prefix = HERMES_ENTRY_NAME.rsplit(".", 1)[0] + "."
    for entry in entries:
        name = entry.name
        if entry.is_symlink() or not entry.is_file():
            return False
        if not (name.startswith(prefix) and name.endswith(".pyc")):
            return False
    # ⛔ `ours_proven` is the LAST word. The shape check above only rejects a cache
    # that plainly is not one; `__init__.*.pyc` on its own proves nothing, because
    # that is what ANY plugin at this path compiles to.
    return True


def _remove_layout_seam(harness: str, root: Path, *,
                        dry_run: bool,
                        home: Path | None = None,
                        include_inject: bool = False) -> InstallResult:
    """Stop capture for a layout-backed seam (claude / codex / cursor / antigravity).

    #15816 bidirectional decoupling: by default (``include_inject=False``),
    removes ONLY ``capability == "capture"`` scripts and registrations.
    ``capability == "inject"`` (``volunteer-turn.sh``) and ``capability == "both"``
    scripts (Claude, Cursor, Antigravity ``session-start.sh``) stay installed so
    automatic memory injection continues working; for ``capability == "both"``
    scripts, sets ``capture.harnesses.<harness> = false`` in
    ``~/.tortoise/settings.json``. Full uninstall passes ``include_inject=True``
    to remove all layout scripts and registrations cleanly.
    """
    layout = hook_install.get_layout(harness)
    hooks_dir = layout.hooks_root(root)
    settings_path = layout.settings_path(root)
    assert settings_path is not None

    if include_inject:
        capture_specs = list(layout.scripts)
        both_specs = []
    else:
        capture_specs = [s for s in layout.scripts if s.capability == "capture"]
        both_specs = [s for s in layout.scripts if s.capability == "both"]

    primary_root: Path | None = None
    tx_state_dir: Path | None = None
    if layout.companion is not None:
        try:
            primary_root = hook_install._companion_root(layout, root, home)
        except ValueError as e:
            return InstallResult(harness, error=f"Refusing: {e}")
        if primary_root is not None:
            overlap = hook_install._companion_overlap_refusal(
                layout, root, primary_root, home=home,
            )
            if overlap:
                return InstallResult(harness, error=f"Refusing: {overlap}")
        if home is not None:
            state_dir, state_err = hook_install._resolve_companion_ledger_dir(home)
            # Keep zero-write no-op removal when nothing is installed at all
            # (no Tortoise settings registrations, scripts, ledger/lockfile, or
            # companion registration).
            present = (
                state_err is not None
                or any(
                    os.path.lexists(hooks_dir / name)
                    for spec in layout.scripts
                    for name in ([spec.name] + ([spec.windows_name]
                                              if spec.windows_name else []))
                )
            )
            if not present and state_dir is not None:
                present = any(
                    os.path.lexists(state_dir / rel_name)
                    for rel_name in (
                        hook_install.COMPANION_ROOTS_RELPATH.name,
                        hook_install.COMPANION_ROOTS_LOCK_RELPATH.name,
                    )
                )
            if not present:
                roots_to_check: list[Path] = []
                if primary_root is not None:
                    roots_to_check.append(primary_root)
                try:
                    default_home: Path | None = Path(home).expanduser()
                except RuntimeError:
                    default_home = None
                if default_home is not None:
                    roots_to_check.append(
                        default_home / layout.companion.root_home_default)
                for r_chk in roots_to_check:
                    reg_p = layout.companion.registration_path(r_chk)
                    if os.path.lexists(reg_p):
                        present = True
                        break
                    d_state, _d_detail = hook_install._companion_dir_discoverability(
                        reg_p, file_present=False, follow_dir_symlink=True,
                    )
                    if d_state != "ok":
                        present = True
                        break
            if not present and os.path.lexists(settings_path):
                escape = _symlink_escape(root, settings_path, label=f"{harness} config dir")
                if escape:
                    return InstallResult(harness, error=f"Refusing: {escape}")
                probe_data, probe_refusal = _load_settings(settings_path)
                if probe_refusal:
                    return InstallResult(harness, error=f"Refusing: {probe_refusal}")
                if probe_data is None:
                    return InstallResult(harness, error=(
                        f"Refusing: {settings_path} could not be read — refusing to touch "
                        "it. Remove the registrations manually."))
                for spec in capture_specs:
                    try:
                        if _remove_capture_registration(
                            probe_data, script_name=spec.name, event=spec.event, root=root,
                            hooks_dir=layout.hooks_dir, flat=layout.flat_entry,
                            container=layout.hook_container,
                        ):
                            present = True
                            break
                    except ValueError as e:
                        return InstallResult(harness, error=(
                            f"Refusing: {settings_path} has {e} — refusing to touch it, "
                            "so no registration is left pointing at a deleted script. "
                            "Merge manually."))
            if not present:
                return InstallResult(harness, changed=False, actions=())
            tx_state_dir, lock_err = hook_install._preflight_companion_tx_lock(home)
            if lock_err is not None:
                return InstallResult(harness, error=f"Refusing: {lock_err}")

    if not dry_run:
        pre_rm = _remove_layout_seam(
            harness, root, dry_run=True, home=home,
            include_inject=include_inject,
        )
        if pre_rm.error:
            return pre_rm

    def _collect_remove_target_locks() -> tuple[
        dict[tuple[int, int, int, tuple[str, ...]] | tuple[int, str], Path],
        str | None,
    ]:
        found: dict[tuple[int, int, int, tuple[str, ...]] | tuple[int, str], Path] = {}
        if layout.companion is None:
            return found, None
        cands: list[Path] = []
        if primary_root is not None:
            cands.append(primary_root)
        if home is not None:
            try:
                dh: Path | None = Path(home).expanduser()
            except RuntimeError:
                dh = None
            if dh is not None and dh.is_absolute():
                with contextlib.suppress(OSError, RuntimeError):
                    dh = dh.resolve(strict=True)
                if ".." not in dh.parts:
                    cands.append(dh / layout.companion.root_home_default)
            rec_roots, _rec_err = hook_install._read_recorded_companion_roots(home)
            if _rec_err is None:
                cands.extend(rec_roots)
        for cand_r in cands:
            # A candidate root that cannot hold a registration needs no target
            # lock: lock only roots where a companion file, wrong-case variant,
            # or existing target lockfile is present, so an unrelated ~/.grok
            # file or a read-only empty recorded root cannot block removal.
            cand_comp = layout.companion.registration_path(cand_r)
            cand_state, _cand_detail = hook_install._companion_path_state(
                cand_r, cand_comp,
            )
            if cand_state == "non_dir_ancestor":
                continue
            has_reg = os.path.lexists(cand_comp)
            has_lock = os.path.lexists(
                cand_r / hook_install.COMPANION_TARGET_LOCK_NAME
            )
            if not has_reg and not has_lock:
                disc_state, _disc_detail = hook_install._companion_dir_discoverability(
                    cand_comp, file_present=False,
                )
                if disc_state != "wrong_case":
                    continue
                has_reg = True
            tlock, terr = hook_install._resolve_companion_target_lock_path(
                cand_r, create=False,
            )
            if terr is not None:
                if not has_reg and not has_lock:
                    continue
                return {}, terr
            if tlock is not None:
                found[hook_install._canonical_lock_key(tlock)] = tlock
        return found, None

    lock_stack = contextlib.ExitStack()
    if layout.companion is not None:
        # Read-only validation: a dry run must refuse on the same bad target
        # lock (symlink/hardlink/FIFO/dir) the live run refuses on.
        target_locks, tlock_err = _collect_remove_target_locks()
        if tlock_err is not None:
            return InstallResult(harness, error=f"Refusing: {tlock_err}")
    if not dry_run and layout.companion is not None:
        acquired_target_keys: set[
            tuple[int, int, int, tuple[str, ...]] | tuple[int, str]
        ] = set()
        locks_converged = False
        for _attempt in range(3):
            lock_specs: list[tuple[Path, bool]] = []
            if tx_state_dir is not None:
                lock_specs.append(
                    (tx_state_dir / hook_install.COMPANION_ROOTS_LOCK_RELPATH.name, True)
                )
            for tpath in target_locks.values():
                lock_specs.append((tpath, False))
            if not lock_specs:
                locks_converged = True
                break
            try:
                lock_stack.enter_context(hook_install._companion_tx_locks(lock_specs))
            except OSError as e:
                lock_stack.close()
                return InstallResult(harness, error=(
                    f"Refusing: cannot lock companion root "
                    f"({e.__class__.__name__}: {e})"))
            acquired_target_keys = set(target_locks)
            refreshed_locks, rerr = _collect_remove_target_locks()
            if rerr is not None:
                lock_stack.close()
                return InstallResult(harness, error=f"Refusing: {rerr}")
            missing_keys = set(refreshed_locks) - acquired_target_keys
            if not missing_keys:
                locks_converged = True
                break
            lock_stack.close()
            lock_stack = contextlib.ExitStack()
            target_locks.update(refreshed_locks)
        if not locks_converged:
            lock_stack.close()
            return InstallResult(
                harness,
                error=(
                    "Refusing: companion hook roots changed repeatedly while acquiring "
                    "transaction locks — retry removal once concurrent operations finish"
                ),
            )
    try:
        for target in (*[hooks_dir / name
                         for spec in capture_specs
                         for name in ([spec.name] + ([spec.windows_name]
                                                     if spec.windows_name else []))],
                       settings_path):
            escape = _symlink_escape(root, target, label=f"{harness} config dir")
            if escape:
                return InstallResult(harness, error=f"Refusing: {escape}")

        data, refusal = _load_settings(settings_path)
        if refusal:
            return InstallResult(harness, error=f"Refusing: {refusal}")
        if data is None:
            return InstallResult(harness, error=(
                f"Refusing: {settings_path} could not be read — refusing to touch "
                "it. Remove the registrations manually."))

        before = json.dumps(data, sort_keys=True)
        removed_events: list[str] = []
        for spec in capture_specs:
            try:
                if _remove_capture_registration(
                        data, script_name=spec.name, event=spec.event, root=root,
                        hooks_dir=layout.hooks_dir, flat=layout.flat_entry,
                        container=layout.hook_container):
                    removed_events.append(spec.event)
            except ValueError as e:
                return InstallResult(harness, error=(
                    f"Refusing: {settings_path} has {e} — refusing to touch it, "
                    "so no registration is left pointing at a deleted script. "
                    "Merge manually."))

        # A companion registration can sit at more than one root: the resolved one
        # ($GROK_HOME when set, else <home>/.grok), the default <home>/.grok when
        # $GROK_HOME changed after an install, and any previously recorded custom
        # $GROK_HOME roots. Removing the scripts while any file still registers
        # them leaves Grok Build pointing at a deleted script.
        companion_plans: list[tuple[Path, Path, dict, str, list[str]]] = []
        if layout.companion is not None:
            candidate_roots: list[Path] = []
            if primary_root is not None:
                candidate_roots.append(primary_root)
            if home is not None:
                try:
                    default_home: Path | None = Path(home).expanduser()
                except RuntimeError:
                    default_home = None
                if default_home is not None and default_home.is_absolute():
                    with contextlib.suppress(OSError, RuntimeError):
                        default_home = default_home.resolve(strict=True)
                    if ".." in default_home.parts:
                        return InstallResult(harness, error=(
                            f"Refusing: cannot resolve companion root from home {home!r} "
                            "— contains unresolved '..' parent traversal."))
                    candidate_roots.append(default_home / layout.companion.root_home_default)
                recorded_roots, ledger_err = hook_install._read_recorded_companion_roots(home)
                if ledger_err is not None:
                    return InstallResult(harness, error=(
                        f"Refusing: {ledger_err} — repair it (valid JSON) or delete "
                        "it, then re-run; deleting it forgets any recorded custom "
                        "$GROK_HOME roots"))
                candidate_roots.extend(recorded_roots)
            # Process non-symlinked candidate roots first: a dotfiles symlink
            # (e.g. `~/.grok -> ~/dotfiles/grok`) can resolve to the SAME companion
            # file a canonical root already covers, and that already-planned entry
            # must not be mistaken for a registration left behind a symlink.
            non_symlink_roots: list[Path] = []
            symlink_roots: list[Path] = []
            covered_comp_entries: set[tuple[int, int, str]] = set()
            for candidate_root in candidate_roots:
                cand_path = layout.companion.registration_path(candidate_root)
                cand_state, _cand_detail = hook_install._companion_path_state(
                    candidate_root, cand_path)
                if cand_state == "symlink":
                    symlink_roots.append(candidate_root)
                else:
                    non_symlink_roots.append(candidate_root)
                    if cand_state == "present":
                        covered_key = hook_install._companion_hardlink_entry_key(cand_path)
                        if covered_key is not None:
                            covered_comp_entries.add(covered_key)
                    elif cand_state == "absent":
                        cand_disc_state, cand_disc_detail = (
                            hook_install._companion_dir_discoverability(
                                cand_path, file_present=False,
                            )
                        )
                        if cand_disc_state == "wrong_case":
                            covered_key = hook_install._companion_hardlink_entry_key(
                                cand_path.parent / str(cand_disc_detail),
                            )
                            if covered_key is not None:
                                covered_comp_entries.add(covered_key)
            seen_comp_entries: set[tuple[int, int, str]] = set()
            for companion_root in (*non_symlink_roots, *symlink_roots):
                comp_wrong_case_name: str | None = None
                overlap = hook_install._companion_overlap_refusal(
                    layout, root, companion_root, home=home,
                )
                if overlap:
                    return InstallResult(harness, error=f"Refusing: {overlap}")
                comp_path = layout.companion.registration_path(companion_root)
                comp_state, comp_detail = hook_install._companion_path_state(
                    companion_root, comp_path,
                )
                if comp_state == "non_dir_ancestor":
                    continue
                if comp_state == "absent":
                    disc_state, disc_detail = hook_install._companion_dir_discoverability(
                        comp_path, file_present=False,
                    )
                    if disc_state == "unreadable":
                        return InstallResult(harness, error=(
                            f"Refusing: {disc_detail} — refusing to touch it so no "
                            "registration is left pointing at a deleted script."))
                    if disc_state == "duplicate":
                        return InstallResult(
                            harness,
                            error=f"Refusing: {hook_install._companion_duplicate_message(comp_path, disc_detail)}",
                        )
                    if disc_state != "wrong_case":
                        continue
                    comp_wrong_case_name = disc_detail
                if comp_state == "symlink":
                    # A symlinked candidate root with NO registration file under it
                    # (e.g. a dotfiles-managed ~/.grok while the install lives under
                    # another $GROK_HOME) has nothing to clean — only refuse when a
                    # registration could be left behind pointing at deleted scripts.
                    symlink_entry_name = comp_path.name
                    try:
                        os.lstat(comp_path)
                    except OSError as e:
                        if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                            return InstallResult(harness, error=(
                                f"Refusing: cannot inspect {comp_path} "
                                f"({e.__class__.__name__}: {e}) — refusing to touch it so "
                                "no registration is left pointing at a deleted script."))
                        disc_state, disc_detail = hook_install._companion_dir_discoverability(
                            comp_path, file_present=False, follow_dir_symlink=True,
                        )
                        if disc_state == "unreadable":
                            return InstallResult(harness, error=(
                                f"Refusing: {disc_detail} — refusing to touch it so no "
                                "registration is left pointing at a deleted script."))
                        if disc_state == "duplicate":
                            return InstallResult(
                                harness,
                                error=f"Refusing: {hook_install._companion_duplicate_message(comp_path, disc_detail)}",
                            )
                        if disc_state != "wrong_case":
                            continue
                        symlink_entry_name = str(disc_detail)
                    linked_key = hook_install._companion_hardlink_entry_key(
                        comp_path.parent / symlink_entry_name,
                    )
                    if linked_key is not None and linked_key in seen_comp_entries:
                        # Same companion file a canonical root already covers.
                        continue
                    return InstallResult(harness, error=(
                        f"Refusing: {comp_detail} is a symlink — Grok Build rejects "
                        "symlinked hook paths, refusing to touch it so no registration "
                        "is left pointing at a deleted script."))
                if comp_state == "error":
                    return InstallResult(harness, error=(
                        f"Refusing: {comp_detail} — refusing to touch it so no "
                        "registration is left pointing at a deleted script."))
                disc_state, disc_detail = hook_install._companion_dir_discoverability(
                    comp_path, file_present=(comp_state == "present"),
                )
                if disc_state == "unreadable":
                    return InstallResult(harness, error=(
                        f"Refusing: {disc_detail} — refusing to touch it so no "
                        "registration is left pointing at a deleted script."))
                if disc_state == "duplicate":
                    return InstallResult(
                        harness,
                        error=f"Refusing: {hook_install._companion_duplicate_message(comp_path, disc_detail)}",
                    )
                if disc_state == "wrong_case":
                    comp_wrong_case_name = disc_detail
                comp_src_path = (
                    comp_path.parent / comp_wrong_case_name
                    if comp_wrong_case_name is not None
                    else comp_path
                )
                escape = _symlink_escape(
                    companion_root, comp_src_path, label=f"{harness} Grok hooks dir")
                if escape:
                    return InstallResult(harness, error=f"Refusing: {escape}")
                if comp_wrong_case_name is not None:
                    leaf = hook_install._companion_leaf_refusal(comp_src_path)
                    if leaf is not None:
                        return InstallResult(harness, error=(
                            f"Refusing: {leaf[1]} — refusing to touch it so no "
                            "registration is left pointing at a deleted script."))
                non_regular = _refuse_non_regular(comp_src_path)
                if non_regular:
                    return InstallResult(harness, error=non_regular)
                try:
                    comp_st = os.lstat(comp_src_path)
                except OSError as e:
                    return InstallResult(harness, error=(
                        f"Refusing: cannot inspect {comp_src_path} "
                        f"({e.__class__.__name__}: {e}) — refusing to touch it so no "
                        "registration is left pointing at a deleted script."))
                if stat.S_ISREG(comp_st.st_mode) and comp_st.st_nlink > 1:
                    extra_dirs, extra_files, unreadable_sources = (
                        hook_install._known_companion_hooks_sources(
                            layout, root, home, extra_roots=candidate_roots,
                        )
                    )
                    sib_aliases = hook_install._companion_discoverable_hardlink_aliases(
                        comp_src_path,
                        comp_st,
                        extra_dirs=extra_dirs,
                        extra_files=extra_files,
                        unreadable_sources=unreadable_sources,
                        covered_entries=covered_comp_entries,
                    )
                    if sib_aliases:
                        return InstallResult(harness, error=(
                            f"Refusing: {comp_path} shares a hard-link inode with "
                            f"discoverable Grok hook file(s) {', '.join(sib_aliases)} — "
                            f"removing {comp_path.name} would leave those alias(es) active "
                            "pointing at deleted scripts; unlink or remove them manually, "
                            "then re-run."))
                try:
                    parent_st = os.stat(comp_path.parent)
                except OSError as e:
                    return InstallResult(harness, error=(
                        f"Refusing: cannot inspect {comp_path.parent} "
                        f"({e.__class__.__name__}: {e}) — refusing to touch it so no "
                        "registration is left pointing at a deleted script."
                    ))
                entry_key = hook_install._companion_hardlink_entry_key(comp_src_path)
                if entry_key is None:
                    entry_key = (parent_st.st_dev, parent_st.st_ino, comp_src_path.name)
                if entry_key in seen_comp_entries:
                    continue
                seen_comp_entries.add(entry_key)
                comp_data, comp_refusal, _comp_kind = hook_install._load_grok_settings(
                    comp_src_path)
                if comp_refusal:
                    return InstallResult(harness, error=f"Refusing: {comp_refusal}")
                if comp_data is None:
                    return InstallResult(harness, error=(
                        f"Refusing: {comp_path} could not be read — refusing to touch "
                        "it. Remove the registrations manually."))
                grok_refusal = hook_install._grok_matcher_group_refusal(comp_data)
                if grok_refusal:
                    return InstallResult(harness, error=(
                        f"Refusing: {comp_path} {grok_refusal} — refusing to touch it, "
                        "so no registration is left pointing at a deleted script. "
                        "Fix it manually."))
                if (
                    comp_wrong_case_name is not None
                    and not hook_install._is_grok_discoverable_json_name(
                        comp_wrong_case_name)
                    and hook_install._companion_has_foreign_handlers(
                        layout, comp_data, root, comp_path,
                    )
                ):
                    return InstallResult(harness, error=(
                        f"Refusing: {comp_path.parent / comp_wrong_case_name} uses "
                        "non-canonical filename casing and holds handlers Tortoise "
                        f"did not write — rewriting it as {comp_path.name!r} would "
                        "make them discoverable by Grok Build. Move the foreign "
                        "entries to a separate file, then re-run."))
                comp_hooks = comp_data.get("hooks") or {}
                spec_commands: list[tuple[hook_install.HookScriptSpec, str, frozenset[str]]] = []
                for spec in capture_specs:
                    try:
                        comp_command = hook_install._companion_spec_command(layout, spec, root)
                    except ValueError as e:
                        return InstallResult(harness, error=f"Refusing: {e}")
                    spec_commands.append((
                        spec,
                        comp_command,
                        frozenset(layout.companion.event_aliases_for(spec.event)),
                    ))
                for ev_key, entries in comp_hooks.items():
                    if ev_key not in hook_install._GROK_KNOWN_EVENT_KEYS or not isinstance(entries, list):
                        continue
                    for entry in entries:
                        for spec, comp_command, mapped_aliases in spec_commands:
                            exclusive, ambiguous = hook_install._companion_entry_handlers(
                                entry, comp_command, spec, layout, root,
                                source_dir=comp_path.parent,
                            )
                            if ambiguous:
                                return InstallResult(harness, error=(
                                    f"Refusing: {comp_path} invokes {spec.name} in "
                                    f"{ev_key} inside a compound or wrapped "
                                    "command — refusing to touch it so user-owned "
                                    "behavior is not deleted and no registration is "
                                    "left pointing at a deleted script."
                                ))
                            if ev_key not in mapped_aliases and exclusive:
                                return InstallResult(harness, error=(
                                    f"Refusing: {comp_path} also references {spec.name} "
                                    f"under {ev_key} — refusing to touch it so no "
                                    "registration is left pointing at a deleted script. "
                                    "Remove that entry manually."
                                ))
                comp_before = json.dumps(comp_data, sort_keys=True, allow_nan=False)
                comp_removed_events: list[str] = []
                for spec, comp_command, _mapped_aliases in spec_commands:
                    for comp_event in layout.companion.event_aliases_for(spec.event):
                        entries = comp_hooks.get(comp_event)
                        if not isinstance(entries, list):
                            continue
                        kept_entries: list = []
                        event_removed = False
                        for entry in entries:
                            exclusive, _ambiguous = hook_install._companion_entry_handlers(
                                entry, comp_command, spec, layout, root,
                                source_dir=comp_path.parent,
                            )
                            if not exclusive:
                                kept_entries.append(entry)
                                continue
                            event_removed = True
                            children = entry.get("hooks")
                            remaining = (
                                [child for child in children if not any(child is mine for mine in exclusive)]
                                if isinstance(children, list)
                                else []
                            )
                            if remaining:
                                kept_entries.append({**entry, "hooks": remaining})
                        if event_removed:
                            comp_removed_events.append(comp_event)
                            if kept_entries:
                                comp_hooks[comp_event] = kept_entries
                            else:
                                comp_hooks.pop(comp_event, None)
                companion_plans.append((
                    comp_path, comp_src_path, comp_data, comp_before, comp_removed_events))
            ref_files = hook_install._companion_discoverable_referencing_files(
                layout,
                root,
                home,
                capture_specs,
                extra_roots=candidate_roots,
                covered_entries=covered_comp_entries | seen_comp_entries,
            )
            if ref_files:
                return InstallResult(harness, error=(
                    f"Refusing: discoverable Grok hook file(s) {', '.join(ref_files)} "
                    "still reference Tortoise hook script(s) — removing scripts would "
                    "leave active registrations pointing at deleted scripts; remove or "
                    "update those file(s) manually, then re-run."))

        primary_changed = before != json.dumps(data, sort_keys=True)
        companion_changed_plans = [
            plan for plan in companion_plans
            if plan[3] != json.dumps(plan[2], sort_keys=True, allow_nan=False)
        ]
        reg_write_dirs: list[Path] = []
        if primary_changed:
            reg_write_dirs.append(settings_path.parent)
        for comp_path, _src, _cd, _cb, _ce in companion_changed_plans:
            reg_write_dirs.append(comp_path.parent)
        if reg_write_dirs:
            unwritable = _preflight_probe(reg_write_dirs)
            if not unwritable and not dry_run:
                unwritable = _preflight_writable(reg_write_dirs)
            if unwritable:
                return InstallResult(harness, error=f"Refusing: {unwritable}")

        actions: list[str] = []
        changed = False
        planned_removed_comp_files: set[Path] = set()
        try:
            if primary_changed:
                events = "/".join(removed_events)
                if dry_run:
                    actions.append(f"[dry-run] would remove our {events} hook "
                                   f"registrations from {settings_path}")
                else:
                    _atomic_bytes(settings_path,
                                  (json.dumps(data, indent=2) + "\n").encode("utf-8"),
                                  0o644 if not settings_path.exists()
                                  else settings_path.stat().st_mode & 0o777)
                    actions.append(f"removed our {events} hook registrations from "
                                   f"{settings_path}")
                changed = True
            for comp_path, comp_src_path, comp_data, _cb, comp_removed_events in (
                companion_changed_plans
            ):
                comp_events = "/".join(comp_removed_events)
                comp_empty = (not comp_data) or (
                    set(comp_data) == {"hooks"} and not comp_data["hooks"]
                )
                if dry_run:
                    if comp_empty:
                        planned_removed_comp_files.add(comp_src_path)
                        actions.append(f"[dry-run] would remove {comp_src_path}")
                    else:
                        if comp_src_path != comp_path:
                            actions.append(
                                f"[dry-run] would rename {comp_src_path} -> {comp_path}")
                        actions.append(
                            f"[dry-run] would remove our {comp_events} Grok Build hook "
                            f"registrations from {comp_path}")
                else:
                    if comp_empty:
                        comp_src_path.unlink()
                        actions.append(
                            f"removed {comp_src_path} ({comp_events} registrations cleared)")
                    else:
                        # Rename a wrong-case file to the canonical name before
                        # writing so the merged file lives at the canonical path.
                        if comp_src_path != comp_path:
                            os.rename(comp_src_path, comp_path)
                        _atomic_bytes(
                            comp_path,
                            (json.dumps(comp_data, indent=2, allow_nan=False) + "\n").encode("utf-8"),
                            0o644 if not comp_path.exists()
                            else comp_path.stat().st_mode & 0o777,
                        )
                        actions.append(
                            f"removed our {comp_events} Grok Build hook registrations from "
                            f"{comp_path}")
                changed = True
        except MemoryError:
            raise
        except Exception as e:
            return _remove_failed(harness, e, actions=tuple(actions))

        removed_names: list[str] = []
        for spec in capture_specs:
            artifacts = [(spec.name, spec.source)]
            if spec.windows_name and spec.windows_source is not None:
                artifacts.append((spec.windows_name, spec.windows_source))
            for name, source in artifacts:
                try:
                    shipped = source.read_bytes() if source.is_file() else None
                    did_remove = _remove_artifact(hooks_dir / name, shipped,
                                                  dry_run=dry_run,
                                                  actions=actions)
                    changed = did_remove or changed
                    if did_remove and not dry_run:
                        removed_names.append(name)
                except MemoryError:
                    raise
                except Exception as e:
                    return _remove_failed(harness, e, actions=tuple(actions))

        # For unified capture+inject scripts (Claude session-start.sh), keep the
        # script on disk for session-start injection and disable capture in settings.json.
        if both_specs and any((hooks_dir / s.name).exists() for s in both_specs):
            from tortoise import inject_settings as _ins
            sp = (Path(home) / ".tortoise" / "settings.json") if home is not None else _ins.default_settings_path()
            if _ins.get_capture_enabled(harness, settings_path=sp):
                if dry_run:
                    actions.append(
                        f"[dry-run] would disable {harness} capture in {sp} "
                        "(leaving session-start injection active)"
                    )
                else:
                    _ins.set_capture_enabled(harness, False, settings_path=sp)
                    actions.append(
                        f"disabled {harness} capture in {sp} "
                        "(session-start injection left active)"
                    )
                changed = True

        if home is not None and layout.companion is not None:
            pruned = hook_install._prune_recorded_companion_roots(
                home,
                layout.companion,
                only_prune=frozenset(str(r) for r in candidate_roots),
                dry_run=dry_run,
                assume_removed_files=frozenset(planned_removed_comp_files),
            )
            if pruned:
                changed = True
                actions.append(
                    "[dry-run] would prune recorded Grok companion roots"
                    if dry_run
                    else "pruned recorded Grok companion roots"
                )

        return InstallResult(harness, changed=changed, actions=tuple(actions),
                             changed_artifacts=tuple(removed_names))
    finally:
        lock_stack.close()


def uninstall_read_seam(
    harness: str,
    *,
    root: str | os.PathLike[str] = ".",
    home: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
) -> InstallResult:
    """Remove ONLY the ``capability == "inject"`` per-turn read hook for
    layout-backed harnesses (``claude`` / ``codex``), leaving capture hooks
    untouched (#15816). Also cleans up any legacy absolute ``volunteer-turn.sh``
    registration from the prior installer.
    """
    layout = hook_install.get_layout(harness)
    resolved_root = (
        Path(root)
        if harness == "claude"
        else hook_install.default_root(
            layout, Path(home) if home is not None else Path.home()
        )
    )
    hooks_dir = layout.hooks_root(resolved_root)
    settings_path = layout.settings_path(resolved_root)
    assert settings_path is not None

    inject_specs = [s for s in layout.scripts if s.capability == "inject"]
    actions: list[str] = []
    changed = False

    # #3808 / #2383: --uninstall must be a clean no-op when settings_path is
    # absent or a dangling symlink, and must NEVER refuse a symlinked config
    # that does not contain our registration (it only READS it).
    if settings_path.exists():
        data, refusal = _load_settings(settings_path)
        if refusal:
            return InstallResult(harness, error=f"Refusing: {refusal}")
        if data is None:
            return InstallResult(harness, error=f"Refusing: {settings_path} could not be read.")

        before = json.dumps(data, sort_keys=True)
        removed_events: list[str] = []
        for spec in inject_specs:
            try:
                if _remove_capture_registration(
                    data,
                    script_name=spec.name,
                    event=spec.event,
                    root=resolved_root,
                    hooks_dir=layout.hooks_dir,
                    flat=layout.flat_entry,
                    container=layout.hook_container,
                ):
                    removed_events.append(spec.event)
            except ValueError as e:
                return InstallResult(harness, error=f"Refusing: {settings_path} has {e}.")

            # Also clean up any legacy absolute-path registration pointing to
            # packaged tortoise/{claude,codex}-hooks/volunteer-turn.sh in the
            # same event — ONLY simple commands pointing to our shipped script,
            # never a user wrapper (e.g. firejail) or another product's hook.
            hooks_map = data.get(layout.hook_container)
            if isinstance(hooks_map, dict) and isinstance(hooks_map.get(spec.event), list):
                kept_entries = []
                for entry in hooks_map[spec.event]:
                    if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                        kept_inner = []
                        for h in entry["hooks"]:
                            cmd = h.get("command") if isinstance(h, dict) else None
                            is_legacy_ours = False
                            if isinstance(cmd, str) and "volunteer-turn.sh" in cmd:
                                toks = hook_install._split_command(cmd)
                                if toks and hook_install._command_is_simple(toks):
                                    head = toks[0][0]
                                    if (head.endswith("/tortoise/claude-hooks/volunteer-turn.sh")
                                            or head.endswith("/tortoise/codex-hooks/volunteer-turn.sh")):
                                        is_legacy_ours = True
                            if is_legacy_ours:
                                if spec.event not in removed_events:
                                    removed_events.append(spec.event)
                            else:
                                kept_inner.append(h)
                        if kept_inner:
                            kept_entries.append({**entry, "hooks": kept_inner})
                    else:
                        kept_entries.append(entry)
                if kept_entries:
                    hooks_map[spec.event] = kept_entries
                else:
                    hooks_map.pop(spec.event, None)

                # Refuse if a foreign/wrapped volunteer-turn.sh entry remains:
                # never delete or silently no-op over an unowned registration.
                for entry in hooks_map.get(spec.event, []):
                    if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                        for h in entry["hooks"]:
                            cmd = h.get("command") if isinstance(h, dict) else None
                            if isinstance(cmd, str) and "volunteer-turn.sh" in cmd:
                                return InstallResult(
                                    harness,
                                    error=(
                                        f"Refusing: {settings_path} contains a "
                                        f"non-Tortoise or wrapped volunteer-turn.sh "
                                        f"entry ({cmd!r}) — remove it manually."
                                    ),
                                )

        if before != json.dumps(data, sort_keys=True):
            escape = _symlink_escape(resolved_root, settings_path, label=f"{harness} config dir")
            if escape:
                return InstallResult(harness, error=f"Refusing: {escape}")
            events = "/".join(removed_events)
            if dry_run:
                actions.append(f"[dry-run] would remove {events} read-hook registration from {settings_path}")
            else:
                _atomic_bytes(
                    settings_path,
                    (json.dumps(data, indent=2) + "\n").encode("utf-8"),
                    0o644 if not settings_path.exists() else settings_path.stat().st_mode & 0o777,
                )
                actions.append(f"removed {events} read-hook registration from {settings_path}")
            changed = True

    removed_names: list[str] = []
    for spec in inject_specs:
        target_script = hooks_dir / spec.name
        if not target_script.exists() and not target_script.is_symlink():
            continue
        escape = _symlink_escape(resolved_root, target_script, label=f"{harness} config dir")
        if escape:
            return InstallResult(harness, error=f"Refusing: {escape}")
        shipped = spec.source.read_bytes() if spec.source.is_file() else None
        did_remove = _remove_artifact(
            target_script, shipped, dry_run=dry_run, actions=actions
        )
        changed = did_remove or changed
        if did_remove and not dry_run:
            removed_names.append(spec.name)

    return InstallResult(
        harness,
        changed=changed,
        actions=tuple(actions),
        changed_artifacts=tuple(removed_names),
    )


def _remove_pi(home: Path, *, dry_run: bool) -> InstallResult:
    """Stop capture for Pi by removing OUR capture extension.

    The read seam (``PI_VOLUNTEER_EXTENSION_NAME``) is NOT removed: it is a
    different capability with its own verb (``install pi --uninstall``), and
    stopping recording must not silently take away per-turn memory injection.
    The legacy/second-producer artifacts the installer retired are likewise left
    retired — re-enabling a producer the user turned off (or that #14342 exists
    to keep as ONE) would change behaviour this verb was not asked to change.

    ⛔ "LEFT RETIRED" IS CHECKED, NOT ASSUMED (#14907 stage 5 review, P2). A box
    whose install failed at the retire step can be carrying a LEGACY producer
    that Pi still LOADS — a dot-prefixed directory is not retired by its name
    (``_pi_entry_is_loadable``'s own rule), only by its entry point being
    renamed. Deleting our extension there and printing a clean "no longer
    records" would be a stop that did not stop, so the other producers are
    probed and the run reports what it found instead.
    """
    harness = "pi"
    ext_dir = pi_home(home)
    dst = ext_dir / PI_EXTENSION_NAME
    # The same symlink-escape refusal the installer applies (#14907 stage 5
    # review round 4, P1): `_install_pi` guards this exact target before writing,
    # so an unguarded delete would remove a file through a link the install would
    # never have written.
    guard_root, guard_label = _install_guard(harness, home)
    escape = _symlink_escape(guard_root, dst, label=guard_label)
    if escape:
        return InstallResult(harness, error=f"Refusing: {escape}")
    src = hook_install.ARTIFACT_CONTRACTS[harness].source
    actions: list[str] = []
    try:
        payload = src.read_bytes() if src.is_file() else None
        changed = _remove_artifact(dst, payload, dry_run=dry_run,
                                  actions=actions)
    except MemoryError:
        raise
    except Exception as e:
        # Same receipt contract as `_remove_layout_seam`: the lines collected
        # so far are the only record of what this run already deleted.
        return _remove_failed(harness, e, actions=tuple(actions))
    # Every producer Pi can still load once ours is gone. `LEGACY_PI_DIRNAME` is
    # the agent-infra extension the installer retires; the DISABLED name is the
    # directory it renames it to (still loaded unless its entry point was
    # renamed inside), and the second producer is the reflect-hook pair. Probing
    # all of them, rather than trusting the install that retired them, is what
    # makes this sentence true.
    still_loading: list[str] = []
    for candidate in (
            ext_dir / LEGACY_PI_DIRNAME,
            ext_dir / PI_DISABLED_DIRNAME,
            ext_dir / PI_SECOND_PRODUCER_NAME,
            ext_dir / PI_SECOND_PRODUCER_DISABLED_NAME,
            *(ext_dir / name for name in PI_SECOND_PRODUCER_OTHER_NAMES)):
        if not (candidate.exists() or candidate.is_symlink()):
            continue
        if _pi_entry_is_loadable(candidate):
            still_loading.append(str(candidate))
    for path in still_loading:
        actions.append(
            f"⚠️ {path} still loads and may capture — it is not part of the "
            "recorder this verb removes; inspect it before reporting that this "
            "machine stopped recording")
    # The same contract `_remove_layout_seam` keeps: the caller asking "did THIS
    # artifact go?" must get an answer, and for Pi that is the whole seam
    # (#14907 stage 5 review round 6, P2).
    return InstallResult(
        harness, changed=changed, actions=tuple(actions),
        changed_artifacts=((PI_EXTENSION_NAME,) if changed and not dry_run
                           else ()))


def _disable_plugin_capture(harness: str, plugin_entry: Path, home: Path, *,
                            dry_run: bool) -> InstallResult:
    """Stop capture for a single-artifact plugin (Hermes / OpenClaw) without
    deleting the plugin directory, so automatic memory injection stays active
    (#15816 bidirectional decoupling).
    """
    from tortoise import inject_settings as _ins

    sp = Path(home) / ".tortoise" / "settings.json"
    if not plugin_entry.exists():
        return InstallResult(harness, changed=False)
    if not _ins.get_capture_enabled(harness, settings_path=sp):
        return InstallResult(harness, changed=False)
    if dry_run:
        return InstallResult(
            harness,
            changed=True,
            actions=(
                f"[dry-run] would disable {harness} capture in {sp} "
                "(leaving automatic memory injection active)",
            ),
        )
    _ins.set_capture_enabled(harness, False, settings_path=sp)
    return InstallResult(
        harness,
        changed=True,
        actions=(
            f"disabled {harness} capture in {sp} "
            "(plugin kept on disk so automatic memory injection stays active)",
        ),
    )


def remove_capture(harness: str, *, root: str | os.PathLike[str] = ".",
                   home: str | os.PathLike[str] | None = None,
                   dry_run: bool = False,
                   scope: str | None = None,
                   include_inject: bool = False) -> InstallResult:
    """Stop recording this harness on THIS machine (``tortoise record off``)."""
    if harness not in RECORD_SEAMS:
        if harness in ("codexDesktop", "codex-desktop"):
            hint = ("Codex Desktop records through the `codex` seam — run "
                    "`tortoise record off --harness codex`.")
        else:
            hint = ("Tortoise files no sessions from this harness, so there "
                    "is nothing to stop.")
        return InstallResult(harness, error=(
            f"{harness} has no recorder `tortoise record` can stop on this "
            f"machine (recordable: {', '.join(sorted(RECORD_SEAMS))}). " + hint))
    if scope is not None:
        refusal = _scope_refusal(harness, scope)
        if refusal is None:
            refusal = _workspace_dir_refusal(harness, scope, root, home)
        if refusal is not None:
            return InstallResult(harness, error=refusal)
    try:
        resolved_home = Path(home) if home is not None else Path.home()
        if harness == "pi":
            return _remove_pi(resolved_home, dry_run=dry_run)
        if harness == "hermes":
            return _disable_plugin_capture(
                "hermes", hermes_plugin_dir(resolved_home) / HERMES_ENTRY_NAME,
                resolved_home, dry_run=dry_run)
        if harness == "openclaw":
            return _disable_plugin_capture(
                "openclaw",
                openclaw_home(resolved_home) / OPENCLAW_PLUGIN_DIRNAME / OPENCLAW_ENTRY_NAME,
                resolved_home, dry_run=dry_run)
        layout = hook_install.get_layout(harness)
        if harness == "claude":
            resolved_root = Path(root)
        elif harness == "antigravity" and scope == "workspace":
            resolved_root = antigravity_workspace_root(Path(root))
        else:
            resolved_root = hook_install.default_root(layout, resolved_home)
        return _remove_layout_seam(
            harness, resolved_root, dry_run=dry_run, home=resolved_home,
            include_inject=include_inject)
    except MemoryError:
        raise
    except Exception as e:
        return _remove_failed(harness, e)


__all__ = [
    "CAPTURE_SEAM",
    "CLAUDE_CAPTURE_HOOKS",
    "CLAUDE_PER_TURN_TIMEOUT",
    "CLAUDE_SCRIPTS",
    "CLAUDE_TIMEOUT",
    "CODEX_EVENT",
    "CODEX_REGISTRATION_FILE",
    "CODEX_SCRIPT_NAME",
    "CONSENT_GATED_SEAMS",
    "CURSOR_EVENT",
    "CURSOR_REGISTRATION_FILE",
    "CURSOR_SCRIPT_NAME",
    "CURSOR_SESSION_START_EVENT",
    "CURSOR_SESSION_START_SCRIPT_NAME",
    "HERMES_ENTRY_NAME",
    "HERMES_MANIFEST_NAME",
    "HERMES_PLUGIN_DIRNAME",
    "OPENCLAW_CONFIG_NAME",
    "OPENCLAW_ENTRY_NAME",
    "OPENCLAW_PLUGIN_DIRNAME",
    "PI_EXTENSION_NAME",
    "RECORD_SEAMS",
    "InstallResult",
    "antigravity_home",
    "antigravity_workspace_root",
    "assert_seam_target",
    "codex_home",
    "cursor_home",
    "grok_home",
    "hermes_home",
    "hermes_plugin_dir",
    "install_capture",
    "merge_capture_hooks",
    "merge_codex_capture_hooks",
    "merge_cursor_capture_hooks",
    "openclaw_home",
    "pi_home",
    "remove_capture",
    "startup_seam_report",
]
