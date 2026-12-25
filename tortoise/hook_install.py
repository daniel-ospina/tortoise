"""Harness-agnostic install / drift / upgrade for capture-hook artifacts.

Why this exists (#3795, #3801)
-------------------------------
The Claude Code capture seam is a *manual copy*: the user copies the two
shipped hook scripts into ``.claude/hooks/`` and separately merges a
``settings.json`` fragment.  Because the copy is byte-frozen at install time,
every already-installed host keeps whatever revision it copied — and the
#3755/#3754 fixes (probe decoupling, the load-bearing ``timeout``) reached
**fresh installs only**.  A stale install silently files no sessions: the
hook is fail-open (``2>/dev/null || exit 0``) and there is no marker, no
drift check, and nothing that tells the user to re-copy.

This module is the mechanism that closes that gap.  It is deliberately
**harness-agnostic**: a harness is described by a :class:`HarnessLayout`
(where its hook dir lives, which scripts belong to it, and — optionally —
the JSON settings file whose entries carry the per-hook ``timeout``).  Today
only ``claude`` is registered; the Cursor and Codex seams (#3819, #3818) plug
in by adding a layout, not by forking this logic.  A layout may omit the
settings file entirely (a scripts-only harness), which is why the settings
half is an adapter rather than an assumption.

Where the "current version" lives (single source of truth)
----------------------------------------------------------
The version is **the marker inside the shipped artifact itself** — there is no
constant, no separate manifest, and nothing to keep in sync::

    # tortoise-hook-version: 3        <- column-0 header line, one per file
    // tortoise-hook-version: 1       <- the same marker in a non-shell artifact

``read_hook_version()`` reads that line out of a file; the "expected" version
for an install is read from the *repo* copy of the artifact, and the "installed"
version from the *user's* copy.  The comparison is therefore directly
source-vs-installed, and the number a user greps is the same number this code
acts on.  All scripts in a layout must declare the **same** generation
(:func:`contract_version` returns ``None`` if they disagree) so the contract
covering both halves — script bytes *and* the settings ``timeout`` — has one
visible number.  The marker is bumped on every behavioural edit to a shipped
artifact, and on every change to the install contract it participates in.

The marker's comment prefix is the artifact's language, not a property of the
contract: a shell hook writes ``#`` and the Pi seam (TypeScript, #4680) writes
``//``.  Both are column-0 anchored, which is what makes the marker canonical.

Deliberately *ignored*: indented markers inside a script body (the historical
``  # tortoise-hook-version: 2`` site markers).  Only a column-0 header line is
the canonical declaration, so a stray in-code comment can never be mistaken
for the contract version.

Detect vs. upgrade
------------------
:func:`detect_install` reports drift without writing anything (the
``tortoise hooks status`` / ``tortoise doctor`` surface);
:func:`upgrade_install` repairs it in place.  The settings half is **merged**,
never overwritten: unrelated events, foreign hooks in the same event list, and
every other settings key survive.  The script half is re-copied from the repo;
any copy whose bytes differ from the shipped hook is first preserved as
``<name>.bak`` (the pre-#3795 population has no marker, so a rule keyed on the
marker would destroy exactly the customizations this migration must protect).
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

#: The marker token.  A canonical marker is a column-0 comment line of the
#: form ``# tortoise-hook-version: <int>`` (shell) or
#: ``// tortoise-hook-version: <int>`` (TypeScript — the Pi seam, #4680).
HOOK_VERSION_TOKEN = "tortoise-hook-version"

# Column-0 anchored on purpose: an indented marker (a comment inside a script
# body) is a historical site marker, never the contract declaration.  The two
# comment prefixes are the artifact's LANGUAGE, not a per-harness setting: a
# shell hook cannot open a line with ``//`` and a TypeScript module cannot open
# one with ``#``, so accepting both here costs nothing and lets ONE reader
# serve every shipped artifact (#4680).
_HOOK_VERSION_RE = re.compile(
    rf"^(?:#|//)\s*{re.escape(HOOK_VERSION_TOKEN)}:\s*(\d+)\s*$", re.MULTILINE
)

#: Where the shipped hook scripts live inside this package.
_HOOKS_SOURCE_DIR = Path(__file__).resolve().parent / "claude-hooks"

#: Where the installer records the module dir it installed FROM, relative to
#: ``$HOME``.  An installed hook sits under ``~/.codex`` / ``~/.cursor`` /
#: ``~/.claude``, so ``$(dirname "$0")/../..`` is ``$HOME`` — not a checkout —
#: and a hook that trusted it captured nothing while still exiting 0 (#4314).
HOOK_SRC_DIR_RELPATH = Path(".tortoise") / "hook-src-dir"

#: The ``kind`` marker on a local ``capture-errors`` breadcrumb.  The two
#: writers no longer share ONE path (#5838) — each kind owns its OWN slot, so a
#: write from one author cannot destroy the other's evidence — but the marker
#: is still what a reader keys on:
#:
#: * the shipped shell hooks write :data:`KIND_INSTALL_INERT` when the installed
#:   hook resolved no module dir (its install leg is inert);
#: * ``tortoise.__main__._record_capture_error`` (and the codex/cursor seams'
#:   own capture path) writes :data:`KIND_CAPTURE_FAILURE` when a
#:   ``sessions import`` capture attempt failed (an API outage, a parse
#:   failure, zero turns).
#:
#: The write condition and the read condition are the SAME condition: session
#: verify accepts a breadcrumb as install-inert evidence ONLY when this marker
#: is present and equal to ``KIND_INSTALL_INERT``, so a capture outage can
#: never read as an inert install.  Conversely a reader looking for a capture
#: failure must exclude the install-inert kind, so an inert install can never
#: read as a failed capture.
#:
#: #5838: the slot each kind lands in is decided by :func:`breadcrumb_name`
#: (``<harness>.json`` for ``capture-failure``, ``<harness>-install.json`` for
#: ``install-inert``).  Two writers with different kinds used to overwrite one
#: file, so an inert install destroyed a live quota/network refusal — and once
#: the reader landed (#4041) the agent was told the WRONG cause.  Separate
#: slots keep BOTH facts: a machine can be over quota AND have a moved
#: checkout, and neither claim may be deleted to keep the reader simple.
KIND_INSTALL_INERT = "install-inert"
KIND_CAPTURE_FAILURE = "capture-failure"

#: The filename suffix that separates the ``install-inert`` slot from the
#: ``capture-failure`` slot (#5838).  It lives on the KIND, not on the writer:
#: the codex/cursor seams write a ``capture-failure`` from SHELL, and the
#: Claude ``session-start`` hook writes ``install-inert`` from shell too, so a
#: writer-keyed rule would put two kinds in one file again.
_INSTALL_INERT_SUFFIX = "-install"

#: The ``kind`` marker on the local ``hook-runs/<harness>.json`` observation.
#:
#: This is a THIRD local writer, and it deliberately lives in its own file
#: rather than as a third ``kind`` on the two ``capture-errors`` slots above:
#: those slots' readers key on an
#: exact marker (``session verify`` accepts it as install-inert evidence ONLY
#: when ``kind == KIND_INSTALL_INERT``), so adding a writer there invites
#: exactly the read/write divergence #4314 fixed.
#:
#: #3797: what it records is that the INSTALLED HOOK RAN.  Before it existed,
#: a host that copied the hook but never ran ``tortoise init`` produced no
#: observation at all — the probe is refused at the credential gate before any
#: request is dispatched, the server route is auth-gated, and the hook
#: discarded the exit code — so "installed and ran" was indistinguishable from
#: "not installed".  The record is written by the HOOK (the only faithful
#: witness: ``tortoise session probe`` is also invoked by hand and by other
#: harnesses), it carries no credential and no content (harness, timestamp,
#: and the probe's outcome), and it is best-effort — a failed write can never
#: change the hook's exit-0 contract.  The read condition is the write
#: condition: a reader accepts the record only when ``kind`` equals this
#: marker AND the recorded ``harness`` matches the one asked about, so a
#: foreign or corrupt file can never read as a run.
KIND_HOOK_RUN = "hook-run"

#: The script generation at which the hook-run observation was INTRODUCED
#: (#3797).  An INSTALLED ``session-start.sh`` below it cannot record a run, so
#: its silence is not evidence that the hook never ran: the reader must say it
#: could not tell, never render the absence as an observation.  While the write
#: contract stays unchanged this coincides with the shipped ``session-start.sh``
#: generation; a later UNRELATED behaviour bump moves the shipped marker past
#: it, and that is correct — an install at or above this generation can still
#: write the record, so this floor must NOT be raised to follow such a bump.
HOOK_RUN_GENERATION = 7


def local_state_dir(leaf: str) -> Path:
    """The HOME-scoped local-state directory ``leaf`` — ONE derivation.

    #3797: the record a hook writes (``hook-runs/``) and the capture breadcrumb
    (``capture-errors/``) sit under the SAME base, and it is derived in several
    places.  This function is the spelling used by
    ``__main__._capture_error_file``, ``__main__._hook_run_file`` (and so
    ``_read_hook_run``) and ``capture_spool._clear_breadcrumb_for``, and
    ``_tortoise_state_dir`` in ``tortoise/claude-hooks/session-start.sh`` is
    the shell one, kept in step by tests rather than by hope.

    The copies that are NOT routed through here must move in lockstep with any
    change to the rule, and are tracked in #5503:

    * ``session_verify._local_capture_error_file`` — a deliberately
      env-parameterised TWIN (it resolves HOME from the environment the hook
      was FIRED with, #4314), so it re-derives this base by hand;
    * the ``sessions import`` RECEIPT path in ``__main__._cmd_sessions_import``
      and its reader ``session_verify._local_import_receipt`` — a copy whose
      EMPTY-override behaviour differs (the writer takes ``""`` as a value,
      the reader as unset);
    * the six sibling shell hooks — five of which, unlike this resolver, do not
      drop a trailing ``/.`` (``cursor-hooks/session-start.sh``, added by
      #2122, does).

    ``TORTOISE_IMPORT_RECEIPT_DIR`` names the RECEIPT dir, so the base is its
    ``.parent``.  An override that is UNSET **or EMPTY** falls back to
    ``$HOME``: the shell spells that ``${VAR:-default}``, and a plain
    ``os.environ.get(name, default)`` would read ``""`` as the CURRENT
    DIRECTORY instead — a writer and its clearer would then look in two
    different trees for the SAME run, so a breadcrumb written under ``$HOME``
    is never removed and a run reads as never-ran (the #4373 class).
    ``Path`` drops a trailing ``/`` and a trailing ``/.`` before ``.parent``,
    matching the shell helper's explicit normalisation.

    ``Path.home()`` is touched only when there is no override at all, so it can
    still RAISE when ``$HOME`` is ``~``/``~/x`` — callers must treat the
    derivation as fallible.
    """
    override = os.environ.get("TORTOISE_IMPORT_RECEIPT_DIR")
    receipt_dir = (Path(override) if override
                   else Path.home() / ".tortoise" / "import-receipts")
    return receipt_dir.parent / leaf


def breadcrumb_name(harness: str, kind: str) -> str:
    """The ``capture-errors`` FILENAME for ``(harness, kind)`` — ONE derivation.

    #5838: the two writers use different ``kind`` values AND different slots,
    so the slot MUST be decided from the kind and not from the caller.  The
    filename half is derived here (the directory half is
    :func:`local_state_dir`), and every reader/writer imports it — including
    ``session_verify._local_capture_error_file``, which cannot call
    :func:`local_state_dir` because it resolves its base from the env the hook
    was FIRED with (#4314).  A second literal for either slot is how the #4373
    false-PROVEN happened, so there is exactly one.

    ``capture-failure`` keeps the historical ``<harness>.json`` and
    ``install-inert`` takes ``<harness>-install.json``.  An UNRECOGNISED kind
    RAISES rather than inheriting a slot: the fallback a caller would reach for
    is the capture slot, which is the one that carries a live quota/network
    refusal, so a third kind quietly landing there would recreate the very
    collision #5838 exists to remove — and it would do so silently.  A new kind
    has to say where it belongs.
    """
    if kind == KIND_CAPTURE_FAILURE:
        return f"{harness}.json"
    if kind == KIND_INSTALL_INERT:
        return f"{harness}{_INSTALL_INERT_SUFFIX}.json"
    raise ValueError(
        f"unrecognised capture-error kind {kind!r}: expected "
        f"{KIND_CAPTURE_FAILURE!r} or {KIND_INSTALL_INERT!r}")


def breadcrumb_file(harness: str, kind: str) -> Path:
    """The full ``capture-errors`` slot for ``(harness, kind)`` under ``$HOME``.

    Composes the ONE directory derivation (:func:`local_state_dir`) with the
    ONE filename derivation (:func:`breadcrumb_name`), so a writer and a
    reader cannot disagree about which of the two slots a kind occupies.
    """
    return local_state_dir("capture-errors") / breadcrumb_name(harness, kind)


#: Substrings that identify a hook body as Tortoise's. Deliberately specific
#: (a bare word ``tortoise`` would match a foreign hook that merely mentions
#: it) — the pre-#3795 un-markered hooks contain several of these.
#:
#: ``TORTOISE_API_KEY`` is the Pi seam's CODE-stable anchor.  The Pi seam's
#: prose matches (``tortoise session``, ``tortoise/claude-hooks``) are comment
#: text, and the artifact's own name ``tortoise-capture`` is a display string
#: (a log prefix) — a comment or log rewording would drop them, so a
#: pre-contract copy would fall to ``foreign-artifact``, whose repair
#: instruction is wrong.  ``TORTOISE_API_KEY`` is an IDENTIFIER the seam must
#: keep to talk to the API, so it cannot be reworded away (#4680).
#:
#: ⚠️ This sniff is FAIL-OPEN toward "ours": a foreign file that mentions any
#: of these is classified as a Tortoise artifact and the installer REPLACES it
#: (after keeping a ``.bak`` copy — never a silent overwrite, never a delete).
#: The opposite error is the loud one, so the asymmetry is the safer
#: direction; do not read the tuple as a security boundary.
_TORTOISE_SIGNATURES = (
    "tortoise context",
    "tortoise session",
    "tortoise index",
    "session probe --harness",
    "from tortoise",
    "import tortoise",
    "tortoise.__main__",
    "tortoise/claude-hooks",
    "TORTOISE_API_KEY",
)


def _atomic_copy(src: Path, dst: Path, mode: int) -> None:
    """Copy ``src`` over ``dst`` via a fresh same-dir temp + ``os.replace``.

    ``os.replace`` swaps the DIRECTORY ENTRY instead of writing through the
    existing inode, so a HARD-LINKED target does not truncate the other link.
    The temp comes from ``tempfile.mkstemp`` (``O_EXCL``, random name) so a
    pre-planted symlink at a deterministic temp path cannot hijack the write,
    and it is removed if anything after creation fails.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst.parent), prefix=dst.name + ".", suffix=".tortoise-tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _atomic_write_text(dst: Path, text: str, mode: int | None = None) -> None:
    """Write ``text`` to ``dst`` via a fresh same-dir temp + ``os.replace``.

    Same hard-link / pre-planted-temp-symlink rationale as :func:`_atomic_copy`.
    By default the destination's existing mode is preserved (``mkstemp``
    creates 0600), so a shared/packaged ``settings.json`` does not silently
    lose group/other read on upgrade; a file that does not exist yet gets
    0o644 — the same policy the capture half applies to the SAME
    ``settings.json`` (``capture_install``'s merge), so the two halves of one
    ``tortoise install claude`` cannot disagree about the mode.

    Pass ``mode`` to SET one instead of preserving it. The mode is applied to
    the TEMP, before the replace, so the permission and the content land
    together: a ``chmod`` after the swap would leave a window in which a crash
    ships a file whose mode contradicts its content — a non-executable hook
    script that silently stops firing (#3918).
    """
    if mode is None:
        try:
            mode = os.stat(dst).st_mode & 0o777
        except OSError:
            mode = 0o644
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst.parent), prefix=dst.name + ".", suffix=".tortoise-tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _hook_src_dir_base(home: Path | None) -> Path:
    """The base the ``hook-src-dir`` record is written under.

    ``~/.tortoise`` by default.  The base is FAIL-SAFE: a call with no
    resolved ``home`` that runs under pytest never writes to the developer
    machine's real ``~/.tortoise`` — under pytest the base is derived
    DETERMINISTICALLY from the test id, so every process of one test shares
    one directory and none of them touches the real home.  Whether to RECORD
    at all is a SEPARATE decision that keys on whether the installed hook can
    resolve on its own (see ``_record_hook_src_dir`` and
    ``_hook_needs_src_dir_record``), not on this fail-safe: ``upgrade_install``
    at a repo-scoped ``--dir`` that is a checkout records nothing.

    This is not hypothetical: the first cut of #4314 used ``Path.home()``
    unconditionally and a single test run created
    ``~/.tortoise/hook-src-dir`` on the developer's machine.
    """
    if home is not None:
        return Path(home)
    test_id = os.environ.get("PYTEST_CURRENT_TEST")
    if test_id:
        # ``PYTEST_CURRENT_TEST`` is ``"<nodeid> (call|setup|teardown)"`` —
        # the phase suffix differs per phase, so hashing it verbatim gave one
        # test three directories and a record written in ``setup`` was
        # invisible in ``call``.  Strip the phase so ONE test == ONE dir.
        node_id = test_id.rsplit(" (", 1)[0]
        digest = hashlib.sha256(
            node_id.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        return Path(tempfile.gettempdir()) / "tortoise-hook-src-tests" / digest
    return Path.home()


def _record_hook_src_dir(home: Path | None = None) -> None:
    """Record this package's module dir for the installed hooks to resolve.

    The module dir is the directory that CONTAINS the ``tortoise`` package —
    the repo root for a checkout, ``site-packages`` for a wheel install.  A
    hook accepts a candidate only when ``<candidate>/tortoise`` exists, so this
    record is what keeps an installed hook from falling through to its silent
    no-op (#4314).

    Best-effort and idempotent: a read-only ``~/.tortoise`` must never fail an
    install, and a re-run whose record is already correct does not rewrite
    (and does not churn the file's mtime).
    """
    base = _hook_src_dir_base(home)
    target = base / HOOK_SRC_DIR_RELPATH
    text = str(Path(__file__).resolve().parent.parent) + "\n"
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(target, text)
    except (OSError, ValueError):
        # Best-effort: this must NEVER fail an install. A non-UTF-8 record
        # raises ``UnicodeDecodeError`` (a ``ValueError``) from the read — a
        # class the old ``except OSError`` guard let escape, so
        # `tortoise install` / `hooks upgrade` tracebacked AFTER the hooks
        # were written (#3999, #4314).
        pass


def _record_hook_src_dir_best_effort(home: Path | None = None) -> None:
    """``_record_hook_src_dir`` that can NEVER fail the caller's install.

    ``_record_hook_src_dir`` already swallows the filesystem/decode failures
    it can name; this wrapper is the belt-and-suspenders boundary the install
    call sites need so no future raise-set member escapes a completed install
    (#3999, #4314). ``MemoryError`` is deliberately propagated: resource
    exhaustion is not a swallowed failure anywhere else in the install.
    """
    try:
        _record_hook_src_dir(home)
    except MemoryError:
        raise
    except Exception:
        pass


def _hook_needs_src_dir_record(layout: HarnessLayout, root: Path) -> bool:
    """True when the installed hook's OWN ``../..`` cannot resolve ``tortoise``.

    The ``hook-src-dir`` record exists for exactly one reason: the installed
    hook falls back to ``$(dirname "$0")/../..`` when ``$TORTOISE_SRC_DIR`` and
    the record are both absent, and from ``~/.codex/hooks`` / ``~/.cursor/
    hooks`` that fallback is ``$HOME`` — not a checkout.  So the record is
    NEEDED iff that fallback directory does not itself contain a ``tortoise/``
    package.  The directory is derived from the ACTUAL install layout
    (``layout.hooks_dir``), never a hardcoded assumption, so it is correct for
    a two-level ``.claude/hooks`` and a one-level ``hooks`` alike.

    This is a NEED-based rule, not a layout-based one, and that is deliberate:
    the write condition (this function) and the read condition (the hook's
    candidate loop) are the SAME condition.  It fixes Claude's project install
    and every ``--dir`` HOME install (``~/.codex``, ``~/.cursor``,
    ``~/.claude``) while still writing NOTHING for a repo-scoped ``--dir`` whose
    ``../..`` IS a checkout — the #4110 case, where a HOME side effect is both
    unnecessary and unwanted.
    """
    implied = (Path(root) / layout.hooks_dir).parent.parent
    return not (implied / "tortoise").is_dir()


def record_hook_src_dir_for_install(harness: str, *, root: Path,
                                    home: Path | None = None) -> bool:
    """Write the ``hook-src-dir`` record iff the installed hook needs it.

    The ONE shared helper both entry points call (``install_capture`` and
    ``upgrade_install``), so the two call sites can never drift: they write the
    record under the same need condition the installed hook reads it under.
    Best-effort and idempotent.  Returns whether a write was attempted.
    """
    layout = get_layout_optional(harness)
    # A harness with no shell-hook layout has no `../..` fallback to rescue, so
    # no record is needed — and this is the SAME condition the record's reader
    # applies (WRITE == READ).  Before the no-fake-layout ruling a
    # `get_layout`-based lookup raised `ValueError` for `pi`, which made
    # `tortoise install pi` crash outright (the ruling is recorded on #4680).
    if layout is None:
        return False
    if not _hook_needs_src_dir_record(layout, Path(root)):
        return False
    _record_hook_src_dir_best_effort(home)
    return True


def _looks_like_our_script(path: Path) -> bool:
    """Heuristic ownership sniff for the *doctor* install signal.

    A file named ``session-start.sh``/``session-end.sh`` could be another
    product's hook (the basenames are generic), so existence alone is not
    enough to report a Tortoise install and print a repair instruction. A
    canonical marker OR the string ``tortoise`` in the body identifies ours —
    the latter is what keeps the pre-#3795 **un-markered** population (the
    exact installs that need the warning) detectable.
    """
    if not path.is_file():
        return False
    if read_hook_version(path) is not None:
        return True
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(sig in text for sig in _TORTOISE_SIGNATURES)


def read_hook_version(path: str | os.PathLike[str]) -> int | None:
    """Return the canonical marker value in ``path``, or ``None``.

    ``None`` means "no readable canonical marker" — the file is missing, a
    directory, carries no column-0 ``# tortoise-hook-version: N`` (shell) or
    ``// tortoise-hook-version: N`` (TypeScript) line, or names a generation
    too large to convert to ``int`` (#3928).  A pre-#3795 install (no marker
    on ``session-start.sh``) is exactly this case, so ``None`` is a
    first-class *stale* signal, never an error.  The ``is_file`` gate also
    keeps a FIFO/socket at the path from blocking on ``read_text``.

    ``is_file`` and ``read_text`` share one guard because ``is_file`` raises as
    readily as ``read_text`` does: ``pathlib`` swallows only ENOENT, ENOTDIR,
    EBADF and ELOOP, so a non-searchable parent directory reaches the caller as
    ``PermissionError`` instead of ``None``.  ``None`` is the only failure
    signal this reader emits for a path the user can edit.
    """
    p = Path(path)
    try:
        if not p.is_file():
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    matches = _HOOK_VERSION_RE.findall(text)
    if not matches:
        return None
    try:
        # #3928: `None` is a first-class STALE signal, so this reader must
        # never raise.  CPython bounds int<->str conversion
        # (`sys.get_int_max_str_digits()`, 4300 by default), and a marker with
        # more digits than that makes `int()` raise `ValueError` — a
        # user-editable artifact at ``~/.pi/agent/extensions/`` therefore
        # reaches one of the new callers (#4680) unguarded.  An
        # unrepresentable generation is not a generation: report it as
        # unmarkered, which is the classification every caller already
        # handles.
        return int(matches[0])
    except ValueError:
        return None


def count_canonical_markers(path: str | os.PathLike[str]) -> int:
    """How many column-0 markers ``path`` declares (the contract wants one)."""
    p = Path(path)
    if not p.is_file():
        return 0
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return len(_HOOK_VERSION_RE.findall(text))


@dataclass(frozen=True)
class HookScriptSpec:
    """One installed script artifact and the settings entry it requires.

    ``timeout`` is ``None`` for a harness that resolves no per-hook timeout
    key (Codex reads no ``timeout``): an entry WITHOUT one is then current,
    not drift.  ``source_subdir``/``source_name`` name the shipped artifact
    when it differs from the installed ``name`` (Codex installs the shipped
    ``session-end.sh`` as ``tortoise-session-end.sh``); ``None`` keeps the
    historical ``claude-hooks/<name>`` default (resolved through the module
    global so a test can point it elsewhere).
    """

    name: str
    event: str
    timeout: int | None
    rel_command: str
    source_subdir: str | None = None
    source_name: str | None = None
    # #15816: capability classification drives bidirectional capture/inject
    # decoupling (`record off` removes only "capture", leaving "inject" and
    # "both" intact). `optional_on_upgrade` marks per-turn read hooks that can
    # be individually uninstalled (`install <h> --uninstall`) so `detect_install`
    # / `upgrade_install` treat them as present-only optional and never re-add
    # them on `hooks upgrade`.
    capability: Literal["capture", "inject", "both"] = "capture"
    optional_on_upgrade: bool = False
    # Optional CLI arguments appended to the registered command (e.g.
    # `("claude",)` for Claude's `volunteer-turn.sh claude`, `("codex",)` for
    # Codex's `volunteer-turn.sh codex`).
    command_args: tuple[str, ...] = ()
    # #16781: a Windows companion script shipped beside this hook (Codex's
    # ``session-start.ps1``). Installed beside ``name`` as a ``.ps1`` sibling
    # and referenced from the SAME handler through Codex's ``commandWindows``.
    windows_source_name: str | None = None

    @property
    def source(self) -> Path:
        """The shipped (repo) copy of this script — the install source."""
        shipped = self.source_name or self.name
        if self.source_subdir is None:
            return _HOOKS_SOURCE_DIR / shipped
        return Path(__file__).resolve().parent / self.source_subdir / shipped

    @property
    def windows_source(self) -> Path | None:
        """The shipped Windows companion script, when this seam declares one."""
        if not self.windows_source_name:
            return None
        if self.source_subdir is None:
            return _HOOKS_SOURCE_DIR / self.windows_source_name
        return (Path(__file__).resolve().parent / self.source_subdir
                / self.windows_source_name)

    @property
    def windows_name(self) -> str | None:
        """The INSTALLED name of the Windows companion (``<stem>.ps1``)."""
        if not self.windows_source_name:
            return None
        return Path(self.name).with_suffix(".ps1").name


#: The companion Grok Build CLI hook registration written alongside Cursor's
#: flat ``~/.cursor/hooks.json`` (#17287).  Grok discovers ``*.json`` files in
#: ``$GROK_HOME/hooks/`` directly and requires nested ``MatcherGroup`` entries.
GROK_HOOKS_SUBDIR = "hooks"
GROK_HOOK_FILENAME = "tortoise.json"
#: Characters that cause Grok Build's command runner to invoke ``sh -c`` rather
#: than executing the path directly (``xai-grok-hooks/src/runner/command.rs``).
_GROK_SHELL_METACHARS = frozenset(" |&;><$")
#: Environment keys always injected by Grok Build's command runner and stripped
#: from user handler ``env`` before expansion (``xai-grok-hooks/src/config.rs``).
_GROK_RUNNER_ALWAYS_SET_ENV: frozenset[str] = frozenset({
    "GROK_HOOK_EVENT",
    "GROK_HOOK_NAME",
    "GROK_SESSION_ID",
    "GROK_WORKSPACE_ROOT",
    "CLAUDE_PROJECT_DIR",
})
#: Non-empty sentinel values for runner-reserved variables during runtime
#: ``sh -c`` expansion (Grok injects all five at spawn, after load-time
#: stripping of user-supplied overrides).
_GROK_RUNTIME_RESERVED_ENV: dict[str, str] = {
    k: "__GROK_RUNTIME_SET__" for k in _GROK_RUNNER_ALWAYS_SET_ENV
}
#: Shell-set cwd variables: their value belongs to the HOOK's process, not the
#: installer's, so never resolve them from the installer env (fail closed).
_GROK_CWD_DYNAMIC_ENV: frozenset[str] = frozenset({"PWD", "OLDPWD"})
_SHELL_CWD_REF_RE = re.compile(
    r"\$(?:\{(?:PWD|OLDPWD)[^}]*\}|(?:PWD|OLDPWD)\b)",
)
#: Numeric and nesting bounds matching Grok Build's pinned ``serde_json 1.0.149``
#: parser (default recursion limit 128 decrements before descending, rejecting
#: depth > 127; integer range covers signed ``i64`` through unsigned ``u64``
#: with ``f64`` fallback).
_GROK_I64_MIN = -(1 << 63)
_GROK_U64_MAX = (1 << 64) - 1
_GROK_JSON_MAX_DEPTH = 127
#: macOS firmlinks skipped by upstream ``path_has_symlink_component``
#: (``xai-grok-config/src/global_hook_sources.rs``).
_GROK_SYSTEM_FIRMLINKS: frozenset[str] = frozenset({
    "/tmp", "/var", "/etc", "/private/tmp", "/private/var", "/private/etc",
})
#: All 16 upstream Grok Build hook events and their aliases
#: (``xai-grok-hooks/src/event.rs@2bdd1d6a``).  Unknown event keys are skipped
#: before group deserialization in ``HooksMap::assemble``.
_GROK_KNOWN_EVENT_KEYS: frozenset[str] = frozenset({
    "SessionStart", "session_start", "sessionStart",
    "UserPromptSubmit", "user_prompt_submit", "beforeSubmitPrompt",
    "PreToolUse", "pre_tool_use", "preToolUse",
    "beforeShellExecution", "beforeMCPExecution", "beforeReadFile",
    "PostToolUse", "post_tool_use", "postToolUse",
    "afterShellExecution", "afterMCPExecution", "afterFileEdit",
    "afterAgentResponse", "afterAgentThought",
    "PostToolUseFailure", "post_tool_use_failure", "postToolUseFailure",
    "PermissionDenied", "permission_denied", "permissionDenied",
    "Stop", "stop",
    "StopFailure", "stop_failure", "stopFailure",
    "StopCancelled", "stop_cancelled", "stopCancelled",
    "Notification", "notification",
    "SubagentStart", "subagent_start", "subagentStart",
    "SubagentStop", "subagent_stop", "subagentStop",
    "SubagentEnd", "subagent_end", "subagentEnd",
    "PreCompact", "pre_compact", "preCompact",
    "PostCompact", "post_compact", "postCompact",
    "SessionEnd", "session_end", "sessionEnd",
})


@dataclass(frozen=True)
class CompanionHookTarget:
    """A secondary hook registration file that points at the primary scripts.

    Used when a second harness shares the primary scripts on disk but requires
    a different registration path and/or JSON schema (e.g. Grok Build CLI
    reads ``$GROK_HOME/hooks/tortoise.json`` in nested ``MatcherGroup`` form
    while Cursor requires flat entries in ``~/.cursor/hooks.json``, #17287).
    """

    root_env: str | None
    root_home_default: str
    registration_relpath: str
    event_map: tuple[tuple[str, tuple[str, ...]], ...]

    def event_aliases_for(self, primary_event: str) -> tuple[str, ...]:
        for src, aliases in self.event_map:
            if src == primary_event:
                return aliases
        return ()

    def event_for(self, primary_event: str) -> str | None:
        aliases = self.event_aliases_for(primary_event)
        return aliases[0] if aliases else None

    def registration_path(self, companion_root: Path) -> Path:
        return companion_root / self.registration_relpath


@dataclass(frozen=True)
class HarnessLayout:
    """Everything harness-specific about a capture-hook install.

    ``settings_file=None`` describes a scripts-only harness (no JSON settings
    merge) — the reason the settings logic is an adapter, not a Claude
    assumption.  ``hooks_dir``/``settings_file`` are install-root-relative.

    ``absolute_command`` registers the script's ABSOLUTE path (Codex runs the
    command from the session's cwd, so a relative path never resolves);
    ``matcher`` is False for a harness whose event entry is a bare group with
    no ``matcher`` key (Codex's nested shape).  Both default to the Claude
    shape so the existing layout is untouched.

    ``root_env`` declares the env var a harness resolves its install root
    through when the caller passes NO explicit directory (``root_home_default``
    is the ``$HOME``-relative fallback).  Codex reads its hooks ONLY from
    ``$CODEX_HOME``; Cursor has NO config-dir env var (verified — the string
    ``CURSOR_HOME`` appears nowhere in Cursor 3.20.21's JS bundle, asar or
    binary; it resolves ``pathService.userHome() / ".cursor"``), so the Cursor
    layout declares ``root_env=None`` with ``root_home_default=".cursor"``: a
    HOME-scoped root with no env override.  A layout with NEITHER (Claude)
    keeps the cwd default — Claude's install is project-scoped.  A cwd default
    for a HOME-scoped harness would inspect and "upgrade" a path it never
    reads while the real install stays broken (#3818, #3819).

    ``flat_entry`` selects the settings ENTRY shape.  Claude and Codex nest
    the handler under a matcher group (``{"hooks": [{"type": "command", …}]}``);
    Cursor's ``.cursor/hooks.json`` uses a FLAT script object
    (``{"command": …, "timeout": …}``) and its own validator REJECTS a nested
    entry (``Hook script command must be a string``), which invalidates the
    WHOLE config so Cursor loads no hooks at all — a silent no-capture (#3819).

    ``hook_container`` names the top-level key of the registration document
    whose value maps EVENT → entry list.  Claude, Codex and Cursor all call it
    ``hooks``; Antigravity's ``hooks.json`` is instead keyed by HOOK NAME, so
    OUR registration is a named hook and the event map lives under that name
    (``{"tortoise": {"Stop": [handler, …]}}``). Naming it here is what keeps
    ONE reader (``_entry_command_dicts``/``registered_commands``) and ONE
    writer for both shapes: the named shape differs ONLY in which key the event
    map hangs from, and every consumer that hard-coded ``"hooks"`` would
    silently read the Antigravity document as containing no registrations —
    the "installed but reported absent" class this module exists to remove.

    ``flat_entry_cursor_contract`` declares the two EXTRA requirements Cursor's
    ``hooks.json`` carries ON TOP of the flat entry shape: a top-level
    positive-integer ``version``, and a validator that rejects any entry it
    cannot parse — thereby invalidating the whole file.  Both are Cursor's, not
    the flat shape's: Antigravity is ALSO a flat-handler document and writing
    Cursor's ``version`` key into it would add a top-level key Antigravity reads
    as a hook definition.  Declared, never inferred from ``flat_entry``, so a
    third flat harness cannot inherit Cursor's file format by accident.
    """

    harness: str
    hooks_dir: str
    scripts: tuple[HookScriptSpec, ...]
    settings_file: str | None = None
    absolute_command: bool = False
    matcher: bool = True
    root_env: str | None = None
    root_home_default: str | None = None
    flat_entry: bool = False
    #: The top-level key of the registration document whose value is the
    #: event → entry-list map. ``"hooks"`` for Claude/Codex/Cursor; Antigravity
    #: keys its document by HOOK NAME, so ours lives under ``"tortoise"``.
    hook_container: str = "hooks"
    #: Cursor's TWO extra flat-document requirements (a positive-integer
    #: ``version`` and a validator that invalidates the whole file on one bad
    #: entry). Declared, never inferred from ``flat_entry`` — see the class
    #: docstring: Antigravity is a flat-handler document WITHOUT them, and
    #: writing ``version`` into it would add a key it reads as a hook.
    flat_entry_cursor_contract: bool = False
    #: Whether this harness's SHIPPED hooks write a local ``hook-run``
    #: observation (``~/.tortoise/hook-runs/<harness>.json``) when they run.
    #: Only the Claude ``session-start.sh`` seam does (#3797): the reader
    #: (``tortoise hooks status``) must not render an absence-of-observation
    #: for a harness whose hooks structurally never write one — that would be
    #: the same "assert what was not observed" defect this record exists to
    #: remove, wearing a new surface.  A harness adopts the record by adding
    #: the write to its own hook and flipping this flag, not by the reader
    #: guessing.
    writes_hook_run: bool = False
    #: The subdirectory a WORKSPACE-scoped install lives under, when the harness
    #: has one. Antigravity reads project hooks from
    #: ``<workspace>/.agents/hooks.json`` (docs ``antigravity.google/docs/hooks``),
    #: so an explicit ``--dir`` naming the workspace must resolve to
    #: ``<workspace>/.agents`` — see :func:`workspace_scope_root`. ``None`` (every
    #: other layout) means ``--dir`` IS the root.
    workspace_subdir: str | None = None
    #: Optional secondary registration file targeting the same installed hook
    #: scripts in a different harness's schema (e.g. Grok Build CLI, #17287).
    companion: CompanionHookTarget | None = None

    def hooks_root(self, root: Path) -> Path:
        return root / self.hooks_dir

    def settings_path(self, root: Path) -> Path | None:
        return (root / self.settings_file) if self.settings_file else None


def _spec_windows_command(layout: HarnessLayout, spec: HookScriptSpec,
                          root: str | os.PathLike[str] | None) -> str | None:
    """The ``commandWindows`` value for a seam with a PowerShell companion.

    Codex documents ``commandWindows`` as an optional Windows-only override on a
    command handler; the value is the registered ``powershell.exe`` invocation
    naming the installed companion script by ABSOLUTE path (Codex runs a hook
    from the session cwd).
    """
    if spec.windows_name is None or root is None:
        return None
    installed = layout.hooks_root(Path(root)) / spec.windows_name
    return (f'powershell.exe -NoProfile -ExecutionPolicy Bypass '
            f'-File "{installed}"')


def _spec_command(layout: HarnessLayout, spec: HookScriptSpec,
                  root: str | os.PathLike[str] | None) -> str:
    """The command string an entry for ``spec`` must carry under ``layout``.

    Claude's is the root-relative ``rel_command``; a harness with
    ``absolute_command`` (Codex) needs the script's absolute path, quoted the
    ONE way the installer quotes it (``shlex.quote``) so the drift detector,
    ``upgrade`` and ``capture_install._install_home_scoped`` agree
    byte-for-byte. Appends ``spec.command_args`` when declared (#15816).
    """
    if not layout.absolute_command or root is None:
        base = spec.rel_command
    else:
        base = shlex.quote(str(layout.hooks_root(Path(root)) / spec.name))
    if spec.command_args:
        return " ".join([base, *(shlex.quote(a) for a in spec.command_args)])
    return base


def _command_is_simple(tokens: list[tuple[str, bool, bool]]) -> bool:
    """True when ``_split_command`` tokens represent a single simple command
    (no unquoted shell separators, pipes, redirects, or subshells)."""
    for tok, quoted, _lead_lit in tokens:
        if quoted:
            continue
        if tok in _SEPARATORS or any(ch in tok for ch in "<>|;&`()"):
            return False
    return True


def _repair_command_args(command: str, spec: HookScriptSpec) -> str | None:
    """If ``command`` is a simple invocation of ``spec`` missing ``spec.command_args``,
    return the repaired command string; otherwise return ``None`` (no change or
    compound command left untouched, #15816)."""
    if not spec.command_args or not isinstance(command, str):
        return None
    tokens = _split_command(command)
    if not tokens or not _command_is_simple(tokens):
        return None
    raw_args = [tok for tok, _q, _l in tokens]
    n_args = len(spec.command_args)
    if len(raw_args) >= n_args + 1 and tuple(raw_args[-n_args:]) == spec.command_args:
        return None
    return " ".join([command.rstrip(), *(shlex.quote(a) for a in spec.command_args)])


_CLAUDE_HOOKS_DIR = ".claude/hooks"


def _claude_layout() -> HarnessLayout:
    return HarnessLayout(
        harness="claude",
        hooks_dir=_CLAUDE_HOOKS_DIR,
        settings_file=".claude/settings.json",
        # #3797: the Claude session-start hook writes the local hook-run
        # observation, so `hooks status` MAY render it for claude — and only
        # for claude (see HarnessLayout.writes_hook_run).
        writes_hook_run=True,
        scripts=(
            HookScriptSpec(
                "session-start.sh", "SessionStart", 60,
                f"{_CLAUDE_HOOKS_DIR}/session-start.sh",
                capability="both",
            ),
            HookScriptSpec(
                "session-end.sh", "SessionEnd", 60,
                f"{_CLAUDE_HOOKS_DIR}/session-end.sh",
                capability="capture",
            ),
            # #3963: the CHEAP per-turn capture. Capture used to happen only at
            # SessionEnd, which is cancelled at its ~1.5s default (#3754) and
            # does not fire at all on a kill — so an interrupted session filed
            # nothing. This hook spools the transcript locally (no network) at
            # every user prompt; the filing is deferred to the SessionStart
            # drain / the SessionEnd final flush.
            HookScriptSpec(
                "session-turn.sh", "UserPromptSubmit", 30,
                f"{_CLAUDE_HOOKS_DIR}/session-turn.sh",
                capability="capture",
            ),
            # #15816: per-turn automatic memory injection wired by default on
            # `tortoise install claude` / `tortoise onboard --harness claude`.
            HookScriptSpec(
                "volunteer-turn.sh", "UserPromptSubmit", 10,
                f"{_CLAUDE_HOOKS_DIR}/volunteer-turn.sh",
                capability="inject",
                optional_on_upgrade=True,
                command_args=("claude",),
            ),
        ),
    )


def _cursor_layout() -> HarnessLayout:
    """The Cursor seam as a layout (#3819, extended by #2122).

    Cursor reads hook registrations from ``~/.cursor/hooks.json`` (verified
    against the installed bundle: ``CursorHooksService`` resolves
    ``pathService.userHome() / ".cursor" / "hooks.json"``, and there is NO
    config-dir env var — ``CURSOR_HOME`` appears nowhere in the app bundle);
    a project-local ``<repo>/.cursor/hooks.json`` is gated on workspace trust
    and fires nothing when untrusted, so the HOME-scoped registration is the
    reliable one.  Its entry is a FLAT ``{"command": …, "timeout": …}``
    object (``flat_entry``), the script is registered by ABSOLUTE path (the
    command runs from the hook cwd, not the install dir), and there is no
    matcher key.  ``sessionEnd`` is an IDE-only event: Cursor's docs state
    cloud agents have no editor-lifetime session boundary.

    TWO scripts, because Cursor's seam has two jobs (#2122):

    * ``sessionEnd`` — the capture half (#3819): file the session.
    * ``sessionStart`` — the injection half (#2122): Cursor's ONE push seam.
      ``sessionStart`` is the only Cursor event whose output contract carries
      ``additional_context`` (the cold-context digest). Its per-turn event,
      ``beforeSubmitPrompt``, can observe/block a prompt but cannot inject
      (verified against Cursor's hook reference 2026-10-11), so the shared
      per-turn reflex is deliberately NOT registered here — claiming it would
      be claiming an unshipped seam.

    This second script is the SEVENTH copy of the HOME-scoped local-state
    derivation whose claude twin is ``claude-hooks/session-start.sh`` — that
    copy's comment no longer restates the count, so a count note cannot itself
    red an already-installed host as "local edit" (see ``detect_install``'s
    byte comparison).  TWO of the seven drop a trailing ``/.`` — the claude
    helper and this one — so a ``TORTOISE_IMPORT_RECEIPT_DIR`` ending in
    ``/.`` still splits them from the five copies that do not; that residual
    is the #4373 duplication, tracked in #5503.

    ``timeout`` is declared for NEITHER script.  Cursor's hook reference DOES
    document the unit — ``timeout number ... Execution timeout in seconds`` —
    but the kill semantics for a fire-and-forget ``sessionStart`` are not
    documented, and Cursor's own default applies when the key is absent.  The
    verified-current install (what Cursor 3.20.21 reads today) carries no
    ``timeout`` key, so omitting it inherits that platform default rather than
    pinning a budget we would have to defend; ``None`` is the
    non-speculative choice, and the spec field stays available for the day a
    budget must be pinned (``sessionEnd`` is IDE-only and joined by Cursor's
    shutdown, so neither half needs one today).
    """
    return HarnessLayout(
        harness="cursor",
        hooks_dir="hooks",
        settings_file="hooks.json",
        absolute_command=True,
        matcher=False,
        root_env=None,
        root_home_default=".cursor",
        flat_entry=True,
        # Cursor's two EXTRA file-format requirements (a positive-integer
        # `version`, a validator that invalidates the WHOLE file on one entry it
        # cannot parse). Declared explicitly so a flat-shaped harness that has
        # neither — Antigravity — does not inherit them.
        flat_entry_cursor_contract=True,
        # #17287: Grok Build CLI rejects Cursor's flat hooks.json entries and
        # discovers nested MatcherGroup files under $GROK_HOME/hooks/*.json.
        companion=CompanionHookTarget(
            root_env="GROK_HOME",
            root_home_default=".grok",
            registration_relpath=f"{GROK_HOOKS_SUBDIR}/{GROK_HOOK_FILENAME}",
            event_map=(
                ("sessionEnd", ("SessionEnd", "session_end", "sessionEnd")),
                ("sessionStart", ("SessionStart", "session_start", "sessionStart")),
            ),
        ),
        scripts=(
            HookScriptSpec(
                "tortoise-session-end.sh", "sessionEnd", None,
                "hooks/tortoise-session-end.sh",
                source_subdir="cursor-hooks", source_name="session-end.sh",
                capability="capture",
            ),
            HookScriptSpec(
                "tortoise-session-start.sh", "sessionStart", None,
                "hooks/tortoise-session-start.sh",
                source_subdir="cursor-hooks", source_name="session-start.sh",
                # #16781: the script now carries BOTH halves — memory
                # injection and the SessionStart install-probe beacon — so
                # `record off` keeps it on disk (injection stays live) while
                # flipping capture.harnesses.cursor=false gates the probe.
                capability="both",
            ),
        ),
    )


def _codex_layout() -> HarnessLayout:
    """The Codex capture seam as a layout (#3818) — NOT a fork of the logic.

    Unlike Claude, Codex resolves NO ``timeout`` key (its SessionEnd budget is
    a hard ~1 s the shipped hook detaches past), registers the script's
    ABSOLUTE path (Codex runs the command from the session cwd), and nests the
    handler under a bare ``{"hooks": [...]}`` group with no ``matcher``.
    ``root`` for every ``detect_install``/``upgrade_install`` call is the
    resolved ``$CODEX_HOME`` (``capture_install.codex_home``), where
    ``hooks/`` and ``hooks.json`` live.
    """
    return HarnessLayout(
        harness="codex",
        hooks_dir="hooks",
        settings_file="hooks.json",
        absolute_command=True,
        matcher=False,
        root_env="CODEX_HOME",
        root_home_default=".codex",
        scripts=(
            # #16781: SessionStart install-probe half. Fires the server-visible
            # install beacon (harness + timestamp only) and injects nothing.
            # The Windows PowerShell companion rides via `commandWindows`.
            HookScriptSpec(
                "tortoise-session-start.sh", "SessionStart", None,
                "hooks/tortoise-session-start.sh",
                source_subdir="codex-hooks", source_name="session-start.sh",
                capability="capture",
                windows_source_name="session-start.ps1",
            ),
            HookScriptSpec(
                "tortoise-session-end.sh", "SessionEnd", None,
                "hooks/tortoise-session-end.sh",
                source_subdir="codex-hooks", source_name="session-end.sh",
                capability="capture",
            ),
            # #15816: per-turn automatic memory injection in $CODEX_HOME/hooks.json
            # (the live Codex hook source verified by #3818). Dedicated codex-hooks
            # copy keeps Codex on its own single generation (v5).
            HookScriptSpec(
                "volunteer-turn.sh", "UserPromptSubmit", None,
                "hooks/volunteer-turn.sh",
                source_subdir="codex-hooks", source_name="volunteer-turn.sh",
                capability="inject",
                optional_on_upgrade=True,
                command_args=("codex",),
            ),
        ),
    )


def _antigravity_layout() -> HarnessLayout:
    """The Google Antigravity capture seam as a layout (#15607 stage 2).

    Antigravity reads lifecycle hooks from ``hooks.json`` — GLOBAL
    ``~/.gemini/config/hooks.json`` or WORKSPACE ``<root>/.agents/hooks.json``
    (docs ``antigravity.google/docs/hooks``, read 2026-12-08). The GLOBAL file
    is the one this layout describes as its DEFAULT root: ``root_home_default``
    is ``.gemini/config``, and there is NO config-dir env var (the docs name
    none, unlike Codex's ``$CODEX_HOME``), so ``root_env`` stays ``None``. The
    WORKSPACE form is declared as ``workspace_subdir=".agents"`` so an explicit
    ``--dir`` naming a workspace resolves to ``<workspace>/.agents``
    (:func:`workspace_scope_root`) rather than to the workspace itself — which
    would write a ``hooks.json`` the client never reads (#16017).

    ⛔ THE DOCUMENT IS KEYED BY HOOK NAME, NOT BY EVENT — the one shape fact
    that differs from every sibling seam. ``{"tortoise": {"Stop": [handler]}}``
    is our registration; ``hook_container="tortoise"`` is what makes the ONE
    reader/writer pair (``_entry_command_dicts`` / ``_merge_capture_hooks``)
    find it, and it is also the name Antigravity's ``/hooks`` inspector shows.

    The handlers themselves are FLAT (``{"type": "command", "command": …}``)
    directly under the event key — no matcher group, because for
    ``SessionStart``/``Stop`` the docs say the matcher is ignored and the
    structure is "a list of handlers directly under the event key". The
    command is registered by ABSOLUTE path (the handler runs from the agent's
    ``cwd``, not from the install dir). ⛔ NO ``timeout`` IS DECLARED, for
    Cursor's and Codex's reason: Antigravity's documented default is 30 s and
    both handlers return in milliseconds (they read stdin, hand off to a
    detached worker and exit), so a pinned budget would be a number this repo
    must defend against a client it has never run. ``None`` means "an entry
    WITHOUT a timeout is current, not drift"; the field stays available for the
    day a real budget must be pinned.
    ⛔ It is NOT Cursor's flat contract: Antigravity's document has no
    ``version`` key and no whole-file validator, so
    ``flat_entry_cursor_contract`` stays False. Writing ``version`` into this
    file would define a hook named "version".

    TWO scripts, because both documented events are useful and each carries a
    different half (the same accounting rule as Cursor's #2122 pair):

    * ``Stop`` — the capture half. Its stdout is parsed as JSON, which is why
      the shipped script prints exactly one JSON object and nothing else.
    * ``SessionStart`` — the install-probe half (harness + timestamp, zero
      content): the only SERVER-VISIBLE signal that the seam is installed on
      this machine, since the browser cannot stat the user's filesystem.

    ⚠️ MIXED VERIFICATION (#15607 / #16011 / #16022): the transcript's record
    types (``USER_INPUT`` / ``PLANNER_RESPONSE``), the OAuth leg and lazy tool
    loading were verified on a live macOS session, and ``session_import.parsers``
    maps those records (#16012). The event names, file locations and payload
    field names below come from ``antigravity.google/docs/hooks``, and the
    ``Stop`` stdin payload itself has not been observed on a live run — so the
    seam still reports what it wrote rather than claiming the client connected.
    """
    return HarnessLayout(
        harness="antigravity",
        hooks_dir="hooks",
        settings_file="hooks.json",
        absolute_command=True,
        matcher=False,
        root_env=None,
        root_home_default=".gemini/config",
        flat_entry=True,
        hook_container="tortoise",
        workspace_subdir=".agents",
        scripts=(
            HookScriptSpec(
                "tortoise-session-end.sh", "Stop", None,
                "hooks/tortoise-session-end.sh",
                source_subdir="antigravity-hooks", source_name="session-end.sh",
                capability="capture",
            ),
            HookScriptSpec(
                "tortoise-session-start.sh", "SessionStart", None,
                "hooks/tortoise-session-start.sh",
                source_subdir="antigravity-hooks", source_name="session-start.sh",
                capability="both",
            ),
            # #15820: per-turn automatic memory injection on Antigravity
            # PreInvocation (strictly gated on invocationNum == 0 inside the
            # hook so mid-turn tool loops incur zero graph calls).
            HookScriptSpec(
                "volunteer-turn.sh", "PreInvocation", None,
                "hooks/volunteer-turn.sh",
                source_subdir="antigravity-hooks", source_name="volunteer-turn.sh",
                capability="inject",
                optional_on_upgrade=True,
            ),
        ),
    )


#: Shipped layouts.  Every seam with an installer is registered here, so it
#: is drift-checked and upgradeable like Claude's (#3818, #3819).
HARNESS_LAYOUTS: dict[str, HarnessLayout] = {
    "claude": _claude_layout(),
    "codex": _codex_layout(),
    "cursor": _cursor_layout(),
    "antigravity": _antigravity_layout(),
}


def get_layout(harness: str) -> HarnessLayout:
    try:
        return HARNESS_LAYOUTS[harness]
    except KeyError:
        known = ", ".join(sorted(HARNESS_LAYOUTS))
        raise ValueError(
            f"unknown harness {harness!r} — known layouts: {known}"
        ) from None


def get_layout_optional(harness: str) -> HarnessLayout | None:
    """``get_layout`` for the harnesses that HAVE a shell-hook layout.

    A ``HarnessLayout`` describes where SHELL hooks live: a ``hooks_dir`` to
    derive the ``$(dirname "$0")/../..`` fallback from, a registration file,
    shipped scripts.  A harness that installs a non-shell integration has no
    such layout — ``pi`` ships a TypeScript extension (``tortoise/pi-hooks/
    tortoise-capture.ts``), not a ``session-end.sh``.

    Asking what such a harness's layout is must not be an ERROR, because the
    only question the layout answers here is "does the installed hook need a
    ``hook-src-dir`` record?" — and for a hook that is not a shell script
    there is no ``../..`` fallback, so the answer is simply NO.

    **The ruling is deliberate and it cuts both ways: a harness with no
    shell-hook layout must NOT be handed a fake one.** A layout-shaped
    stand-in would claim a ``hooks_dir`` and a registration file the seam does
    not have, and every layout consumer (``default_root``, ``detect_install``,
    ``upgrade_install``) would then act on paths that do not exist. Such a
    seam is described by :class:`ArtifactContract` instead. Recorded (with the
    ``OVERRIDES:`` marker) on #4680; the number that used to sit here, #4544,
    is a backup issue that does not carry it.
    """
    return HARNESS_LAYOUTS.get(harness)


#: The extension name Pi auto-discovers under ``~/.pi/agent/extensions/``.  It
#: lives HERE because the artifact and its version contract are one fact: the
#: detector must inspect exactly the file the installer writes, and
#: ``capture_install.PI_EXTENSION_NAME`` DERIVES from this declaration so the
#: two can never name different files (#4680).
PI_EXTENSION_NAME = "tortoise-capture.ts"

#: Pi's per-turn READ extension (#2119) — the second artifact ``tortoise
#: install pi`` writes into the same directory.  Declared here for the same
#: reason as ``PI_EXTENSION_NAME``: writer (``capture_install._install_pi``),
#: uninstaller (``__main__._uninstall_pi_volunteer``) and the version contract
#: all derive from ONE declaration, so no consumer can name a file the
#: installer does not write.
PI_VOLUNTEER_EXTENSION_NAME = "tortoise-volunteer.ts"

#: The OpenClaw seam (#2120): a plugin DIRECTORY, not a single file.  The
#: directory name is the manifest `id` (OpenClaw's own identity rule), and the
#: entry file is the one `package.json#openclaw.extensions` declares.  Declared
#: HERE for the same reason as ``PI_EXTENSION_NAME``: the version contract's
#: detector must inspect exactly the file the installer writes, so writer and
#: reader read one declaration (#4680).
OPENCLAW_PLUGIN_DIRNAME = "tortoise"
OPENCLAW_ENTRY_NAME = "index.mjs"

#: The Hermes seam (#15545 stage 2): a plugin DIRECTORY, like OpenClaw's —
#: ``<hermes home>/plugins/tortoise-volunteer/`` holding ``plugin.yaml`` and
#: ``__init__.py``. Declared HERE for the same reason as the OpenClaw pair: the
#: version contract's detector must inspect exactly the file the installer
#: writes, so writer and reader read one declaration (#4680). The directory
#: name is also the manifest ``name``, which is what `hermes plugins enable`
#: takes.
HERMES_PLUGIN_DIRNAME = "tortoise-volunteer"
HERMES_ENTRY_NAME = "__init__.py"


@dataclass(frozen=True)
class ArtifactContract:
    """A shipped capture seam that is NOT a shell hook.

    ``HarnessLayout`` describes a hooks *directory* plus a registration *file*
    — neither of which a non-shell seam has, and the no-fake-layout ruling
    documented on :func:`get_layout_optional` says inventing one for it is
    wrong.  What the VERSION CONTRACT needs from such a seam is the shipped
    artifact, the name it installs under, and the root it installs into, so
    that is all this carries; the marker's comment prefix is the READER's
    business (``read_hook_version`` accepts a shell ``#`` or a TS ``//``
    column-0 marker), never restated per artifact.

    ``root_relpath`` is here so the module that OWNS the contract also owns
    where the seam lives: without it every consumer re-hardcodes the harness
    (``session_verify`` and ``doctor`` each hardcoded ``pi_home``), so a second
    artifact seam would be probed at Pi's path — the same silent-omission
    class this registry exists to remove (#4680 review).

    This is deliberately NOT a ``HarnessLayout`` and must never grow into one:
    a layout-shaped stand-in would claim a ``hooks_dir`` and a registration
    file the seam does not have, which is the exact fake that ruling rejects.
    """

    harness: str
    source: Path
    install_name: str
    #: Directory the artifact installs into, RELATIVE to ``$HOME``.
    root_relpath: Path
    #: The harness's own state-directory environment variable, when it has one
    #: (OpenClaw's ``OPENCLAW_STATE_DIR``).  ``None`` for a harness with no env
    #: override (Pi).  The variable relocates the seam's OWN state directory —
    #: ``root_relpath``'s FIRST component — so an install that ignored it would
    #: write where the harness never looks and report success (#2120).  This is
    #: the artifact peer of ``HarnessLayout.root_env``, resolved with the same
    #: rules (tilde-expanded; a relative value anchored at ``home``).
    root_env: str | None = None
    #: (#2119) The READ half's artifact, when the seam has one, installed as a
    #: SIBLING of ``source`` in the same root.  Deliberately NOT part of what
    #: ``detect_artifact_install`` inspects: a user who installed only the
    #: capture half has no drift, and grading its absence would manufacture a
    #: blocking finding for an OPTIONAL seam.  It joins the ONE contract number
    #: instead (:func:`contract_version_for`), which is the defect this field
    #: exists to catch — a half-upgraded pair whose two files declare different
    #: generations, silently half-working.
    volunteer_source: Path | None = None


def _pi_extensions_relpath() -> Path:
    """`getAgentDir()/extensions`, home-relative ONLY when the env value is.

    A `~`-rooted (or unset, i.e. the documented default) value is home-relative by
    definition, so the relpath is too. An ABSOLUTE `PI_CODING_AGENT_DIR` is
    env-authoritative and the relpath stays absolute — see the guard below.

    ⛔ THIS RUNS AT IMPORT TIME and so it must NOT raise. The module builds
    `ARTIFACT_CONTRACTS` at module scope, i.e. before any command has decided it needs pi
    at all, and `Path.home()` raises `RuntimeError` when `HOME` is unset-and-unresolvable
    or names a value `~` cannot expand to. Measured before this guard, on this tree:
    `HOME='~' python -c "import tortoise.hook_install"` raised `Could not determine home
    directory.`, which took every `hooks status --dir …` path down with it — an explicit
    `--dir` must keep `HOME` IRRELEVANT, and a refusal must be a POPULATED error rather
    than a traceback (`tests/test_capture_install.py`'s three `…unresolvable_home…`
    contracts). `main` did not have this failure mode: its contract carried the literal
    `Path(".pi") / "agent" / "extensions"`, so it never touched `HOME`.

    The fallback is that same documented default: with no resolvable home, pi's seam is
    declared relative to whatever home a caller supplies, and any command that genuinely
    cannot proceed reports it through its own populated error.
    """
    try:
        from tortoise.mcp_selfcheck import _pi_agent_dir, _pi_agent_dir_is_known
    except Exception:            # pragma: no cover - import cycle would be a bug, not a path
        return Path(".pi") / "agent" / "extensions"
    try:
        resolved = _pi_agent_dir()
    except RuntimeError:
        # `Path.home()` could not resolve: declare the documented default rather than
        # aborting the import of the whole module.
        return Path(".pi") / "agent" / "extensions"
    # ⛔ AN ABSOLUTE `PI_CODING_AGENT_DIR` MUST STAY ABSOLUTE (round 6, P2). Relativising
    # EVERY resolved dir against this process's home made the seam home-relative whenever
    # the env value merely HAPPENED to sit under `$HOME`: measured with
    # `PI_CODING_AGENT_DIR=<home>/custom/agent`, the relpath came back
    # `custom/agent/extensions`, so `artifact_root("pi", <other home>)` answered
    # `<other home>/custom/agent/extensions` — a directory pi never reads — while the SAME
    # value outside home kept its absolute path and WAS honoured. Two halves of one rule
    # disagreeing is the #14904 shape: the seam lands where no running loader looks, and
    # the caller that supplies a home (`install_capture(..., home=…)`,
    # `session_verify.resolve_install_root`) is exactly the caller that cannot see it.
    # Only a `~`-rooted value (and the unset default) is home-relative by definition.
    env = os.environ.get("PI_CODING_AGENT_DIR")
    home_relative = not env or env == "~" or env.startswith("~/")
    if home_relative or not _pi_agent_dir_is_known():
        try:
            return resolved.relative_to(Path.home()) / "extensions"
        except (ValueError, RuntimeError):
            pass
    return resolved / "extensions"      # absolute: an env-authoritative install path


def _pi_artifact_contract() -> ArtifactContract:
    """Pi's seam — the TypeScript extension installed at
    ``~/.pi/agent/extensions/tortoise-capture.ts`` (#3575)."""
    #: (#2119) The read half ships as its own extension file: Pi loads every
    #: top-level file under ``~/.pi/agent/extensions/`` as an INDEPENDENT
    #: extension, and folding the two halves into one file would make an
    #: `install pi` that a user ran for capture silently start injecting
    #: context too — an exposure change nobody asked for.  Two files, one
    #: install command, one contract number.
    return ArtifactContract(
        harness="pi",
        source=Path(__file__).resolve().parent / "pi-hooks" / PI_EXTENSION_NAME,
        install_name=PI_EXTENSION_NAME,
        # ⛔ pi's extension root is `join(getAgentDir(), "extensions")`, so
        # `PI_CODING_AGENT_DIR` moves it (`dist/config.js::getAgentDir`). A hardcoded
        # `.pi/agent/extensions` installed the seam where pi does not look — `onboard`
        # reported it installed while the env-named agent dir stayed empty. `.relative_to`
        # of the resolved dir gives the relpath whose expansion is that dir.
        root_relpath=_pi_extensions_relpath(),
        volunteer_source=(Path(__file__).resolve().parent / "pi-hooks"
                          / PI_VOLUNTEER_EXTENSION_NAME),
    )


def _openclaw_artifact_contract() -> ArtifactContract:
    """OpenClaw's seam — the native plugin installed at
    ``~/.openclaw/extensions/tortoise/`` (#2120).

    ``install_name`` is deliberately the plugin's ENTRY file
    (``index.mjs``): the contract's readers (``detect_artifact_install``,
    ``contract_version_for``) compose ``root / install_name`` and read the
    version marker out of THAT file, so naming the entry pins the generation
    of the plugin OpenClaw actually loads.  The manifest
    (``openclaw.plugin.json``), ``package.json`` and ``README.md`` the
    installer also copies are metadata, not the behaviour, and carry no
    marker.

    ``root_relpath`` ends at the PLUGIN DIRECTORY, not at OpenClaw's shared
    ``extensions`` parent: the seam is the plugin, so the contract root is
    the directory whose entry file the version detector grades — the same
    relation Pi's single-file contract expresses with its own basename (the
    registry pins ``source.name == install_name``, which a nested
    ``tortoise/index.mjs`` would break).  ``OPENCLAW_STATE_DIR`` relocates the
    whole state tree, so the state directory is ``root.parent.parent``
    (``.openclaw`` by default, its env override when set) and the contract's
    ``root_env`` resolves through it.
    """
    return ArtifactContract(
        harness="openclaw",
        source=(Path(__file__).resolve().parent / "openclaw-plugin"
                / OPENCLAW_ENTRY_NAME),
        install_name=OPENCLAW_ENTRY_NAME,
        root_relpath=(Path(".openclaw") / "extensions"
                      / OPENCLAW_PLUGIN_DIRNAME),
        root_env="OPENCLAW_STATE_DIR",
    )


def _hermes_artifact_contract() -> ArtifactContract:
    """Hermes' seam — the native Python plugin at
    ``~/.hermes/plugins/tortoise-volunteer/`` (#15545 stage 2).

    ``install_name`` is the plugin's ``__init__.py`` — the module Hermes
    imports when it loads ``plugin.yaml`` — so the contract grades the file
    whose behaviour actually runs, and ``source.name == install_name`` holds
    (the registry pins that relation; a plugin whose entry file were renamed
    would silently drop out of the version contract).

    ``root_relpath`` ends at the PLUGIN DIRECTORY, exactly as OpenClaw's does.
    ``HERMES_HOME`` relocates the whole state tree (config, ``state.db``, the
    ``plugins`` directory), so the contract declares it as ``root_env`` and the
    FIRST component of the relpath is the state directory the variable
    replaces.
    """
    return ArtifactContract(
        harness="hermes",
        source=(Path(__file__).resolve().parent / "hermes-plugin"
                / HERMES_ENTRY_NAME),
        install_name=HERMES_ENTRY_NAME,
        root_relpath=(Path(".hermes") / "plugins" / HERMES_PLUGIN_DIRNAME),
        root_env="HERMES_HOME",
    )


def _artifact_env_base(contract: ArtifactContract,
                       home: Path) -> Path | None:
    """The state directory ``contract.root_env`` relocates the seam to, or
    ``None`` when the variable is unset/blank or the contract declares none.

    Mirrors ``default_root``'s env rules exactly: the value is
    tilde-expanded, and a RELATIVE value is anchored at ``home`` so the root
    is always absolute — a relative env value must never produce a
    cwd-relative install root that ``install`` and ``status`` resolve
    differently (the ``CODEX_HOME=relcodex`` defect, #3818).
    """
    if not contract.root_env:
        return None
    value = os.environ.get(contract.root_env, "").strip()
    if not value:
        return None
    base = Path(value).expanduser()
    if not base.is_absolute():
        base = Path(home).expanduser() / base
    return base


def _artifact_relpath_under_env(contract: ArtifactContract) -> Path:
    """``root_relpath`` with its state-directory component dropped.

    ``root_relpath``'s FIRST component names the harness's own state
    directory (``.openclaw``), whose parent the env variable replaces; what
    remains (``extensions``) is appended to the relocated base.
    """
    parts = contract.root_relpath.parts
    return Path(*parts[1:]) if len(parts) > 1 else Path()


def artifact_root(harness: str, home: Path) -> Path | None:
    """The state-scoped install root for a REGISTERED artifact seam.

    ``None`` for a harness that declares no artifact contract, so a caller can
    tell "no such seam" from "a seam at this path" — the same distinction
    :func:`get_layout_optional` draws for the shell half.

    A contract that declares ``root_env`` (OpenClaw's ``OPENCLAW_STATE_DIR``)
    resolves through it when set, else ``$HOME/<root_relpath>`` — the artifact
    peer of :func:`default_root`, so an install never lands where the harness
    does not look (#2120).
    """
    contract = ARTIFACT_CONTRACTS.get(harness)
    if contract is None:
        return None
    base = _artifact_env_base(contract, Path(home))
    if base is not None:
        return base / _artifact_relpath_under_env(contract)
    # ⛔ pi's root relpath is ENV-DEPENDENT (`PI_CODING_AGENT_DIR`), and the frozen
    # `ARTIFACT_CONTRACTS` entry was computed at import. Derive it here as well as in
    # :func:`artifact_home`, so the two halves of the same invariant cannot disagree:
    # with only `artifact_home` deriving, a `PI_CODING_AGENT_DIR` set AFTER the import
    # gave `artifact_root(...) == <home>/.pi/agent/extensions` while the inverse read
    # the env and returned the wrong base — a `--dir` round trip that #5351 exists to
    # stop, reachable from any caller that resolves pi's path later than module load.
    if harness == "pi":
        return Path(home) / _pi_extensions_relpath()
    return Path(home) / contract.root_relpath


def artifact_home(harness: str, root: str | os.PathLike[str]) -> Path | None:
    """The base an artifact install root is scoped under, or ``None``.

    The INVERSE of :func:`artifact_root`: ``root`` is that base with the
    contract's relpath appended, so the home is the ancestor
    ``artifact_root`` appended to.  ``None`` when ``root`` does not END with
    that relpath, or the harness declares no artifact contract.

    The relpath is the ENV-RELATIVE one when ``root_env`` is set: with
    ``OPENCLAW_STATE_DIR`` active the base is the state directory itself, not
    the user home, and comparing against the un-relocated ``.openclaw/…``
    relpath would report ``None`` for the install the installer just wrote.

    The distinction is LOAD-BEARING, never a best-effort guess: the installer
    is state-scoped (it writes ``<base>/<relpath>``), so a caller that
    derived a base from an unrelated directory would install into a DIFFERENT
    tree while leaving the directory it named untouched (#5351).

    A caller that only grades whatever is AT ``root`` does not need this —
    :func:`detect_artifact_install` falls back to ``root`` itself — so ``None``
    is not an error here; it is "this root is not the contract's root".
    """
    contract = ARTIFACT_CONTRACTS.get(harness)
    if contract is None:
        return None
    # ⛔ pi's root relpath is ENV-DEPENDENT (`PI_CODING_AGENT_DIR`), while the frozen
    # `ARTIFACT_CONTRACTS` entry was computed at import. Deriving it here keeps the
    # inverse consistent with the install even when the env changed after import — which
    # is exactly the case a CLI that reads the env at startup and a test that sets it
    # later both hit.
    if harness == "pi":
        relpath = _pi_extensions_relpath()
        root_path = Path(root)
        absolute = relpath.is_absolute()
        tail = relpath.parts[1:] if absolute else relpath.parts
        if not tail or tuple(root_path.parts[-len(tail):]) != tail:
            return None
        return Path(root_path.anchor) if absolute else root_path.parents[len(tail) - 1]
    if _artifact_env_base(contract, Path.home()) is not None:
        relpath = _artifact_relpath_under_env(contract)
    else:
        relpath = contract.root_relpath
    root_path = Path(root)
    # ⛔ AN ABSOLUTE RELPATH IS ROOTED AT THE FILESYSTEM ANCHOR. pi's agent dir can be
    # relocated outside `$HOME` by `PI_CODING_AGENT_DIR`, and the contract then carries
    # that absolute path — for which the old `parents[len(parts) - 1]` was an IndexError
    # (and the suffix compare could never match, because the anchor is not a path
    # component), so `hooks status` crashed on the very install `onboard` had written.
    # Compare and invert against the relpath's TAIL, anchored at `/`.
    absolute = Path(relpath).is_absolute()
    tail = relpath.parts[1:] if absolute else relpath.parts
    if not tail or tuple(root_path.parts[-len(tail):]) != tail:
        return None
    if absolute:
        return Path(root_path.anchor)
    return root_path.parents[len(tail) - 1]


def artifact_install_scope(harness: str, home: Path) -> Path:
    """A derived install home as a REAL directory a guard can be scoped to.

    :func:`artifact_home` is the exact INVERSE of :func:`artifact_root`, and for an
    ABSOLUTE contract relpath the only base that inverts it is the filesystem ANCHOR
    (``/`` — because ``/ / /a/b/extensions`` is ``/a/b/extensions`` for any base). That
    answer is RIGHT as an inverse and WRONG as a directory, and consumers must not use
    it as one: ``_symlink_escape("/", x)`` can never refuse, because every absolute
    ``x`` has ``/`` among its parents, and ``_symlink_in_path("/", x)`` walks every
    component from the root, so a ``$HOME`` reached through a symlink alias is reported
    as a ``symlinked-install`` on a HEALTHY install.

    A bare anchor is therefore replaced by the SEAM's own directory
    (``artifact_root(harness, home).parent`` — for pi, the agent dir the seam lands in).
    That keeps the refusal (a leaf symlink leaving the seam is still refused, and a
    symlinked ``extensions`` dir is still refused) while staying exactly as broad as the
    seam being guarded, instead of claiming to guard the whole filesystem.

    ONE declaration with three consumers — ``detect_artifact_install``,
    ``capture_install._install_guard`` (hence ``_install_pi``/``assert_seam_target``) and
    the ``hooks upgrade`` CLI — for the same reason ``_install_guard`` itself is one: a
    second derivation is how two halves of one rule come to disagree (#5351, #14904).
    """
    if home.is_absolute() and home == Path(home.anchor):
        # ``artifact_root`` answers ``None`` for a harness that declares no artifact
        # contract (``claude``/``codex``/``cursor``). No production path reaches this
        # with an anchor today — their relpaths are relative, so ``artifact_home`` never
        # answers one — but this is a shared helper, and a future caller must get the
        # unchanged home rather than an ``AttributeError`` out of a guard.
        root = artifact_root(harness, home)
        return root.parent if root is not None else home
    return home


#: Shipped non-shell seams, by harness.  The version contract is the
#: harness-agnostic half of this module: a shell-hook seam answers through
#: ``HARNESS_LAYOUTS``, a non-shell seam through this registry, and the
#: version ACCESSOR (``contract_version_for``) is the same call either way —
#: so ``pi`` is pinned by the same test table as its siblings without a fake
#: layout.  Detection has two siblings instead (``detect_install`` for shell
#: hooks, ``detect_artifact_install`` for artifacts): they cannot share one
#: body because the shell half needs a ``hooks_dir``, a registration file and
#: an exec bit, none of which apply here — so they are kept in lockstep
#: deliberately (same ``read_hook_version``, same ``Finding`` vocabulary),
#: not by delegation (#4680).
ARTIFACT_CONTRACTS: dict[str, ArtifactContract] = {
    "pi": _pi_artifact_contract(),
    "openclaw": _openclaw_artifact_contract(),
    # #15545 stage 2: the Hermes plugin — a directory artifact whose entry file
    # is the module Hermes loads.
    "hermes": _hermes_artifact_contract(),
}


def workspace_scope_root(layout: HarnessLayout,
                         directory: str | os.PathLike[str]) -> Path:
    """The install root an explicit WORKSPACE path denotes for ``layout``.

    A layout that declares ``workspace_subdir`` (Antigravity: ``.agents``)
    reads its project-scoped document from ``<workspace>/<subdir>/hooks.json``,
    so a directory naming the WORKSPACE resolves to ``<workspace>/.agents``.
    Resolving it to ``<workspace>`` itself is not a cosmetic difference: on
    Antigravity it made ``hooks upgrade --dir <repo>`` write ``<repo>/hooks.json``
    plus a ``<repo>/hooks/`` script pair the client never reads, print
    ``✅ … upgraded.``, and leave the real ``.agents`` seam stale — the
    installed-but-reported-present class this module exists to remove (#16054
    review, P1).

    A path that ALREADY ends in the subdirectory is accepted as-is, so pasting
    the resolved root from an install message back into ``--dir`` is not
    double-nested. A layout with no workspace form returns ``directory``
    unchanged. The result is ``~``-expanded and ABSOLUTE, like
    :func:`default_root` — the registered hook command is an absolute path (the
    handler runs from the agent's cwd), so a relative root would register a
    relative command that never resolves.

    ⛔ This is the WORKSPACE resolution and nothing else: it is what the
    `scope="workspace"` WRITERS use, so it must turn ``--dir`` into a workspace
    unconditionally. Round-tripping the layout's own ``$HOME`` root belongs in
    :func:`explicit_dir_root`, which only the READERS call — kept here, it made
    `record on --scope workspace --dir ~/.gemini/config` install the GLOBAL,
    machine-wide recorder for a user who asked for a repo-only one (#16054
    review round 6, P1).
    """
    path = Path(directory).expanduser()
    subdir = layout.workspace_subdir
    if subdir is None:
        return path.resolve()
    # ⛔ CHECK THE `.agents` NAME **BEFORE** RESOLVING SYMLINKS (#16076 review):
    # a symlinked `<repo>/.agents` resolved to its target, whose name is no
    # longer `.agents`, so the seam was re-nested as `<target>/.agents` — the
    # installed hook then derived a different workspace id than the CLI, and
    # `record off`/`--uninstall` could never clear the row it stamped. Keep the
    # caller's lexical seam name while still making the path absolute; the id
    # derivation realpaths anyway (so both spellings still converge). A link
    # whose OWN name is not the subdir but whose TARGET is must still
    # round-trip as the seam, so fall back to the resolved name.
    if path.name == subdir:
        return Path(os.path.abspath(path))
    resolved = path.resolve()
    if resolved.name == subdir:
        return resolved
    return Path(os.path.abspath(path / subdir))


def explicit_dir_root(layout: HarnessLayout,
                     directory: str | os.PathLike[str]) -> Path:
    """The seam root a READER's explicit ``--dir`` denotes for ``layout``.

    Two round trips, both measured as live defects on this seam:

    * ``<workspace>/.agents`` is the seam itself, not a workspace one level up;
    * the layout's OWN ``$HOME``-scoped root (``~/.gemini/config``) stays itself
      — appending ``.agents`` made `hooks upgrade --harness antigravity --dir
      ~/.gemini/config` write ``~/.gemini/config/.agents/…`` it had invented,
      print the success line, and leave the real global seam stale (#16054
      review round 5, P2).

    Only readers use this. A ``scope="workspace"`` WRITER must never silently
    answer the global root — it refuses ``--dir`` equal to it instead
    (``capture_install``'s scope refusal), so "I asked for repo-only" cannot
    become a machine-wide install (#16054 review round 6, P1).
    """
    # Name check BEFORE resolving symlinks, for the same reason as
    # `workspace_scope_root` (#16076 review): a symlinked `.agents` must still
    # round-trip as the seam, not as `<target>/.agents`.
    path = Path(os.path.abspath(Path(directory).expanduser()))
    subdir = layout.workspace_subdir
    try:
        default_global = default_root(layout, Path.home())
        global_root = default_global.resolve()
    except Exception:
        # `default_root` raises on an unresolvable $HOME (a literal `~`, a
        # relative one); that cannot be the row this guard is about, and a
        # failed comparison must not fail the resolution.
        return workspace_scope_root(layout, path)
    # `<global root>/.agents` is NOT a workspace: the only workspace the client
    # reads a `.agents` from is a REPOSITORY's. Treated as a seam it made
    # `hooks upgrade --dir ~/.gemini/config/.agents` "upgrade" a path no client
    # reads while the real global seam stayed stale (#16054 review round 8).
    seam = path.parent if subdir is not None and path.name == subdir else path
    if seam.resolve() == global_root:
        return default_global if default_global.is_absolute() else global_root
    return workspace_scope_root(layout, path)


def default_root(layout: HarnessLayout, home: Path) -> Path:
    """The install root to use when the caller passes no explicit directory.

    Claude's install is project-scoped, so its default is the cwd (``.``).  A
    layout with a HOME-scoped root (``root_env`` and/or ``root_home_default``)
    resolves through the env var when set — Codex's documented
    ``${CODEX_HOME:-$HOME/.codex}`` — else ``$HOME/<root_home_default>``.
    Cursor declares only ``root_home_default=".cursor"`` (no env var; Cursor
    has none), so its root is ``~/.cursor``.  A cwd default for such a harness
    would inspect and "upgrade" the dead project-local path this seam
    replaces, and report success while nothing is captured (#3818, #3819).

    The returned root is ALWAYS absolute and ``~``-expanded.  Returning the
    env value verbatim registered a command the harness could never resolve: a
    literal ``CODEX_HOME=~/.codex`` (a tilde written into a config file is
    never shell-expanded) stayed a literal ``~`` directory, and a relative
    ``CODEX_HOME=relcodex`` registered ``relcodex/hooks/...`` — which the
    harness resolves against the SESSION cwd, so it silently captured nothing
    while ``install`` printed success.  A relative env value is anchored at the
    same HOME-scoped base the documented fallback uses, so the root is
    deterministic and ``install``/``status`` can never disagree (#3818).
    """
    if layout.root_env is None and not layout.root_home_default:
        return Path(".")
    home = Path(home).expanduser()
    env = (os.environ.get(layout.root_env, "").strip()
           if layout.root_env else "")
    root = (Path(env).expanduser() if env
            else home / (layout.root_home_default or ""))
    if not root.is_absolute():
        root = home / root
    if not root.is_absolute():
        # Truly unresolvable (not even the supplied home is absolute) —
        # refuse loudly rather than register a cwd-relative command that
        # the harness will resolve somewhere unknowable.
        raise ValueError(
            f"cannot resolve an absolute install root for the {layout.harness} "
            f"capture hook from home {home!r} — set an absolute HOME"
            + (f" or ${layout.root_env}" if layout.root_env else ""))
    return root


def contract_version(layout: HarnessLayout) -> int | None:
    """The single generation every script in ``layout`` declares.

    Returns ``None`` when any shipped script is unmarkered or the scripts
    disagree — the "one contract, one number" invariant.  A ``None`` here is a
    *repo* defect (pinned by tests), distinct from an installed copy being
    stale.
    """
    versions: set[int | None] = set()
    for spec in layout.scripts:
        versions.add(read_hook_version(spec.source))
        if spec.windows_source is not None:
            versions.add(read_hook_version(spec.windows_source))
    if len(versions) != 1:
        return None
    version = versions.pop()
    return version


def _layout_script_artifacts(layout: HarnessLayout):
    """Yield every (spec, installed_name, shipped_source, is_primary) artifact.

    A seam's primary script comes first, followed by any declared Windows
    companion (``windows_source_name``) installed beside it.  Keeping the
    companion here means detection, upgrade and removal grade the WHOLE
    install contract, not just the POSIX half.
    """
    for spec in layout.scripts:
        yield spec, spec.name, spec.source, True
        if spec.windows_source is not None and spec.windows_name:
            yield spec, spec.windows_name, spec.windows_source, False


def contract_version_for(harness: str) -> int | None:
    """The generation the SHIPPED capture seam for ``harness`` declares.

    The harness-agnostic accessor: a caller never has to know whether the seam
    is a shell hook (answered by ``contract_version`` over a ``HarnessLayout``)
    or a non-shell artifact (answered from :data:`ARTIFACT_CONTRACTS`), so
    ``pi`` is pinned by the SAME test table as its three shell siblings instead
    of falling outside the machinery (#4680).  BOTH seam classes reach this
    version through BOTH surfaces: ``tortoise doctor`` step 7 grades them, and
    ``tortoise hooks status`` reads it for a layout OR (since #5351) an
    artifact harness — the CLI resolves the latter through
    ``ARTIFACT_CONTRACTS`` and prints ``contract vN`` for a Pi seam.

    ``None`` means "no contract is registered for this harness" or "the
    shipped seam declares no readable generation".  The former is the normal
    answer for a harness with no seam.  The latter is a REPO defect pinned by
    tests, never an install's problem — and for a layout it also covers the
    scripts DISAGREEING with each other (``contract_version`` returns ``None``
    then), a check the single-file artifact half has no analogue for.
    """
    layout = HARNESS_LAYOUTS.get(harness)
    if layout is not None:
        return contract_version(layout)
    artifact = ARTIFACT_CONTRACTS.get(harness)
    if artifact is None:
        return None
    sources = [artifact.source]
    if artifact.volunteer_source is not None:
        sources.append(artifact.volunteer_source)
    versions = {read_hook_version(path) for path in sources}
    if len(versions) != 1:
        # The same "one contract, one number" invariant the layout half
        # enforces (:func:`contract_version`): a pair whose two artifacts
        # declare different generations — or one of which is unmarkered — is a
        # REPO defect pinned by tests, never an install's problem.
        return None
    return versions.pop()


@dataclass(frozen=True)
class Finding:
    """One piece of drift (or a note) about an installed layout."""

    kind: str
    detail: str
    script: str | None = None
    event: str | None = None
    #: Blocking findings mean "this install is stale and can be repaired";
    #: non-blocking findings are informational (e.g. installed ahead of source).
    blocking: bool = True
    #: Structured provenance so callers distinguish primary settings findings
    #: from companion registration findings without matching detail text.
    source: Literal["primary", "companion"] = "primary"

    def line(self) -> str:
        icon = "❌" if self.blocking else "⚠️"
        return f"{icon} {self.kind}: {self.detail}"


#: Blocking finding kinds the automated repair CANNOT fix: the installer
#: refuses rather than clobber an unreadable, unsafe or foreign path, so the
#: only correct instruction is the manual one the finding already carries.
#: One declaration, consulted by both surfaces that recommend a repair
#: (``tortoise hooks status`` for shell seams, ``tortoise doctor`` for both
#: classes): a list copied into each caller drifts, and a drifted copy tells
#: the user to run a command that refuses (#4680 review).  Both seam classes
#: share the two structural names; the rest are per-class.
MANUAL_FIX_KINDS = frozenset({
    "unreadable-settings",
    "settings-unreadable-entry",
    "not-a-regular-file",
    "not-executable-symlink",
    "not-readable",
    "foreign-script",
    "foreign-artifact",
})

#: Blocking finding kinds a repair run DOES improve but cannot clear, so the
#: only honest footer is "run it, then decide": merging our registration beside
#: a foreign handler is worth doing, while switching the shared definition on
#: starts that handler — the user's call, never a machine's. Naming them apart is
#: what stops both wrong footers: "a manual fix before upgrade can run" is false,
#: and the plain recommendation LOOPS (upgrade runs, the finding is
#: byte-identical afterwards, and the footer repeats itself) — #15626 review.
PARTIAL_FIX_KINDS = frozenset({
    "settings-hook-disabled-foreign",
})


def is_partial_fix(kind: str) -> bool:
    """Whether a repair run helps with ``kind`` but leaves the decision open."""
    return kind in PARTIAL_FIX_KINDS


def is_manual_fix(kind: str) -> bool:
    """Whether a finding of ``kind`` needs a human fix before any repair run.

    True for :data:`MANUAL_FIX_KINDS` and for every ``symlinked*`` kind.  For
    the SHELL half that is exact: ``upgrade_install`` refuses on any symlink in
    a target path.

    For an artifact seam the same rule is deliberately CONSERVATIVE, and the
    direction matters more than the precision: ``install_capture`` refuses a
    symlinked install ROOT outright, and for a leaf link whether it refuses
    depends on where the link RESOLVES TO (a target outside ``$HOME`` is
    refused, an in-home one is replaced) — which no finding kind expresses.  A
    blocking ``symlinked-artifact`` covers a broken leaf link, which the
    installer does replace, so this predicate can ask for a needless manual
    step.  That is the cheap error: the other one recommends a command that
    fails.  Callers must therefore read ``kind`` only, never "the installer
    will work" (the doctor/status hint wording is scoped accordingly).
    """
    return kind in MANUAL_FIX_KINDS or kind.startswith("symlinked")


#: The installer-command CLAUSES the artifact details embed — the ones a caller
#: must not render while the installer would refuse them (#5351).  Declared
#: beside the details that write them, and matched as CLAUSES rather than as the
#: bare `` `tortoise install <h>` `` token, because a caller matches rendered
#: prose: the token also occurs inside an install PATH (backticks are legal
#: filename characters), and a caller testing for the token alone withholds a
#: `chmod` instruction whose path merely looks like a command — measured, and
#: pinned by
#: ``tests/test_doctor.py::test_doctor_keeps_a_command_free_detail_when_the_path_looks_like_a_command``
#: A caller must ALSO exempt the manual kinds: the ``symlinked-install`` note
#: (also non-blocking) embeds the ``re-run`` clause as the second step of an
#: instruction whose first step is the user's, so its clause must not be read as
#: a bare prescription.
ARTIFACT_INSTALLER_CLAUSES = (
    "reinstall with `tortoise install {harness}`",
    "re-run `tortoise install {harness}`",
)


# ── settings helpers ────────────────────────────────────────────────────


#: Tokens that start a command WITHOUT being the executed program — the NEXT
#: non-option token is in executable position (``bash script.sh``,
#: ``timeout 5 script.sh``).  ``command`` is handled specially (``-v`` is a
#: query).  A backtick starts a command substitution, so the token after it is
#: in executable position.  Membership is tested on the token's BASENAME, so a
#: path-qualified launcher (``/bin/bash``, ``/usr/bin/env``) is recognised the
#: same as the bare name — see :func:`_as_launcher`.
_LAUNCHERS = frozenset({
    "bash", "sh", "zsh", "dash", "ksh", "env", "exec", "nohup", "sudo",
    "time", "timeout", "setsid", "nice", "ionice", "xargs", "firejail",
    "eval", "!", ".", "source", "if", "while", "until", "then", "do",
    "else", "elif", "`",
})

#: Shells whose ``-n``/``--noexec`` flag means "parse only, execute nothing".
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})

#: Shell flags whose NEXT token is a command string to be re-parsed (and thus
#: executed), not an option value.  Only valid for :data:`_SHELLS`: ``sudo -c``
#: is ``--close-from`` (an option VALUE) and must not be recursed into.
_SHELL_COMMAND_FLAGS = frozenset({"-c", "-lc", "-cl", "-ic"})

#: The same question, answered the way bash does: a short-option CLUSTER
#: containing ``c`` (``-ec``, ``-xc``, ``-euc``) is a command string too, and an
#: enumerated set misses every cluster nobody thought of. ``--``-prefixed words
#: are long options and never carry it.  Used by BOTH the ownership predicate and
#: ``_invokes_script``'s recursion, because they must agree: when they did not,
#: `bash -ec "<ours>; theirs"` was certified ours AND read the string's argv0 as
#: the executed command.
_REPARSING_COMMANDS = frozenset({"eval", ".", "source"})


def _is_shell_command_flag(tok: str) -> bool:
    """Whether ``tok`` is a shell flag whose NEXT token is a command string."""
    return tok in _SHELL_COMMAND_FLAGS or (
        not tok.startswith("--") and tok.startswith("-") and "c" in tok[1:])

#: Shell separators that start a new command within a compound command line.
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})

#: Redirection operators.  A bare operator redirects to the NEXT token (not a
#: command); one carrying a filename (``2>/dev/null``) is skipped by itself.
_REDIRECT_OPS = frozenset({
    ">", ">>", "<", "<<", "<>", "&>", "&>>", ">&>", ">|",
    "1>", "1>>", "2>", "2>>", "2>&1", "0<",
})
_REDIRECT_RE = re.compile(r"^[0-9]*(?:&?>>?|&?>&|<>)")

#: Grouping punctuation — a fresh command follows ``(``/``{`` and a command
#: ends at ``)``/``}``.
_GROUP = frozenset({"(", ")", "{", "}"})

#: Options that take a SEPARATE argument, keyed by the launcher's basename —
#: the following token is the option's VALUE, never the executed command.
#:
#: A single flat table cannot be right: ``-n`` is sudo's boolean
#: ``--non-interactive`` flag but nice/ionice/xargs' argument-taking adjustment,
#: and ``-s`` is timeout's ``--signal`` value but sudo's boolean ``--shell``
#: flag.  A flat set therefore makes ``sudo -u <hook>`` and ``sudo -n <hook>``
#: agree when bash disagrees about which token is the command, and the wrong
#: side is a FAIL-OPEN (the hook is never run, yet the matcher says current).
_OPTIONS_WITH_ARG: dict[str, frozenset[str]] = {
    # Shells: ``-c`` (command string) and ``-o``/``-O`` (option name) take a
    # separate word; ``-n`` is the no-execute flag handled above.
    "bash": frozenset({"-c", "-o", "+o", "-O", "+O",
                       "--rcfile", "--init-file"}),
    "sh": frozenset({"-c", "-o", "+o"}),
    "dash": frozenset({"-c", "-o", "+o"}),
    "zsh": frozenset({"-c", "-o", "+o"}),
    "ksh": frozenset({"-c", "-o", "+o"}),
    # env (GNU + BSD): ``-u``/``-C``/``-S``/``-P``/``--argv0`` take a word;
    # ``-i``/``-0``/``-v`` do not.
    "env": frozenset({"-a", "--argv0", "-u", "--unset", "-C", "--chdir",
                      "-S", "--split-string", "-P", "--path"}),
    # sudo: every option that names a user/group/dir/role/host/prompt takes a
    # word; ``-n``/``-s``/``-k``/``-i``/``-E``/``-S``/``-b``/``-A``/``-H`` are
    # booleans.
    "sudo": frozenset({
        "-a", "--auth-type", "-c", "--login-class", "-C", "--close-from",
        "-D", "--chdir", "-g", "--group", "-h", "--host", "-p",
        "--prompt", "-R", "--chroot", "-r", "--role", "-t", "--type",
        "-T", "--command-timeout", "-u", "--user", "-U", "--other-user",
    }),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    # GNU/BSD ``time``: ``-o file``/``--output`` and GNU ``-f``/``--format``
    # take the next word.  ``time`` is a LAUNCHER, so an unlisted argument-
    # taking option (``time -o <hook>``) parsed ``<hook>`` as the timed command
    # and reported a healthy install while BSD time consumed it as the output
    # file and ran nothing.
    "time": frozenset({"-o", "--output", "-f", "--format"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid",
                         "-P", "--pgid", "-u", "--uid"}),
    "exec": frozenset({"-a"}),
    # GNU + BSD xargs: BSD adds ``-J``/``-R``/``-S`` (all take a word) and the
    # optional-argument ``-i``/``-l``/``-e``.  Omitting ``-J``/``-R``/``-S``
    # made ``xargs -J <hook>`` parse ``<hook>`` as the utility and report a
    # healthy install while BSD xargs consumed it as the replacement string.
    "xargs": frozenset({
        "-a", "--arg-file", "-d", "--delimiter", "-E", "--eof", "-i",
        "-I", "--replace", "-J", "-l", "-L", "--max-lines", "-n",
        "--max-args", "-e", "-P", "--max-procs", "--process-slot-var",
        "-R", "-s", "-S", "--max-chars",
    }),
    # Launchers whose option arity is DECLARED even when empty: an explicit
    # table keeps the coverage assertion below honest (every program launcher
    # declares its arity) instead of relying on a missing key defaulting to
    # "nothing takes an argument" — the exact shape that hid ``time -o`` and
    # ``xargs -J``.  ``setsid`` has no documented argument-taking option, but
    # ``-t``/``--wait-timeout`` are listed defensively: real util-linux setsid
    # rejects them (so bash runs nothing) and a future version that accepts
    # them takes a word — either way the hook is not the program.
    "setsid": frozenset({"-t", "--wait-timeout"}),
    "nohup": frozenset(),
    # firejail documents every value-taking option in the ``--opt=value`` form
    # (there is no separate-argument form to skip); its bare long options are
    # boolean.
    "firejail": frozenset(),
}

#: LONG options that are BOOLEAN — they consume no separate argument.  THE
#: ARITY DEFAULT IS "CONSUMES": an option not proved boolean here is assumed
#: to take the following token as its value.  Enumerating argument-taking
#: long options cannot be complete — GNU ``getopt_long`` accepts any
#: unambiguous PREFIX (``--sig`` == ``--signal``), a short option has many
#: long aliases (``env -a`` == ``--argv0``), and builds differ (BSD sudo's
#: ``--login-class``) — and every gap was a FAIL-OPEN (the hook is read as the
#: option's value, bash runs nothing, and the install still reports current).
#: Defaulting the unknown case to "consumes" makes the class safe by
#: construction: a long option can leave the hook in command position only
#: when it is one of these booleans.
_BOOLEAN_LONG: dict[str, frozenset[str]] = {
    "bash": frozenset({
        "--debugger", "--dump-po-strings", "--dump-strings", "--help",
        "--login", "--noediting", "--noprofile", "--norc", "--posix",
        "--protected", "--restricted", "--verbose", "--version",
        "--wordexp",
    }),
    "sh": frozenset({"--help", "--version"}),
    "dash": frozenset({"--help", "--version"}),
    "zsh": frozenset({"--help", "--version", "--no-rcs", "--login",
                      "--interactive"}),
    "ksh": frozenset({"--help", "--version"}),
    "env": frozenset({"--ignore-environment", "--null", "--debug",
                      "--list-signal-handling", "--help", "--version"}),
    "sudo": frozenset({
        "--edit", "--help", "--login", "--list", "--non-interactive",
        "--preserve-env", "--remove-timestamp", "--reset-timestamp",
        "--set-home", "--shell", "--stdin", "--validate", "--version",
    }),
    "timeout": frozenset({"--verbose", "--foreground", "--preserve-status",
                          "--help", "--version"}),
    "nice": frozenset({"--help", "--version"}),
    "ionice": frozenset({"--ignore", "--help", "--version"}),
    "time": frozenset({"--append", "--portability", "--quiet", "--verbose",
                       "--help", "--version"}),
    "xargs": frozenset({"--interactive", "--no-run-if-empty", "--verbose",
                        "--exit", "--open-tty", "--null", "--help",
                        "--version"}),
    "exec": frozenset({"-c", "-l"}),
    "setsid": frozenset({"--ctty", "--fork", "--wait", "--help",
                         "--version"}),
    "nohup": frozenset({"--help", "--version"}),
    "firejail": frozenset({
        "--allow-debuggers", "--allusers", "--apparmor", "--appimage",
        "--build", "--caps", "--debug", "--force", "--help", "--list",
        "--noprofile", "--private", "--quiet", "--top", "--tree",
        "--version", "--x11",
    }),
}

#: SHORT options that are PROVED BOOLEAN — they consume no separate argument
#: AND leave the token that follows them in executable position.  THE ARITY
#: DEFAULT FOR SHORT OPTIONS IS "CONSUMES": a short option (or one letter of a
#: combined cluster) that is not in this table is assumed to take the next
#: token as its VALUE.
#:
#: This is the same design as :data:`_BOOLEAN_LONG`, and for the same reason.
#: Enumerating the ARGUMENT-TAKING short options cannot be complete — ``ksh``'s
#: ``-R file`` / ``-T mask`` and bash-as-``sh``'s ``-O`` were missing from the
#: old per-launcher table — and every gap was a FAIL-OPEN: the hook path was
#: read as the option's value, bash ran nothing, and the install still reported
#: current (the entry kept a stamped ``timeout`` and no real registration was
#: appended).  A false NEGATIVE reports "missing", which only appends a
#: DUPLICATE registration, so the unknown case MUST consume.
#:
#: Only options PROVEN boolean belong here: verified against the tool's own
#: documentation AND, where the tool is installed on the development box,
#: against real bash ground truth (``<launcher> -X <hook>`` actually executes
#: the hook).  An option that is boolean but still does not run the following
#: token — ``bash -s`` (stdin), ``bash -t``/``-D`` (no execution), ``sudo -V``
#: (prints version and exits) — is deliberately ABSENT: treating it as boolean
#: would put the hook back into command position and re-open the class.
#: Under-listing is safe (a duplicate at worst); over-listing is not.
_BOOLEAN_SHORT: dict[str, frozenset[str]] = {
    "bash": frozenset({"-a", "-b", "-e", "-f", "-h", "-i", "-k", "-l",
                       "-m", "-p", "-r", "-u", "-v", "-x", "-B", "-C",
                       "-E", "-H", "-P", "-T"}),
    "sh": frozenset({"-a", "-b", "-C", "-e", "-f", "-i", "-k", "-l",
                     "-m", "-u", "-v", "-x"}),
    "dash": frozenset({"-a", "-b", "-C", "-e", "-f", "-i", "-l", "-m",
                       "-u", "-v", "-x"}),
    "zsh": frozenset({"-a", "-b", "-C", "-D", "-e", "-E", "-f", "-g",
                      "-G", "-h", "-H", "-i", "-I", "-k", "-l", "-L",
                      "-m", "-N", "-p", "-P", "-Q", "-r", "-R", "-T",
                      "-U", "-v", "-w", "-W", "-x", "-X", "-y", "-Y",
                      "-Z"}),
    "ksh": frozenset({"-a", "-b", "-e", "-f", "-h", "-i", "-k", "-l",
                      "-m", "-p", "-r", "-u", "-v", "-x", "-B", "-C",
                      "-E", "-G", "-H"}),
    "env": frozenset({"-i"}),
    "sudo": frozenset({"-A", "-b", "-B", "-E", "-H", "-n", "-P", "-S",
                       "-s"}),
    "timeout": frozenset({"-v"}),
    "time": frozenset({"-a", "-p"}),
    "nice": frozenset(),
    "ionice": frozenset({"-t"}),
    "exec": frozenset({"-c", "-l"}),
    "xargs": frozenset(),
    "setsid": frozenset({"-c", "-f", "-w"}),
    "nohup": frozenset(),
    "firejail": frozenset(),
}

#: Launchers that are shell syntax, not programs, and so cannot have options.
_OPTION_LESS_LAUNCHERS = frozenset({
    "eval", "!", ".", "source", "if", "while", "until", "then", "do",
    "else", "elif", "`",
})

#: Launchers after which the next command word is still looked up in the CURRENT
#: shell, so ``command`` there is the shell BUILTIN and the builtin grammar
#: applies.  ``.``/``source`` are excluded ON PURPOSE: they read the next word as
#: a FILE, so a following ``command`` is a filename, never the builtin.  Shells
#: (``bash``/``sh``/…) and program launchers (``env``/``sudo``/``xargs``/…) also
#: exec a NEW program, which is why bare ``time`` (a reserved word) is handled at
#: its call site rather than here.
_SHELL_KEYWORD_LAUNCHERS = frozenset({
    "eval", "!", "if", "while", "until", "then", "do",
    "else", "elif", "`",
})

#: An environment assignment prefix (``A=/x/y``, ``PATH=$PATH:/bin``).
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: Variables whose VALUE is the project root.  A ``$VAR``-prefixed hook path can
#: only be ours when ``VAR`` is one of these: the value of any other variable is
#: unknowable at classification time, and accepting it by directory suffix judged
#: a FOREIGN hook ours — the timeout was stamped on the foreign entry and the
#: real registration was never added (a silent no-capture, #3864 residual 1).
#: ``$CLAUDE_PROJECT_DIR`` is the form Claude Code documents; ``$PWD`` is the
#: shell's own project-root spelling.
_PROJECT_ROOT_VARS = frozenset({"CLAUDE_PROJECT_DIR", "PWD"})

#: A launcher operand that is a number/duration (``timeout 5``, ``nice -n 7``).
_LAUNCHER_OPERAND_RE = re.compile(r"^[0-9]+(\.[0-9]+)?[smhd]?$")


def _as_launcher(tok: str, quoted: bool = False,
                 root: str | os.PathLike[str] | None = None) -> str | None:
    """The launcher basename for ``tok``, or ``None`` when it is not one.

    ``/bin/sh``, ``/usr/bin/env`` and ``./bash`` exec exactly the program the
    bare name does, so they are launchers too: recognising only the bare name
    made ``/bin/bash <hook>`` look like a foreign entry, which reported a
    working install as ``missing-hook-entry`` and appended a DUPLICATE
    registration (the hook then ran twice per event).

    A QUOTED single word that names a real launcher PROGRAM (``'/bin/bash'``,
    ``'env'``) is also accepted — bash removes the quotes and runs the program
    — but a quoted shell KEYWORD (``'if'``) is a plain command name, not the
    reserved word, so it must not open an operand position.  The final check
    keeps the exact unquoted non-path launchers (``.``, ``!``, ```` ` ````)
    which ``Path`` mangles.

    A PATH-QUALIFIED launcher is accepted only when bash can actually find it.
    A nonexistent path (``./bash``, ``/opt/nope/bash``) runs nothing, so
    recognising it would leave the hook as a mere operand and FAIL OPEN —
    reporting the install current while bash ran nothing.
    """
    name = tok if tok in _LAUNCHERS else Path(tok).name
    if name in _OPTIONS_WITH_ARG:
        if "/" in tok:
            path = Path(tok)
            if not path.is_absolute() and root is not None:
                path = Path(root) / tok
            if not (path.is_file() and os.access(path, os.X_OK)):
                return None
        return name  # a real launcher program: path-qualified and quoted both run it
    if not quoted and tok in _LAUNCHERS:
        return tok   # exact unquoted shell keyword/builtin (never path-qualified)
    return None


def _balanced_parens_end(command: str, start: int, open_len: int,
                        depth: int) -> int | None:
    """End index (exclusive) of a balanced paren group, or ``None``.

    ``open_len`` is the width of the opener (3 for ``$((``, 2 for ``((``) and
    ``depth`` is how many ``(`` that opener contributes.  Used for the two
    ARITHMETIC forms, whose contents are operands, never commands.  Nesting is
    counted so a ``$(…)`` inside closes the right paren; an unterminated group
    is a bash syntax error that executes nothing, reported as ``None``.
    """
    i, n = start + open_len, len(command)
    while i < n:
        ch = command[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _arithmetic_expansion_end(command: str, start: int) -> int | None:
    """End index (exclusive) of the ``$((…))`` opening at ``start``, or None.

    ``$((`` opens an ARITHMETIC expansion — its contents are operands, not
    commands — so ``echo $((<hook>))`` (and ``x=$((<hook>))``) executes
    nothing, while ``echo $(<hook>)`` (single paren: command substitution)
    really does run the hook.
    """
    return _balanced_parens_end(command, start, 3, 2)


def _split_command(command: str) -> list[tuple[str, bool, bool]] | None:
    """Split a shell command into ``(token, quoted, lead_literal)`` triples.

    Unquoted ``(``/``)``/``;``/``&&``/``|``/backtick become their own tokens so
    executable position can be tracked; an unquoted newline is a command
    separator, EXCEPT directly after a separator, where bash CONTINUES the same
    list (``cmd &&\nnext`` is one AND-OR list, not two commands).  A token that
    had ANY quoted span is marked ``quoted`` — a
    quoted ``'('`` or ``';'`` is an ARGUMENT, never a boundary (treating it as
    one is how ``grep -e '(' .claude/hooks/session-end.sh`` was mistaken for an
    executed hook).  ``lead_literal`` is True when the token's FIRST character
    is a ``$`` that bash will NOT expand: either it came from inside SINGLE
    quotes, or it was backslash-escaped INSIDE double quotes.  Such a token is
    a literal filename, never our hook — accepting it judged
    ``'$PWD/.claude/hooks/session-end.sh'`` and ``"\\$PWD/…"`` ours while bash
    ran nothing.  A single ``quoted`` flag cannot tell the expanding spelling
    from the literal one, because ``"$PWD/…"`` DOES expand and both spellings
    arrive here with the quotes stripped.  ``${VAR}`` is consumed atomically
    (its braces are not
    grouping punctuation) and a ``$((…))`` arithmetic expansion is dropped —
    its contents are operands, never executed commands (a ``$(…)`` command
    substitution, by contrast, keeps its ``(`` so its contents are).  Returns
    ``None`` for an unterminated quote or expansion — a command bash would
    reject executes nothing.
    """
    tokens: list[tuple[str, bool, bool]] = []
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c == "\n":
            # A newline directly AFTER an unquoted separator is a CONTINUATION
            # of the same list, not a new command: ``command -v nosuchtool &&\n
            # <hook>`` is the dead ``&&`` RHS, not a fresh executable position.
            # (After a real ``;``/``|``/``&`` the newline is redundant whitespace,
            # so skipping it changes no verdict.)  A newline that ENDS a command
            # (``cmd\nnext``) is still a separator.
            if not (tokens and not tokens[-1][1]
                    and tokens[-1][0] in _SEPARATORS):
                tokens.append((";", False, False))
            i += 1
            continue
        if c.isspace():
            i += 1
            continue
        if c in ";|&":
            if c == "&" and command.startswith("&>", i):
                j = i + 2
                if j < n and command[j] == ">":
                    j += 1  # ``&>>``
                tokens.append((command[i:j], False, False))
                i = j
                continue
            j = i
            while j < n and command[j] in ";|&":
                j += 1
            run = command[i:j]
            if run in _SEPARATORS:
                tokens.append((run, False, False))
            else:
                for ch in run:
                    tokens.append((ch, False, False))
            i = j
            continue
        if c == "(" and command.startswith("((", i):
            # ``((expr))`` is an arithmetic COMMAND: its contents are operands,
            # never commands (the same family as ``$((…))``).  A lone ``(`` —
            # or ``( (`` with a space — is a subshell and stays a boundary.
            j = _balanced_parens_end(command, i, 2, 2)
            if j is None:
                return None  # unterminated ``((`` — bash executes nothing
            i = j
            continue
        if c in "(){}\\`":
            tokens.append((c, False, False))
            i += 1
            continue
        buf: list[str] = []
        quoted = False
        lead_literal = False
        while i < n and not command[i].isspace() and command[i] not in ";|&(){}\\`":
            ch = command[i]
            if ch == "$" and command.startswith("$((", i):
                # Arithmetic expansion: an OPERAND, not a command.  Flush the
                # word so far and DROP the expansion — its contents are never
                # executed (unlike ``$(…)``, whose contents are).
                if buf:
                    tokens.append(("".join(buf), quoted, lead_literal))
                    buf = []
                    quoted = False
                    lead_literal = False
                j = _arithmetic_expansion_end(command, i)
                if j is None:
                    return None  # unterminated ``$((`` — bash executes nothing
                i = j
                continue
            if ch == "'":
                quoted = True
                i += 1
                span: list[str] = []
                while i < n and command[i] != "'":
                    span.append(command[i])
                    i += 1
                if i >= n:
                    return None  # unterminated quote
                i += 1
                if span and not buf:
                    # This span supplies the token's FIRST character, and that
                    # character is single-quoted, so a leading ``$`` is LITERAL.
                    lead_literal = True
                buf.extend(span)
            elif ch == '"':
                quoted = True
                i += 1
                while i < n and command[i] != '"':
                    if command[i] == "\\" and i + 1 < n:
                        # ``\$`` inside double quotes is the LITERAL ``$`` —
                        # bash expands nothing — so a leading escaped ``$``
                        # makes the token a literal filename exactly as a
                        # single-quoted one does.
                        if not buf and command[i + 1] == "$":
                            lead_literal = True
                        buf.append(command[i + 1])
                        i += 2
                    else:
                        buf.append(command[i])
                        i += 1
                if i >= n:
                    return None  # unterminated quote
                i += 1
            elif ch == "$" and i + 1 < n and command[i + 1] == "{":
                j = i + 2
                while j < n and command[j] != "}":
                    j += 1
                buf.append(command[i:j + 1] if j < n else command[i:])
                i = j + 1 if j < n else n
            elif ch == "\\" and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
            else:
                buf.append(ch)
                i += 1
        if buf or quoted:
            tokens.append(("".join(buf), quoted, lead_literal))
    return tokens


def _leading_var(tok: str) -> str | None:
    """The variable a ``$VAR``/``${VAR}``-prefixed token starts with, else None.

    The two spellings are kept apart because the prefix's WIDTH differs: the
    token ``${CLAUDE_PROJECT_DIR}/…`` carries its braces (``_split_command``
    consumes ``${…}`` atomically), so the remainder starts after the ``}``.
    """
    if not tok.startswith("$"):
        return None
    rest = tok[1:]
    if rest.startswith("{"):
        end = rest.find("}")
        return rest[1:end] if end != -1 else None
    j = 0
    while j < len(rest) and (rest[j].isalnum() or rest[j] == "_"):
        j += 1
    return rest[:j] or None


def _dir_suffix_matches(tok: str, hooks_dir: str) -> bool:
    """Directory-suffix fallback, used ONLY when no install root is known.

    An absolute path is never accepted this way: it resolves elsewhere, so a
    suffix match would judge another project's hook ours.
    """
    if os.path.isabs(tok):
        return False
    dir_parts = Path(tok).parent.parts
    want = Path(hooks_dir).parts
    return len(dir_parts) >= len(want) and dir_parts[-len(want):] == want


def _token_is_our_script(tok: str, script_name: str, hooks_dir: str | None,
                         root: str | os.PathLike[str] | None = None,
                         *, lead_literal: bool = False,
                         require_absolute: bool = False) -> bool:
    """True when a single EXECUTED token names our script under ``hooks_dir``.

    ``lead_literal`` says the token's first character is a ``$`` bash does NOT
    expand — it came from inside SINGLE quotes, or it was backslash-escaped
    inside DOUBLE quotes.  bash then reads a literal filename ``$VAR/…``, so
    such a token can never be our hook.

    Basename alone is not enough; the rejected forms are documented in
    :func:`_invokes_script`.

    ``require_absolute`` is the OWNERSHIP-GATE switch (``absolute_command``
    layouts): the handler runs from the AGENT's cwd, not the install root, so a
    relative or ``$VAR``-prefixed token resolves against a directory this
    module cannot know and is therefore never certifiably ours.  Drift
    detection leaves it False — it must still recognise the ``$PWD``/relative
    spellings so it can flag and repair them.
    """
    if Path(tok).name != script_name:
        return False
    if require_absolute and (tok.startswith("$") or not os.path.isabs(tok)):
        return False
    if hooks_dir is None:
        return True
    if tok.startswith("$"):
        if lead_literal:
            # ``'$PWD/.claude/hooks/session-end.sh'`` and ``"\$PWD/…"`` are
            # LITERAL filenames to bash (no expansion), so bash runs nothing
            # while the matcher read them as our registration — the silent
            # no-capture this module exists to prevent.  Only the EXPANDING
            # spellings (``$PWD/…`` / ``"$PWD/…"``) stay ours.
            return False
        # A ``$VAR``-prefixed path is ours only when the variable IS the
        # project root.  An UNKNOWN variable names a path we cannot resolve,
        # and the directory-suffix fallback then judged a FOREIGN hook ours:
        # ``$OTHER_PROJECT/.claude/hooks/session-end.sh`` (bash expands to a
        # path outside this install) stamped the timeout on the foreign entry
        # and suppressed the real registration — a silent no-capture.  Fail
        # CLOSED instead: a false "missing" only appends a duplicate.
        var = _leading_var(tok)
        if var not in _PROJECT_ROOT_VARS:
            return False
        if root is None:
            return _dir_suffix_matches(tok, hooks_dir)
        # The variable expands to the project ROOT, so ``$VAR/rest`` resolves
        # as ``root/rest`` — exactly as a relative path does.
        prefix = "${" + var + "}" if tok.startswith("${") else "$" + var
        candidate = Path(str(root) + tok[len(prefix):])
    elif root is None:
        return _dir_suffix_matches(tok, hooks_dir)
    else:
        # The token must resolve to THIS project's installed hook.  Absolute
        # AND relative paths are compared against ``root/hooks_dir/script`` —
        # suffix-matching a relative path let ``vendor/.claude/hooks/
        # session-end.sh`` (a DIFFERENT file) count as ours, which stamped a
        # timeout on the foreign entry and never registered the real one (a
        # silent no-capture).
        candidate = Path(tok) if os.path.isabs(tok) else Path(root) / tok
    expected = Path(root) / hooks_dir / script_name
    try:
        return candidate.resolve() == expected.resolve()
    except (OSError, ValueError, RuntimeError):
        # NUL byte (ValueError) / symlink loop (RuntimeError) / IO error
        return False


def _invokes_script(command: str, script_name: str,
                    hooks_dir: str | None,
                    root: str | os.PathLike[str] | None = None,
                    *, matched: list[str] | None = None,
                    require_absolute: bool = False) -> bool:
    """True when a command line EXECUTES our script under ``hooks_dir``.

    ``matched``, when given, receives the raw token the classifier resolved as
    our script (the first one, matching this predicate's first-hit semantics).
    It is informational only and does not change the verdict.

    THE RULE: walk the token stream and ask, at each position, whether the token
    that BASH would resolve as an executed command names our hook.  A token is in
    executable position at the start of a command (the first token, after a
    separator/group-open, or inside a command substitution ``$(…)``/backtick);
    after a recognised launcher it remains executable, because a launcher
    (``env``/``sudo``/``timeout``/``bash`` …) runs its first non-option operand.
    Skipped before executable position: a launcher's own options and the separate
    VALUE of any option the launcher's per-launcher table declares argument-taking
    (``sudo -u root cmd``, ``timeout -s KILL 60 cmd``), environment-assignment
    prefixes, redirection operators and their targets, ``timeout``'s numeric
    duration operand, and ``$((…))`` arithmetic contents (operands, never
    commands).  A shell's ``-c`` argument is RECURSED into as a nested command
    line.  A launcher is matched by BASENAME, so ``/bin/sh -c '…'`` behaves as
    ``sh -c '…'``.

    The ``command`` BUILTIN gets its own grammar (``command [-pVv] command
    [arg …]``) only while it is reachable as a builtin: after a program launcher
    (``env``/``xargs``/``bash`` …) the word names an external program, so the
    grammar must not apply.  ``-p`` and any all-``p`` cluster are boolean;
    ``-v``/``-V`` (or any cluster containing one) is a QUERY whose operands are
    arguments; ``--`` ends its options, so the next word is the command NAME
    (``command -- -p <hook>`` executes ``-p``); and any other option is a usage
    error that executes nothing AND carries a proven failure status, so a
    following ``&&`` is skipped while ``||`` runs.  A query's exit status makes
    a following
    ``&&`` (runs when it succeeds) or ``||`` (runs when it fails) conditional,
    with ``!`` inverting the two.  That status is a property of the query's
    OPERAND, so it is decided there: the conditional RHS is ours only when the
    operand resolves to our installed hook (which is what makes ``command -v``
    succeed) and the operator is the one that then runs; an operand whose
    resolution cannot be proved leaves the whole AND-OR list foreign.  A
    boundary that only opens or closes a grouping construct (``(``/``{``, a
    command substitution's ``(``, a backtick, ``)``/``}``) CONTINUES the current
    position, so an RHS bash never entered stays dead inside it —
    ``command -v nosuchtool && ( <hook> )`` (and its ``{ …; }``/``$( … )``/
    backtick/newline-continuation spellings) executes nothing.

    A BARE filename is rejected because it resolves to the project root, and an
    absolute path is accepted only when it resolves to THIS project's hook.  A
    ``$VAR``-prefixed path is accepted only when ``VAR`` is itself the project
    root (``$CLAUDE_PROJECT_DIR``/``$PWD``) AND the ``$`` is EXPANDED — the
    literal spellings (inside single quotes, or backslash-escaped inside double
    quotes) name a file that does not exist, so they are foreign;
    any other variable is foreign,
    because its value is unknowable and a directory-suffix match on it judged a
    FOREIGN hook ours (a silent no-capture).  Each
    false positive would suppress our own registration while reporting a healthy
    install; each false negative appends a DUPLICATE registration.
    """
    tokens = _split_command(command)
    if tokens is None or not tokens:
        return False  # unterminated quote — bash executes nothing
    if not tokens[0][1] and tokens[0][0] in _SEPARATORS:
        return False  # leading separator: a syntax error, nothing executes
    heredoc: str | None = None
    expect_cmd = True
    skip_next = False  # separate argument of an argument-taking launcher option
    skip_operand = False  # redirection target (never a command)
    recurse_next = False  # previous token was ``-c`` (a shell command string)
    launcher_word: str | None = None  # the launcher that governs operands
    # ``command`` is the shell BUILTIN only while the command word is looked up in
    # the CURRENT shell.  After a program launcher (``env``/``sudo``/``xargs``/a
    # shell running a script file) the word ``command`` names an EXTERNAL program
    # and the builtin's grammar must not apply; after a shell keyword it still
    # does.  Reset at every separator/group boundary.
    builtin_reachable = True
    # ``!`` immediately before the ``command`` word negates its exit status, which
    # flips which side of a following ``&&``/``||`` runs.
    command_negated = False
    # The current simple command's ``command -v``/``-V`` QUERY, if any: its exit
    # status makes a following ``&&`` (runs when it succeeds) or ``||`` (runs when
    # it fails) CONDITIONAL.  ``None`` until a query is recognised.
    query: str | None = None  # "plain" | "negated"
    # The query's exit status is a property of its OPERAND, not of the operator,
    # so the operand is classified too.  ``query_operand_pending`` marks the
    # single token that IS that operand, and ``query_list_status`` then carries
    # the status of the current AND-OR list: ``None`` while the list holds no
    # query (a plain ``&&``/``||`` list keeps its pre-existing unconditional
    # re-arm), ``"success"``/``"failure"`` when the query's operand PROVES it,
    # and ``"unknown"`` when it cannot be proved.  A conditional RHS that
    # actually RUNS has an unknowable status, so it resets the list to unknown.
    query_operand_pending = False
    query_list_status: str | None = None
    # The current AND-OR list's RHS was NOT entered (a conditional ``&&``/``||``
    # whose side bash does not take, or a query whose status cannot be proved).
    # ``list_dead`` is scoped to the current grouping level and survives a
    # conditional operator and a boundary OPENER for as long as the branch is
    # not entered; only an unconditional separator starts a fresh, live
    # position.  ``expect_cmd`` alone cannot carry this: a boundary opener must
    # tell "dead list" from "a token like ``$`` merely ended the current
    # command".
    list_dead = False
    # Grouping levels.  ``group_dead`` carries, per level, whether the level
    # itself was entered (``command -v nosuchtool && ( <hook> )`` never enters
    # the group, so EVERY ``;``-separated command inside it is dead too);
    # ``saved_list_dead`` restores the enclosing list's state at the closer and
    # ``open_groups`` matches closers to openers (a backtick is its own closer).
    group_dead: list[bool] = [False]
    saved_list_dead: list[bool] = []
    open_groups: list[str] = []
    for tok, quoted, lead_literal in tokens:
        if heredoc is not None:
            if tok == heredoc:
                heredoc = None
            continue
        if not quoted and (tok in _SEPARATORS or tok in _GROUP
                           or tok == "`"):
            # A QUERY's exit status makes ``&&``/``||`` conditional: ``command -v
            # <hook> && <hook>`` runs the second (the query SUCCEEDS for the hook
            # it names) while ``command -v <hook> || <hook>`` runs NOTHING (bash
            # never reaches the RHS).  ``!`` inverts both.  Re-arming executable
            # position unconditionally judged that dead RHS ours — a fail-open —
            # so the run/skip decision is keyed to which side actually executes.
            # ``;``/``|``/``&`` always re-arm.  A group / command-substitution /
            # backtick boundary is NOT a separator: it CONTINUES the current
            # position, so a conditional RHS that was not entered must stay dead
            # INSIDE it — ``command -v nosuch && ( <hook> )`` (also ``{ …; }``,
            # ``$( … )``, backtick) is a boundary-opener spelling of the same
            # dead RHS, and re-arming there judged it ours while bash never
            # enters the group.
            #
            # The query's exit status belongs to its OPERAND, never to the
            # operator: ``command -v <pathname>`` succeeds because the file
            # exists and is executable, while ``command -v nosuchtool`` FAILS,
            # so that ``&&`` RHS never runs.  Reading success out of the operator
            # alone judged ``command -v nosuchtool && <hook>`` ours — the same
            # silent no-capture.  Only an operand that resolves to OUR installed
            # hook PROVES success (``query_list_status == "success"``); any other
            # operand is unknowable, and an unknown status keeps EVERY
            # conditional RHS of the AND-OR list foreign (fail closed — a false
            # "missing" only appends a duplicate registration).
            # A ``command -v``/``-V``/``-pv`` QUERY whose next token is a
            # boundary has NO operand, and bash's ``command -v`` with no
            # operand exits 0 — the query SUCCEEDS.  Decide the conditional
            # from that instead of leaving it unknowable (which would report a
            # working ``command -v && <hook>`` as foreign).
            if query_operand_pending:
                query_operand_pending = False
                query_list_status = ("failure" if query == "negated"
                                     else "success")
            conditional = tok in ("&&", "||")
            if conditional:
                if query_list_status is None:
                    # No query in this AND-OR list: a plain ``&&``/``||`` keeps
                    # its pre-existing unconditional re-arm.
                    run_rhs = True
                elif query_list_status == "unknown":
                    run_rhs = False
                else:
                    run_rhs = ((tok == "&&")
                               == (query_list_status == "success"))
                # A dead position stays dead: nothing reached through a
                # ``&&``/``||`` of a branch that was not entered can execute.
                run_rhs = run_rhs and not (group_dead[-1] or list_dead)
                if query_list_status is not None and run_rhs:
                    # The RHS ran, but ITS exit status is not known, so the
                    # list's own status is no longer provable.
                    query_list_status = "unknown"
                list_dead = not run_rhs
                expect_cmd = run_rhs
            elif tok in (";", "|", "&"):
                # An UNCONDITIONAL separator starts a fresh command position
                # that always executes — unless the whole enclosing group was
                # never entered, in which case it is dead too.
                list_dead = False
                query_list_status = None
                expect_cmd = not group_dead[-1]
            elif tok in ("(", "{") or (
                    tok == "`" and not (open_groups
                                        and open_groups[-1] == "`")):
                # A group / command-substitution / backtick OPENER does not
                # start a new command position: it CONTINUES the current one, so
                # it is entered only when that position is alive.  When the
                # branch was not entered the whole group is dead, and stays dead
                # across every ``;`` inside it.
                open_groups.append(tok)
                saved_list_dead.append(list_dead)
                group_dead.append(group_dead[-1] or list_dead)
                list_dead = False
                query_list_status = None
                expect_cmd = not group_dead[-1]
            else:
                # A group CLOSER (``)`` / ``}`` / a matching backtick) ends the
                # grouping level and restores the enclosing list's state; a
                # following ``;``/``|``/``&`` re-arms from there.  A closer with
                # no matching opener is the bash syntax error that executes
                # nothing.
                want = "`" if tok == "`" else ("(" if tok == ")" else "{")
                if open_groups and open_groups[-1] == want:
                    open_groups.pop()
                    group_dead.pop()
                    list_dead = saved_list_dead.pop()
                else:
                    list_dead = True
                query_list_status = None
                expect_cmd = not (group_dead[-1] or list_dead)
            skip_next = False
            skip_operand = False
            recurse_next = False
            launcher_word = None
            builtin_reachable = True
            query = None
            query_operand_pending = False
            continue
        if tok.startswith("<<") and not tok.startswith("<<<"):
            heredoc = tok[2:].lstrip("-")
            continue
        if not quoted and (_REDIRECT_OPS.issuperset({tok})
                           or _REDIRECT_RE.match(tok)):
            # A redirection is not a command; a BARE operator redirects to the
            # next token — which is a filename, never an executed command.
            skip_operand = tok in _REDIRECT_OPS
            skip_next = False
            continue
        if skip_operand:
            skip_operand = False
            continue
        if query_operand_pending:
            # The token after a recognised ``command -v``/``-V`` flag is its
            # OPERAND.  ``command -v`` succeeds for a pathname that exists and is
            # executable — which is exactly the case where the operand is OUR
            # installed hook — and fails for a name it cannot resolve.  Only the
            # former is provable here; any other operand leaves the status
            # unknowable, and a conditional RHS behind it is judged foreign.
            query_operand_pending = False
            if _token_is_our_script(tok, script_name, hooks_dir, root,
                                    lead_literal=lead_literal,
                                    require_absolute=require_absolute):
                query_list_status = ("failure" if query == "negated"
                                     else "success")
            continue
        if not expect_cmd:
            continue
        if recurse_next:
            recurse_next = False
            # Trailing tokens after a ``-c`` command string are the child
            # shell's positional args ($0, $1, …), not commands.
            expect_cmd = False
            if _invokes_script(tok, script_name, hooks_dir, root,
                               matched=matched,
                               require_absolute=require_absolute):
                return True
            continue
        if skip_next:
            skip_next = False
            # A launcher option's separate argument is a VALUE, never the
            # executed command (``sudo -u <user>``, ``timeout -s <signal>``,
            # ``bash -o <option-name>``).  Which options take one is decided by
            # the launcher's own table, so nothing here may be executed — the
            # old blanket "if it is our hook, it ran" safety net was the
            # fail-open: it fired for ``sudo -u <hook>`` where bash consumes the
            # path as a username.
            continue
        if not quoted and tok == "command":
            if builtin_reachable:
                command_negated = launcher_word == "!"
                launcher_word = "command"
                continue
            # ``command`` after a PROGRAM launcher (``env -i command …``,
            # ``xargs command …``, ``bash command …``) is an EXTERNAL program
            # name, not the builtin.  Treating it as a plain command word ends
            # this simple command, so the hook that follows cannot be read as
            # executed — bash only runs it where a ``command`` PROGRAM exists on
            # PATH, which the matcher cannot prove.
            expect_cmd = False
            launcher_word = None
            continue
        if not quoted and launcher_word == "command" and tok.startswith("-"):
            # ``command`` is a shell BUILTIN whose grammar is ``command [-pVv]
            # command [arg …]``, so its options are handled here rather than by a
            # per-launcher table (``_OPTIONS_WITH_ARG``/``_BOOLEAN_SHORT`` are
            # keyed to ``_LAUNCHERS``, which holds programs).  ``-p`` is BOOLEAN
            # (use the default PATH) and the command still follows; ``-v``/``-V``
            # is a QUERY; ``--`` ENDS the options; any OTHER option is a usage
            # error that aborts this simple command.  The previous block read only
            # the literal ``-p`` and ``"v" in tok[1:]``, so a ``p``-cluster
            # (``-pp``) fell through to the generic "consumes" default (the hook
            # was read as the consumed value → foreign → DUPLICATE),
            # ``command -- -p <hook>`` read ``-p`` as BOOLEAN (bash resolves it as
            # the command name and runs nothing → silent no-capture), an
            # UPPERCASE cluster (``-pV``) missed the query test, and an invalid
            # option left the hook in executable position — every one a
            # FAIL-OPEN or a duplicate in the direction this module exists to
            # close.
            if tok == "--":
                # ``--`` ends the builtin's options: the NEXT token is the
                # command word, never one of ``command``'s own flags.
                launcher_word = None
                continue
            chars = tok[1:]
            if chars and all(c in "pvV" for c in chars):
                if "v" in chars or "V" in chars:
                    # ``-v``/``-V`` — or ANY cluster containing one — is a
                    # QUERY whose operands are arguments, never executed
                    # commands, for the rest of THIS simple command.
                    expect_cmd = False
                    launcher_word = None
                    query = "negated" if command_negated else "plain"
                    query_operand_pending = True
                    query_list_status = "unknown"
                    continue
                # An all-``p`` cluster (``-p``, ``-pp``, ``-ppp``) is BOOLEAN:
                # the command word still follows.
                continue
            # Not in the builtin's grammar: bash reports ``command: -o: invalid
            # option`` and executes NOTHING for the rest of this simple command.
            # Falling through to the generic "consumes" default swallowed the
            # next token and left the hook in executable position — the
            # FAIL-OPEN direction, not the fail-closed one the old comment
            # claimed.  The usage error is also an EXIT STATUS: a following
            # ``&&`` is skipped and a following ``||`` runs, so the list status
            # is recorded as a proven failure — otherwise the dead RHS of
            # ``command -o X <hook> && <hook>`` was re-armed and read as ours.
            expect_cmd = False
            launcher_word = None
            query_list_status = "failure"
            continue
        launcher = _as_launcher(tok, quoted, root)
        if launcher is not None:
            launcher_word = launcher
            # Bare ``time`` is the shell RESERVED WORD (it runs its command in
            # this shell, so a following ``command`` is still the builtin);
            # ``/usr/bin/time`` and a quoted ``'time'`` are programs that exec a
            # NEW process.
            builtin_reachable = (
                launcher in _SHELL_KEYWORD_LAUNCHERS
                or (launcher == "time" and tok == "time" and not quoted))
            continue
        if (not quoted and launcher_word is not None
                and tok.startswith("-")):
            # A launcher governs this operand position, so an option-looking
            # token here is an OPTION of that launcher.  With NO launcher
            # (``launcher_word is None``) an option-looking token is the
            # command NAME itself — bash reports ``-x: command not found`` —
            # so nothing after it executes: this block is skipped and the
            # token is judged as a command below (which ends the run).
            if launcher_word in _SHELLS and (
                    tok == "--noexec"
                    or (not tok.startswith("--") and "n" in tok[1:])):
                return False  # ``bash -n`` / ``sh -n``: syntax check only
            options = _OPTIONS_WITH_ARG.get(launcher_word, frozenset())
            long_booleans = _BOOLEAN_LONG.get(launcher_word, frozenset())
            short_booleans = _BOOLEAN_SHORT.get(launcher_word, frozenset())
            if launcher_word in _SHELLS and _is_shell_command_flag(tok):
                # A shell's ``-c`` argument is a command STRING to re-parse.
                recurse_next = True
            elif tok == "--":
                pass  # end of options: the NEXT token is the command
            elif "=" in tok:
                pass  # attached value (``--signal=KILL``) consumes no token
            elif tok.startswith("--"):
                if any(o.startswith("--") and o.startswith(tok)
                       for o in options):
                    # GNU getopt_long accepts an unambiguous PREFIX of a long
                    # option (``timeout --sig`` == ``--signal``).
                    skip_next = True
                elif any(b.startswith("--") and b.startswith(tok)
                         for b in long_booleans):
                    pass  # a boolean long option (or its abbreviation)
                else:
                    # UNKNOWN long option: assume it consumes the next token.
                    # Enumerating argument-taking options cannot be complete —
                    # GNU prefixes, short/long aliases, and platform builds
                    # (``sudo --login-class``) — and every gap is a FAIL-OPEN
                    # (the hook is read as the option's value and bash runs
                    # nothing), so the default is the safe direction.
                    skip_next = True
            elif (len(tok) > 1
                    and all(("-" + ch) in short_booleans
                            for ch in tok[1:])):
                pass  # every clustered short option is PROVED boolean
            else:
                # THE SHORT-OPTION ARITY DEFAULT IS "CONSUMES".  A short
                # option (or one letter of a combined cluster) that the
                # launcher's ``_BOOLEAN_SHORT`` table does not PROVE boolean is
                # assumed to take the next token as its VALUE.  Enumerating
                # the argument-taking short options cannot be complete
                # (``ksh -R``/``-T``, bash-as-``sh``'s ``-O``) and every gap
                # was a FAIL-OPEN: the hook was read as the option's value,
                # bash ran nothing, and the install still reported current.
                # A false "missing" only appends a DUPLICATE registration, so
                # the unknown case MUST consume.
                skip_next = True
            continue
        if _ASSIGNMENT_RE.match(tok):
            continue
        if (launcher_word == "timeout" and not quoted
                and _LAUNCHER_OPERAND_RE.match(tok)):
            continue
        expect_cmd = False
        if _token_is_our_script(tok, script_name, hooks_dir, root,
                                lead_literal=lead_literal,
                                require_absolute=require_absolute):
            if matched is not None:
                matched.append(tok)
            return True
    return False


def grok_home(home: Path) -> Path:
    """Resolve Grok Build CLI's config root: ``$GROK_HOME`` when non-empty, else ``<home>/.grok``.

    Mirrors ``xai-dirs`` (``resolve_grok_home_from``): upstream uses a non-empty
    ``GROK_HOME`` verbatim (no whitespace trimming, no ``~`` expansion, and no
    relative anchoring against ``HOME``), so ambiguous values (including ``..``
    parent traversals) are refused explicitly instead of writing to a directory
    Grok Build never scans or creating missing parents that expose existing config.
    """
    raw = os.environ.get("GROK_HOME")
    if raw is not None and raw != "":
        if "\x00" in raw:
            raise ValueError(
                "GROK_HOME contains a NUL byte — set a canonical absolute "
                "$GROK_HOME or unset it"
            )
        if raw != raw.strip() or raw.startswith("~") or not Path(raw).is_absolute():
            raise ValueError(
                "GROK_HOME is not an absolute path — Grok Build uses "
                "$GROK_HOME verbatim without trimming whitespace, expanding '~', "
                "or resolving relative paths against HOME; set an absolute "
                "$GROK_HOME or unset it"
            )
        if ".." in Path(raw).parts:
            raise ValueError(
                "GROK_HOME contains '..' parent traversal — set a canonical "
                "absolute $GROK_HOME or unset it"
            )
        return Path(raw)
    try:
        home_p = Path(home).expanduser()
    except (RuntimeError, OSError, UnicodeEncodeError, ValueError) as e:
        raise ValueError(
            f"cannot resolve an absolute Grok home from home {home!r} "
            "— set an absolute HOME or $GROK_HOME"
        ) from e
    if not home_p.is_absolute():
        raise ValueError(
            f"cannot resolve an absolute Grok home from home {home!r} "
            "— set an absolute HOME or $GROK_HOME"
        )
    # Py3.12 Path.resolve raises RuntimeError on a symlink loop, not OSError;
    # keeping the raw path lets the symlink-component refusal handle it.
    with contextlib.suppress(OSError, RuntimeError):
        home_p = home_p.resolve(strict=True)
    if ".." in home_p.parts:
        raise ValueError(
            f"cannot resolve an absolute Grok home from home {home!r} "
            "— contains unresolved '..' parent traversal"
        )
    return home_p / ".grok"


COMPANION_ROOTS_RELPATH = Path(".tortoise") / "grok-companion-roots.json"
COMPANION_ROOTS_LOCK_RELPATH = Path(".tortoise") / ".grok-companion-roots.lock"
COMPANION_TARGET_LOCK_NAME = ".tortoise-hooks.lock"
_COMPANION_LEDGER_LOCKS_GUARD = threading.Lock()
_COMPANION_LEDGER_LOCKS: dict[
    tuple[int, int, int, tuple[str, ...]] | tuple[int, str],
    threading.RLock,
] = {}
_COMPANION_LEDGER_THREAD_LOCAL = threading.local()


def _real_home_for_companion_root(layout: HarnessLayout, root: Path) -> Path | None:
    """Return resolved ``Path.home()`` when ``root`` names the real home's default install."""
    try:
        raw_home = Path.home()
    except RuntimeError:
        return None
    if not raw_home.is_absolute():
        return None
    try:
        resolved_home = raw_home.resolve(strict=False)
    except (OSError, RuntimeError):
        resolved_home = Path(os.path.abspath(raw_home))
    if (
        layout.root_home_default
        and root.name == layout.root_home_default
        and root.parent.is_absolute()
    ):
        raw_base = root.parent
        try:
            resolved_base = raw_base.resolve(strict=False)
        except (OSError, RuntimeError):
            resolved_base = Path(os.path.abspath(raw_base))
        if (
            raw_base == raw_home
            or resolved_base == resolved_home
            or _same_dir_path(resolved_base, resolved_home)
        ):
            return resolved_home
    try:
        real_default = default_root(layout, raw_home)
    except Exception:
        return None
    if real_default.is_absolute():
        try:
            resolved_root = root.resolve(strict=False)
        except (OSError, RuntimeError):
            resolved_root = Path(os.path.abspath(root))
        try:
            resolved_default = real_default.resolve(strict=False)
        except (OSError, RuntimeError):
            resolved_default = Path(os.path.abspath(real_default))
        if (
            root == real_default
            or resolved_root == resolved_default
            or _same_dir_path(root, real_default)
        ):
            return resolved_home
    return None


def _companion_root(
    layout: HarnessLayout,
    root: Path,
    home: Path | None = None,
) -> Path | None:
    """Resolve ``layout.companion``'s root without leaking explicit ``--dir`` calls.

    When ``home`` is supplied (home-scoped install/remove/status/upgrade),
    delegates to :func:`grok_home` for ``GROK_HOME`` companions so both paths
    share one strict resolver.  When ``home is None`` (explicit ``--dir`` or
    root-only calls), an explicit ``--dir`` naming the REAL home's default-named
    root (e.g. ``~/.cursor``) delegates to :func:`grok_home` as well; any other
    root anchors only beside a default-named absolute ``root`` (never reading
    ambient ``$GROK_HOME``), returning ``None`` otherwise.
    """
    companion = layout.companion
    if companion is None:
        return None
    if home is not None:
        if companion.root_env == "GROK_HOME":
            return grok_home(home)
        try:
            base_home = Path(home).expanduser()
        except (RuntimeError, OSError, UnicodeEncodeError, ValueError) as e:
            raise ValueError(
                f"cannot resolve companion root from home {home!r}"
            ) from e
        if not base_home.is_absolute():
            return None
        with contextlib.suppress(OSError, RuntimeError):
            base_home = base_home.resolve(strict=True)
        if ".." in base_home.parts:
            raise ValueError(
                f"cannot resolve companion root from home {home!r} "
                "— contains unresolved '..' parent traversal"
            )
        return base_home / companion.root_home_default
    real_home = _real_home_for_companion_root(layout, root)
    if real_home is not None and companion.root_env == "GROK_HOME":
        return grok_home(real_home)
    if (
        layout.root_home_default
        and root.name == layout.root_home_default
        and root.parent.is_absolute()
    ):
        base_home = root.parent
        with contextlib.suppress(OSError, RuntimeError):
            base_home = base_home.resolve(strict=True)
        if ".." in base_home.parts:
            raise ValueError(
                f"cannot resolve companion root from {root!r} "
                "— contains unresolved '..' parent traversal"
            )
        return base_home / companion.root_home_default
    return None


def _companion_path_state(
    companion_root: Path,
    comp_path: Path,
) -> tuple[
    Literal["absent", "present", "symlink", "non_dir_ancestor", "error"],
    Path | str | None,
]:
    """Inspect ``companion_root`` and ``comp_path`` via explicit ``os.lstat``.

    Distinguishes absence (``ENOENT``) from inspection errors (e.g. ``EACCES``)
    so Python 3.14's ``Path.exists()``/``is_symlink()`` returning ``False`` on
    permission errors can never silently skip an inaccessible companion root.
    """
    for candidate in (companion_root, comp_path):
        cur = Path()
        for part in candidate.parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except OSError as e:
                if e.errno == errno.ENOENT:
                    break
                if e.errno == errno.ENOTDIR:
                    return "non_dir_ancestor", cur.parent
                if e.errno == errno.ELOOP:
                    return "symlink", cur
                return "error", f"cannot inspect {cur} ({e.__class__.__name__}: {e})"
            if stat.S_ISLNK(st.st_mode):
                if str(cur) in _GROK_SYSTEM_FIRMLINKS:
                    continue
                return "symlink", cur
            if cur != comp_path and not stat.S_ISDIR(st.st_mode):
                return "non_dir_ancestor", cur
    try:
        final_st = os.lstat(comp_path)
    except OSError as e:
        if e.errno == errno.ENOENT:
            return "absent", None
        if e.errno == errno.ENOTDIR:
            return "non_dir_ancestor", comp_path.parent
        if e.errno == errno.ELOOP:
            return "symlink", comp_path
        return "error", f"cannot inspect {comp_path} ({e.__class__.__name__}: {e})"
    if stat.S_ISLNK(final_st.st_mode):
        return "symlink", comp_path
    return "present", comp_path


def _companion_leaf_refusal(path: Path) -> tuple[str, str] | None:
    """Return ``(finding_kind, detail)`` when ``path`` is not a usable regular file."""
    try:
        st = os.lstat(path)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        return (
            "unreadable-settings",
            f"cannot inspect {path} ({e.__class__.__name__}: {e})",
        )
    if stat.S_ISLNK(st.st_mode):
        return (
            "symlinked-settings",
            f"{path} is a symlink — Grok Build rejects symlinked hook paths "
            "(unlink it first, or point $GROK_HOME at the real directory)",
        )
    if not stat.S_ISREG(st.st_mode):
        return (
            "not-a-regular-file",
            f"{path} exists and is not a regular file — move it aside and re-run",
        )
    return None


def _companion_dir_discoverability(
    comp_path: Path,
    *,
    file_present: bool,
    follow_dir_symlink: bool = False,
) -> tuple[Literal["ok", "wrong_case", "duplicate", "unreadable"], str | None]:
    """Verify Grok Build can actually discover ``comp_path`` via ``read_dir``.

    Grok enumerates ``$GROK_HOME/hooks/`` and requires a case-sensitive
    ``.json`` suffix.  A directory with mode ``0311`` (traversable but not
    listable) or an uppercase ``TORTOISE.JSON`` entry on case-insensitive APFS
    lets direct ``lstat``/``open`` succeed while Grok discovers zero hooks.
    """
    hooks_dir = comp_path.parent
    try:
        dir_st = os.stat(hooks_dir) if follow_dir_symlink else os.lstat(hooks_dir)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            return "ok", None
        return (
            "unreadable",
            f"cannot list {hooks_dir} ({e.__class__.__name__}: {e}) — "
            "Grok Build cannot discover hooks without read permission on the hooks directory",
        )
    if not stat.S_ISDIR(dir_st.st_mode):
        return "ok", None
    try:
        entries = os.listdir(hooks_dir)
    except OSError as e:
        return (
            "unreadable",
            f"cannot list {hooks_dir} ({e.__class__.__name__}: {e}) — "
            "Grok Build cannot discover hooks without read permission on the hooks directory",
        )
    want_folded = unicodedata.normalize("NFD", comp_path.name).casefold()
    variants = sorted(
        name
        for name in entries
        if name != comp_path.name
        and unicodedata.normalize("NFD", name).casefold() == want_folded
    )
    # Only Grok-discoverable siblings (`*.json` lowercase suffix) are live;
    # a dormant `TORTOISE.JSON` backup beside canonical `tortoise.json` must
    # not be reported as a duplicate.
    live_variants = [
        name for name in variants if _is_grok_discoverable_json_name(name)
    ]
    if comp_path.name in entries:
        if live_variants:
            return (
                "duplicate",
                live_variants[0] if len(live_variants) == 1 else ", ".join(live_variants),
            )
        return "ok", None
    if len(live_variants) > 1:
        return "duplicate", ", ".join(live_variants)
    if live_variants:
        return "wrong_case", live_variants[0]
    if len(variants) > 1:
        return "duplicate", ", ".join(variants)
    if variants:
        return "wrong_case", variants[0]
    return "ok", None


def _companion_duplicate_message(comp_path: Path, disc_detail: str | None) -> str:
    """Format a refusal/finding message for duplicate case-variant companion files."""
    names = [n.strip() for n in str(disc_detail or "").split(",") if n.strip()]
    if len(names) == 1:
        return (
            f"{comp_path.parent / names[0]} is a distinct case-variant of "
            f"{comp_path} — both files are discoverable by Grok Build; "
            "merge or remove one manually, then re-run"
        )
    paths = ", ".join(str(comp_path.parent / name) for name in names)
    return (
        f"multiple case-variant companion files exist in {comp_path.parent} "
        f"({paths}) — merge or remove duplicates manually, then re-run"
    )


def _is_grok_discoverable_json_name(name: str) -> bool:
    """Match upstream ``xai_grok_config::is_direct_hook_json_name``."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return (
        name.endswith(".json")
        and len(name) > 5
        and not name.startswith(".")
        and not name.endswith(("~", ".swp", ".swo"))
    )


_RUST_WHITESPACE = (
    "\t\n\x0b\x0c\r \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _rust_lines(content: str) -> list[str]:
    """Match Rust ``str::lines()``: split only on ``\\n`` or ``\\r\\n``."""
    if not content:
        return []
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def _known_companion_hooks_sources(
    layout: HarnessLayout,
    root: Path,
    home: Path | None,
    *,
    extra_roots: Iterable[Path] = (),
    recorded_roots: Iterable[Path] | None = None,
) -> tuple[list[Path], list[Path], list[str]]:
    """Return ``(hook_dirs, hook_files, unreadable_sources)`` across Grok roots.

    Includes each root's ``hooks/`` directory plus absolute entries declared in
    ``<root>/hooks-paths`` (matching upstream ``global_hook_sources.rs:494-524``
    and ``discovery.rs:317-359``).
    """
    companion = layout.companion
    if companion is None:
        return [], [], []
    roots: list[Path] = []
    with contextlib.suppress(ValueError):
        resolved = _companion_root(layout, root, home)
        if resolved is not None:
            roots.append(resolved)
    base_home = home if home is not None else _real_home_for_companion_root(layout, root)
    if base_home is not None:
        try:
            default_home: Path | None = Path(base_home).expanduser()
        except RuntimeError:
            default_home = None
        if default_home is not None and default_home.is_absolute():
            with contextlib.suppress(OSError, RuntimeError):
                default_home = default_home.resolve(strict=True)
            roots.append(default_home / companion.root_home_default)
        if recorded_roots is not None:
            roots.extend(recorded_roots)
        else:
            _recorded_roots, _ledger_err = _read_recorded_companion_roots(base_home)
            roots.extend(_recorded_roots)
    roots.extend(extra_roots)
    dedup_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for r in roots:
        norm_r = Path(_normalize_dot_segments(str(r)))
        if norm_r in seen_roots:
            continue
        seen_roots.add(norm_r)
        dedup_roots.append(r)
    dirs: list[Path] = []
    seen_dirs: set[tuple[int, int] | Path] = set()
    files: list[Path] = []
    seen_files: set[tuple[int, int, str] | Path] = set()
    unreadable: list[str] = []
    seen_unreadable: set[str] = set()

    def _add_dir(p: Path) -> None:
        key: tuple[int, int] | Path
        try:
            st_p = os.stat(p)
            key = (st_p.st_dev, st_p.st_ino)
        except OSError:
            key = Path(_normalize_dot_segments(str(p)))
        if key not in seen_dirs:
            seen_dirs.add(key)
            dirs.append(p)

    def _add_file(p: Path) -> None:
        key: tuple[int, int, str] | Path | None = _companion_hardlink_entry_key(p)
        if key is None:
            key = Path(_normalize_dot_segments(str(p)))
        if key not in seen_files:
            seen_files.add(key)
            files.append(p)

    def _add_unreadable(msg: str) -> None:
        if msg not in seen_unreadable:
            seen_unreadable.add(msg)
            unreadable.append(msg)

    for r in dedup_roots:
        hooks_src = companion.registration_path(r).parent
        try:
            hs_st = os.stat(hooks_src)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                _add_unreadable(f"{hooks_src} (unreadable: {e.__class__.__name__})")
        else:
            if stat.S_ISDIR(hs_st.st_mode):
                _add_dir(hooks_src)
            elif stat.S_ISREG(hs_st.st_mode):
                _add_file(hooks_src)
        hp = r / "hooks-paths"
        try:
            hp_st = os.stat(hp)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                _add_unreadable(f"{hp} (unreadable: {e.__class__.__name__})")
            continue
        if not stat.S_ISREG(hp_st.st_mode):
            _add_unreadable(f"{hp} (unreadable: not a regular file)")
            continue
        try:
            fd = os.open(hp, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                _add_unreadable(f"{hp} (unreadable: {e.__class__.__name__})")
            continue
        try:
            fd_st = os.fstat(fd)
        except OSError as e:
            with contextlib.suppress(OSError):
                os.close(fd)
            _add_unreadable(f"{hp} (unreadable: {e.__class__.__name__})")
            continue
        if not stat.S_ISREG(fd_st.st_mode):
            with contextlib.suppress(OSError):
                os.close(fd)
            _add_unreadable(f"{hp} (unreadable: not a regular file)")
            continue
        try:
            with os.fdopen(fd, "rb") as f:
                content = f.read().decode("utf-8")
        except (OSError, UnicodeDecodeError) as e:
            _add_unreadable(f"{hp} (unreadable: {e.__class__.__name__})")
            continue
        for line in _rust_lines(content):
            trimmed = line.strip(_RUST_WHITESPACE)
            if not trimmed or "\x00" in trimmed:
                continue
            cand = Path(trimmed)
            if not cand.is_absolute():
                continue
            try:
                cand_st = os.stat(cand)
            except OSError as e:
                if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                    _add_unreadable(f"{cand} (unreadable: {e.__class__.__name__})")
                continue
            if stat.S_ISDIR(cand_st.st_mode):
                _add_dir(cand)
            else:
                _add_file(cand)
    # Match upstream discovery.rs:369-383: global compatibility SettingsFiles.
    if base_home is not None:
        try:
            compat_home: Path | None = Path(base_home).expanduser()
        except RuntimeError:
            compat_home = None
        if compat_home is not None and compat_home.is_absolute():
            with contextlib.suppress(OSError, RuntimeError):
                compat_home = compat_home.resolve(strict=True)
            primary_norms: set[Path] = set()
            primary_path = layout.settings_path(root)
            primary_norms.add(Path(_normalize_dot_segments(str(primary_path))))
            with contextlib.suppress(OSError, RuntimeError):
                primary_norms.add(
                    Path(
                        _normalize_dot_segments(
                            str(primary_path.resolve(strict=False)),
                        ),
                    ),
                )
            for compat_file in (
                compat_home / ".claude" / "settings.json",
                compat_home / ".claude" / "settings.local.json",
                compat_home / ".cursor" / "hooks.json",
            ):
                cf_norms = {Path(_normalize_dot_segments(str(compat_file)))}
                with contextlib.suppress(OSError, RuntimeError):
                    cf_norms.add(
                        Path(
                            _normalize_dot_segments(
                                str(compat_file.resolve(strict=False)),
                            ),
                        ),
                    )
                is_primary_settings = bool(cf_norms & primary_norms)
                try:
                    cf_st = os.stat(compat_file)
                except OSError as e:
                    if (
                        e.errno not in (errno.ENOENT, errno.ENOTDIR)
                        and not is_primary_settings
                    ):
                        _add_unreadable(
                            f"{compat_file} (unreadable: {e.__class__.__name__})",
                        )
                    continue
                if stat.S_ISREG(cf_st.st_mode):
                    _add_file(compat_file)
    return dirs, files, unreadable


def _known_companion_hooks_dirs(
    layout: HarnessLayout,
    root: Path,
    home: Path | None,
    *,
    extra_roots: Iterable[Path] = (),
) -> list[Path]:
    """Return deduplicated Grok hooks dirs across resolved, default, and recorded roots."""
    return _known_companion_hooks_sources(
        layout, root, home, extra_roots=extra_roots,
    )[0]


def _companion_hardlink_entry_key(comp_path: Path) -> tuple[int, int, str] | None:
    """Return ``(parent_dev, parent_ino, normalized_name)`` for ``comp_path``."""
    try:
        parent_st = os.stat(comp_path.parent)
    except OSError:
        return None
    name = (
        unicodedata.normalize("NFD", comp_path.name).casefold()
        if _is_case_insensitive_fs(comp_path)
        else comp_path.name
    )
    return (parent_st.st_dev, parent_st.st_ino, name)


def _companion_discoverable_hardlink_aliases(
    comp_path: Path,
    st: os.stat_result | None = None,
    *,
    extra_dirs: Iterable[Path] = (),
    extra_files: Iterable[Path] = (),
    unreadable_sources: Iterable[str] = (),
    covered_entries: Iterable[tuple[int, int, str]] = (),
) -> list[str]:
    """Sorted discoverable ``*.json`` names sharing ``comp_path``'s inode.

    Scans ``comp_path.parent`` plus any additional Grok hooks directories in
    ``extra_dirs`` and configured files from ``hooks-paths`` in ``extra_files``.
    External hard-links (outside all known Grok hooks sources) are repairable
    by rewriting ``comp_path`` atomically; discoverable aliases in any known
    Grok hooks source would remain active after rewrite or removal.  Entries
    listed in ``covered_entries`` (canonical non-symlink companion files that
    removal is already clearing in the same transaction) are skipped for
    cross-source scans.  If an extra Grok hooks source cannot be read while
    ``st_nlink > 1``, it is reported as unreadable so callers fail closed.
    Same-directory aliases are returned as basenames; cross-source aliases are
    returned as full paths.
    """
    if st is None:
        try:
            st = os.lstat(comp_path)
        except OSError:
            return []
    if not stat.S_ISREG(st.st_mode) or st.st_nlink <= 1:
        return []
    covered = set(covered_entries)
    self_key = _companion_hardlink_entry_key(comp_path)
    comp_parent_key: tuple[int, int] | None
    try:
        comp_parent_st = os.stat(comp_path.parent)
        comp_parent_key = (comp_parent_st.st_dev, comp_parent_st.st_ino)
    except OSError:
        comp_parent_key = None
    scan_dirs: list[tuple[Path, tuple[int, int] | None]] = [
        (comp_path.parent, comp_parent_key),
    ]
    seen_dirs: set[tuple[int, int] | Path] = {
        comp_parent_key
        if comp_parent_key is not None
        else Path(_normalize_dot_segments(str(comp_path.parent)))
    }
    aliases: list[str] = list(unreadable_sources)
    seen_norm_dirs: set[Path] = {Path(_normalize_dot_segments(str(comp_path.parent)))}
    for extra_dir in extra_dirs:
        norm_extra = Path(_normalize_dot_segments(str(extra_dir)))
        if norm_extra in seen_norm_dirs:
            continue
        try:
            extra_st = os.stat(extra_dir)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                aliases.append(f"{extra_dir} (unreadable: {e.__class__.__name__})")
            continue
        seen_norm_dirs.add(norm_extra)
        if not stat.S_ISDIR(extra_st.st_mode):
            continue
        dir_key = (extra_st.st_dev, extra_st.st_ino)
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        scan_dirs.append((extra_dir, dir_key))

    def _check_alias_candidate(cand: Path, label: str) -> None:
        try:
            target_st = os.stat(cand)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                aliases.append(f"{label} (unreadable: {e.__class__.__name__})")
            return
        if (
            stat.S_ISREG(target_st.st_mode)
            and (target_st.st_dev, target_st.st_ino) == (st.st_dev, st.st_ino)
        ):
            if os.path.islink(cand):
                try:
                    real_key = _companion_hardlink_entry_key(Path(os.path.realpath(cand)))
                except OSError:
                    real_key = None
                if real_key is not None and (real_key == self_key or real_key in covered):
                    return
            aliases.append(label)

    fs_ci = _is_case_insensitive_fs(comp_path)
    self_folded = (
        unicodedata.normalize("NFD", comp_path.name).casefold()
        if fs_ci
        else None
    )
    for idx, (scan_dir, dir_key) in enumerate(scan_dirs):
        is_same_dir = idx == 0
        try:
            entries = os.listdir(scan_dir)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                aliases.append(f"{scan_dir} (unreadable: {e.__class__.__name__})")
            continue
        dir_ci = (
            _is_case_insensitive_fs(scan_dir / comp_path.name)
            if (not is_same_dir and covered)
            else False
        )
        for name in entries:
            if is_same_dir:
                if name == comp_path.name:
                    continue
                if (
                    self_folded is not None
                    and unicodedata.normalize("NFD", name).casefold() == self_folded
                ):
                    continue
            elif covered and dir_key is not None:
                cand_name = (
                    unicodedata.normalize("NFD", name).casefold()
                    if dir_ci
                    else name
                )
                if (dir_key[0], dir_key[1], cand_name) in covered:
                    continue
            if not _is_grok_discoverable_json_name(name):
                continue
            cand = scan_dir / name
            _check_alias_candidate(cand, name if is_same_dir else str(cand))
    for extra_file in extra_files:
        file_key = _companion_hardlink_entry_key(extra_file)
        if file_key is not None and (file_key == self_key or file_key in covered):
            continue
        _check_alias_candidate(extra_file, str(extra_file))
    return sorted(aliases)


def _companion_discoverable_referencing_files(
    layout: HarnessLayout,
    root: Path,
    home: Path | None,
    capture_specs: Iterable[HookScriptSpec],
    *,
    extra_roots: Iterable[Path] = (),
    covered_entries: Iterable[tuple[int, int, str]] = (),
    require_unreadable: bool = False,
    recorded_roots: Iterable[Path] | None = None,
) -> list[str]:
    """Return sorted discoverable Grok hook files still referencing ``capture_specs``.

    Scans every discoverable ``*.json`` under known Grok hooks dirs plus every
    file declared in ``hooks-paths`` regardless of hard-link count, so
    independent copies (e.g. ``backup.json`` or ``extra.cfg``) cannot survive
    removal pointing at deleted scripts.
    """
    if layout.companion is None or not capture_specs:
        return []
    hooks_dir = layout.hooks_root(root)
    any_script_present = any(
        os.path.lexists(hooks_dir / name)
        for spec in capture_specs
        for name in ([spec.name] + ([spec.windows_name] if spec.windows_name else []))
    )
    report_unreadable = any_script_present or require_unreadable
    extra_dirs, extra_files, unreadable_sources = _known_companion_hooks_sources(
        layout, root, home, extra_roots=extra_roots,
        recorded_roots=recorded_roots,
    )
    covered = set(covered_entries)
    referencing: set[str] = set()
    if report_unreadable:
        referencing.update(
            u for u in unreadable_sources if "not a regular file" not in u
        )

    spec_commands: list[tuple[HookScriptSpec, str]] = []
    for spec in capture_specs:
        with contextlib.suppress(ValueError):
            spec_commands.append((spec, _companion_spec_command(layout, spec, root)))
    if not spec_commands:
        return sorted(referencing)

    candidates: list[tuple[Path, Path | None]] = []
    seen_cand_keys: set[tuple[int, int, str] | Path] = set()

    def _add_candidate(cand: Path) -> None:
        covered_target_dir: Path | None = None
        key = _companion_hardlink_entry_key(cand)
        if key is not None:
            if key in covered or key in seen_cand_keys:
                return
            if os.path.islink(cand):
                try:
                    real_path = Path(os.path.realpath(cand))
                    real_key = _companion_hardlink_entry_key(real_path)
                except OSError:
                    real_path = None
                    real_key = None
                if real_key is not None and real_key in covered and real_path is not None:
                    same_parent = False
                    try:
                        c_pst = os.stat(cand.parent)
                        r_pst = os.stat(real_path.parent)
                        same_parent = (c_pst.st_dev, c_pst.st_ino) == (
                            r_pst.st_dev, r_pst.st_ino,
                        )
                    except OSError:
                        same_parent = (
                            _normalize_dot_segments(str(cand.parent))
                            == _normalize_dot_segments(str(real_path.parent))
                        )
                    if same_parent:
                        return
                    # A symlink in another directory resolves relative commands
                    # against cand.parent (config.rs:505, runner_command.rs:182).
                    covered_target_dir = real_path.parent
            seen_cand_keys.add(key)
        else:
            norm = Path(_normalize_dot_segments(str(cand)))
            if norm in seen_cand_keys:
                return
            seen_cand_keys.add(norm)
        candidates.append((cand, covered_target_dir))

    for d in extra_dirs:
        try:
            entries = os.listdir(d)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR) and report_unreadable:
                referencing.add(f"{d} (unreadable: {e.__class__.__name__})")
            continue
        for name in entries:
            if not _is_grok_discoverable_json_name(name):
                continue
            _add_candidate(d / name)
    for f in extra_files:
        _add_candidate(f)

    for cand, covered_target_dir in candidates:
        try:
            st = os.stat(cand)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR) and report_unreadable:
                referencing.add(f"{cand} (unreadable: {e.__class__.__name__})")
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            fd = os.open(cand, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENOTDIR) and report_unreadable:
                referencing.add(f"{cand} (unreadable: {e.__class__.__name__})")
            continue
        try:
            fd_st = os.fstat(fd)
        except OSError as e:
            with contextlib.suppress(OSError):
                os.close(fd)
            if report_unreadable:
                referencing.add(f"{cand} (unreadable: {e.__class__.__name__})")
            continue
        if not stat.S_ISREG(fd_st.st_mode):
            with contextlib.suppress(OSError):
                os.close(fd)
            continue
        try:
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read()
        except OSError as e:
            if report_unreadable:
                referencing.add(f"{cand} (unreadable: {e.__class__.__name__})")
            continue
        cand_data, _cand_refusal, _cand_kind = _parse_grok_settings_bytes(cand, raw)
        if not isinstance(cand_data, dict):
            continue
        cand_hooks = cand_data.get("hooks")
        if not isinstance(cand_hooks, dict):
            continue
        matched_file = False
        for ev_key, groups in cand_hooks.items():
            if ev_key not in _GROK_KNOWN_EVENT_KEYS or not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                children = group.get("hooks")
                if not isinstance(children, list):
                    continue
                for h in children:
                    if not isinstance(h, dict) or h.get("type") != "command":
                        continue
                    cmd = h.get("command")
                    if not isinstance(cmd, str):
                        continue
                    h_env = h.get("env") if isinstance(h.get("env"), dict) else None
                    for spec, expected_cmd in spec_commands:
                        cls_here = _classify_companion_handler_command(
                            cmd,
                            expected_cmd,
                            spec,
                            layout,
                            root,
                            handler_env=h_env,
                            source_dir=cand.parent,
                        )
                        if cls_here == "foreign":
                            continue
                        if covered_target_dir is not None:
                            cls_target = _classify_companion_handler_command(
                                cmd,
                                expected_cmd,
                                spec,
                                layout,
                                root,
                                handler_env=h_env,
                                source_dir=covered_target_dir,
                            )
                            if cls_target == "exclusive":
                                continue
                        referencing.add(str(cand))
                        matched_file = True
                        break
                    if matched_file:
                        break
                if matched_file:
                    break
            if matched_file:
                break
    return sorted(referencing)


def _resolve_companion_ledger_dir(home: Path) -> tuple[Path | None, str | None]:
    """Resolve ``home/.tortoise`` without creating it, following a dir symlink.

    ``os.lstat`` ensures non-directory ``.tortoise`` files and symlink loops
    fail closed before any read, lock, record, or prune touches the ledger.
    """
    if not _is_valid_fs_path_str(str(home)):
        return None, f"invalid home path {home!r}"
    base = Path(home)
    try:
        base = base.resolve(strict=True)
    except (OSError, RuntimeError):
        # Not created yet: still resolve existing ancestors so the path used
        # before and after mkdir is identical (re-entrancy keys the lock on it).
        base = Path(os.path.realpath(base))
    state_dir = base / COMPANION_ROOTS_RELPATH.parent
    try:
        st = os.lstat(state_dir)
    except OSError as e:
        if e.errno == errno.ENOENT:
            return state_dir, None
        if e.errno == errno.ELOOP:
            return None, f"{state_dir} is a symlink loop"
        return None, f"cannot inspect {state_dir} ({e.__class__.__name__}: {e})"
    if stat.S_ISLNK(st.st_mode):
        # `.tortoise` is ordinary state users may symlink into a dotfiles repo;
        # only the ledger and lock FILES themselves must be regular non-symlinks.
        try:
            resolved = state_dir.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            return None, f"cannot inspect {state_dir} ({e.__class__.__name__}: {e})"
        if not resolved.is_dir():
            return None, f"{state_dir} is not a directory"
        return resolved, None
    if not stat.S_ISDIR(st.st_mode):
        return None, f"{state_dir} is not a directory"
    return state_dir, None


def _canonical_lock_key(
    lock_path: Path,
) -> tuple[int, int, int, tuple[str, ...]] | tuple[int, str]:
    """Canonical filesystem-identity key for lock deduplication and ordering."""
    real_str = os.path.realpath(str(lock_path))
    real = Path(real_str)
    tail: list[str] = [real.name]
    anc = real.parent
    while True:
        try:
            st = os.stat(anc)
        except OSError as e:
            if e.errno in (errno.ENOENT, errno.ENOTDIR) and anc.parent != anc:
                tail.append(anc.name)
                anc = anc.parent
                continue
            return (1, real_str)
        except ValueError:
            return (1, real_str)
        if stat.S_ISDIR(st.st_mode):
            ci = _is_case_insensitive_fs(anc)
            folded_tail = tuple(
                unicodedata.normalize("NFD", part).casefold() if ci else part
                for part in reversed(tail)
            )
            return (0, st.st_dev, st.st_ino, folded_tail)
        if anc.parent == anc:
            return (1, real_str)
        tail.append(anc.name)
        anc = anc.parent


def _get_companion_ledger_thread_lock(
    lock_key: tuple[int, int, int, tuple[str, ...]] | tuple[int, str],
) -> threading.RLock:
    with _COMPANION_LEDGER_LOCKS_GUARD:
        lock = _COMPANION_LEDGER_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.RLock()
            _COMPANION_LEDGER_LOCKS[lock_key] = lock
        return lock


@contextlib.contextmanager
def _file_flock_lock(lock_path: Path) -> Iterator[None]:
    """Serialize access on ``lock_path`` across threads and processes (re-entrant)."""
    lock_key = _canonical_lock_key(lock_path)
    thread_lock = _get_companion_ledger_thread_lock(lock_key)
    with thread_lock:
        depths: dict[
            tuple[int, int, int, tuple[str, ...]] | tuple[int, str],
            int,
        ] | None = getattr(
            _COMPANION_LEDGER_THREAD_LOCAL, "depths", None,
        )
        if depths is None:
            depths = {}
            _COMPANION_LEDGER_THREAD_LOCAL.depths = depths
        cur_depth = depths.get(lock_key, 0)
        if cur_depth > 0:
            depths[lock_key] = cur_depth + 1
            try:
                yield
            finally:
                depths[lock_key] = cur_depth
            return
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        else:
            try:
                pre_st = os.lstat(lock_path)
            except OSError as e:
                if e.errno != errno.ENOENT:
                    raise
            else:
                if not stat.S_ISREG(pre_st.st_mode):
                    raise OSError(
                        errno.EINVAL,
                        f"{lock_path} is not a regular file",
                    )
                if pre_st.st_nlink > 1:
                    raise OSError(
                        errno.EINVAL,
                        f"{lock_path} has hard-link aliases "
                        f"(st_nlink={pre_st.st_nlink}) — refusing to use "
                        "hard-linked lockfile",
                    )
        fd = os.open(lock_path, flags, 0o600)
        locked = False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(
                    errno.EINVAL,
                    f"{lock_path} is not a regular file",
                )
            if st.st_nlink > 1:
                raise OSError(
                    errno.EINVAL,
                    f"{lock_path} has hard-link aliases "
                    f"(st_nlink={st.st_nlink}) — refusing to use "
                    "hard-linked lockfile",
                )
            if hasattr(os, "fchmod"):
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
            if os.name == "nt":
                import msvcrt

                if st.st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
            depths[lock_key] = 1
            yield
        finally:
            depths.pop(lock_key, None)
            if locked:
                with contextlib.suppress(OSError):
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


@contextlib.contextmanager
def _companion_ledger_lock(state_dir: Path) -> Iterator[None]:
    """Serialize ledger read-modify-write across threads and processes."""
    with _file_flock_lock(state_dir / COMPANION_ROOTS_LOCK_RELPATH.name):
        yield


@contextlib.contextmanager
def _companion_tx_locks(lock_specs: Iterable[tuple[Path, bool]]) -> Iterator[None]:
    """Acquire ``(lock_path, create_parent_dir)`` locks in canonical sorted order."""
    specs = list(lock_specs)
    for lock_path, create_parent in specs:
        if create_parent:
            Path(os.path.realpath(str(lock_path))).parent.mkdir(
                parents=True, exist_ok=True,
            )
    merged: dict[
        tuple[int, int, int, tuple[str, ...]] | tuple[int, str],
        Path,
    ] = {}
    for lock_path, _create_parent in specs:
        key = _canonical_lock_key(lock_path)
        if key not in merged:
            merged[key] = Path(os.path.realpath(str(lock_path)))
    with contextlib.ExitStack() as stack:
        for key in sorted(merged):
            stack.enter_context(_file_flock_lock(merged[key]))
        yield


def _is_valid_fs_path_str(entry: str) -> bool:
    """True when ``entry`` is fs-encodable (rejects NUL bytes and lone surrogates)."""
    if "\x00" in entry:
        return False
    try:
        os.fsencode(entry)
    except (UnicodeEncodeError, ValueError):
        return False
    return True


def _is_valid_recorded_root_entry(entry: object) -> bool:
    """True when ``entry`` is a well-formed custom companion root path."""
    if not isinstance(entry, str):
        return False
    if (
        not entry
        or "\x00" in entry
        or not _is_valid_fs_path_str(entry)
        or entry != entry.strip()
        or entry.startswith("~")
    ):
        return False
    try:
        path = Path(entry)
    except ValueError:
        return False
    return path.is_absolute() and ".." not in path.parts


def _read_recorded_companion_roots_in_dir(
    state_dir: Path,
) -> tuple[list[Path], str | None]:
    ledger = state_dir / COMPANION_ROOTS_RELPATH.name
    try:
        st = os.lstat(ledger)
    except OSError as e:
        if e.errno == errno.ENOENT:
            return [], None
        return [], f"cannot inspect {ledger} ({e.__class__.__name__}: {e})"
    if not stat.S_ISREG(st.st_mode):
        return [], f"{ledger} is not a regular file — refusing to trust companion root ledger"
    try:
        raw = json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as e:
        return [], f"{ledger} could not be parsed ({e.__class__.__name__})"
    if not isinstance(raw, dict):
        return [], f"{ledger} top level is not a JSON object"
    roots = raw.get("roots")
    if not isinstance(roots, list):
        return [], f'{ledger} "roots" is not a list'
    out: list[Path] = []
    for entry in roots:
        if not _is_valid_recorded_root_entry(entry):
            return [], f"{ledger} contains an invalid companion root entry"
        out.append(Path(entry))
    return out, None


def _read_recorded_companion_roots(home: Path) -> tuple[list[Path], str | None]:
    """Read previously recorded custom companion roots from ``home/.tortoise``.

    Resolves ``home`` itself (so a symlinked ``$HOME`` works just as it does in
    :func:`grok_home`), then walks ``.tortoise/grok-companion-roots.json`` via
    ``os.lstat`` so symlinks, non-regular files, and embedded NUL bytes fail
    closed rather than trusting a redirected or corrupt ledger.
    """
    state_dir, err = _resolve_companion_ledger_dir(home)
    if err is not None or state_dir is None:
        return [], err
    return _read_recorded_companion_roots_in_dir(state_dir)


def _same_dir_path(a: Path, b: Path) -> bool:
    if a == b:
        return True
    try:
        sa = os.stat(a)
        sb = os.stat(b)
    except (OSError, UnicodeEncodeError, ValueError):
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _is_same_non_symlink_default_root(
    companion_root: Path,
    default_root: Path | None,
) -> bool:
    """True only when ``companion_root`` matches a non-symlink ``default_root``.

    A mutable symlink at ``~/.grok -> /tmp/custom`` must not suppress ledger
    recording for an explicit ``GROK_HOME=/tmp/custom`` install.
    """
    if default_root is None or not _is_valid_fs_path_str(str(default_root)):
        return False
    try:
        st = os.lstat(default_root)
    except (OSError, UnicodeEncodeError, ValueError):
        st = None
    if st is not None and stat.S_ISLNK(st.st_mode):
        return False
    return companion_root == default_root or _same_dir_path(companion_root, default_root)


def _preflight_lock_path(lock_path: Path, label: str) -> str | None:
    """Write-free check that ``lock_path`` can be opened safely for locking."""
    try:
        lock_st = os.lstat(lock_path)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            dir_err = _preflight_dir_probe(lock_path)
            if dir_err is not None:
                return f"cannot lock {label}: {dir_err}"
            return None
        return f"cannot inspect {lock_path} ({e.__class__.__name__}: {e})"
    if not stat.S_ISREG(lock_st.st_mode):
        return f"{lock_path} is not a regular file — refusing to trust {label}"
    if lock_st.st_nlink > 1:
        return (
            f"{lock_path} has hard-link aliases "
            f"(st_nlink={lock_st.st_nlink}) — refusing to use hard-linked {label}"
        )
    if not os.access(lock_path, os.R_OK | os.W_OK):
        return f"{lock_path} is not readable/writable — chmod it and re-run"
    return None


def _preflight_companion_lock_file(state_dir: Path) -> str | None:
    """Write-free check that the companion ledger lockfile can be opened safely."""
    lock_path = state_dir / COMPANION_ROOTS_LOCK_RELPATH.name
    ledger = state_dir / COMPANION_ROOTS_RELPATH.name
    return _preflight_lock_path(lock_path, f"companion root ledger ({ledger})")


def _resolve_companion_target_lock_path(
    companion_root: Path,
    *,
    create: bool,
) -> tuple[Path | None, str | None]:
    """Resolve the shared per-companion-root transaction lockfile path."""
    if not _is_valid_fs_path_str(str(companion_root)):
        return None, f"invalid companion root path {companion_root!r}"
    try:
        st = os.stat(companion_root)
    except OSError as e:
        if e.errno == errno.ENOENT:
            if not create:
                return None, None
            lock_dir = Path(os.path.realpath(str(companion_root)))
        elif e.errno == errno.ENOTDIR:
            return None, f"{companion_root} is not a directory"
        else:
            return None, f"cannot inspect {companion_root} ({e.__class__.__name__}: {e})"
    else:
        if not stat.S_ISDIR(st.st_mode):
            return None, f"{companion_root} is not a directory"
        try:
            lock_dir = companion_root.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            return None, f"cannot inspect {companion_root} ({e.__class__.__name__}: {e})"
    lock_path = lock_dir / COMPANION_TARGET_LOCK_NAME
    lock_err = _preflight_lock_path(lock_path, f"companion target lock ({lock_dir})")
    if lock_err is not None:
        return None, lock_err
    return lock_path, None


def _preflight_companion_tx_lock(home: Path) -> tuple[Path | None, str | None]:
    """Resolve and write-free validate the companion transaction lock directory."""
    state_dir, err = _resolve_companion_ledger_dir(home)
    if err is not None or state_dir is None:
        return None, f"{err} — repair it (valid JSON) or delete it, then re-run"
    lock_err = _preflight_companion_lock_file(state_dir)
    if lock_err is not None:
        return None, lock_err
    return state_dir, None


def _companion_ledger_surface_error(home: Path) -> str | None:
    """Read-only ledger/lock validation surfaced by detect_install/status."""
    state_dir, lock_err = _preflight_companion_tx_lock(home)
    if lock_err is not None or state_dir is None:
        return lock_err
    _existing, read_err = _read_recorded_companion_roots_in_dir(state_dir)
    if read_err is not None:
        return f"{read_err} — repair it (valid JSON) or delete it, then re-run"
    return None


def _preflight_record_companion_root(
    home: Path,
    companion_root: Path,
    default_root: Path | None,
) -> tuple[bool, str | None]:
    """Write-free check returning ``(needs_record, error)`` for a custom root.

    Validates the ledger directory, lockfile, and JSON contents even when
    ``companion_root`` is the default root so a corrupt ledger is refused
    consistently across install, detect, upgrade, and remove.
    """
    if not _is_valid_fs_path_str(str(home)):
        return False, f"invalid home path {home!r}"
    want = str(companion_root)
    if not _is_valid_fs_path_str(want):
        return False, (
            f"cannot record companion root {companion_root!r} — invalid filesystem path"
        )
    is_default = _is_same_non_symlink_default_root(companion_root, default_root)
    state_dir, err = _resolve_companion_ledger_dir(home)
    if err is not None or state_dir is None:
        return False, f"{err} — repair it (valid JSON) or delete it, then re-run"
    lock_err = _preflight_companion_lock_file(state_dir)
    if lock_err is not None:
        return False, lock_err
    existing, err = _read_recorded_companion_roots_in_dir(state_dir)
    if err is not None:
        return False, f"{err} — repair it (valid JSON) or delete it, then re-run"
    if is_default:
        return False, None
    if not _is_valid_recorded_root_entry(want):
        return False, (
            f"cannot record companion root {companion_root!r} — invalid filesystem path"
        )
    if want in [str(p) for p in existing]:
        return False, None
    ledger = state_dir / COMPANION_ROOTS_RELPATH.name
    dir_err = _preflight_dir_probe(ledger)
    if dir_err is not None:
        return False, (
            f"cannot record companion root {companion_root} in {ledger} "
            f"({dir_err})"
        )
    return True, None


def _record_companion_root(
    home: Path,
    companion_root: Path,
    default_root: Path | None,
) -> tuple[bool, str | None]:
    """Record a non-default companion root atomically; return ``(wrote, error)``.

    Serialized by :func:`_companion_ledger_lock` across threads and processes
    so concurrent installs with distinct custom ``$GROK_HOME`` roots never lose
    each other's entry.
    """
    if not _is_valid_fs_path_str(str(home)):
        return False, f"invalid home path {home!r}"
    want = str(companion_root)
    if not _is_valid_fs_path_str(want):
        return False, (
            f"cannot record companion root {companion_root!r} — invalid filesystem path"
        )
    is_default = _is_same_non_symlink_default_root(companion_root, default_root)
    state_dir, err = _resolve_companion_ledger_dir(home)
    if err is not None or state_dir is None:
        return False, f"{err} — repair it (valid JSON) or delete it, then re-run"
    if is_default:
        _existing, read_err = _read_recorded_companion_roots_in_dir(state_dir)
        if read_err is not None:
            return False, (
                f"{read_err} — repair it (valid JSON) or delete it, then re-run"
            )
        return False, None
    if not _is_valid_recorded_root_entry(want):
        return False, (
            f"cannot record companion root {companion_root!r} — invalid filesystem path"
        )
    ledger = state_dir / COMPANION_ROOTS_RELPATH.name
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with _companion_ledger_lock(state_dir):
            existing, read_err = _read_recorded_companion_roots_in_dir(state_dir)
            if read_err is not None:
                return False, (
                    f"{read_err} — repair it (valid JSON) or delete it, then re-run"
                )
            existing_strs = [str(p) for p in existing]
            if want in existing_strs:
                return False, None
            payload = json.dumps({"roots": [*existing_strs, want]}, indent=2) + "\n"
            _atomic_write_text(ledger, payload, mode=0o644)
            return True, None
    except OSError as e:
        return False, (
            f"cannot record companion root {companion_root} in {ledger} "
            f"({e.__class__.__name__}: {e})"
        )


def _prune_recorded_companion_roots(
    home: Path,
    companion: CompanionHookTarget,
    *,
    only_prune: frozenset[str] | None = None,
    dry_run: bool = False,
    assume_removed_files: frozenset[Path] = frozenset(),
) -> bool:
    """Drop absent recorded custom roots under lock; unlink ledger when empty.

    Returns True when a live run changed the ledger, or a dry run would have.
    """
    state_dir, err = _resolve_companion_ledger_dir(home)
    if err is not None or state_dir is None:
        return False
    ledger = state_dir / COMPANION_ROOTS_RELPATH.name
    try:
        os.lstat(ledger)
    except OSError:
        return False
    assumed_removed_keys = (
        {
            k
            for p in assume_removed_files
            if (k := _companion_hardlink_entry_key(p)) is not None
        }
        if dry_run and assume_removed_files
        else set()
    )
    try:
        with (contextlib.nullcontext() if dry_run else _companion_ledger_lock(state_dir)):
            existing, read_err = _read_recorded_companion_roots_in_dir(state_dir)
            if read_err is not None or not existing:
                return False
            keep: list[str] = []
            for root in existing:
                root_str = str(root)
                if only_prune is not None and root_str not in only_prune:
                    keep.append(root_str)
                    continue
                comp_path = companion.registration_path(root)
                state, _detail = _companion_path_state(root, comp_path)
                if (
                    dry_run
                    and assumed_removed_keys
                    and state == "present"
                    and _companion_hardlink_entry_key(comp_path) in assumed_removed_keys
                ):
                    state = "absent"
                if state not in ("absent", "non_dir_ancestor"):
                    keep.append(root_str)
                elif state == "absent":
                    disc_state, disc_detail = _companion_dir_discoverability(
                        comp_path, file_present=False,
                    )
                    if (
                        dry_run
                        and assumed_removed_keys
                        and disc_state == "wrong_case"
                        and disc_detail is not None
                        and _companion_hardlink_entry_key(comp_path.parent / disc_detail)
                        in assumed_removed_keys
                    ):
                        disc_state = "ok"
                    if disc_state != "ok":
                        keep.append(root_str)
            if len(keep) == len(existing):
                return False
            if dry_run:
                return True
            if not keep:
                ledger.unlink(missing_ok=True)
            else:
                _atomic_write_text(
                    ledger, json.dumps({"roots": keep}, indent=2) + "\n", mode=0o644,
                )
            return True
    except OSError:
        return False


def _companion_overlap_refusal(
    layout: HarnessLayout,
    root: Path,
    companion_root: Path,
    *,
    home: Path | None = None,
) -> str:
    """Refusal when the companion target overlaps a primary or state file path.

    Setting ``$GROK_HOME`` to ``$HOME/.cursor/hooks.json`` (or a Tortoise state
    file) passes ancestor-only preflight when the file does not yet exist,
    then ``mkdir`` turns the file path into a directory before the primary write
    fails with ``IsADirectoryError``.
    """
    companion = layout.companion
    if companion is None:
        return ""
    for bad_p in (root, companion_root, *((home,) if home is not None else ())):
        if not _is_valid_fs_path_str(str(bad_p)):
            return f"invalid filesystem path {bad_p!r}"
    comp_raw = companion.registration_path(companion_root)
    fs_ci = _is_case_insensitive_fs(comp_raw)

    def _variants(path: Path) -> list[Path]:
        norm = Path(os.path.normpath(str(path)))
        out = [norm]
        try:
            resolved = path.resolve(strict=False)
        except (OSError, RuntimeError, UnicodeEncodeError, ValueError):
            resolved = None
        if resolved is not None and resolved != norm:
            out.append(resolved)
        if fs_ci:
            folded = [
                Path(unicodedata.normalize("NFD", str(p)).casefold())
                for p in out
            ]
            out.extend(folded)
        return out

    protected: list[Path] = []
    settings_path = layout.settings_path(root)
    if settings_path is not None:
        protected.append(settings_path)
    hooks_root = layout.hooks_root(root)
    for spec in layout.scripts:
        protected.append(hooks_root / spec.name)
        if spec.windows_name:
            protected.append(hooks_root / spec.windows_name)
    if home is not None:
        home_p = Path(home)
        # The whole state dir: settings, ledger, lock, hook-src-dir, credentials.
        protected.append(home_p / ".tortoise")

    comp_norm = Path(os.path.normpath(str(comp_raw)))
    comp_variants = _variants(comp_raw)
    for target in protected:
        target_norm = Path(os.path.normpath(str(target)))
        for cv in comp_variants:
            for tv in _variants(target):
                if cv == tv or tv in cv.parents or cv in tv.parents:
                    return (
                        f"$GROK_HOME resolves the Grok companion file to {comp_norm}, "
                        f"which overlaps {target_norm} — set $GROK_HOME to a "
                        "directory that holds no Tortoise settings, state, or "
                        "hook-script path"
                    )
    return ""


def _companion_has_foreign_handlers(
    layout: HarnessLayout,
    data: dict,
    root: Path,
    comp_path: Path,
) -> bool:
    """True when the companion document holds a handler Tortoise did not write."""
    companion = layout.companion
    if companion is None or not isinstance(data, dict):
        return False
    if "hooks" not in data or data["hooks"] is None:
        return False
    hooks = data["hooks"]
    if not isinstance(hooks, dict):
        return True
    specs: list[tuple[HookScriptSpec, str]] = []
    for spec in layout.scripts:
        if not companion.event_aliases_for(spec.event):
            continue
        try:
            specs.append((spec, _companion_spec_command(layout, spec, root)))
        except ValueError:
            return True
    for ev_key, entries in hooks.items():
        if not isinstance(entries, list):
            return True
        for entry in entries:
            if not isinstance(entry, dict):
                return True
            children = entry.get("hooks")
            if not isinstance(children, list):
                return True
            for child in children:
                if not isinstance(child, dict) or child.get("type") != "command":
                    return True
                child_env = (
                    child.get("env") if isinstance(child.get("env"), dict) else None
                )
                ours = False
                for spec, expected in specs:
                    if ev_key not in companion.event_aliases_for(spec.event):
                        continue
                    if _classify_companion_handler_command(
                        child.get("command"),
                        expected,
                        spec,
                        layout,
                        root,
                        handler_env=child_env,
                        source_dir=comp_path.parent,
                    ) == "exclusive":
                        ours = True
                        break
                if not ours:
                    return True
    return False


def _companion_spec_command(
    layout: HarnessLayout,
    spec: HookScriptSpec,
    root: Path,
) -> str:
    """Command string for a Grok Build companion entry pointing at the primary script.

    Mirrors ``xai-grok-hooks/src/runner/command.rs``: Grok executes commands
    containing shell metacharacters (or leading ``~``) via ``sh -c`` and all
    other commands directly via ``Command::new``.
    """
    script_str = str(layout.hooks_root(Path(root)) / spec.name)
    if "$" in script_str:
        raise ValueError(
            f"cannot register Grok Build hook for {script_str!r}: Grok Build "
            "expands '$' / $VAR / $$ sequences in hook commands before shell "
            "quoting, so script paths containing '$' cannot be invoked safely"
        )
    if (any(ch in script_str for ch in _GROK_SHELL_METACHARS)
            or script_str.startswith("~")):
        base = shlex.quote(script_str)
    else:
        base = script_str
    if spec.command_args:
        return " ".join([base, *(shlex.quote(a) for a in spec.command_args)])
    return base


_SHELL_SPLIT_SEPS = frozenset(" \t\r\n|&;><()")


def _shell_split_fragments(text: str, *, _depth: int = 0) -> list[str]:
    """Split a shell command string into unquoted/dequoted word fragments.

    Handles single quotes, double quotes with POSIX escapes, adjacent mixed
    quotes (such as ``shlex.quote``'s ``Bob'"'"'s Home``), unquoted backslash
    escapes, redirects glued to commands (``END>/dev/null``), inline backtick
    command substitutions, and one level of nested shell strings
    (``sh -c '...'``) plus ``KEY=VALUE`` RHS extraction.
    """
    raw_frags: list[str] = []
    nested_backticks: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\":
                if i + 1 < n and text[i + 1] in '$`"\\\n':
                    if text[i + 1] != "\n":
                        buf.append(text[i + 1])
                    i += 2
                    continue
                buf.append(ch)
                i += 1
                continue
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue
        if ch == "\\":
            if i + 1 < n:
                if text[i + 1] != "\n":
                    buf.append(text[i + 1])
                i += 2
                continue
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    break
                j += 1
            if j < n:
                buf.append(text[i:j + 1])
                nested_backticks.append(text[i + 1:j])
                i = j + 1
                continue
            buf.append(text[i:])
            break
        if ch == "(" and buf and buf[-1] in "@+?*!":
            # extglob atom: keep the whole `@(…)` attached to its word so
            # callers can match it as a pattern instead of a split fragment.
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                cj = text[j]
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if ch in _SHELL_SPLIT_SEPS:
            if buf:
                raw_frags.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        raw_frags.append("".join(buf))
    out: list[str] = []
    for frag in raw_frags:
        out.append(frag)
        if _depth < 1:
            if "=" in frag:
                rhs = frag.split("=", 1)[1]
                if rhs:
                    out.append(rhs)
            if any(c in _SHELL_SPLIT_SEPS or c in "'\"\\" for c in frag):
                out.extend(_shell_split_fragments(frag, _depth=_depth + 1))
    if _depth < 1:
        for nb in nested_backticks:
            out.extend(_shell_split_fragments(nb, _depth=_depth + 1))
    return out


def _expand_grok_env_pass(
    text: str,
    effective_env: dict[str, str],
    *,
    max_len: int = 65536,
) -> str:
    """Single-pass load-time ``$VAR`` / ``${VAR}`` expansion mirroring Grok Build.

    Mirrors ``xai-grok-hooks/src/env_expand.rs``: plain ``$NAME`` and
    ``${NAME}`` expand from ``effective_env`` while modifier forms, unset
    references, unterminated braces, shell specials, and empty identifiers
    survive verbatim for the runtime shell pass.
    """
    parts: list[str] = []
    out_len = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "$":
            nxt = text.find("$", i)
            chunk = text[i:] if nxt == -1 else text[i:nxt]
            out_len += len(chunk)
            if out_len > max_len:
                return text
            parts.append(chunk)
            i = n if nxt == -1 else nxt
            continue
        if i + 1 >= n:
            out_len += 1
            if out_len > max_len:
                return text
            parts.append("$")
            break
        nxt_ch = text[i + 1]
        if nxt_ch == "{":
            body_start = i + 2
            name_end = body_start
            while name_end < n and text[name_end].isascii() and (
                text[name_end].isalnum() or text[name_end] == "_"
            ):
                name_end += 1
            close = text.find("}", name_end)
            if close == -1:
                out_len += 1
                if out_len > max_len:
                    return text
                parts.append("$")
                i += 1
                continue
            name = text[body_start:name_end]
            raw_ref = text[i:close + 1]
            emit = effective_env.get(name, raw_ref) if name and name_end == close else raw_ref
            out_len += len(emit)
            if out_len > max_len:
                return text
            parts.append(emit)
            i = close + 1
            continue
        if nxt_ch.isascii() and (nxt_ch.isalpha() or nxt_ch == "_"):
            end_id = i + 2
            while end_id < n and text[end_id].isascii() and (
                text[end_id].isalnum() or text[end_id] == "_"
            ):
                end_id += 1
            name = text[i + 1:end_id]
            emit = effective_env.get(name, text[i:end_id])
            out_len += len(emit)
            if out_len > max_len:
                return text
            parts.append(emit)
            i = end_id
            continue
        chunk = text[i:i + 2]
        out_len += len(chunk)
        if out_len > max_len:
            return text
        parts.append(chunk)
        i += 2
    return "".join(parts)


def _find_balanced_brace(text: str, start: int) -> int:
    """Return index of the ``}`` matching ``${`` opened at ``start - 2``, or ``-1``."""
    depth = 1
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            depth += 1
            i += 2
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_unescaped_slash(body: str) -> tuple[str, str]:
    """Split ``${VAR/pat/rep}`` body on the first unquoted, top-level ``/``."""
    in_single = False
    in_double = False
    brace_depth = 0
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and body[i + 1] == "{":
            brace_depth += 1
            i += 2
            continue
        if ch == "}" and brace_depth > 0:
            brace_depth -= 1
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if ch == "/" and not in_single and not in_double and brace_depth == 0:
            return body[:i], body[i + 1:]
        i += 1
    return body, ""


def _shell_modifier_pattern_regex(
    raw: str,
    *,
    anchored: bool = True,
) -> tuple[re.Pattern[str] | None, bool]:
    """Compile a POSIX parameter-expansion pattern, honoring shell quoting.

    A quoted or backslash-escaped metacharacter is literal: ``${HOOK%%"*"}``
    strips a trailing ``*`` rather than matching every suffix. Returns
    ``(compiled, has_glob)``; ``compiled`` is ``None`` when the pattern cannot
    be modeled cleanly (for example, unclosed quotes) so the caller fails closed.
    """
    out: list[str] = ["^" if anchored else ""]
    has_glob = False
    in_single = False
    in_double = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                out.append(re.escape(ch))
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and raw[i + 1] in '$`"\\\n':
                if raw[i + 1] != "\n":
                    out.append(re.escape(raw[i + 1]))
                i += 2
                continue
            if ch == '"':
                in_double = False
            else:
                out.append(re.escape(ch))
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if raw[i + 1] != "\n":
                out.append(re.escape(raw[i + 1]))
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch in "?*+@!" and i + 1 < n and raw[i + 1] == "(":
            return None, True
        if ch == "*":
            has_glob = True
            out.append(".*")
            i += 1
            continue
        if ch == "?":
            has_glob = True
            out.append(".")
            i += 1
            continue
        if ch == "[":
            j = i + 1
            if j < n and raw[j] in "!^":
                j += 1
            if j < n and raw[j] == "]":
                j += 1
            while j < n and raw[j] != "]":
                if raw[j:j + 2] in ("[:", "[.", "[=") or raw[j] in "\\'\"":
                    return None, True
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
                continue
            body = raw[i + 1:j]
            if body.startswith("!"):
                body = "^" + body[1:]
            elif body.startswith("^"):
                # Shell-dependent: POSIX/dash treats leading '^' as literal,
                # while bash/macOS /bin/sh treats '[^...]' as class negation.
                # Fail closed so both shells classify conservatively.
                return None, True
            if not body:
                out.append(re.escape(ch))
                i += 1
                continue
            has_glob = True
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j + 1
            continue
        out.append(re.escape(ch))
        i += 1
    if in_single or in_double:
        return None, has_glob
    if anchored:
        out.append("$")
    try:
        return re.compile("".join(out), re.DOTALL), has_glob
    except re.error:
        return None, has_glob


def _bash_glob_replace_all(pat_re: re.Pattern[str], val: str, rep: str) -> str:
    """Replace all glob matches with bash ``${v//pat/rep}`` semantics.

    Python re.sub also matches an empty string after a match that consumed the
    whole value (``.*`` on ``abc`` yields two replacements); bash stops once the
    rest is consumed.
    """
    if not val:
        return rep if pat_re.fullmatch("") is not None else val
    parts: list[str] = []
    pos = 0
    n = len(val)
    while pos < n:
        m = pat_re.match(val, pos)
        if m is None:
            parts.append(val[pos])
            pos += 1
            continue
        end = m.end()
        parts.append(rep)
        if end == pos:
            parts.append(val[pos:])
            break
        pos = end
    return "".join(parts)


def _unquote_shell_word(word: str) -> str:
    """Remove simple POSIX shell quoting from a parameter modifier operand."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(word)
    while i < n:
        ch = word[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                out.append(ch)
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n and word[i + 1] in '$`"\\\n':
                if word[i + 1] != "\n":
                    out.append(word[i + 1])
                i += 2
            elif ch == '"':
                in_double = False
                i += 1
            else:
                out.append(ch)
                i += 1
        elif ch == "\\" and i + 1 < n:
            if word[i + 1] != "\n":
                out.append(word[i + 1])
            i += 2
        elif ch == "'":
            in_single = True
            i += 1
        elif ch == '"':
            in_double = True
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_top_level_colons(text: str) -> list[str]:
    """Split ``text`` on ``:`` characters outside nested ``${...}`` braces."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            buf.append(text[i:i + 2])
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            depth += 1
            buf.append("${")
            i += 2
            continue
        if ch == "}" and depth > 0:
            depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == ":" and depth == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _eval_shell_int(expr: str, effective_env: dict[str, str]) -> int:
    """Parse integer literals, bare env names, and simple ``+``/``-`` expressions."""
    if not re.fullmatch(
        r"\s*(?:[+-]\s*)*(?:[A-Za-z_][A-Za-z0-9_]*|\d+)"
        r"(?:\s*[+-]\s*(?:[+-]\s*)*(?:[A-Za-z_][A-Za-z0-9_]*|\d+))*\s*",
        expr,
    ):
        raise ValueError("unsupported arithmetic expression")
    tokens = re.findall(r"[+-]|[A-Za-z_][A-Za-z0-9_]*|\d+", expr.strip())
    if not tokens:
        raise ValueError("empty arithmetic expression")
    total = 0
    sign = 1
    expect_val = True
    for tok in tokens:
        if tok in ("+", "-"):
            sign *= 1 if tok == "+" else -1
            expect_val = True
            continue
        if not expect_val:
            raise ValueError("unexpected token")
        if _is_ascii_digits(tok):
            if len(tok) > 1 and tok.startswith("0"):
                raise ValueError("octal integer literal not supported")
            parsed_tok = _safe_int(tok)
            if parsed_tok is None:
                raise ValueError("integer overflow")
            total += sign * parsed_tok
        else:
            raw_v = effective_env.get(tok, "0").strip()
            if raw_v:
                if not re.fullmatch(r"[+-]?(?:0|[1-9]\d*)", raw_v):
                    raise ValueError("unsupported arithmetic variable value")
                parsed_v = _safe_int(raw_v)
                if parsed_v is None:
                    raise ValueError("integer overflow")
                total += sign * parsed_v
        sign = 1
        expect_val = False
    if expect_val:
        raise ValueError("dangling operator")
    return total


def _expand_grok_shell_env(
    text: str,
    effective_env: dict[str, str],
    *,
    empty_glob_replaces: bool = True,
    _depth: int = 0,
    max_depth: int = 8,
    max_len: int = 65536,
) -> str:
    """Expand runtime ``sh -c`` parameter expressions against ``effective_env``."""
    def _sub(expr: str) -> str:
        if _depth >= max_depth:
            return expr
        return _expand_grok_shell_env(
            expr,
            effective_env,
            empty_glob_replaces=empty_glob_replaces,
            _depth=_depth + 1,
            max_depth=max_depth,
            max_len=max_len,
        )

    parts: list[str] = []
    out_len = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "$":
            nxt = text.find("$", i)
            chunk = text[i:] if nxt == -1 else text[i:nxt]
            out_len += len(chunk)
            if out_len > max_len:
                return text
            parts.append(chunk)
            i = n if nxt == -1 else nxt
            continue
        if i + 1 >= n:
            out_len += 1
            if out_len > max_len:
                return text
            parts.append("$")
            break
        nxt_ch = text[i + 1]
        if nxt_ch == "{":
            body_start = i + 2
            close = _find_balanced_brace(text, body_start)
            if close == -1:
                out_len += 1
                if out_len > max_len:
                    return text
                parts.append("$")
                i += 1
                continue
            raw_ref = text[i:close + 1]
            if body_start < close and text[body_start] == "!":
                ind_name = text[body_start + 1:close]
                if ind_name.isascii() and ind_name.replace("_", "a").isalnum():
                    target_key = effective_env.get(ind_name, "")
                    emit = effective_env.get(target_key, "") if target_key else ""
                else:
                    emit = raw_ref
                out_len += len(emit)
                if out_len > max_len:
                    return text
                parts.append(emit)
                i = close + 1
                continue
            name_end = body_start
            while name_end < close and text[name_end].isascii() and (
                text[name_end].isalnum() or text[name_end] == "_"
            ):
                name_end += 1
            name = text[body_start:name_end]
            if not name:
                emit = raw_ref
            elif name_end == close:
                emit = effective_env.get(name, raw_ref)
            else:
                is_set = name in effective_env
                val = effective_env.get(name, "")
                mod = text[name_end:close]
                if mod.startswith((":-", ":=")):
                    emit = val if val != "" else _sub(mod[2:])
                elif mod.startswith(":?"):
                    emit = val if val != "" else raw_ref
                elif mod.startswith(":+"):
                    emit = _sub(mod[2:]) if val != "" else ""
                elif mod.startswith(("-", "=")):
                    emit = val if is_set else _sub(mod[1:])
                elif mod.startswith("?"):
                    emit = val if is_set else raw_ref
                elif mod.startswith("+"):
                    emit = _sub(mod[1:]) if is_set else ""
                elif mod.startswith(("%%", "%", "##", "#")):
                    if not is_set:
                        emit = ""
                    elif len(val) > 4096:
                        emit = raw_ref
                    else:
                        op = mod[:2] if mod.startswith(("%%", "##")) else mod[0]
                        pat_raw = _sub(mod[len(op):])
                        pat_re, _pat_glob = _shell_modifier_pattern_regex(pat_raw)
                        if pat_re is None:
                            emit = raw_ref
                        elif op == "%":
                            emit = val
                            for idx in range(len(val), -1, -1):
                                if pat_re.fullmatch(val[idx:]) is not None:
                                    emit = val[:idx]
                                    break
                        elif op == "%%":
                            emit = val
                            for idx in range(0, len(val) + 1):
                                if pat_re.fullmatch(val[idx:]) is not None:
                                    emit = val[:idx]
                                    break
                        elif op == "#":
                            emit = val
                            for idx in range(0, len(val) + 1):
                                if pat_re.fullmatch(val[:idx]) is not None:
                                    emit = val[idx:]
                                    break
                        else:
                            emit = val
                            for idx in range(len(val), -1, -1):
                                if pat_re.fullmatch(val[:idx]) is not None:
                                    emit = val[idx:]
                                    break
                elif mod.startswith("/"):
                    if not is_set:
                        emit = ""
                    else:
                        replace_all = mod.startswith("//")
                        anchor_prefix = not replace_all and mod.startswith("/#")
                        anchor_suffix = not replace_all and mod.startswith("/%")
                        body = mod[2:] if (replace_all or anchor_prefix or anchor_suffix) else mod[1:]
                        pat_raw, rep_raw = _split_unescaped_slash(body)
                        pat_sub = _sub(pat_raw)
                        pat = _unquote_shell_word(pat_sub)
                        rep = _unquote_shell_word(_sub(rep_raw))
                        pat_re, pat_glob = _shell_modifier_pattern_regex(
                            pat_sub, anchored=False,
                        )
                        if pat_re is None:
                            emit = raw_ref
                        elif not pat_glob:
                            if not pat:
                                if anchor_prefix:
                                    emit = rep + val
                                elif anchor_suffix:
                                    emit = val + rep
                                else:
                                    emit = val
                            elif anchor_prefix:
                                emit = (rep + val[len(pat):]) if val.startswith(pat) else val
                            elif anchor_suffix:
                                emit = (val[:-len(pat)] + rep) if val.endswith(pat) else val
                            else:
                                emit = (
                                    val.replace(pat, rep)
                                    if replace_all
                                    else val.replace(pat, rep, 1)
                                )
                        elif not val and not empty_glob_replaces:
                            # macOS Bash 3.2 returns "" when replacing a glob
                            # pattern against an empty value (Linux Bash 5.2
                            # matches and emits `rep`).
                            emit = ""
                        elif anchor_prefix:
                            if len(val) > 4096:
                                emit = raw_ref
                            else:
                                emit = val
                                for idx in range(len(val), -1, -1):
                                    if pat_re.fullmatch(val[:idx]) is not None:
                                        emit = rep + val[idx:]
                                        break
                        elif anchor_suffix:
                            if len(val) > 4096:
                                emit = raw_ref
                            else:
                                emit = val
                                for idx in range(0, len(val) + 1):
                                    if pat_re.fullmatch(val[idx:]) is not None:
                                        emit = val[:idx] + rep
                                        break
                        else:
                            try:
                                emit = (
                                    _bash_glob_replace_all(pat_re, val, rep)
                                    if replace_all
                                    else pat_re.sub(lambda _m, _rep=rep: _rep, val, count=1)
                                )
                            except re.error:
                                emit = raw_ref
                elif mod in (",,", ",", "^^", "^"):
                    if not is_set:
                        emit = ""
                    elif mod == ",,":
                        emit = val.lower()
                    elif mod == ",":
                        emit = (val[0].lower() + val[1:]) if val else ""
                    elif mod == "^^":
                        emit = val.upper()
                    else:
                        emit = (val[0].upper() + val[1:]) if val else ""
                elif mod.startswith(":"):
                    slice_parts = _split_top_level_colons(mod[1:])
                    if len(slice_parts) in (1, 2):
                        try:
                            off = _eval_shell_int(_sub(slice_parts[0]), effective_env)
                            if off < 0:
                                off = max(len(val) + off, 0)
                            if len(slice_parts) == 1:
                                emit = val[off:]
                            else:
                                length = _eval_shell_int(_sub(slice_parts[1]), effective_env)
                                emit = val[off:length] if length < 0 else val[off:off + length]
                        except ValueError:
                            emit = raw_ref
                    else:
                        emit = raw_ref
                else:
                    emit = raw_ref
            out_len += len(emit)
            if out_len > max_len:
                return text
            parts.append(emit)
            i = close + 1
            continue
        if nxt_ch.isascii() and (nxt_ch.isalpha() or nxt_ch == "_"):
            end_id = i + 2
            while end_id < n and text[end_id].isascii() and (
                text[end_id].isalnum() or text[end_id] == "_"
            ):
                end_id += 1
            name = text[i + 1:end_id]
            emit = effective_env.get(name, text[i:end_id])
            out_len += len(emit)
            if out_len > max_len:
                return text
            parts.append(emit)
            i = end_id
            continue
        chunk = text[i:i + 2]
        out_len += len(chunk)
        if out_len > max_len:
            return text
        parts.append(chunk)
        i += 2
    return "".join(parts)


def _expand_grok_handler_env(
    command: str,
    handler_env: dict[str, str] | None,
    *,
    fallback_home: str | None = None,
) -> tuple[str, list[str], dict[str, str]]:
    """Expand handler ``env`` over process env matching Grok Build load + shell passes.

    Returns ``(load_expanded, extra_candidates, runtime_env)``.  Runner-reserved
    keys in :data:`_GROK_RUNNER_ALWAYS_SET_ENV` are stripped for the load-time
    pass and modeled as non-empty during the runtime ``sh -c`` pass.
    """
    if "$" not in command:
        return command, [], {}
    effective_env = {
        k: v
        for k, v in os.environ.items()
        if k not in _GROK_RUNNER_ALWAYS_SET_ENV
    }
    has_handler_home = False
    has_handler_pwd = False
    has_handler_oldpwd = False
    if isinstance(handler_env, dict):
        for k, v in handler_env.items():
            if (
                isinstance(k, str)
                and isinstance(v, str)
                and k not in _GROK_RUNNER_ALWAYS_SET_ENV
            ):
                effective_env[k] = v
                if k == "HOME":
                    has_handler_home = True
                elif k == "PWD":
                    has_handler_pwd = True
                elif k == "OLDPWD":
                    has_handler_oldpwd = True
    runtime_env = {**effective_env, **_GROK_RUNTIME_RESERVED_ENV}
    # PWD belongs to the hook's shell process (overwrite any handler value so
    # ``${PWD:-default}`` never substitutes a misleading fallback); OLDPWD keeps
    # explicit handler values when provided.
    runtime_env["PWD"] = "__GROK_RUNTIME_SET__"
    runtime_env.setdefault("OLDPWD", "__GROK_RUNTIME_SET__")
    # A shell with IFS unset still splits on the default " \t\n".
    runtime_env.setdefault("IFS", " \t\n")

    def _expand_pair(env_map: dict[str, str]) -> tuple[str, list[str]]:
        ld = _expand_grok_env_pass(command, env_map)
        rt_map = {**env_map, **_GROK_RUNTIME_RESERVED_ENV}
        rt_map["PWD"] = "__GROK_RUNTIME_SET__"
        rt_map.setdefault("OLDPWD", "__GROK_RUNTIME_SET__")
        rt_map.setdefault("IFS", " \t\n")
        if "$" not in ld or len(ld) > 65536:
            return ld, []
        rt_cands: list[str] = []
        rt_bash5 = _expand_grok_shell_env(ld, rt_map, empty_glob_replaces=True)
        if rt_bash5 != ld:
            rt_cands.append(rt_bash5)
        rt_bash3 = _expand_grok_shell_env(ld, rt_map, empty_glob_replaces=False)
        if rt_bash3 != ld and rt_bash3 not in rt_cands:
            rt_cands.append(rt_bash3)
        if (
            re.search(
                r"\$(?:\{[!#]?(?:OLD)?PWD(?![A-Za-z0-9_])|(?:OLD)?PWD(?![A-Za-z0-9_]))",
                ld,
            )
            and ld not in rt_cands
        ):
            rt_cands.append(ld)
        return ld, rt_cands

    load_cmd, rt_cands = _expand_pair(effective_env)
    extras: list[str] = list(rt_cands)
    if (
        ("PWD" in command and not has_handler_pwd)
        or ("OLDPWD" in command and not has_handler_oldpwd)
    ):
        dyn_env = {
            k: v
            for k, v in effective_env.items()
            if (k != "PWD" or has_handler_pwd)
            and (k != "OLDPWD" or has_handler_oldpwd)
        }
        if dyn_env != effective_env:
            dyn_ld, dyn_rts = _expand_pair(dyn_env)
            for cand in (dyn_ld, *dyn_rts):
                if cand != load_cmd and cand not in extras:
                    extras.append(cand)
    if (
        not has_handler_home
        and fallback_home is not None
        and effective_env.get("HOME") != fallback_home
    ):
        alt_ld, alt_rts = _expand_pair({**effective_env, "HOME": fallback_home})
        for cand in (alt_ld, *alt_rts):
            if cand != load_cmd and cand not in extras:
                extras.append(cand)
    return load_cmd, extras, runtime_env


_SHELL_ASSIGN_RE = re.compile(r"(?:^|[^A-Za-z0-9_./-])[A-Za-z_][A-Za-z0-9_]*\+?=")
_SHELL_LOCAL_ASSIGN_RE = re.compile(
    r"(?:^|[;&|\n(\s])([A-Za-z_][A-Za-z0-9_]*)(\+?)="
    r"((?:\"[^\"]*\"|'[^']*'|\\.|[^\s;&|\"'()\\])*)"
)
_SHELL_VAR_REF_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])"
)


def _non_single_quoted_mask(text: str) -> list[bool]:
    """Return a mask marking indices outside single-quoted spans."""
    n = len(text)
    mask = [False] * n
    in_single = False
    in_double = False
    i = 0
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                mask[i] = True
                mask[i + 1] = True
                i += 2
                continue
            mask[i] = True
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            mask[i] = True
            mask[i + 1] = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        mask[i] = True
        if ch == '"':
            in_double = True
        i += 1
    return mask


def _unquoted_char_mask(text: str) -> list[bool]:
    """Return a mask marking indices outside single and double quotes."""
    n = len(text)
    mask = [False] * n
    in_single = False
    in_double = False
    i = 0
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        mask[i] = True
        i += 1
    return mask


def _split_shell_statements_with_spans(cmd: str) -> list[tuple[int, int]]:
    """Split ``cmd`` on top-level separators returning ``(start, end)`` spans."""
    spans: list[tuple[int, int]] = []
    start = 0
    in_single = False
    in_double = False
    in_backtick = False
    paren_depth = 0
    pattern_depth = 0
    after_case_pat_boundary = False
    # `in` only opens a case-pattern list after a `case` keyword; a bare `in`
    # word elsewhere (`echo in; (...)`) must not swallow the next `)`.
    case_depth = 0
    pending_case_kw = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and cmd[i + 1] in '$`"\\\n':
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            after_case_pat_boundary = False
            i += 2
            continue
        if ch == "`":
            in_backtick = not in_backtick
            after_case_pat_boundary = False
            i += 1
            continue
        if not in_backtick:
            if ch == "#" and (
                i == 0 or cmd[i - 1] in " \t\n;&|()"
            ):
                while i < n and cmd[i] != "\n":
                    i += 1
                continue
            if ch == "'":
                in_single = True
                after_case_pat_boundary = False
                i += 1
                continue
            if ch == '"':
                in_double = True
                after_case_pat_boundary = False
                i += 1
                continue
            if ch == "(" and paren_depth == 0:
                if after_case_pat_boundary:
                    pattern_depth += 1
                after_case_pat_boundary = False
                if pattern_depth > 0:
                    i += 1
                    continue
                paren_depth += 1
                i += 1
                continue
            if ch == ")" and pattern_depth > 0:
                pattern_depth -= 1
                after_case_pat_boundary = False
                if pattern_depth == 0:
                    if i > start:
                        spans.append((start, i))
                    i += 1
                    start = i
                    continue
                i += 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                after_case_pat_boundary = False
                i += 1
                continue
            if paren_depth == 0 and pattern_depth == 0 and ch == ")":
                # `case pattern)` terminates the pattern; the branch body starts fresh.
                after_case_pat_boundary = False
                if i > start:
                    spans.append((start, i))
                i += 1
                start = i
                continue
            if (
                paren_depth == 0
                and pattern_depth == 0
                and ch in ";\n&|"
            ):
                if ch == "&":
                    prev_ch = cmd[i - 1] if i > 0 else ""
                    next_ch = cmd[i + 1] if i + 1 < n else ""
                    if prev_ch in "<>" or next_ch == ">":
                        # Part of a redirection (`2>&1`, `&>file`), not a separator.
                        after_case_pat_boundary = False
                        i += 1
                        continue
                if i > start:
                    spans.append((start, i))
                if ch == ";":
                    if cmd[i:i + 3] == ";;&":
                        i += 3
                        after_case_pat_boundary = case_depth > 0
                    elif cmd[i:i + 2] in (";;", ";&"):
                        i += 2
                        after_case_pat_boundary = case_depth > 0
                    else:
                        i += 1
                        after_case_pat_boundary = False
                elif ch in "&|" and i + 1 < n and cmd[i + 1] == ch:
                    i += 2
                    after_case_pat_boundary = False
                elif ch == "\n":
                    i += 1
                else:
                    i += 1
                    after_case_pat_boundary = False
                start = i
                continue
            if paren_depth == 0 and pattern_depth == 0:
                if ch in " \t\r":
                    i += 1
                    continue
                if ch.isalnum() or ch == "_":
                    w_start = i
                    while i < n and (cmd[i].isalnum() or cmd[i] == "_"):
                        i += 1
                    word = cmd[w_start:i]
                    prev_ok = w_start == 0 or cmd[w_start - 1] in " \t\r\n;&|()"
                    next_ok = i >= n or cmd[i] in " \t\r\n;&|()#"
                    if not (prev_ok and next_ok):
                        after_case_pat_boundary = False
                    elif word == "case":
                        pending_case_kw = True
                        after_case_pat_boundary = False
                    elif word == "in" and pending_case_kw:
                        pending_case_kw = False
                        case_depth += 1
                        after_case_pat_boundary = True
                    elif word == "esac" and case_depth > 0:
                        case_depth -= 1
                        pending_case_kw = False
                        after_case_pat_boundary = False
                    else:
                        after_case_pat_boundary = False
                    continue
                after_case_pat_boundary = False
        i += 1
    if start < n:
        spans.append((start, n))
    return spans


def _subst_outside_single_quotes(
    text: str,
    assigns: dict[str, str],
    *,
    base_env: dict[str, str] | None = None,
    empty_glob_replaces: bool = True,
) -> str:
    """Apply ``_subst_local_shell_vars`` only outside single-quoted spans."""
    out: list[str] = []
    in_single = False
    in_double = False
    seg_start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
                out.append(text[seg_start:i + 1])
                seg_start = i + 1
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            if i > seg_start:
                out.append(_subst_local_shell_vars_core(
                    text[seg_start:i],
                    assigns,
                    base_env=base_env,
                    empty_glob_replaces=empty_glob_replaces,
                ))
            in_single = True
            seg_start = i
            i += 1
            continue
        if ch == '"':
            in_double = True
        i += 1
    if seg_start < n:
        tail = text[seg_start:]
        if in_single:
            out.append(tail)
        else:
            out.append(_subst_local_shell_vars_core(
                tail,
                assigns,
                base_env=base_env,
                empty_glob_replaces=empty_glob_replaces,
            ))
    return "".join(out)


def _subst_local_shell_vars(
    text: str,
    assigns: dict[str, str],
    *,
    base_env: dict[str, str] | None = None,
    empty_glob_replaces: bool = True,
) -> str:
    """Substitute shell-local ``VAR`` uses including parameter modifiers."""
    if not assigns or "$" not in text:
        return text
    if "'" in text:
        return _subst_outside_single_quotes(
            text, assigns, base_env=base_env, empty_glob_replaces=empty_glob_replaces,
        )
    return _subst_local_shell_vars_core(
        text, assigns, base_env=base_env, empty_glob_replaces=empty_glob_replaces,
    )


def _subst_local_shell_vars_core(
    text: str,
    assigns: dict[str, str],
    *,
    base_env: dict[str, str] | None = None,
    empty_glob_replaces: bool = True,
) -> str:
    """Substitute ``VAR`` uses without the single-quote splitting dispatch."""
    merged_env = {**base_env, **assigns} if base_env else dict(assigns)
    # A shell-local snapshot of a cwd variable (`launchdir=$PWD`) is positional:
    # substituting the raw `$PWD` at a later use would resolve against the cwd at
    # THAT point, not the snapshotted one. Leave the reference intact so the
    # positional cwd analyzers track the assignment.
    for _ck in list(assigns):
        if _SHELL_CWD_REF_RE.search(assigns.get(_ck) or ""):
            merged_env.pop(_ck, None)
    if len(text) <= 65536:
        return _expand_grok_shell_env(
            text, merged_env, empty_glob_replaces=empty_glob_replaces,
        )
    return _SHELL_VAR_REF_RE.sub(
        lambda m: merged_env[name] if (name := (m.group(1) or m.group(2))) in merged_env else m.group(0),
        text,
    )


def _eval_local_assign_rhs(
    raw_rhs: str,
    env: dict[str, str],
    *,
    base_env: dict[str, str] | None = None,
    empty_glob_replaces: bool = True,
) -> str:
    """Evaluate a simple shell assignment RHS left-to-right honoring quoting."""
    out: list[str] = []
    i = 0
    n = len(raw_rhs)
    while i < n:
        ch = raw_rhs[i]
        if ch == "'":
            end = raw_rhs.find("'", i + 1)
            if end == -1:
                out.append(raw_rhs[i + 1:])
                break
            out.append(raw_rhs[i + 1:end])
            i = end + 1
            continue
        if ch == '"':
            buf: list[str] = []
            i += 1
            while i < n and raw_rhs[i] != '"':
                if raw_rhs[i] == "\\" and i + 1 < n and raw_rhs[i + 1] in '$`"\\\n':
                    if raw_rhs[i + 1] != "\n":
                        buf.append(raw_rhs[i + 1])
                    i += 2
                    continue
                buf.append(raw_rhs[i])
                i += 1
            if i < n and raw_rhs[i] == '"':
                i += 1
            out.append(_subst_local_shell_vars(
                "".join(buf),
                env,
                base_env=base_env,
                empty_glob_replaces=empty_glob_replaces,
            ))
            continue
        if ch == "\\" and i + 1 < n:
            if raw_rhs[i + 1] != "\n":
                out.append(raw_rhs[i + 1])
            i += 2
            continue
        start = i
        while i < n and raw_rhs[i] not in "'\"\\":
            i += 1
        out.append(_subst_local_shell_vars(
            raw_rhs[start:i],
            env,
            base_env=base_env,
            empty_glob_replaces=empty_glob_replaces,
        ))
    return "".join(out)


def _parse_getopts_steps(
    optstr: str,
    gargs: list[str],
    *,
    start_optind: int = 1,
) -> list[str]:
    """Parse POSIX ``getopts`` argument steps from ``start_optind``."""
    spec = optstr[1:] if optstr.startswith(":") else optstr
    steps: list[str] = []
    gi = max(0, start_optind - 1)
    while gi < len(gargs):
        gtok = gargs[gi]
        if gtok in ("--", "-") or not gtok.startswith("-"):
            break
        letters = gtok[1:]
        li = 0
        while li < len(letters):
            ch = letters[li]
            accepts = re.search(rf"(?<!\\){re.escape(ch)}:", spec) is not None
            if accepts:
                if li + 1 < len(letters):
                    steps.append(letters[li + 1:])
                elif gi + 1 < len(gargs):
                    steps.append(gargs[gi + 1])
                    gi += 1
                else:
                    steps.append("")
                break
            steps.append("")
            li += 1
        gi += 1
    return steps


_LEAD_ASSIGN_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "do", "while", "until",
    "!", "{", "time",
})
_DECL_BUILTINS = frozenset({"export", "local", "declare", "typeset", "readonly"})
_SINGLE_SCALAR_ASSIGN_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=((?:\"[^\"]*\"|'[^']*'|\\.|[^\s;&|\"'()\\])*)",
)
_ARITH_SUBSCRIPT_EXPR = r"[^\[\]\n]+"
_ARRAY_ELEM_ASSIGN_RE = re.compile(
    rf"([A-Za-z_][A-Za-z0-9_]*)\[({_ARITH_SUBSCRIPT_EXPR})\](\+?)=((?:\"[^\"]*\"|'[^']*'|\\.|[^\s;&|\"'()\\])*)",
)
_ARRAY_ASSIGN_HEAD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=\(")
_REDIR_OP_RE = re.compile(r"[0-9]*(?:>>|<<-|<<<|<>|<&|>&|&>>|&>|<|>)")


def _skip_shell_word(s: str, off: int) -> int:
    """Advance past one shell word honoring quotes and escapes."""
    n = len(s)
    in_s = False
    in_d = False
    while off < n:
        ch = s[off]
        if in_s:
            if ch == "'":
                in_s = False
            off += 1
            continue
        if in_d:
            if ch == "\\" and off + 1 < n and s[off + 1] in '$`"\\\n':
                off += 2
                continue
            if ch == '"':
                in_d = False
            off += 1
            continue
        if ch in " \t\r\n":
            break
        if ch == "\\" and off + 1 < n:
            off += 2
            continue
        if ch == "'":
            in_s = True
        elif ch == '"':
            in_d = True
        off += 1
    return off


def _skip_leading_redirs(stmt: str, off: int) -> int:
    """Skip leading whitespace and shell redirections starting at ``off``."""
    n = len(stmt)
    while off < n:
        cur = off
        while cur < n and stmt[cur] in " \t\r\n":
            cur += 1
        rm = _REDIR_OP_RE.match(stmt, cur)
        if rm is None:
            break
        after = rm.end()
        if after < n and stmt[after] in " \t\r\n":
            while after < n and stmt[after] in " \t\r\n":
                after += 1
            if after < n:
                after = _skip_shell_word(stmt, after)
        else:
            after = _skip_shell_word(stmt, after)
        off = after
    return off


def _match_any_assign_end(stmt: str, off: int) -> int | None:
    """Return end index if ``stmt[off:]`` starts with any valid assignment word."""
    n = len(stmt)
    hm = _ARRAY_ASSIGN_HEAD_RE.match(stmt, off)
    if hm is not None:
        j = hm.end()
        depth = 1
        in_s = False
        in_d = False
        while j < n and depth > 0:
            cj = stmt[j]
            if in_s:
                if cj == "'":
                    in_s = False
                j += 1
                continue
            if in_d:
                if cj == "\\" and j + 1 < n and stmt[j + 1] in '$`"\\\n':
                    j += 2
                    continue
                if cj == '"':
                    in_d = False
                j += 1
                continue
            if cj == "\\" and j + 1 < n:
                j += 2
                continue
            if cj == "'":
                in_s = True
            elif cj == '"':
                in_d = True
            elif cj == "(":
                depth += 1
            elif cj == ")":
                depth -= 1
            j += 1
        if depth == 0 and (j == n or stmt[j] in " \t\r\n"):
            return j
        return None
    for pat in (_ARRAY_ELEM_ASSIGN_RE, _SINGLE_SCALAR_ASSIGN_RE):
        m = pat.match(stmt, off)
        if m is not None and (m.end() == n or stmt[m.end()] in " \t\r\n"):
            return m.end()
    return None


def _leading_statement_assign_matches(
    stmt: str,
    s_start: int,
    unquoted: list[bool],
    pat: re.Pattern[str],
) -> list[tuple[int, int, re.Match[str]]]:
    """Return matches of ``pat`` only in persistent leading assignment position."""
    out: list[tuple[int, int, re.Match[str]]] = []
    n = len(stmt)
    off = 0
    while off < n and stmt[off] in " \t\r\n({":
        off += 1
    in_decl = False
    while off < n:
        while off < n and stmt[off] in " \t\r\n":
            off += 1
        if off >= n:
            break
        if not unquoted[s_start + off]:
            break
        new_off = _skip_leading_redirs(stmt, off)
        if new_off != off:
            off = new_off
            continue
        w_end = off
        while w_end < n and stmt[w_end] not in " \t\r\n":
            w_end += 1
        word = stmt[off:w_end]
        if not in_decl and word in _LEAD_ASSIGN_KEYWORDS:
            off = w_end
            continue
        if not in_decl and word in _DECL_BUILTINS:
            in_decl = True
            off = w_end
            while off < n:
                while off < n and stmt[off] in " \t\r\n":
                    off += 1
                if off < n and stmt[off] in ("-", "+") and stmt[off:off + 2] != "--":
                    while off < n and stmt[off] not in " \t\r\n":
                        off += 1
                    continue
                if stmt[off:off + 2] == "--" and (off + 2 == n or stmt[off + 2] in " \t\r\n"):
                    off += 2
                    break
                break
            continue
        m = pat.match(stmt, off)
        if m is not None:
            if pat is _ARRAY_ASSIGN_HEAD_RE:
                a_end = _match_any_assign_end(stmt, off)
                if a_end is not None:
                    out.append((s_start + m.start(), s_start + a_end, m))
                    off = a_end
                    continue
            elif m.end() == n or stmt[m.end()] in " \t\r\n":
                out.append((s_start + m.start(), s_start + m.end(), m))
                off = m.end()
                continue
        assign_end = _match_any_assign_end(stmt, off)
        if assign_end is not None:
            off = assign_end
            continue
        if in_decl:
            off = w_end
            continue
        return []
    return out


def _strip_line_continuations(text: str) -> str:
    """Remove unquoted backslash-newline line continuations (shell preprocessing)."""
    if "\\\n" not in text:
        return text
    out: list[str] = []
    in_s = False
    in_d = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_s:
            out.append(ch)
            if ch == "'":
                in_s = False
            i += 1
            continue
        if in_d:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                if text[i + 1] != "\n":
                    out.append(text[i:i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_d = False
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
            _nl = text.find("\n", i)
            if _nl == -1:
                out.append(text[i:])
                break
            out.append(text[i:_nl + 1])
            i = _nl + 1
            continue
        if ch == "\\" and i + 1 < n:
            if text[i + 1] != "\n":
                out.append(text[i:i + 2])
            i += 2
            continue
        if ch == "'":
            in_s = True
        elif ch == '"':
            in_d = True
        out.append(ch)
        i += 1
    return "".join(out)


def _shell_keyword_at_cmd_pos(cmd: str, pos: int) -> bool:
    """True when the keyword at ``pos`` is in shell command position."""
    j = pos - 1
    while j >= 0 and cmd[j] in " \t\r":
        j -= 1
    if j < 0:
        return True
    if cmd[j] in ";|&\n({)":
        return True
    k = j
    while k >= 0 and (cmd[k].isalnum() or cmd[k] in "_!"):
        k -= 1
    return cmd[k + 1:j + 1] in (
        "then", "do", "else", "elif", "if", "while", "until", "for", "select", "!",
    )


def _extract_balanced_loops(
    cmd: str,
    unquoted: list[bool],
) -> list[tuple[str, int, int, int, int, int, int]]:
    """Return balanced ``(kw, kw_start, kw_end, do_start, do_end, done_start, done_end)``."""
    loops: list[tuple[str, int, int, int, int, int, int]] = []
    lstack: list[tuple[str, int, int, int, int]] = []
    for m in re.finditer(r"\b(for|select|while|until|do|done)\b", cmd):
        if not unquoted[m.start()]:
            continue
        if not _shell_keyword_at_cmd_pos(cmd, m.start()):
            continue
        tok = m.group(1)
        if tok in ("for", "select", "while", "until"):
            lstack.append((tok, m.start(), m.end(), -1, -1))
        elif tok == "do":
            if lstack and lstack[-1][3] < 0:
                kw, ks, ke, _, _ = lstack[-1]
                lstack[-1] = (kw, ks, ke, m.start(), m.end())
        elif tok == "done" and lstack:
            kw, ks, ke, ds, de = lstack.pop()
            if ds >= 0:
                loops.append((kw, ks, ke, ds, de, m.start(), m.end()))
    return loops


def _body_has_unconditional_break(body: str) -> bool:
    """True when a loop body executes ``break`` unconditionally on its first pass."""
    depth = 0
    prev_sep = ""
    for s_start, s_end in _split_shell_statements_with_spans(body):
        stmt = body[s_start:s_end].strip()
        if not stmt:
            prev_sep = ""
            continue
        first_tok = stmt.split(None, 1)[0]
        if first_tok in ("if", "case", "for", "select", "while", "until"):
            depth += 1
        elif first_tok in ("fi", "esac", "done"):
            depth = max(0, depth - 1)
        elif depth == 0 and prev_sep not in ("&&", "||") and first_tok not in ("elif", "else"):
            parsed = _shell_simple_segments_ex(stmt)
            if parsed:
                seg, _r, _sep = parsed[0]
                idx = _advance_shell_exec_index(seg, 0)
                if idx < len(seg) and os.path.basename(seg[idx]) == "break":
                    return True
        sep_tail = body[s_end:s_end + 2]
        prev_sep = sep_tail if sep_tail in ("&&", "||") else ""
    return False


def _shell_scope_spans(
    cmd: str,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]]:
    """Return unquoted ``(...)`` spans, live loop spans, and dead loop spans."""
    unquoted = _unquoted_char_mask(cmd)
    n = len(cmd)
    paren_spans: list[tuple[int, int]] = []
    stack: list[int] = []
    for i in range(n):
        if not unquoted[i]:
            continue
        if cmd[i] == "(":
            stack.append(i)
        elif cmd[i] == ")" and stack:
            paren_spans.append((stack.pop(), i))
    live_loop_spans: list[tuple[int, int]] = []
    dead_loop_spans: list[tuple[int, int]] = []
    for kw, ks, ke, ds, _de, _dns, dne in _extract_balanced_loops(cmd, unquoted):
        if kw in ("while", "until"):
            cond = cmd[ke:ds].strip().rstrip(";").strip()
            if (
                (kw == "while" and cond in ("false", "/bin/false", "/usr/bin/false"))
                or (kw == "until" and cond in ("true", ":", "/bin/true", "/usr/bin/true"))
                or (
                    kw == "until"
                    and re.fullmatch(
                        r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*getopts\b[^;&|\n]*", cond,
                    )
                )
            ):
                dead_loop_spans.append((ks, dne))
                continue
        live_loop_spans.append((ks, dne))
    return paren_spans, live_loop_spans, dead_loop_spans


def _expand_local_shell_assignments_variants(
    cmd: str,
    *,
    base_env: dict[str, str] | None = None,
    _initial_cur: dict[str, str] | None = None,
    _depth: int = 0,
) -> list[str]:
    """Expand shell-local ``VAR=...`` left-to-right plus bounded reassignment variants.

    Grok runs handler commands through ``sh -c``; a local variable can split
    our script stem (``A=.../tortoise-session; $A-end.sh``), feed a parameter
    modifier (``S=sessionX; tortoise-${S%X}-end.sh``), or be reassigned later
    (``S=session; ...$S...; S=other``) or inside branches.  Sequential
    expansion preserves each use's in-scope value; bounded alternates cover
    earlier/other branch values and macOS Bash 3.2 empty-glob replacement.
    """
    cmd = _strip_line_continuations(cmd)
    unquoted = _unquoted_char_mask(cmd)
    non_single = _non_single_quoted_mask(cmd)
    loop_records = _extract_balanced_loops(cmd, unquoted)
    stmt_events: list[tuple[str, int, int, str, str | None, object]] = []
    protected_spans: list[tuple[int, int]] = []
    assign_events: list[tuple[str, int, int, str, str | None, object]] = []

    for kw, ks, ke, ds, _de, _dns, _dne in loop_records:
        if kw not in ("while", "until"):
            continue
        cond_raw = cmd[ke:ds].strip().rstrip(";").strip()
        if not cond_raw:
            continue
        parsed_c = _shell_simple_segments_ex(cond_raw)
        if not parsed_c:
            continue
        cseg, _cr, _cs = parsed_c[0]
        c_off = 0
        saw_bang = False
        while c_off < len(cseg) and cseg[c_off] == "!":
            saw_bang = not saw_bang
            c_off += 1
        if kw == "until" and not saw_bang:
            continue
        if kw == "while" and saw_bang:
            continue
        c_idx = _advance_shell_exec_index(cseg, c_off)
        if c_idx < len(cseg) and os.path.basename(cseg[c_idx]) == "read":
            r_info = _parse_read_invocation(cseg, c_idx, None)
            if r_info is not None and r_info[0]:
                stmt_events.append(
                    ("read_loop_shadow", ks, ds, cmd[ks:ds], None, r_info[0]),
                )
                protected_spans.append((ks, ds))

    _stmt_spans = _split_shell_statements_with_spans(cmd)
    for _si, (s_start, s_end) in enumerate(_stmt_spans):
        if any(ps <= s_start and s_end <= pe for ps, pe in protected_spans):
            continue
        stmt = cmd[s_start:s_end]
        stripped = stmt.lstrip()
        if not stripped:
            continue
        unwrapped = _unwrap_subshell_stmt(stmt) if _depth < 8 else None
        if unwrapped is not None:
            stmt_events.append(("subshell_block", s_start, s_end, stmt, None, unwrapped))
            protected_spans.append((s_start, s_end))
            continue
        fm = _FOR_IN_RE.match(stripped)
        if fm is None:
            _kw_m = re.match(r"^(?:(?:if|then|else|elif|do)\s+)+", stripped)
            if _kw_m is not None:
                fm = _FOR_IN_RE.match(stripped, _kw_m.end())
        if fm is not None:
            for_id = s_start
            stmt_events.append(("for_shadow", s_start, s_end, stmt, fm.group(1), for_id))
            for _lkw, _lks, _lke, _lds, _lde, _ldns, _ldne in loop_records:
                if s_start <= _lks < s_end:
                    stmt_events.append(("for_done", _ldne, _ldne, "", fm.group(1), for_id))
                    break
            continue
        if any(ps <= s_start < pe or ps < s_end <= pe for ps, pe in protected_spans):
            continue
        handled = False
        parsed_segs = _shell_simple_segments_ex(stmt)
        if parsed_segs:
            seg, in_redirs, _sep = parsed_segs[0]
            idx = _advance_shell_exec_index(seg, 0)
            if idx < len(seg):
                base = os.path.basename(seg[idx])
                if base == "printf" and idx + 2 < len(seg) and seg[idx + 1] == "-v":
                    vname = seg[idx + 2]
                    rem = seg[idx + 3:]
                    if vname.isidentifier() and rem:
                        stmt_events.append(("printf_v", s_start, s_end, stmt, vname, rem))
                        protected_spans.append((s_start, s_end))
                        handled = True
                elif base == "read":
                    here_vals = [tgt for op, tgt in in_redirs if op == "<<<"]
                    if here_vals:
                        r_info = _parse_read_invocation(seg, idx, None)
                        if r_info is not None and r_info[0]:
                            stmt_events.append(
                                ("read", s_start, s_end, stmt, None, (seg, idx, here_vals[-1])),
                            )
                            protected_spans.append((s_start, s_end))
                            handled = True
                elif base == "getopts" and idx + 3 < len(seg):
                    _optstr = seg[idx + 1]
                    _gargs = seg[idx + 3:]
                    _in_loop = False
                    for _lkw, _lks, _lke, _lds, _lde, _ldns, _ldne in loop_records:
                        if _lkw in ("while", "until") and _lks < s_end and s_start < _lds:
                            _cond_txt = cmd[_lke:_lds].strip()
                            _is_neg = _cond_txt.startswith("!")
                            if (_lkw == "while" and not _is_neg) or (_lkw == "until" and _is_neg):
                                _in_loop = not _body_has_unconditional_break(cmd[_lde:_ldns])
                            break
                    stmt_events.append(
                        ("getopts", s_start, s_end, stmt, "OPTARG", (_optstr, _gargs, _in_loop)),
                    )
                    protected_spans.append((s_start, s_end))
                    handled = True
                elif base == "eval":
                    ej = idx + 1
                    if ej < len(seg) and seg[ej] == "--":
                        ej += 1
                    if ej < len(seg):
                        _eval_text = " ".join(seg[ej:])
                        _eval_uq = _unquoted_char_mask(_eval_text)
                        _assigns_list: list[tuple[str, str, str]] = []
                        for _es, _ee in _split_shell_statements_with_spans(_eval_text):
                            for _as, _ae, em in _leading_statement_assign_matches(
                                _eval_text[_es:_ee], _es, _eval_uq, _SINGLE_SCALAR_ASSIGN_RE,
                            ):
                                if not (
                                    em.end() < len(_eval_text[_es:_ee])
                                    and _eval_text[_es:_ee][em.end()] == "("
                                ):
                                    _assigns_list.append(
                                        (em.group(1), em.group(2), em.group(3)),
                                    )
                        if _assigns_list:
                            stmt_events.append(
                                ("eval_assign", s_start, s_end, stmt, None, _assigns_list),
                            )
                            protected_spans.append((s_start, s_end))
                            handled = True
        if not handled:
            for a_start, a_end, m in _leading_statement_assign_matches(
                stmt, s_start, unquoted, _SINGLE_SCALAR_ASSIGN_RE,
            ):
                # Skip `P=$(...)` / `A=(...)` so command-substitution and array
                # expansion handle them instead of truncating `$P` to `$`.
                if a_end < len(cmd) and cmd[a_end] == "(":
                    continue
                assign_events.append(
                    ("assign", a_start, a_end, m.group(0), m.group(1), (m.group(2), m.group(3))),
                )

    all_events: list[tuple[str, int, int, str, str | None, object]] = (
        list(stmt_events) + assign_events
    )
    for pm in re.finditer(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:?=)([^}]*)\}", cmd):
        if not non_single[pm.start()]:
            continue
        if any(ps <= pm.start() < pe for ps, pe in protected_spans):
            continue
        all_events.append(
            ("param_assign", pm.start(), pm.end(), pm.group(0), pm.group(1), (pm.group(2), pm.group(3))),
        )
    if not all_events and not _initial_cur:
        return [cmd]
    all_events.sort(key=lambda ev: (ev[1], ev[2], 0 if ev[0] == "for_done" else 1))

    segments: list[tuple[str, str, str | None, object, str | None]] = []
    _paren_spans, _live_loop_spans, _dead_loop_spans = _shell_scope_spans(cmd)

    def _event_scope(ev_kind: str, ev_start: int, ev_end: int) -> str | None:
        if ev_kind == "subshell_block":
            return None
        if any(a <= ev_start < b or ev_start <= a < ev_end for a, b in _dead_loop_spans):
            return "dead_loop"
        if any(a <= ev_start and ev_end <= b for a, b in _paren_spans):
            return "subshell"
        if any(a <= ev_start < b or ev_start <= a < ev_end for a, b in _live_loop_spans):
            return "loop"
        for _si, (s_start, s_end) in enumerate(_stmt_spans):
            if s_start <= ev_start < s_end:
                if _stmt_is_pipeline_or_bg(cmd, _stmt_spans, _si):
                    return "subshell"
                break
        return None

    pos = 0
    for kind, ev_start, ev_end, raw, name, payload in all_events:
        if ev_start < pos:
            continue
        if ev_start > pos:
            segments.append(("plain", cmd[pos:ev_start], None, None, None))
        segments.append((kind, raw, name, payload, _event_scope(kind, ev_start, ev_end)))
        pos = ev_end
    if pos < len(cmd):
        segments.append(("plain", cmd[pos:], None, None, None))

    def _run_sequential(
        empty_glob_replaces: bool,
    ) -> tuple[str, dict[str, str], dict[str, list[str]], bool, set[str], bool]:
        cur: dict[str, str] = dict(_initial_cur) if _initial_cur else {}
        history: dict[str, list[str]] = {}
        loop_alt_names: set[str] = set()
        saved_for_words: dict[int, list[str]] = {}
        seq_parts: list[str] = []
        saw_assign = bool(_initial_cur)
        saw_multi_getopts = False
        getopts_step = 0
        optind_override: int | None = None

        def _apply_cur(name: str, val: str, scope: str | None) -> None:
            nonlocal optind_override, getopts_step
            # Dead loops and subshell/pipeline/background assignments never persist
            # to outer scope; live loop bodies keep history alternates.
            if scope in ("subshell", "dead_loop"):
                return
            cur[name] = val
            if name == "OPTIND":
                oi = _safe_int(val)
                if oi is not None and oi >= 1:
                    optind_override = oi
                    getopts_step = 0
            if scope == "loop":
                loop_alt_names.add(name)

        def _record_hist(name: str, val: str, scope: str | None) -> None:
            if scope in ("subshell", "dead_loop"):
                return
            hist = history.setdefault(name, [])
            if val not in hist and len(hist) < 8:
                hist.append(val)

        for kind, raw, name, payload, scope in segments:
            if kind == "plain":
                seq_parts.append(_subst_local_shell_vars(
                    raw,
                    cur,
                    base_env=base_env,
                    empty_glob_replaces=empty_glob_replaces,
                ))
                continue
            if kind == "subshell_block":
                assert isinstance(payload, tuple)
                pre, inner, post = payload
                sub_vars = _expand_local_shell_assignments_variants(
                    inner,
                    base_env=base_env,
                    _initial_cur=dict(cur),
                    _depth=_depth + 1,
                )
                if sub_vars and sub_vars[0] != inner:
                    saw_assign = True
                seq_parts.append(pre + (sub_vars[0] if sub_vars else inner) + post)
                continue
            if kind == "read_loop_shadow":
                assert isinstance(payload, list)
                for rvar in payload:
                    cur.pop(rvar, None)
                seq_parts.append(raw)
                continue
            if kind == "for_shadow":
                assert name is not None and isinstance(payload, int)
                saw_assign = True
                _hdr = _subst_local_shell_vars(
                    raw,
                    cur,
                    base_env=base_env,
                    empty_glob_replaces=empty_glob_replaces,
                )
                _fm = re.match(
                    r"^\s*(?:(?:if|then|else|elif|do)\s+)*(?:for|select)\s+[A-Za-z_][A-Za-z0-9_]*\s+in\s+(.*)$",
                    _hdr,
                    re.DOTALL,
                )
                _fwords = _shell_split_fragments(_fm.group(1)) if _fm else []
                saved_for_words[payload] = _fwords
                _prev_val = cur.get(name)
                if _prev_val is None and base_env and name in base_env:
                    _prev_val = base_env[name]
                if _prev_val is not None:
                    _record_hist(name, _prev_val, scope)
                cur.pop(name, None)
                seq_parts.append(_hdr)
                continue
            if kind == "for_done":
                assert name is not None and isinstance(payload, int)
                _fwords = saved_for_words.get(payload, [])
                if _fwords:
                    last_w = _fwords[-1]
                    _apply_cur(name, last_w, scope)
                    _record_hist(name, last_w, scope)
                continue
            if kind == "printf_v":
                saw_assign = True
                assert name is not None and isinstance(payload, list)
                env_now = {**base_env, **cur} if base_env else cur
                rem_exp = [
                    _expand_grok_shell_env(t, env_now) if "$" in t else t
                    for t in payload
                ]
                new_val = _approx_sub_output(
                    "printf " + " ".join(shlex.quote(t) for t in rem_exp),
                )
                _apply_cur(name, new_val, scope)
                _record_hist(name, new_val, scope)
                seq_parts.append(raw)
                continue
            if kind == "read":
                saw_assign = True
                assert isinstance(payload, tuple)
                rseg, ridx, raw_hval = payload
                r_parsed = _parse_read_invocation(rseg, ridx, cur.get("IFS"))
                if r_parsed is not None and r_parsed[0]:
                    read_vars, _an, delim, nchars, exact_n, eff_ifs = r_parsed
                    env_now = {**base_env, **cur} if base_env else cur
                    exp_hval = _expand_grok_shell_env(raw_hval, env_now) if "$" in raw_hval else raw_hval
                    rmap, _ = _apply_read_chunk(
                        exp_hval,
                        delim=delim,
                        nchars=nchars,
                        exact_n=exact_n,
                        eff_ifs=eff_ifs,
                        target_vars=read_vars,
                        arr_name=None,
                    )
                    for rname, rval in rmap.items():
                        _apply_cur(rname, rval, scope)
                        _record_hist(rname, rval, scope)
                seq_parts.append(raw)
                continue
            if kind == "param_assign":
                assert name is not None and isinstance(payload, tuple)
                colon_eq, default_raw = payload
                existing = (
                    cur[name]
                    if name in cur
                    else (base_env.get(name) if base_env else None)
                )
                if (colon_eq == ":=" and not existing) or (colon_eq == "=" and existing is None):
                    saw_assign = True
                    new_val = _eval_local_assign_rhs(
                        default_raw,
                        cur,
                        base_env=base_env,
                        empty_glob_replaces=empty_glob_replaces,
                    )
                    _apply_cur(name, new_val, scope)
                    _record_hist(name, new_val, scope)
                seq_parts.append(raw)
                continue
            if kind == "getopts":
                saw_assign = True
                assert name is not None and isinstance(payload, tuple)
                optstr, gargs, in_loop = payload
                steps = _parse_getopts_steps(
                    optstr, gargs, start_optind=optind_override or 1,
                )
                if steps:
                    if in_loop:
                        non_empty = [gv for gv in steps if gv]
                        if len(non_empty) > 1:
                            saw_multi_getopts = True
                        for _gval in non_empty:
                            _record_hist(name, _gval, scope)
                        if non_empty:
                            _apply_cur(name, non_empty[-1], scope)
                    else:
                        val = steps[getopts_step] if getopts_step < len(steps) else ""
                        getopts_step += 1
                        _apply_cur(name, val, scope)
                        _record_hist(name, val, scope)
                seq_parts.append(raw)
                continue
            if kind == "eval_assign":
                saw_assign = True
                assert isinstance(payload, list)
                for ename, eplus, erhs in payload:
                    eval_v = _eval_local_assign_rhs(
                        erhs,
                        cur,
                        base_env=base_env,
                        empty_glob_replaces=empty_glob_replaces,
                    )
                    eprev = (
                        cur[ename]
                        if ename in cur
                        else (base_env.get(ename, "") if base_env else "")
                    )
                    enew = (eprev + eval_v) if eplus else eval_v
                    _apply_cur(ename, enew, scope)
                    _record_hist(ename, enew, scope)
                seq_parts.append(raw)
                continue
            saw_assign = True
            assert name is not None and isinstance(payload, tuple)
            plus, rhs = payload
            val = _eval_local_assign_rhs(
                rhs,
                cur,
                base_env=base_env,
                empty_glob_replaces=empty_glob_replaces,
            )
            prev_val = (
                cur[name]
                if name in cur
                else (base_env.get(name, "") if base_env else "")
            )
            new_val = (prev_val + val) if plus else val
            _apply_cur(name, new_val, scope)
            _record_hist(name, new_val, scope)
            seq_parts.append(raw)
        return "".join(seq_parts), cur, history, saw_assign, loop_alt_names, saw_multi_getopts

    seq_text, cur, history, saw_assign, loop_alt_names, has_multi_getopts = _run_sequential(True)
    if not saw_assign:
        return [cmd]
    variants: list[str] = [seq_text]
    seen = {seq_text}
    if "${" in cmd and "/" in cmd:
        seq_bash3, _cur3, _hist3, _saw3, _loop3, _mg3 = _run_sequential(False)
        if seq_bash3 not in seen:
            seen.add(seq_bash3)
            variants.append(seq_bash3)
    has_branch = has_multi_getopts or bool(
        re.search(r"\b(?:if|then|else|elif|case)\b|\|\||&&", cmd),
    )
    alt_names = set(loop_alt_names)
    if has_branch:
        alt_names.update(history)
    for name in alt_names:
        vals = history.get(name, [])
        if len(vals) <= 1:
            continue
        for v in vals:
            if len(variants) >= 16:
                return variants
            alt_env = {**cur, name: v}
            _alt_cur = dict(alt_env)
            _alt_for_words: dict[int, list[str]] = {}
            _cand_parts: list[str] = []
            for kind, raw, _n, _p, _s in segments:
                if kind == "plain":
                    _cand_parts.append(
                        _subst_local_shell_vars(raw, _alt_cur, base_env=base_env),
                    )
                elif kind == "subshell_block":
                    assert isinstance(_p, tuple)
                    pre, inner, post = _p
                    _sub_v = _expand_local_shell_assignments_variants(
                        inner,
                        base_env=base_env,
                        _initial_cur=dict(_alt_cur),
                        _depth=_depth + 1,
                    )
                    _cand_parts.append(pre + (_sub_v[0] if _sub_v else inner) + post)
                elif kind == "for_shadow":
                    _alt_hdr = _subst_local_shell_vars(
                        raw, _alt_cur, base_env=base_env,
                    )
                    _cand_parts.append(_alt_hdr)
                    _alt_fm = re.match(
                        r"^\s*(?:(?:if|then|else|elif|do)\s+)*(?:for|select)\s+[A-Za-z_][A-Za-z0-9_]*\s+in\s+(.*)$",
                        _alt_hdr,
                        re.DOTALL,
                    )
                    if _alt_fm and isinstance(_p, int):
                        _alt_for_words[_p] = _shell_split_fragments(_alt_fm.group(1))
                    if _n is not None:
                        _alt_cur.pop(_n, None)
                elif kind == "for_done":
                    if _n is not None and isinstance(_p, int):
                        _fw = _alt_for_words.get(_p, [])
                        if _fw and _s not in ("subshell", "dead_loop"):
                            _alt_cur[_n] = _fw[-1]
                elif kind == "read_loop_shadow":
                    if isinstance(_p, list):
                        for _rv in _p:
                            _alt_cur.pop(_rv, None)
                    _cand_parts.append(raw)
                else:
                    _cand_parts.append(raw)
            cand = "".join(_cand_parts)
            if cand not in seen:
                seen.add(cand)
                variants.append(cand)
    return variants


def _expand_local_shell_assignments(cmd: str) -> str:
    """Substitute simple shell-local ``VAR=...`` values into later uses."""
    return _expand_local_shell_assignments_variants(cmd)[0]


def _normalize_dot_segments(path_str: str) -> str:
    """Collapse duplicate ``/`` and ``.`` segments without collapsing ``..``."""
    if not path_str:
        return path_str
    leading_slash = path_str.startswith("/")
    trailing_slash = path_str.endswith("/") and len(path_str) > 1
    out: list[str] = []
    for part in path_str.split("/"):
        if not part or part == ".":
            continue
        out.append(part)
    if not out:
        return "/" if leading_slash else "."
    joined = ("/" if leading_slash else "") + "/".join(out)
    if trailing_slash and not joined.endswith("/"):
        joined += "/"
    return joined


def _expand_shell_braces(text: str, *, limit: int = 32, level: int = 0) -> list[str] | None:
    """Expand shell ``{a,b}`` brace lists up to ``limit``; ``None`` if ambiguous."""
    if level > 16:
        return None
    if "{" not in text and "}" not in text:
        return [text]
    out: list[str] = [""]
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            lit = text[i:i + 2]
            out = [p + lit for p in out]
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            close = _find_balanced_brace(text, i + 2)
            if close == -1:
                return None
            lit = text[i:close + 1]
            out = [p + lit for p in out]
            i = close + 1
            continue
        if ch == "{":
            depth = 1
            j = i + 1
            commas: list[int] = []
            while j < n and depth > 0:
                cj = text[j]
                if cj == "\\":
                    j += 2
                    continue
                if cj == "$" and j + 1 < n and text[j + 1] == "{":
                    inner_close = _find_balanced_brace(text, j + 2)
                    if inner_close == -1:
                        return None
                    j = inner_close + 1
                    continue
                if cj == "{":
                    depth += 1
                elif cj == "}":
                    depth -= 1
                    if depth == 0:
                        break
                elif cj == "," and depth == 1:
                    commas.append(j)
                j += 1
            if depth != 0:
                return None
            body = text[i + 1:j]
            if not commas:
                if ".." in body:
                    return None
                lit = text[i:j + 1]
                out = [p + lit for p in out]
                i = j + 1
                continue
            alts: list[str] = []
            start = i + 1
            for c_pos in (*commas, j):
                sub = _expand_shell_braces(
                    text[start:c_pos], limit=limit, level=level + 1,
                )
                if sub is None:
                    return None
                alts.extend(sub)
                start = c_pos + 1
            if len(out) * len(alts) > limit:
                return None
            out = [p + a for p in out for a in alts]
            i = j + 1
            continue
        out = [p + ch for p in out]
        i += 1
    return out


_DOLLAR_EXPR_RE = re.compile(r"\$\{[^}]*\}|\$[A-Za-z0-9_@*#?!$-]+")


def _pattern_can_match_leaf(
    raw_leaf: str,
    spec_name: str,
    *,
    fs_case_insensitive: bool = False,
    allow_pure_dynamic: bool = True,
) -> bool:
    """Sound over-approximation whether shell pattern ``raw_leaf`` can match ``spec_name``.

    Handles exact globs directly, and falls back to a prefix/suffix-preserving
    wildcard over-approximation for braces, ranges, POSIX character classes,
    and extglobs so unrelated names (e.g. ``audit-[[:digit:]].sh``,
    ``audit-{1..3}.sh``) stay ``"foreign"``.
    """
    if not raw_leaf:
        return False
    want_leaf = spec_name.casefold() if fs_case_insensitive else spec_name
    if "{" not in raw_leaf and "}" not in raw_leaf and "`" not in raw_leaf:
        leaf_pat = _DOLLAR_EXPR_RE.sub("*", raw_leaf)
        if "$" not in leaf_pat:
            if (
                not allow_pure_dynamic
                and not leaf_pat.strip("*")
                and "*" not in raw_leaf
            ):
                return False
            cmp_pat = leaf_pat.casefold() if fs_case_insensitive else leaf_pat
            leaf_re, _ = _shell_modifier_pattern_regex(cmp_pat, anchored=True)
            if leaf_re is not None:
                return leaf_re.fullmatch(want_leaf) is not None
    out: list[str] = ["^"]
    has_concrete = False
    in_single = False
    in_double = False
    i = 0
    n = len(raw_leaf)
    while i < n:
        ch = raw_leaf[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                out.append(re.escape(ch.casefold() if fs_case_insensitive else ch))
                has_concrete = True
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and raw_leaf[i + 1] in '$`"\\\n':
                if raw_leaf[i + 1] != "\n":
                    out.append(re.escape(raw_leaf[i + 1].casefold() if fs_case_insensitive else raw_leaf[i + 1]))
                    has_concrete = True
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == "$":
                m = _DOLLAR_EXPR_RE.match(raw_leaf, i)
                if m is not None:
                    out.append(".*")
                    i = m.end()
                else:
                    out.append(".*")
                    break
                continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if raw_leaf[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if raw_leaf[j] == "`":
                        break
                    j += 1
                out.append(".*")
                if j >= n:
                    break
                i = j + 1
                continue
            out.append(re.escape(ch.casefold() if fs_case_insensitive else ch))
            has_concrete = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if raw_leaf[i + 1] != "\n":
                out.append(re.escape(raw_leaf[i + 1].casefold() if fs_case_insensitive else raw_leaf[i + 1]))
                has_concrete = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "$":
            m = _DOLLAR_EXPR_RE.match(raw_leaf, i)
            if m is not None:
                out.append(".*")
                i = m.end()
            else:
                out.append(".*")
                break
            continue
        if ch == "`":
            j = i + 1
            while j < n:
                if raw_leaf[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if raw_leaf[j] == "`":
                    break
                j += 1
            out.append(".*")
            if j >= n:
                break
            i = j + 1
            continue
        if ch == "{":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if raw_leaf[j] == "\\":
                    j += 2
                    continue
                if raw_leaf[j] == "{":
                    depth += 1
                elif raw_leaf[j] == "}":
                    depth -= 1
                j += 1
            if depth == 0:
                body = raw_leaf[i + 1:j - 1]
                if "," not in body and ".." not in body:
                    lit = raw_leaf[i:j]
                    out.append(re.escape(lit.casefold() if fs_case_insensitive else lit))
                    has_concrete = True
                    i = j
                    continue
                out.append(".*")
                has_concrete = True
                i = j
                continue
            # An unmatched `{` is a literal character in shell words.
            out.append(re.escape(ch))
            has_concrete = True
            i += 1
            continue
        if ch == "[":
            j = i + 1
            if j < n and raw_leaf[j] in "!^":
                j += 1
            if j < n and raw_leaf[j] == "]":
                j += 1
            closed = False
            while j < n:
                if raw_leaf[j:j + 2] in ("[:", "[.", "[="):
                    close_tok = ":" if raw_leaf[j + 1] == ":" else raw_leaf[j + 1]
                    end_cls = raw_leaf.find(f"{close_tok}]", j + 2)
                    if end_cls == -1:
                        break
                    j = end_cls + 2
                    continue
                if raw_leaf[j] == "]":
                    closed = True
                    j += 1
                    break
                j += 1
            if closed:
                out.append(".*")
                has_concrete = True
                i = j
                continue
            # An unmatched `[` is literal in shell words.
            out.append(re.escape(ch))
            has_concrete = True
            i += 1
            continue
        if ch in "?*+@!" and i + 1 < n and raw_leaf[i + 1] == "(":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if raw_leaf[j] == "\\":
                    j += 2
                    continue
                if raw_leaf[j] == "(":
                    depth += 1
                elif raw_leaf[j] == ")":
                    depth -= 1
                j += 1
            out.append(".*")
            has_concrete = True
            if depth != 0:
                break
            i = j
            continue
        if ch == "*":
            out.append(".*")
            has_concrete = True
            i += 1
            continue
        if ch == "?":
            out.append(".")
            has_concrete = True
            i += 1
            continue
        out.append(re.escape(ch.casefold() if fs_case_insensitive else ch))
        has_concrete = True
        i += 1
    if not allow_pure_dynamic and not has_concrete:
        return False
    out.append("$")
    try:
        return re.compile("".join(out), re.DOTALL).fullmatch(want_leaf) is not None
    except re.error:
        return True


_POSIX_CHAR_CLASSES: dict[str, str] = {
    "alnum": r"A-Za-z0-9",
    "alpha": r"A-Za-z",
    "blank": r" \t",
    "cntrl": r"\x00-\x1f\x7f",
    "digit": r"0-9",
    "graph": r"\x21-\x7e",
    "lower": r"a-z",
    "print": r"\x20-\x7e",
    "punct": r"""!"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~""",
    "space": r" \t\r\n\v\f",
    "upper": r"A-Z",
    "xdigit": r"0-9A-Fa-f",
}


def _posix_glob_segment_matches(
    pattern: str,
    entry: str,
    *,
    fs_case_insensitive: bool = False,
) -> bool:
    """Match a single path segment glob supporting POSIX ``[:class:]`` brackets."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    in_single = False
    in_double = False
    while i < n:
        ch = pattern[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                out.append(re.escape(ch.casefold() if fs_case_insensitive else ch))
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and pattern[i + 1] in '$`"\\\n':
                if pattern[i + 1] != "\n":
                    out.append(re.escape(pattern[i + 1].casefold() if fs_case_insensitive else pattern[i + 1]))
                i += 2
                continue
            if ch == '"':
                in_double = False
            else:
                out.append(re.escape(ch.casefold() if fs_case_insensitive else ch))
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if pattern[i + 1] != "\n":
                out.append(re.escape(pattern[i + 1].casefold() if fs_case_insensitive else pattern[i + 1]))
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "*":
            out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            j = i + 1
            negated = False
            if j < n and pattern[j] == "!":
                negated = True
                j += 1
            elif j < n and pattern[j] == "^":
                return _pattern_can_match_leaf(
                    pattern, entry,
                    fs_case_insensitive=fs_case_insensitive,
                    allow_pure_dynamic=True,
                )
            cls_parts: list[str] = []
            if j < n and pattern[j] == "]":
                cls_parts.append(r"\]")
                j += 1
            closed = False
            while j < n:
                if pattern[j:j + 2] in ("[.", "[="):
                    return _pattern_can_match_leaf(
                        pattern, entry,
                        fs_case_insensitive=fs_case_insensitive,
                        allow_pure_dynamic=True,
                    )
                if pattern[j:j + 2] == "[:":
                    end_cls = pattern.find(":]", j + 2)
                    if end_cls == -1:
                        break
                    cls_name = pattern[j + 2:end_cls]
                    mapped = _POSIX_CHAR_CLASSES.get(cls_name)
                    if mapped is None:
                        return _pattern_can_match_leaf(
                            pattern, entry,
                            fs_case_insensitive=fs_case_insensitive,
                            allow_pure_dynamic=True,
                        )
                    if fs_case_insensitive and cls_name in ("lower", "upper"):
                        mapped = _POSIX_CHAR_CLASSES["alpha"]
                    cls_parts.append(mapped)
                    j = end_cls + 2
                    continue
                if pattern[j] == "]":
                    closed = True
                    j += 1
                    break
                c = pattern[j]
                if c == "\\" and j + 1 < n:
                    j += 1
                    c = pattern[j]
                cls_c = c.casefold() if fs_case_insensitive else c
                if c == "-" and cls_parts and j + 1 < n and pattern[j + 1] != "]":
                    cls_parts.append("-")
                else:
                    cls_parts.append(re.escape(cls_c))
                j += 1
            if not closed:
                out.append(re.escape("["))
                i += 1
                continue
            out.append(f"[{'^' if negated else ''}{''.join(cls_parts)}]")
            i = j
            continue
        out.append(re.escape(ch.casefold() if fs_case_insensitive else ch))
        i += 1
    out.append("$")
    cmp_entry = entry.casefold() if fs_case_insensitive else entry
    try:
        return re.compile("".join(out), re.DOTALL).fullmatch(cmp_entry) is not None
    except re.error:
        return _pattern_can_match_leaf(
            pattern, entry,
            fs_case_insensitive=fs_case_insensitive,
            allow_pure_dynamic=True,
        )


def _shell_path_pattern_can_match_script(
    frag: str,
    spec_name: str,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    *,
    effective_homes: tuple[str, ...] = (),
    source_dir: Path | None = None,
    path_entries: tuple[str, ...] = (),
    is_shell_exec: bool = True,
    unresolved_rel_path: bool = False,
    in_exec_pos: bool = False,
    is_cwd_operand: bool = False,
    fs_case_insensitive: bool = False,
) -> bool:
    """True when glob/brace/dynamic path fragment ``frag`` can resolve to ``spec_name``."""
    if not frag or not (
        any(ch in frag for ch in "$`*?[]{}")
        or any(op + "(" in frag for op in "@+?!*")
    ):
        return False

    def _bare_parent() -> str | None:
        if source_dir is not None and _parent_matches_hooks_dir(
            source_dir,
            target_parents,
            target_parent_inode,
            fs_case_insensitive=fs_case_insensitive,
        ):
            return str(source_dir)
        if is_shell_exec:
            for p in path_entries:
                if _parent_matches_hooks_dir(
                    p,
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return p
        return None

    def _parent_glob_matches(p_norm: str, norm_targets: list[str]) -> bool:
        if ".." in Path(p_norm).parts or "**" in p_norm:
            return True
        cands = [p_norm]
        p_parts = p_norm.split("/")
        first_glob = next(
            (idx for idx, seg in enumerate(p_parts) if _segment_has_glob(seg)),
            -1,
        )
        if first_glob > 0:
            prefix = "/".join(p_parts[:first_glob]) or "/"
            prefix_path = (
                Path(prefix)
                if prefix.startswith("/") or source_dir is None
                else (source_dir / prefix)
            )
            with contextlib.suppress(OSError, RuntimeError):
                resolved_prefix = str(prefix_path.resolve(strict=True))
                cands.append(_normalize_dot_segments(
                    resolved_prefix.rstrip("/") + "/" + "/".join(p_parts[first_glob:])
                ))
        for cand_norm in cands:
            p_cmp = cand_norm.casefold() if fs_case_insensitive else cand_norm
            p_segs = p_cmp.split("/")
            for t_norm in norm_targets:
                t_segs = t_norm.split("/")
                if len(p_segs) != len(t_segs):
                    continue
                matched = True
                for p_seg, t_seg in zip(p_segs, t_segs, strict=True):
                    if p_seg == t_seg:
                        continue
                    if not _segment_has_glob(p_seg):
                        matched = False
                        break
                    if (
                        t_seg.startswith(".")
                        and not p_seg.startswith((".", "'", '"', "\\"))
                        # An extglob alternative (`@(.cursor)`) or bracket
                        # class (`[.]cursor`) can explicitly start with a dot.
                        and not _segment_has_extglob(p_seg)
                        and not _segment_explicit_leading_dot(p_seg)
                    ):
                        matched = False
                        break
                    if _segment_has_extglob(p_seg):
                        if not _pattern_can_match_leaf(
                            p_seg,
                            t_seg,
                            fs_case_insensitive=fs_case_insensitive,
                            allow_pure_dynamic=False,
                        ):
                            matched = False
                            break
                        continue
                    seg_re, _ = _shell_modifier_pattern_regex(p_seg, anchored=True)
                    if seg_re is None:
                        if not _posix_glob_segment_matches(
                            p_seg, t_seg, fs_case_insensitive=fs_case_insensitive,
                        ):
                            matched = False
                            break
                        continue
                    if seg_re.fullmatch(t_seg) is None:
                        matched = False
                        break
                if matched:
                    return True
        # Walk symlinks inside globbed parent segments, supporting POSIX classes.
        if first_glob == -1:
            return False
        if first_glob > 0:
            prefix = "/".join(p_parts[:first_glob]) or "/"
            start_dir = (
                Path(prefix)
                if prefix.startswith("/") or source_dir is None
                else (source_dir / prefix)
            )
        else:
            start_dir = (
                Path("/")
                if p_norm.startswith("/")
                else (source_dir if source_dir is not None else Path("."))
            )
        cur_dirs = [start_dir]
        for seg in p_parts[first_glob:]:
            next_dirs: list[Path] = []
            seen_next: set[Path] = set()
            seg_has_glob = _segment_has_glob(seg)
            seg_has_extglob = _segment_has_extglob(seg)
            seg_re = (
                _shell_modifier_pattern_regex(
                    seg.casefold() if fs_case_insensitive else seg,
                    anchored=True,
                )[0]
                if seg_has_glob and not seg_has_extglob
                else None
            )
            seg_allows_dot = (
                seg.startswith((".", "'", '"', "\\"))
                or _segment_has_extglob(seg)
                or _segment_explicit_leading_dot(seg)
            )
            for d in cur_dirs:
                if not seg_has_glob:
                    cand = d / seg
                    try:
                        cand_st = os.stat(cand)
                    except OSError as e:
                        if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                            return True
                        continue
                    if stat.S_ISDIR(cand_st.st_mode) and cand not in seen_next:
                        seen_next.add(cand)
                        next_dirs.append(cand)
                    if len(next_dirs) >= 64:
                        return True
                    continue
                try:
                    entries = os.listdir(d)
                except OSError as e:
                    if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                        return True
                    continue
                for entry in entries:
                    literal_match = (
                        entry.casefold() == seg.casefold()
                        if fs_case_insensitive
                        else entry == seg
                    )
                    if not literal_match:
                        if entry.startswith(".") and not seg_allows_dot:
                            continue
                        if seg_has_extglob:
                            if not _pattern_can_match_leaf(
                                seg,
                                entry,
                                fs_case_insensitive=fs_case_insensitive,
                                allow_pure_dynamic=False,
                            ):
                                continue
                        elif seg_re is not None:
                            cmp_entry = entry.casefold() if fs_case_insensitive else entry
                            if seg_re.fullmatch(cmp_entry) is None:
                                continue
                        elif not _posix_glob_segment_matches(
                            seg,
                            entry,
                            fs_case_insensitive=fs_case_insensitive,
                        ):
                            continue
                    cand = d / entry
                    try:
                        cand_st = os.stat(cand)
                    except OSError as e:
                        if e.errno not in (errno.ENOENT, errno.ENOTDIR):
                            return True
                        continue
                    if stat.S_ISDIR(cand_st.st_mode) and cand not in seen_next:
                        seen_next.add(cand)
                        next_dirs.append(cand)
                        if len(next_dirs) >= 64:
                            return True
            cur_dirs = next_dirs
            if not cur_dirs:
                return False
        return any(
            _parent_matches_hooks_dir(
                matched_dir,
                target_parents,
                target_parent_inode,
                fs_case_insensitive=fs_case_insensitive,
            )
            for matched_dir in cur_dirs
        )

    expanded = _expand_shell_braces(frag)
    if expanded is None:
        if "/" not in frag:
            return (
                (
                    _bare_parent() is not None
                    or (is_shell_exec and in_exec_pos and unresolved_rel_path)
                    or (is_shell_exec and is_cwd_operand)
                )
                and _pattern_can_match_leaf(
                    frag,
                    spec_name,
                    fs_case_insensitive=fs_case_insensitive,
                    allow_pure_dynamic=False,
                )
            )
        leaf_tail = frag.rsplit("/", 1)[-1]
        return leaf_tail.count("{") != leaf_tail.count("}") or _pattern_can_match_leaf(
            leaf_tail,
            spec_name,
            fs_case_insensitive=fs_case_insensitive,
            allow_pure_dynamic=False,
        )
    norm_targets = [
        _normalize_dot_segments(tp).casefold() if fs_case_insensitive
        else _normalize_dot_segments(tp)
        for tp in target_parents if tp
    ]
    for pat in expanded:
        if not pat or pat.endswith("/"):
            continue
        if "/" in pat:
            pat_parent, pat_leaf = pat.rsplit("/", 1)
            if not pat_parent:
                pat_parent = "/"
        else:
            bare_parent = _bare_parent()
            if bare_parent is None:
                if (
                    (
                        (is_shell_exec and in_exec_pos and unresolved_rel_path)
                        or (is_shell_exec and is_cwd_operand)
                    )
                    and _pattern_can_match_leaf(
                        pat,
                        spec_name,
                        fs_case_insensitive=fs_case_insensitive,
                        allow_pure_dynamic=False,
                    )
                ):
                    return True
                continue
            pat_parent = bare_parent
            pat_leaf = pat
        leaf_exact = _pattern_can_match_leaf(
            pat_leaf,
            spec_name,
            fs_case_insensitive=fs_case_insensitive,
            allow_pure_dynamic=False,
        )
        if not leaf_exact and (
            "/" not in pat
            or not _pattern_can_match_leaf(
                pat_leaf,
                spec_name,
                fs_case_insensitive=fs_case_insensitive,
                allow_pure_dynamic=True,
            )
        ):
            continue
        if (
            is_shell_exec
            and in_exec_pos
            and leaf_exact
            and _is_unanchored_workspace_path(pat)
        ):
            return True
        parent_norm_raw = _normalize_dot_segments(pat_parent)
        parent_cands = [parent_norm_raw]
        if parent_norm_raw.startswith("~") and not parent_norm_raw.startswith("~/"):
            with contextlib.suppress(RuntimeError, OSError, UnicodeError, ValueError):
                expanded_tilde = os.path.expanduser(parent_norm_raw)
                if expanded_tilde.startswith("/"):
                    parent_cands = [expanded_tilde]
        else:
            for prefix in ("~/", "$HOME/", "${HOME}/"):
                if parent_norm_raw == prefix[:-1] and effective_homes:
                    parent_cands = [h for h in effective_homes if h.startswith("/")]
                    break
                if parent_norm_raw.startswith(prefix) and effective_homes:
                    tail = parent_norm_raw[len(prefix):]
                    parent_cands = [
                        f"{h.rstrip('/')}/{tail}"
                        for h in effective_homes if h.startswith("/")
                    ]
                    break
        for p_cand in parent_cands:
            p_norm = _normalize_dot_segments(p_cand)
            if "$" in p_norm:
                if leaf_exact:
                    return True
                continue
            has_pglob = _segment_has_glob(p_norm)
            if not has_pglob:
                check_p: str | Path = p_norm
                if not p_norm.startswith("/") and source_dir is not None:
                    check_p = source_dir / p_norm
                if _parent_matches_hooks_dir(
                    check_p,
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
                continue
            if _parent_glob_matches(p_norm, norm_targets):
                return True
    return False
def _segment_explicit_leading_dot(seg: str) -> bool:
    """True when ``seg`` can explicitly match a leading dot."""
    if seg.startswith((".", "'", '"', "\\")) or _segment_has_extglob(seg):
        return True
    if seg.startswith("["):
        i = 1
        negated = False
        if i < len(seg) and seg[i] in "!^":
            negated = True
            i += 1
        first = seg[i] if i < len(seg) else ""
        if first == "]":
            first = seg[i + 1] if i + 1 < len(seg) else ""
        if negated:
            return False
        return first == "."
    return False


def _segment_has_extglob(seg: str) -> bool:
    """True when a path segment uses an extglob atom (`@(...)`, `+(...)`, …)."""
    return any(op + "(" in seg for op in "@+?!*")


def _segment_has_glob(seg: str) -> bool:
    """True when a path segment carries glob, POSIX-class, or extglob syntax."""
    return any(ch in seg for ch in "*?[]") or _segment_has_extglob(seg)


def _fragment_leaf_can_match_spec(
    frag: str,
    spec_name: str,
    *,
    fs_case_insensitive: bool = False,
) -> bool:
    """True when the path leaf of ``frag`` (glob/brace/dollar-aware) can name ``spec_name``."""
    if not frag or frag.endswith("/"):
        return False
    expanded = _expand_shell_braces(frag)
    if expanded is None:
        if "/" in frag:
            leaf_tail = frag.rsplit("/", 1)[-1]
            if leaf_tail.count("{") != leaf_tail.count("}"):
                return True
            return _pattern_can_match_leaf(
                leaf_tail,
                spec_name,
                fs_case_insensitive=fs_case_insensitive,
                allow_pure_dynamic=False,
            )
        return _pattern_can_match_leaf(
            frag,
            spec_name,
            fs_case_insensitive=fs_case_insensitive,
            allow_pure_dynamic=False,
        )
    for pat in expanded:
        if not pat or pat.endswith("/"):
            continue
        leaf = pat.rsplit("/", 1)[-1]
        if leaf and _pattern_can_match_leaf(
            leaf,
            spec_name,
            fs_case_insensitive=fs_case_insensitive,
            allow_pure_dynamic=False,
        ):
            return True
    return False


_SHELL_IFS_REF_RE = re.compile(r"\$(?:\{IFS(?![A-Za-z0-9_])[^}]*\}|IFS(?![A-Za-z0-9_]))")


def _has_ansic_quoting(text: str) -> bool:
    """True when ``text`` contains an unquoted shell ANSI-C ``$'...'`` opener."""
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "'":
            return True
        i += 1
    return False


_SHELL_BIN_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
_SHELL_PREFIX_KEYWORDS = frozenset({
    "if", "then", "elif", "else", "fi", "do", "done", "while", "until", "!", "{", "}",
})
_SHELL_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_SHELL_FIND_NAME_FLAGS = frozenset({"-name", "-iname", "-path", "-ipath"})
_FIND_OUTPUT_ACTIONS = frozenset({"-print", "-print0", "-printf", "-ls"})
_FIND_EXPLICIT_ACTIONS = (
    _FIND_OUTPUT_ACTIONS
    | _SHELL_FIND_EXEC_FLAGS
    | frozenset({"-fprint", "-fprint0", "-fprintf", "-fls", "-delete", "-quit"})
)
_SHELL_NO_ARG_WRAPPERS = frozenset({"nohup", "time", "setsid", "builtin"})
_SHELL_WRAPPER_NAMES = _SHELL_NO_ARG_WRAPPERS | frozenset({
    "exec", "command", "env", "timeout", "nice", "stdbuf", "xargs", "sudo",
    "flock", "ionice", "runuser", "taskset", "chrt", "watch", "firejail",
})


def _is_unanchored_workspace_path(path_str: str) -> bool:
    """True for workspace-relative paths or sentinel paths outside ``…/hooks``."""
    if not path_str:
        return False
    if path_str == "__GROK_RUNTIME_SET__":
        return True
    if "/" not in path_str:
        return False
    if path_str.startswith("__GROK_RUNTIME_SET__/"):
        parent_norm = _normalize_dot_segments(path_str.rsplit("/", 1)[0])
        tail = parent_norm[len("__GROK_RUNTIME_SET__"):].strip("/")
        return tail != "hooks"
    return not path_str.startswith(("/", "~", "$", "__GROK_RUNTIME_SET__"))


def _is_generic_wildcard_leaf(leaf: str) -> bool:
    """True when ``leaf`` has wildcards and zero concrete alphanumeric stem chars."""
    if not any(ch in leaf for ch in "*?[]"):
        return False
    stem = leaf.rsplit(".", 1)[0] if "." in leaf else leaf
    stripped = re.sub(r"\[[^\]]*\]|[*?]", "", stem)
    return not any(ch.isalnum() for ch in stripped)


def _is_ascii_digits(s: str) -> bool:
    """True only when ``s`` is non-empty ASCII decimal digits (safe for ``int()``)."""
    return bool(s) and s.isascii() and s.isdigit()


def _safe_int(text: str, *, max_digits: int = 18) -> int | None:
    """Parse a bounded signed ASCII decimal integer without raising ValueError."""
    s = text.strip()
    if not s:
        return None
    digits = s[1:] if s[0] in "+-" else s
    if not digits or len(digits) > max_digits or not digits.isascii() or not digits.isdigit():
        return None
    return int(s)


def _unwrap_subshell_stmt(stmt: str) -> tuple[str, str, str] | None:
    """If ``stmt`` is a single ``(...)`` subshell (plus optional redirs), split it."""
    n = len(stmt)
    open_i = 0
    while open_i < n and stmt[open_i] in " \t\r\n":
        open_i += 1
    if open_i >= n or stmt[open_i] != "(":
        return None
    depth = 1
    in_s = False
    in_d = False
    j = open_i + 1
    while j < n and depth > 0:
        cj = stmt[j]
        if in_s:
            if cj == "'":
                in_s = False
            j += 1
            continue
        if in_d:
            if cj == "\\" and j + 1 < n and stmt[j + 1] in '$`"\\\n':
                j += 2
                continue
            if cj == '"':
                in_d = False
            j += 1
            continue
        if cj == "\\" and j + 1 < n:
            j += 2
            continue
        if cj == "'":
            in_s = True
        elif cj == '"':
            in_d = True
        elif cj == "(":
            depth += 1
        elif cj == ")":
            depth -= 1
            if depth == 0:
                break
        j += 1
    if depth != 0:
        return None
    tail = stmt[j + 1:]
    if _skip_leading_redirs(tail, 0) < len(tail.rstrip(" \t\r\n")):
        return None
    return stmt[:open_i + 1], stmt[open_i + 1:j], stmt[j:]


def _stmt_is_pipeline_or_bg(
    cmd: str,
    stmt_spans: list[tuple[int, int]],
    si: int,
) -> bool:
    """True when statement ``si`` runs inside a pipeline stage or background job."""
    _s_start, s_end = stmt_spans[si]
    if s_end < len(cmd):
        sep = cmd[s_end]
        if sep in "|&" and cmd[s_end:s_end + 2] not in ("||", "&&"):
            return True
    if si > 0:
        prev_end = stmt_spans[si - 1][1]
        if prev_end < len(cmd) and cmd[prev_end] == "|" and cmd[prev_end:prev_end + 2] != "||":
            return True
    return False


_READ_VALUE_OPTS = frozenset({"a", "d", "i", "n", "N", "p", "t", "u"})


def _parse_read_invocation(
    seg: list[str],
    idx: int,
    base_ifs: str | None,
) -> tuple[list[str], str | None, str, int | None, bool, str] | None:
    """Parse ``[IFS=...] read [opts] VAR...`` including combined short option clusters."""
    eff_ifs = " \t\n" if base_ifs is None else base_ifs
    for ptok in seg[:idx]:
        if ptok.startswith("IFS="):
            rhs = ptok[4:]
            eff_ifs = "" if rhs in ("", "''", '""') else _unquote_shell_word(rhs)
    arr_name: str | None = None
    delim = "\n"
    nchars: int | None = None
    exact_n = False
    rj = idx + 1
    while rj < len(seg):
        ropt = seg[rj]
        if ropt == "--":
            rj += 1
            break
        if not ropt.startswith("-") or ropt == "-":
            break
        cluster = ropt[1:]
        k = 0
        consumed = False
        while k < len(cluster):
            ch = cluster[k]
            if ch in _READ_VALUE_OPTS:
                if k + 1 < len(cluster):
                    arg = cluster[k + 1:]
                    rj += 1
                elif rj + 1 < len(seg):
                    arg = seg[rj + 1]
                    rj += 2
                else:
                    arg = ""
                    rj += 1
                if ch == "a":
                    arr_name = arg
                elif ch == "d":
                    delim = arg[:1]
                elif ch == "n":
                    nv = _safe_int(arg)
                    nchars = max(0, nv) if nv is not None else None
                    exact_n = False
                elif ch == "N":
                    nv = _safe_int(arg)
                    nchars = max(0, nv) if nv is not None else None
                    exact_n = True
                consumed = True
                break
            k += 1
        if not consumed:
            rj += 1
    if arr_name is not None:
        if not arr_name.isidentifier():
            return None
        return [], arr_name, delim, nchars, exact_n, eff_ifs
    scalar_vars = [tok for tok in seg[rj:] if tok.isidentifier()]
    if not scalar_vars:
        return None
    return scalar_vars, None, delim, nchars, exact_n, eff_ifs


def _split_ifs_fields(chunk: str, eff_ifs: str, max_vars: int | None) -> list[str]:
    """Split ``chunk`` using POSIX/Bash ``IFS`` rules with optional max field count."""
    if eff_ifs == "":
        return [chunk]
    ifs_ws = {c for c in eff_ifs if c in " \t\n"}
    ifs_nonws = {c for c in eff_ifs if c not in " \t\n"}
    n = len(chunk)
    i = 0
    while i < n and chunk[i] in ifs_ws:
        i += 1
    if i >= n:
        return []
    if max_vars == 1:
        end = n
        while end > i and chunk[end - 1] in ifs_ws:
            end -= 1
        if end > i and chunk[end - 1] in ifs_nonws:
            prev = end - 1
            while prev > i and chunk[prev - 1] in ifs_ws:
                prev -= 1
            if not any(c in ifs_nonws for c in chunk[i:prev]):
                end = prev
        return [chunk[i:end]]
    fields: list[str] = []
    while i < n:
        if max_vars is not None and len(fields) == max_vars - 1:
            rem = chunk[i:]
            end = len(rem)
            while end > 0 and rem[end - 1] in ifs_ws:
                end -= 1
            if end > 0 and rem[end - 1] in ifs_nonws:
                prev = end - 1
                while prev > 0 and rem[prev - 1] in ifs_ws:
                    prev -= 1
                if not any(c in ifs_nonws for c in rem[:prev]):
                    end = prev
            fields.append(rem[:end])
            break
        start = i
        while i < n and chunk[i] not in ifs_ws and chunk[i] not in ifs_nonws:
            i += 1
        fields.append(chunk[start:i])
        while i < n and chunk[i] in ifs_ws:
            i += 1
        if i < n and chunk[i] in ifs_nonws:
            i += 1
            while i < n and chunk[i] in ifs_ws:
                i += 1
    return fields


def _apply_read_chunk(
    raw_input: str,
    *,
    delim: str,
    nchars: int | None,
    exact_n: bool,
    eff_ifs: str,
    target_vars: list[str],
    arr_name: str | None,
) -> tuple[dict[str, str], list[str] | None]:
    """Apply ``read`` delimiter, ``-n``/``-N``, and ``IFS`` splitting to ``raw_input``."""
    if exact_n and nchars is not None:
        chunk = raw_input[:nchars]
    else:
        sep = delim if delim else "\x00"
        chunk = raw_input.split(sep, 1)[0]
        if nchars is not None:
            chunk = chunk[:nchars]
    if arr_name is not None:
        return {}, _split_ifs_fields(chunk, eff_ifs, None)
    fields = _split_ifs_fields(chunk, eff_ifs, len(target_vars))
    return {
        vname: (fields[vi] if vi < len(fields) else "")
        for vi, vname in enumerate(target_vars)
    }, None


def _is_preceded_by_assign_eq(out: list[str]) -> bool:
    """True when ``out`` ends immediately at an assignment ``=`` outside ``(...)``."""
    tail = "".join(out[-16:])[-128:]
    if not tail.endswith("="):
        return False
    return re.search(
        r"(?:^|[;\s&|({])(?:[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=)$",
        tail,
    ) is not None


def _scan_here_string_after_done(cur: str, done_end: int) -> str | None:
    """Extract a ``<<<`` here-string target after ``done``, preserving quoted newlines."""
    n = len(cur)
    i = done_end
    in_s = False
    in_d = False
    while i < n:
        ch = cur[i]
        if in_s:
            if ch == "'":
                in_s = False
            i += 1
            continue
        if in_d:
            if ch == "\\" and i + 1 < n and cur[i + 1] in '$`"\\\n':
                i += 2
                continue
            if ch == '"':
                in_d = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_s = True
            i += 1
            continue
        if ch == '"':
            in_d = True
            i += 1
            continue
        if ch in ";|\n":
            break
        if ch == "&":
            prev_c = cur[i - 1] if i > 0 else ""
            next_c = cur[i + 1] if i + 1 < n else ""
            if prev_c in "<>" or next_c == ">":
                i += 1
                continue
            break
        if cur[i:i + 3] == "<<<":
            j = i + 3
            while j < n and cur[j] in " \t":
                j += 1
            if j >= n:
                return None
            if cur[j:j + 2] == "$'":
                k = j + 2
                while k < n:
                    if cur[k] == "\\" and k + 1 < n:
                        k += 2
                        continue
                    if cur[k] == "'":
                        k += 1
                        break
                    k += 1
                return _decode_ansi_c(cur[j:k])
            end_w = j
            _ws = False
            _wd = False
            while end_w < n:
                _wc = cur[end_w]
                if _ws:
                    if _wc == "'":
                        _ws = False
                    end_w += 1
                    continue
                if _wd:
                    if _wc == "\\" and end_w + 1 < n and cur[end_w + 1] in '$`"\\\n':
                        end_w += 2
                        continue
                    if _wc == '"':
                        _wd = False
                    end_w += 1
                    continue
                if _wc == "\\" and end_w + 1 < n:
                    end_w += 2
                    continue
                if _wc == "'":
                    _ws = True
                    end_w += 1
                    continue
                if _wc == '"':
                    _wd = True
                    end_w += 1
                    continue
                if _wc in ";&|)\n \t\r(<>":
                    break
                end_w += 1
            raw_w = cur[j:end_w]
            return _unquote_shell_word(raw_w) if raw_w else None
        i += 1
    return None


def _shell_simple_segments_full(
    text: str,
    *,
    keep_group_markers: bool = False,
) -> list[tuple[list[str], dict[int, tuple[str, str]], str]]:
    """Split ``text`` into ``(words, fd_map, sep_after)`` simple commands.

    Captures effective redirection state per descriptor left-to-right
    (including heredocs, output redirects, and descriptor dup/move forms),
    consumes every heredoc body in declaration order, discards redirection
    targets from command words, and preserves the exact separator ending each
    segment (distinguishing ``|`` from ``||`` and ``&`` from ``&&``).
    """
    segments: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
    cur_seg: list[str] = []
    fd_sources: dict[int, tuple[str, str]] = {}
    buf: list[str] = []
    buf_had_quote = False
    in_single = False
    in_double = False
    skip_next_redir_fd: int | None = None
    pending_redir: tuple[int, str] | None = None
    cur_heredocs: list[tuple[int, str, bool, str]] = []
    pending_heredocs: list[
        tuple[str, bool, dict[int, tuple[str, str]] | None, list[int], str]
    ] = []
    hd_counter = 0
    fd_hd_id: dict[int, int] = {}
    i = 0
    n = len(text)

    def _apply_redir(fd_num: int, op: str, target: str) -> None:
        nonlocal hd_counter
        if op in ("<<", "<<-"):
            hd_id = hd_counter
            hd_counter += 1
            cur_heredocs.append((hd_id, target, op == "<<-", op))
            fd_hd_id[fd_num] = hd_id
        elif op in ("<&", ">&"):
            if target == "-":
                fd_hd_id.pop(fd_num, None)
            else:
                move_src = target.endswith("-") and len(target) > 1
                src_str = target[:-1] if move_src else target
                if _is_ascii_digits(src_str):
                    src_fd = _safe_int(src_str)
                    if src_fd is not None:
                        if src_fd in fd_hd_id:
                            fd_hd_id[fd_num] = fd_hd_id[src_fd]
                        elif src_fd != fd_num:
                            fd_hd_id.pop(fd_num, None)
                        if move_src and src_fd != fd_num:
                            fd_hd_id.pop(src_fd, None)
                    else:
                        fd_hd_id.pop(fd_num, None)
                else:
                    fd_hd_id.pop(fd_num, None)
        else:
            fd_hd_id.pop(fd_num, None)
        if op in ("<&", ">&"):
            if target == "-":
                fd_sources[fd_num] = (op, "-")
                return
            move_src = target.endswith("-") and len(target) > 1
            src_str = target[:-1] if move_src else target
            if _is_ascii_digits(src_str):
                src_fd = _safe_int(src_str)
                if src_fd is not None:
                    if src_fd in fd_sources:
                        fd_sources[fd_num] = fd_sources[src_fd]
                    elif src_fd != fd_num:
                        fd_sources[fd_num] = (op, src_str)
                    if move_src and src_fd != fd_num:
                        fd_sources[src_fd] = (op, "-")
                    return
            fd_sources[fd_num] = (op, target)
            return
        fd_sources[fd_num] = (op, target)

    def _flush_word() -> None:
        nonlocal skip_next_redir_fd, pending_redir, buf_had_quote
        if not buf and not buf_had_quote:
            return
        word = "".join(buf)
        buf.clear()
        buf_had_quote = False
        if pending_redir is not None:
            fd_num, op = pending_redir
            pending_redir = None
            _apply_redir(fd_num, op, word)
            return
        if skip_next_redir_fd is not None:
            skip_next_redir_fd = None
            return
        cur_seg.append(word)

    def _flush_seg(sep_after: str) -> None:
        nonlocal skip_next_redir_fd, pending_redir
        _flush_word()
        skip_next_redir_fd = None
        pending_redir = None
        if cur_seg or fd_sources:
            fd_map = dict(fd_sources)
            segments.append((list(cur_seg), fd_map, sep_after))
            if cur_heredocs:
                hd_to_fds: dict[int, list[int]] = {}
                for _fd_k, _hd_v in fd_hd_id.items():
                    hd_to_fds.setdefault(_hd_v, []).append(_fd_k)
                for hd_id, hd_delim, hd_strip, hd_op in cur_heredocs:
                    target_fds = hd_to_fds.get(hd_id, [])
                    pending_heredocs.append((
                        hd_delim,
                        hd_strip,
                        fd_map if target_fds else None,
                        target_fds,
                        hd_op,
                    ))
                cur_heredocs.clear()
            cur_seg.clear()
            fd_sources.clear()
            fd_hd_id.clear()
        else:
            if cur_heredocs:
                for _hd_id, hd_delim, hd_strip, hd_op in cur_heredocs:
                    pending_heredocs.append((hd_delim, hd_strip, None, [], hd_op))
                cur_heredocs.clear()
            fd_hd_id.clear()

    def _read_redir_target(pos: int) -> tuple[str, int]:
        out: list[str] = []
        j = pos
        while j < n and text[j] not in " \t\r\n;|&()<>":
            cj = text[j]
            if cj == "\\" and j + 1 < n:
                if text[j + 1] != "\n":
                    out.append(text[j + 1])
                j += 2
                continue
            if cj == "'":
                j += 1
                while j < n and text[j] != "'":
                    out.append(text[j])
                    j += 1
                if j < n:
                    j += 1
                continue
            if cj == '"':
                j += 1
                while j < n and text[j] != '"':
                    if text[j] == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                        if text[j + 1] != "\n":
                            out.append(text[j + 1])
                        j += 2
                        continue
                    out.append(text[j])
                    j += 1
                if j < n:
                    j += 1
                continue
            out.append(cj)
            j += 1
        return "".join(out), j

    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                if text[i + 1] != "\n":
                    buf.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue
        if (
            ch == "#"
            and not buf
            and not buf_had_quote
            and (i == 0 or text[i - 1] in " \t\r\n;|&()")
        ):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            buf_had_quote = True
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'":
            buf_had_quote = True
            in_single = True
            i += 1
            continue
        if ch == '"':
            buf_had_quote = True
            in_double = True
            i += 1
            continue
        if ch == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    j += 1
                    break
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if ch in "$<>" and i + 1 < n and text[i + 1] == "(":
            depth = 1
            j = i + 2
            sub_s = False
            sub_d = False
            while j < n and depth > 0:
                cj = text[j]
                if sub_s:
                    if cj == "'":
                        sub_s = False
                    j += 1
                    continue
                if sub_d:
                    if cj == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if cj == '"':
                        sub_d = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'":
                    sub_s = True
                elif cj == '"':
                    sub_d = True
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if ch == "(" and buf and (
            (buf[-1] and buf[-1][-1] in "@+?*!")
            or (
                not buf_had_quote
                and "".join(buf).endswith("=")
                and "".join(buf).rstrip("+=").isidentifier()
            )
        ):
            depth = 1
            j = i + 1
            arr_s = False
            arr_d = False
            while j < n and depth > 0:
                cj = text[j]
                if arr_s:
                    if cj == "'":
                        arr_s = False
                    j += 1
                    continue
                if arr_d:
                    if cj == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                        j += 2
                        continue
                    if cj == '"':
                        arr_d = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'":
                    arr_s = True
                elif cj == '"':
                    arr_d = True
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if (
            ch in "<>"
            and i + 1 < n
            and text[i + 1] == "("
            and not buf_had_quote
        ):
            depth = 1
            j = i + 2
            p_s = False
            p_d = False
            while j < n and depth > 0:
                cj = text[j]
                if p_s:
                    if cj == "'":
                        p_s = False
                    j += 1
                    continue
                if p_d:
                    if cj == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                        j += 2
                        continue
                    if cj == '"':
                        p_d = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'":
                    p_s = True
                elif cj == '"':
                    p_d = True
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if ch in "<>":
            explicit_fd: int | None = None
            joined_buf = "".join(buf)
            if buf and not buf_had_quote and _is_ascii_digits(joined_buf):
                parsed_fd = _safe_int(joined_buf)
                if parsed_fd is not None:
                    explicit_fd = parsed_fd
                    buf.clear()
                    buf_had_quote = False
                else:
                    _flush_word()
            elif (
                buf
                and not buf_had_quote
                and re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", joined_buf)
            ):
                # `{fd}<file` — bash allocates a descriptor >=10 and assigns its
                # number to the named variable; represent it with a synthetic
                # key so persistence still tracks the target.
                explicit_fd = -1 - len(fd_sources)
                buf.clear()
                buf_had_quote = False
            else:
                _flush_word()
            j = i + 1
            op = ch
            if ch == "<" and text[j:j + 2] in ("<<", "<-"):
                op = text[i:j + 2]
                j += 2
            elif j < n and (
                (ch == "<" and text[j] in "<>&")
                or (ch == ">" and text[j] in ">&|")
            ):
                op = text[i:j + 1]
                j += 1
            eff_fd = explicit_fd if explicit_fd is not None else (0 if ch == "<" else 1)
            tracked_redir = op in (
                "<", "<>", "<<<", "<<", "<<-", "<&", ">&", ">", ">>", ">|",
            )
            if j < n and text[j] not in " \t\r\n;|&()<>":
                target_word, j = _read_redir_target(j)
                if tracked_redir:
                    _apply_redir(eff_fd, op, target_word)
                i = j
                continue
            if tracked_redir:
                pending_redir = (eff_fd, op)
            else:
                skip_next_redir_fd = eff_fd
            i = j
            continue
        if ch in ";|\n&()":
            if ch == "&" and i + 1 < n and text[i + 1] == ">":
                # `&>file` / `&>>file` is a redirection, not a background separator.
                j = i + 2
                op = "&>"
                if j < n and text[j] == ">":
                    op = "&>>"
                    j += 1
                if j < n and text[j] not in " \t\r\n;|&()<>":
                    target_word, j = _read_redir_target(j)
                    _apply_redir(1, op, target_word)
                    i = j
                else:
                    pending_redir = (1, op)
                    i = j
                continue
            if keep_group_markers and ch in "()":
                _flush_seg("")
                segments.append(([], {}, ch))
                i += 1
            elif ch == "|" and i + 1 < n and text[i + 1] == "|":
                _flush_seg("||")
                i += 2
            elif ch == "&" and i + 1 < n and text[i + 1] == "&":
                _flush_seg("&&")
                i += 2
            else:
                _flush_seg(ch)
                i += 1
                if ch == "\n" and pending_heredocs:
                    while pending_heredocs and i < n:
                        hd_delim, hd_strip, hd_map, hd_fds, hd_op = pending_heredocs.pop(0)
                        body_lines: list[str] = []
                        while i < n:
                            nl = text.find("\n", i)
                            line_end = n if nl == -1 else nl
                            raw_line = text[i:line_end]
                            if raw_line.endswith("\r"):
                                raw_line = raw_line[:-1]
                            cmp_line = raw_line.lstrip("\t") if hd_strip else raw_line
                            i = n if nl == -1 else nl + 1
                            if cmp_line == hd_delim:
                                break
                            body_lines.append(cmp_line)
                        if hd_map is not None:
                            hd_body = "\n".join(body_lines)
                            for t_fd in hd_fds:
                                if hd_map.get(t_fd) == (hd_op, hd_delim):
                                    hd_map[t_fd] = (hd_op, hd_body)
                    pending_heredocs.clear()
            continue
        if ch in " \t\r":
            _flush_word()
            i += 1
            continue
        buf.append(ch)
        i += 1
    _flush_seg("")
    return segments


def _shell_simple_segments_ex(
    text: str,
    *,
    keep_group_markers: bool = False,
) -> list[tuple[list[str], list[tuple[str, str]], str]]:
    """Split ``text`` into ``(words, in_redirs, sep_after)`` simple commands."""
    return [
        (words, [fd_map[0]] if 0 in fd_map else [], sep_after)
        for words, fd_map, sep_after in _shell_simple_segments_full(
            text, keep_group_markers=keep_group_markers,
        )
    ]


def _extract_process_sub_bodies(text: str) -> list[str]:
    bodies: list[str] = []
    i = 0
    n = len(text)
    while i + 1 < n:
        if text[i] in "<>" and text[i + 1] == "(":
            depth = 1
            j = i + 2
            p_s = False
            p_d = False
            while j < n and depth > 0:
                cj = text[j]
                if p_s:
                    if cj == "'":
                        p_s = False
                    j += 1
                    continue
                if p_d:
                    if cj == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                        j += 2
                        continue
                    if cj == '"':
                        p_d = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'":
                    p_s = True
                elif cj == '"':
                    p_d = True
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            bodies.append(text[i + 2 : j - 1 if depth == 0 else j])
            i = j
            continue
        i += 1
    return bodies


def _parse_fd_component(raw: str) -> int | None:
    if _is_ascii_digits(raw):
        return _safe_int(raw)
    m = re.fullmatch(r"\[(\d+)\]", raw)
    if m:
        return _safe_int(m.group(1))
    return None


def _parse_fd_path(tok: str) -> int | None:
    """Return the descriptor number for ``/dev/stdin``, ``/dev/fd/N``, or ``/proc/.../fd/N``."""
    if tok in ("/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", "/proc/thread-self/fd/0"):
        return 0
    for prefix in ("/dev/fd/", "/proc/self/fd/", "/proc/thread-self/fd/"):
        if tok.startswith(prefix):
            return _parse_fd_component(tok[len(prefix):])
    return None


def _shell_or_dot_input_fd(seg: list[str], idx: int) -> tuple[bool, int | None]:
    """Return ``(reads_descriptor, fd_num)`` when ``seg[idx]`` reads script code from an fd."""
    base = os.path.basename(seg[idx])
    if base in _SHELL_BIN_NAMES:
        saw_c, saw_s, j = _parse_shell_bin_invocation(seg, idx)
        if saw_c:
            return False, None
        if saw_s or j >= len(seg):
            return True, 0
        fd_num = 0 if seg[j] == "-" else _parse_fd_path(seg[j])
        return (True, fd_num) if fd_num is not None else (False, None)
    if base in (".", "source"):
        j = idx + 1
        if j < len(seg) and seg[j] == "--":
            j += 1
        if j < len(seg):
            fd_num = _parse_fd_path(seg[j])
            if fd_num is not None:
                return True, fd_num
    return False, None


def _resolve_dev_fd_operand(tgt: str, persist_map: dict[int, str]) -> str:
    fd_num = _parse_fd_path(tgt) if tgt else None
    if fd_num is not None and fd_num in persist_map:
        return persist_map[fd_num]
    if (
        tgt
        and persist_map
        and any(ch in tgt for ch in "*?[]")
        and re.match(r"^/(?:dev|proc/(?:self|thread-self))/fd/", tgt)
    ):
        return "\n".join(dict.fromkeys(persist_map.values()))
    return tgt


def _resolve_fd_feed_target(
    fd_num: int,
    fd_map: dict[int, tuple[str, str]],
    persist_map: dict[int, str],
) -> str | None:
    if fd_num in fd_map:
        op, tgt = fd_map[fd_num]
        if op in ("<", "<>"):
            _src_fd = _parse_fd_path(tgt)
            if _src_fd is not None:
                if _src_fd in persist_map:
                    return _resolve_dev_fd_operand(persist_map[_src_fd], persist_map)
                if _src_fd != fd_num and _src_fd in fd_map:
                    op2, tgt2 = fd_map[_src_fd]
                    if op2 in ("<", "<>", "<<<", "<<", "<<-"):
                        return _resolve_dev_fd_operand(tgt2, persist_map)
                    if op2 in ("<&", ">&") and _is_ascii_digits(tgt2):
                        src2 = _safe_int(tgt2)
                        return persist_map.get(src2) if src2 is not None else None
                return None
            if (
                tgt
                and persist_map
                and any(ch in tgt for ch in "*?[]")
                and re.match(r"^/(?:dev|proc/(?:self|thread-self))/fd/", tgt)
            ):
                return "\n".join(dict.fromkeys(persist_map.values()))
            return _resolve_dev_fd_operand(tgt, persist_map)
        if op in ("<&", ">&"):
            if tgt == "-":
                # A same-segment close can follow a dup that already consumed the
                # persisted descriptor; fall back to it (fail closed).
                if fd_num in persist_map:
                    return _resolve_dev_fd_operand(persist_map[fd_num], persist_map)
                return None
            if _is_ascii_digits(tgt):
                src = _safe_int(tgt)
                if src is not None and src in persist_map:
                    return persist_map[src]
                if src is not None and src != fd_num and src in fd_map:
                    op2, tgt2 = fd_map[src]
                    if op2 in ("<", "<>", "<<<", "<<", "<<-"):
                        return _resolve_dev_fd_operand(tgt2, persist_map)
                    if op2 in ("<&", ">&") and _is_ascii_digits(tgt2):
                        src2 = _safe_int(tgt2)
                        return persist_map.get(src2) if src2 is not None else None
                return None
            if persist_map:
                return "\n".join(dict.fromkeys(persist_map.values()))
            return None
        return None
    if fd_num in persist_map:
        return _resolve_dev_fd_operand(persist_map[fd_num], persist_map)
    return None


_NON_STDIN_PIPE_PRODUCERS = frozenset({
    "echo", "printf", ":", "true", "false", "seq", "pwd", "date",
    "id", "whoami", "ls", "stat", "dirname", "basename", "readlink",
    "realpath", "file", "sleep",
})


def _fd_inherits_stdin(fd_map: dict[int, tuple[str, str]], fd: int) -> bool:
    """True when descriptor ``fd`` reads from the command's inherited stdin."""
    if fd not in fd_map:
        return fd == 0
    op, tgt = fd_map[fd]
    if op in ("<&", ">&") and tgt == "0":
        return True
    return op in ("<", "<>") and _parse_fd_path(tgt) == 0


def _fd_inherits_stdout(fd_map: dict[int, tuple[str, str]]) -> bool:
    """True when stdout still flows to the command's inherited stdout/pipe."""
    if 1 not in fd_map:
        return True
    op, tgt = fd_map[1]
    if op in (">&", "<&") and tgt == "1":
        return True
    return (
        op in (">", ">>", ">|", "<>", "&>", "&>>")
        and tgt in ("/dev/stdout", "/dev/fd/1", "/proc/self/fd/1", "/proc/thread-self/fd/1")
    )


def _xargs_arg_file_fd(tok: str) -> int | None:
    """Descriptor an ``xargs -a`` arg-file operand reads from (``-`` is stdin)."""
    return 0 if tok == "-" else _parse_fd_path(tok)


def _parse_xargs_arg_files(
    seg: list[str],
    x_pos: int,
) -> tuple[bool, list[str], int, str | None]:
    """Parse ``xargs`` options from ``x_pos + 1`` including clustered short flags."""
    saw_arg_file = False
    arg_files: list[str] = []
    repl_str: str | None = None
    j = x_pos + 1
    n = len(seg)
    while j < n:
        opt = seg[j]
        if opt == "--":
            j += 1
            break
        if opt in ("-a", "--arg-file") and j + 1 < n:
            saw_arg_file = True
            arg_files.append(seg[j + 1])
            j += 2
            continue
        if opt.startswith("--arg-file="):
            saw_arg_file = True
            arg_files.append(opt.split("=", 1)[1])
            j += 1
            continue
        if opt in ("-I", "-J") and j + 1 < n:
            repl_str = seg[j + 1]
            j += 2
            continue
        if opt.startswith("--replace="):
            repl_str = opt.split("=", 1)[1] or "{}"
            j += 1
            continue
        if opt == "--replace":
            repl_str = "{}"
            j += 1
            continue
        if opt in _XARGS_ONE_OPTS and j + 1 < n:
            j += 2
            continue
        if opt.startswith("--"):
            j += 1
            continue
        if opt.startswith("-") and opt != "-":
            cluster = opt[1:]
            ck = 0
            consumed_next = False
            while ck < len(cluster):
                cch = cluster[ck]
                if cch in ("a", "I", "J", "d", "E", "L", "n", "P", "s"):
                    rest = cluster[ck + 1:]
                    if rest:
                        val = rest
                    elif j + 1 < n:
                        val = seg[j + 1]
                        consumed_next = True
                    else:
                        val = ""
                    if cch == "a":
                        saw_arg_file = True
                        arg_files.append(val)
                    elif cch in ("I", "J"):
                        repl_str = val
                    break
                if cch in ("i", "e", "l"):
                    rest = cluster[ck + 1:]
                    if cch == "i":
                        repl_str = rest or "{}"
                    break
                ck += 1
            j += 2 if consumed_next else 1
            continue
        break
    return saw_arg_file, arg_files, j, repl_str


def _xargs_reads_pipe_stdin(
    seg: list[str],
    x_pos: int,
    fd_map: dict[int, tuple[str, str]],
) -> bool:
    """True when ``xargs`` reads its argument list from the incoming pipeline."""
    saw_arg_file, arg_files, _cmd_j, _repl = _parse_xargs_arg_files(seg, x_pos)
    if not saw_arg_file:
        return _fd_inherits_stdin(fd_map, 0)
    for af in arg_files:
        cfd = _xargs_arg_file_fd(af)
        if cfd is not None and _fd_inherits_stdin(fd_map, cfd):
            return True
    return False


def _xargs_reads_any_live_input(
    seg: list[str],
    x_pos: int,
    fd_map: dict[int, tuple[str, str]],
) -> bool:
    """True when ``xargs`` reads from a source not provably ``/dev/null`` or closed."""
    dead_redirs = {("<", "/dev/null"), ("<>", "/dev/null"), ("<&", "-")}
    saw_arg_file, arg_files, _cmd_j, _repl = _parse_xargs_arg_files(seg, x_pos)
    if not saw_arg_file:
        return fd_map.get(0) not in dead_redirs
    for af in arg_files:
        if af == "/dev/null":
            continue
        cfd = _xargs_arg_file_fd(af)
        if cfd is not None and fd_map.get(cfd) in dead_redirs:
            continue
        return True
    return False


def _parse_cat_operands(p_seg: list[str], p_idx: int) -> tuple[list[int], bool, bool]:
    """Return ``(read_fds, has_non_fd_file, has_non_null_file)`` for a ``cat`` stage."""
    op_j = p_idx + 1
    file_ops: list[str] = []
    after_dd = False
    while op_j < len(p_seg):
        tok = p_seg[op_j]
        if not after_dd and tok == "--":
            after_dd = True
            op_j += 1
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            op_j += 1
            continue
        file_ops.append(tok)
        op_j += 1
    if not file_ops:
        return [0], False, False
    read_fds: list[int] = []
    has_non_fd_file = False
    has_non_null_file = False
    for fop in file_ops:
        if fop == "-":
            read_fds.append(0)
            continue
        cfd = _parse_fd_path(fop)
        if cfd is not None:
            read_fds.append(cfd)
            continue
        has_non_fd_file = True
        if fop != "/dev/null":
            has_non_null_file = True
    return read_fds, has_non_fd_file, has_non_null_file


def _stage_stdin_pass_and_feeds(
    p_seg: list[str],
    p_fd_map: dict[int, tuple[str, str]],
) -> tuple[bool, list[tuple[str, str]], bool, set[int]]:
    """Return ``(reads_upstream, fwd_redirs, emits_own_args, inherited_fds)`` for a stage."""
    p_idx = _advance_shell_exec_index(p_seg, 0)
    p_base = os.path.basename(p_seg[p_idx]) if p_idx < len(p_seg) else ""
    if p_base in _NON_STDIN_PIPE_PRODUCERS:
        emits_own = p_base not in ("true", "false", ":", "sleep")
        return False, [], emits_own, set()
    if p_base == "cat":
        read_fds, has_non_fd_file, has_non_null_file = _parse_cat_operands(p_seg, p_idx)
        inherited_fds: set[int] = set()
        for cfd in read_fds:
            if cfd not in p_fd_map:
                inherited_fds.add(cfd)
            elif p_fd_map[cfd][0] in ("<&", ">&") and _is_ascii_digits(p_fd_map[cfd][1]):
                sfd = _safe_int(p_fd_map[cfd][1])
                if sfd is not None:
                    inherited_fds.add(sfd)
            elif p_fd_map[cfd][0] in ("<", "<>"):
                sfd = _parse_fd_path(p_fd_map[cfd][1])
                if sfd is not None:
                    inherited_fds.add(sfd)
        reads_upstream = any(_fd_inherits_stdin(p_fd_map, cfd) for cfd in read_fds)
        fwd_redirs = [
            p_fd_map[cfd]
            for cfd in read_fds
            if cfd in p_fd_map and p_fd_map[cfd][0] in ("<", "<>", "<<<", "<<", "<<-")
        ]
        return reads_upstream, fwd_redirs, (has_non_fd_file and has_non_null_file), inherited_fds
    inherited = set()
    if 0 not in p_fd_map:
        inherited.add(0)
    elif p_fd_map[0][0] in ("<&", ">&") and _is_ascii_digits(p_fd_map[0][1]):
        sfd = _safe_int(p_fd_map[0][1])
        if sfd is not None:
            inherited.add(sfd)
    elif p_fd_map[0][0] in ("<", "<>"):
        sfd = _parse_fd_path(p_fd_map[0][1])
        if sfd is not None:
            inherited.add(sfd)
    reads_upstream = _fd_inherits_stdin(p_fd_map, 0)
    fwd_redirs = (
        [p_fd_map[0]]
        if 0 in p_fd_map and p_fd_map[0][0] in ("<", "<>", "<<<", "<<", "<<-")
        else []
    )
    return reads_upstream, fwd_redirs, True, inherited


def _stage_is_identity_passthrough(
    p_seg: list[str],
    p_fd_map: dict[int, tuple[str, str]],
) -> bool:
    """True when a pipeline stage passes stdin through unmodified."""
    if not p_seg and not p_fd_map:
        return True
    p_idx = _advance_shell_exec_index(p_seg, 0)
    if p_idx >= len(p_seg) or os.path.basename(p_seg[p_idx]) != "cat":
        return False
    after_dd = False
    for tok in p_seg[p_idx + 1:]:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            return False
    read_fds, has_non_fd_file, _has_non_null = _parse_cat_operands(p_seg, p_idx)
    if has_non_fd_file:
        return False
    return any(_fd_inherits_stdin(p_fd_map, cfd) for cfd in read_fds)


def _connected_pipe_producers_ex(
    pipe: list[tuple[list[str], dict[int, tuple[str, str]], str]],
    consumer_i: int,
) -> list[tuple[int, list[str], dict[int, tuple[str, str]], list[tuple[str, str]], bool]]:
    """Return upstream pipeline stages reaching ``pipe[consumer_i]`` with feed details."""
    connected: list[
        tuple[int, list[str], dict[int, tuple[str, str]], list[tuple[str, str]], bool]
    ] = []
    for k in range(consumer_i - 1, -1, -1):
        p_seg, p_fd_map, p_sep = pipe[k]
        if not p_seg and not p_fd_map and p_sep in ("(", ")"):
            continue
        if not _fd_inherits_stdout(p_fd_map):
            break
        reads_upstream, fwd_redirs, emits_own, _inh = _stage_stdin_pass_and_feeds(
            p_seg, p_fd_map,
        )
        connected.append((k, p_seg, p_fd_map, fwd_redirs, emits_own))
        if not reads_upstream:
            break
    connected.reverse()
    return connected


def _connected_pipe_producers(
    pipe: list[tuple[list[str], dict[int, tuple[str, str]], str]],
    consumer_i: int,
) -> list[tuple[list[str], dict[int, tuple[str, str]]]]:
    """Return upstream pipeline stages whose stdout actually reaches ``pipe[consumer_i]``."""
    return [
        (p_seg, p_fd_map)
        for _k, p_seg, p_fd_map, _fwd, _emits in _connected_pipe_producers_ex(pipe, consumer_i)
    ]


def _shell_body_consumed_fds(body: str, *, _depth: int = 0) -> set[int]:
    """Return parent descriptors consumed by ``body`` (``-1`` means any persisted fd)."""
    if _depth > 4 or not body:
        return set()
    exec_bins = _SHELL_BIN_NAMES | {".", "source", "eval"}
    _fd_glob_re = re.compile(r"^/(?:dev|proc/(?:self|thread-self))/fd/")
    consumed: set[int] = set()
    pipelines: list[list[tuple[list[str], dict[int, tuple[str, str]], str]]] = []
    cur_pipe: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
    for item in _shell_simple_segments_full(body):
        cur_pipe.append(item)
        if item[2] != "|":
            pipelines.append(cur_pipe)
            cur_pipe = []
    if cur_pipe:
        pipelines.append(cur_pipe)
    for inner_pipe in pipelines:
        for c_i, (cseg, cfd_map, _csep) in enumerate(inner_pipe):
            cfds: set[int] = set()
            x_pos = _find_xargs_exec_pos(cseg)
            if x_pos >= 0 and _xargs_segment_can_execute(
                cseg, x_pos, exec_bins, _depth=_depth + 1,
            ):
                saw_af, arg_files, _cj, _repl = _parse_xargs_arg_files(cseg, x_pos)
                if not saw_af:
                    cfds.add(0)
                else:
                    for af in arg_files:
                        afd = _xargs_arg_file_fd(af)
                        if afd is not None:
                            cfds.add(afd)
                        elif any(ch in af for ch in "*?[]") and _fd_glob_re.match(af):
                            consumed.add(-1)
            else:
                cidx = _advance_shell_exec_index(cseg, 0)
                if cidx < len(cseg):
                    cbase = os.path.basename(cseg[cidx])
                    if cbase in _SHELL_BIN_NAMES:
                        _sc, _ss, cj = _parse_shell_bin_invocation(cseg, cidx)
                        if not _sc and not _ss and cj < len(cseg):
                            _opnd = cseg[cj]
                            if any(ch in _opnd for ch in "*?[]") and _fd_glob_re.match(_opnd):
                                consumed.add(-1)
                    elif cbase in (".", "source"):
                        cj = cidx + 1
                        if cj < len(cseg) and cseg[cj] == "--":
                            cj += 1
                        if cj < len(cseg):
                            _opnd = cseg[cj]
                            if any(ch in _opnd for ch in "*?[]") and _fd_glob_re.match(_opnd):
                                consumed.add(-1)
                    cfds = _shell_or_dot_consumed_fds(cseg, cidx, _depth=_depth + 1)
            for cfd in cfds:
                if cfd == -1:
                    consumed.add(-1)
                    continue
                if cfd not in cfd_map:
                    efd: int | None = cfd
                elif cfd_map[cfd][0] in ("<&", ">&"):
                    _rtgt = cfd_map[cfd][1]
                    if _rtgt == "-":
                        efd = None
                    elif _is_ascii_digits(_rtgt):
                        efd = _safe_int(_rtgt)
                    else:
                        consumed.add(-1)
                        efd = None
                elif cfd_map[cfd][0] in ("<", "<>"):
                    _rtgt = cfd_map[cfd][1]
                    _pfd = _parse_fd_path(_rtgt)
                    if _pfd is not None:
                        efd = _pfd
                    elif any(ch in _rtgt for ch in "*?[]") and _fd_glob_re.match(_rtgt):
                        consumed.add(-1)
                        efd = None
                    else:
                        efd = None
                else:
                    efd = None
                if efd is None:
                    continue
                if efd == 0 and c_i > 0:
                    for pk, pseg, pfd_map, _pfwd, _pem in _connected_pipe_producers_ex(
                        inner_pipe, c_i,
                    ):
                        pidx = _advance_shell_exec_index(pseg, 0)
                        pbase = os.path.basename(pseg[pidx]) if pidx < len(pseg) else ""
                        if pbase in ("true", "false", ":", "sleep"):
                            continue
                        _r0, _f0, _e0, inh0 = _stage_stdin_pass_and_feeds(pseg, pfd_map)
                        has_dd_if = pbase == "dd" and any(
                            t.startswith("if=") for t in pseg[pidx + 1:]
                        )
                        for ifd in inh0:
                            if ifd > 0 or (pk == 0 and not has_dd_if):
                                consumed.add(ifd)
                        for ptok in pseg[pidx + 1:]:
                            cand_tok = ptok.split("=", 1)[1] if "=" in ptok else ptok
                            tfd = _parse_fd_path(cand_tok)
                            if tfd is not None:
                                consumed.add(tfd)
                            elif any(ch in cand_tok for ch in "*?[]") and _fd_glob_re.match(cand_tok):
                                consumed.add(-1)
                else:
                    consumed.add(efd)
    return consumed


def _shell_or_dot_consumed_fds(
    seg: list[str],
    idx: int,
    *,
    _depth: int = 0,
) -> set[int]:
    """Return descriptors read as script code by shell / ``.`` / ``source`` / ``eval``."""
    base = os.path.basename(seg[idx])
    if base in _SHELL_BIN_NAMES:
        saw_c, _saw_s, j = _parse_shell_bin_invocation(seg, idx)
        if saw_c:
            if j < len(seg) and _depth < 4:
                return _shell_body_consumed_fds(seg[j], _depth=_depth + 1)
            return set()
        is_rdr, in_fd = _shell_or_dot_input_fd(seg, idx)
        return {in_fd} if (is_rdr and in_fd is not None) else set()
    if base in (".", "source"):
        is_rdr, in_fd = _shell_or_dot_input_fd(seg, idx)
        return {in_fd} if (is_rdr and in_fd is not None) else set()
    if base == "eval" and _depth < 4:
        ej = idx + 1
        if ej < len(seg) and seg[ej] == "--":
            ej += 1
        if ej < len(seg):
            return _shell_body_consumed_fds(" ".join(seg[ej:]), _depth=_depth + 1)
    return set()


def _stage_pipe_consumer_kind(
    seg: list[str],
    fd_map: dict[int, tuple[str, str]],
    *,
    exec_bins: frozenset[str],
    _depth: int = 0,
) -> tuple[bool, bool]:
    """Return ``(is_exec_xargs_from_pipe, is_shell_from_pipe)`` for a pipe consumer."""
    x_pos = _find_xargs_exec_pos(seg)
    is_exec_xargs = (
        x_pos >= 0
        and _xargs_segment_can_execute(seg, x_pos, exec_bins, _depth=_depth)
        and _xargs_reads_pipe_stdin(seg, x_pos, fd_map)
    )
    idx = _advance_shell_exec_index(seg, 0)
    is_shell = idx < len(seg) and any(
        _fd_inherits_stdin(fd_map, fd)
        for fd in _shell_or_dot_consumed_fds(seg, idx, _depth=_depth)
    )
    return is_exec_xargs, is_shell


def _is_pure_static_printer(raw_prod: str) -> bool:
    """True when ``raw_prod`` is a single static ``echo``/``printf``/``:`` command."""
    segs = _shell_simple_segments_full(raw_prod)
    if len(segs) != 1 or not segs[0][0]:
        return False
    p_seg = segs[0][0]
    p_idx = _advance_shell_exec_index(p_seg, 0)
    if p_idx >= len(p_seg) or os.path.basename(p_seg[p_idx]) not in ("echo", "printf", ":"):
        return False
    in_s = False
    i = 0
    n = len(raw_prod)
    while i < n:
        ch = raw_prod[i]
        if in_s:
            if ch == "'":
                in_s = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_s = True
            i += 1
            continue
        if ch in ("`", "$"):
            return False
        i += 1
    return True


def _shell_simple_segments(text: str) -> list[list[str]]:
    """Split ``text`` into simple-command word lists, skipping unquoted redirections."""
    return [words for words, _redirs, _sep in _shell_simple_segments_ex(text)]


def _is_env_assignment_word(tok: str) -> bool:
    if not tok or tok.startswith("=") or "=" not in tok:
        return False
    lhs = tok.split("=", 1)[0]
    return bool(
        _SHELL_ASSIGN_RE.fullmatch(tok)
        or lhs.isidentifier()
        or (lhs.endswith("+") and lhs[:-1].isidentifier())
    )


def _is_known_zero_arg(
    opt: str,
    zero_opts: frozenset[str],
    one_opts: frozenset[str],
) -> bool:
    """Return True if ``opt`` is a known zero-arg/attached-arg wrapper option."""
    if opt in zero_opts or "=" in opt:
        return True
    if opt.startswith("-") and not opt.startswith("--") and len(opt) > 2:
        if opt[:2] in one_opts:
            return True
        return all(f"-{ch}" in zero_opts for ch in opt[1:])
    return False


_FLOCK_ZERO_OPTS = frozenset({
    "-s", "-x", "-u", "-n", "-o", "-F", "-e",
    "--shared", "--exclusive", "--unlock", "--nonblock", "--nb",
    "--no-fork", "--close", "--verbose",
})
_FLOCK_PRE_ONE_OPTS = frozenset({
    "-w", "-E", "--timeout", "--conflict-exit-code", "-c", "--command",
})
_FLOCK_POST_ONE_OPTS = frozenset({"-c", "--command"})
_IONICE_ONE_OPTS = frozenset({
    "-c", "-n", "-p", "-P", "-u",
    "--class", "--classdata", "--pid", "--pgid", "--uid",
})
_IONICE_ZERO_OPTS = frozenset({"-t", "--ignore"})
_RUNUSER_ONE_OPTS = frozenset({
    "-u", "--user", "-g", "--group", "-G", "--supp-group",
    "-s", "--shell", "-w", "--whitelist-environment",
    "--session-command",
})
_RUNUSER_ZERO_OPTS = frozenset({
    "-l", "--login", "-m", "-p", "--preserve-environment",
    "-P", "--pty", "--no-pty",
})
_TASKSET_ZERO_OPTS = frozenset({"-a", "--all-tasks", "-c", "--cpu-list", "-p", "--pid"})
_CHRT_ONE_OPTS = frozenset({
    "-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline",
})
_CHRT_ZERO_OPTS = frozenset({
    "-a", "--all-tasks", "-b", "--batch", "-d", "--deadline",
    "-f", "--fifo", "-i", "--idle", "-m", "--max", "-o", "--other",
    "-p", "--pid", "-r", "--rr", "-R", "--reset-on-fork", "-v", "--verbose",
})
_WATCH_ONE_OPTS = frozenset({"-n", "--interval", "-q", "--equexit"})
_WATCH_ZERO_OPTS = frozenset({
    "-b", "--beep", "-c", "--color", "-e", "--errexit", "-g", "--chgexit",
    "-p", "--precise", "-r", "--no-rerun", "-t", "--no-title",
    "-w", "--no-wrap", "-x", "--exec",
})
_FIREJAIL_ZERO_OPTS = frozenset({
    "--quiet", "--private", "--noprofile", "--noroot", "--nonewprivs",
    "--nogroups", "--nodbus", "--nosound", "--no3d", "--novideo",
    "--seccomp", "--debug", "--trace", "--overlay", "--overlay-tmpfs", "--x11",
})
_TIME_ZERO_OPTS = frozenset({"-p", "-l"})
_SETSID_ZERO_OPTS = frozenset({"-c", "-f", "-w", "--ctty", "--fork", "--wait"})
_ENV_ONE_OPTS = frozenset({
    "-u", "-C", "-S", "-P", "-a",
    "--unset", "--chdir", "--split-string", "--argv0",
})
_ENV_ZERO_OPTS = frozenset({"-i", "-0", "-v", "--ignore-environment", "--null", "--debug"})
_TIMEOUT_ONE_OPTS = frozenset({"-k", "-s", "--kill-after", "--signal"})
_TIMEOUT_ZERO_OPTS = frozenset({"-v", "--verbose", "--preserve-status", "--foreground"})
_NICE_ONE_OPTS = frozenset({"-n", "--adjustment"})
_STDBUF_ONE_OPTS = frozenset({"-i", "-o", "-e", "--input", "--output", "--error"})
_XARGS_ONE_OPTS = frozenset({
    "-n", "-I", "-J", "-L", "-P", "-d", "-s", "-E", "-a",
    "--max-args", "--max-procs",
    "--delimiter", "--max-chars", "--arg-file",
    "--process-slot-var",
})
_XARGS_ZERO_OPTS = frozenset({
    "-0", "-r", "-t", "-p", "-x", "-o", "-e", "-i", "-l",
    "--null", "--no-run-if-empty", "--verbose", "--interactive",
    "--exit", "--open-tty", "--replace", "--max-lines", "--eof",
})
_SUDO_ONE_OPTS = frozenset({
    "-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-a", "-R", "-c",
    "--user", "--group", "--chdir", "--host", "--prompt",
    "--close-from", "--role", "--type", "--other-user",
    "--command-timeout", "--chroot", "--login-class", "--bsdauth-type",
})
_SUDO_ZERO_OPTS = frozenset({
    "-A", "-b", "-E", "-H", "-i", "-k", "-K", "-n", "-P", "-S", "-s", "-v",
    "--askpass", "--background", "--preserve-env", "--set-home", "--login",
    "--reset-timestamp", "--remove-timestamp", "--non-interactive",
    "--preserve-groups", "--stdin", "--shell", "--validate",
})
_EMPTY_OPTS: frozenset[str] = frozenset()


def _env_split_string_has_command(split_val: str) -> bool:
    """True when ``env -S <split_val>`` itself names an executable utility."""
    segs = _shell_simple_segments(split_val)
    if not segs:
        return False
    toks = segs[0]
    k = 0
    while k < len(toks):
        t = toks[k]
        if t == "--":
            return k + 1 < len(toks)
        if t in _ENV_ONE_OPTS:
            k += 2
            continue
        if t.startswith("-S") and len(t) > 2:
            k += 1
            continue
        if t.startswith("-") and t != "-":
            k += 1
            continue
        if _is_env_assignment_word(t):
            k += 1
            continue
        return True
    return False


def _join_env_split_command(split_val: str, trailing: list[str]) -> str:
    """Combine an ``env -S`` string with trailing argv tokens, preserving plain tildes."""
    if not trailing:
        return split_val
    q_args = [
        shlex.quote(a)
        if (not a or any(ch in " \t\n'\"\\;|&<>()$`*?" for ch in a))
        else a
        for a in trailing
    ]
    return f"{split_val} {' '.join(q_args)}"


def _advance_one_shell_wrapper_checked(seg: list[str], i: int) -> tuple[int, bool]:
    """Advance past one prefix command wrapper; report whether an unknown option was seen."""
    n = len(seg)
    if i >= n:
        return i, False
    base = os.path.basename(seg[i])
    if base not in _SHELL_WRAPPER_NAMES:
        return i, False
    saw_unknown = False
    i += 1
    if base == "exec":
        one_opts = frozenset({"-a"})
        zero_opts = frozenset({"-c", "-l"})
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in one_opts:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, zero_opts, one_opts):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "command":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt == "-p":
                i += 1
                continue
            break
    elif base == "flock":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _FLOCK_PRE_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _FLOCK_ZERO_OPTS, _FLOCK_PRE_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
        if i < n:
            i += 1  # skip the lock-file operand
        while i < n:
            opt = seg[i]
            if opt in _FLOCK_POST_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _FLOCK_ZERO_OPTS, _FLOCK_POST_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "ionice":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _IONICE_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _IONICE_ZERO_OPTS, _IONICE_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "runuser":
        saw_user_opt = False
        saw_non_user_mode_opt = False
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in ("-c", "--command", "--session-command") and i + 1 < n:
                saw_non_user_mode_opt = True
                return n, saw_unknown
            if opt.startswith(("--command=", "--session-command=")):
                saw_non_user_mode_opt = True
                return n, saw_unknown
            if opt in ("-l", "--login", "-f", "--fast"):
                saw_non_user_mode_opt = True
                i += 1
                continue
            if opt in ("-s", "--shell") and i + 1 < n:
                saw_non_user_mode_opt = True
                i += 2
                continue
            if opt.startswith("--shell="):
                saw_non_user_mode_opt = True
                i += 1
                continue
            if opt in ("-u", "--user") and i + 1 < n:
                saw_user_opt = True
                i += 2
                continue
            if opt.startswith("--user=") and len(opt) > len("--user="):
                saw_user_opt = True
                i += 1
                continue
            if opt.startswith("-") and not opt.startswith("--") and len(opt) >= 2:
                cluster = opt[1:]
                consumed_cluster = False
                for ci, cch in enumerate(cluster):
                    if cch in ("l", "f"):
                        saw_non_user_mode_opt = True
                        continue
                    if cch == "c":
                        saw_non_user_mode_opt = True
                        return n, saw_unknown
                    if cch == "s":
                        saw_non_user_mode_opt = True
                        i += 1 if ci + 1 < len(cluster) else (2 if i + 1 < n else 1)
                        consumed_cluster = True
                        break
                    if cch == "u":
                        saw_user_opt = True
                        i += 1 if ci + 1 < len(cluster) else (2 if i + 1 < n else 1)
                        consumed_cluster = True
                        break
                    if cch in ("g", "G", "w"):
                        i += 1 if ci + 1 < len(cluster) else (2 if i + 1 < n else 1)
                        consumed_cluster = True
                        break
                    if f"-{cch}" not in _RUNUSER_ZERO_OPTS:
                        saw_unknown = True
                if not consumed_cluster:
                    i += 1
                continue
            if opt in _RUNUSER_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _RUNUSER_ZERO_OPTS, _RUNUSER_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
        if saw_user_opt and saw_non_user_mode_opt:
            # util-linux `runuser` rejects `-u` combined with `-l`/`-s`/`-f`/`-c`.
            return n, saw_unknown
        if not saw_user_opt and i < n:
            if seg[i] == "-":
                i += 1
            if i < n:
                i += 1  # su-compatible positional user operand
    elif base == "taskset":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _TASKSET_ZERO_OPTS, _EMPTY_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
        if i < n:
            i += 1  # mask/cpu-list operand
    elif base == "chrt":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _CHRT_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _CHRT_ZERO_OPTS, _CHRT_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
        if i < n:
            i += 1  # priority operand
    elif base == "watch":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _WATCH_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _WATCH_ZERO_OPTS, _WATCH_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "firejail":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _FIREJAIL_ZERO_OPTS, _EMPTY_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base in _SHELL_NO_ARG_WRAPPERS:
        zero_opts = (
            _TIME_ZERO_OPTS
            if base == "time"
            else _SETSID_ZERO_OPTS
            if base == "setsid"
            else _EMPTY_OPTS
        )
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, zero_opts, _EMPTY_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "env":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in ("-S", "--split-string") and i + 1 < n:
                if _env_split_string_has_command(seg[i + 1]):
                    return n, saw_unknown
                i += 2
                continue
            if opt.startswith("--split-string="):
                if _env_split_string_has_command(opt.split("=", 1)[1]):
                    return n, saw_unknown
                i += 1
                continue
            if opt.startswith("-S") and len(opt) > 2:
                if _env_split_string_has_command(opt[2:]):
                    return n, saw_unknown
                i += 1
                continue
            if opt in _ENV_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _ENV_ZERO_OPTS, _ENV_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            if _is_env_assignment_word(opt):
                i += 1
                continue
            break
    elif base == "timeout":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _TIMEOUT_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _TIMEOUT_ZERO_OPTS, _TIMEOUT_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
        if i < n:
            i += 1
    elif base == "nice":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _NICE_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not (
                    opt[1:].isdigit()
                    or _is_known_zero_arg(opt, _EMPTY_OPTS, _NICE_ONE_OPTS)
                ):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "stdbuf":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _STDBUF_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _EMPTY_OPTS, _STDBUF_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "xargs":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _XARGS_ONE_OPTS:
                i += 2
                continue
            if opt.startswith(("-i", "-e", "-l")) and len(opt) > 2:
                i += 1
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _XARGS_ZERO_OPTS, _XARGS_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            break
    elif base == "sudo":
        while i < n:
            opt = seg[i]
            if opt == "--":
                i += 1
                break
            if opt in _SUDO_ONE_OPTS:
                i += 2
                continue
            if opt.startswith("-") and opt != "-":
                if not _is_known_zero_arg(opt, _SUDO_ZERO_OPTS, _SUDO_ONE_OPTS):
                    saw_unknown = True
                i += 1
                continue
            if _is_env_assignment_word(opt):
                i += 1
                continue
            break
    return i, saw_unknown


def _advance_one_shell_wrapper(seg: list[str], i: int) -> int:
    """Advance past a single prefix command wrapper and its options."""
    return _advance_one_shell_wrapper_checked(seg, i)[0]


def _advance_shell_exec_index_checked(seg: list[str], start: int = 0) -> tuple[int, bool]:
    """Advance past leading keywords, assignments, and prefix command wrappers."""
    i = start
    n = len(seg)
    saw_unknown = False
    while i < n:
        tok = seg[i]
        if tok == "function":
            i += 1
            if i < n:
                i += 1
            continue
        if (
            "(" in tok
            and tok.endswith(")")
            and not tok.startswith("$")
            and "`" not in tok
            and "=" not in tok
        ):
            i += 1
            continue
        if tok in _SHELL_PREFIX_KEYWORDS or _is_env_assignment_word(tok):
            i += 1
            continue
        next_i, w_unknown = _advance_one_shell_wrapper_checked(seg, i)
        if next_i == i:
            break
        saw_unknown = saw_unknown or w_unknown
        i = next_i
    return i, saw_unknown


def _advance_shell_exec_index(seg: list[str], start: int = 0) -> int:
    """Advance past leading keywords, assignments, and prefix command wrappers."""
    return _advance_shell_exec_index_checked(seg, start)[0]


def _find_xargs_exec_pos(seg: list[str]) -> int:
    """Return index of ``xargs`` in executable position, or ``-1``."""
    i = 0
    n = len(seg)
    while i < n:
        tok = seg[i]
        if tok in _SHELL_PREFIX_KEYWORDS or _is_env_assignment_word(tok):
            i += 1
            continue
        if os.path.basename(tok) == "xargs":
            return i
        next_i = _advance_one_shell_wrapper(seg, i)
        if next_i == i:
            return -1
        i = next_i
    return -1


def _parse_shell_bin_invocation(seg: list[str], idx: int) -> tuple[bool, bool, int]:
    """Parse options after a shell binary, continuing past ``-c`` until the payload.

    Returns ``(saw_c, saw_s, operand_idx)``.
    """
    saw_c = False
    saw_s = False
    j = idx + 1
    n = len(seg)
    while j < n:
        opt = seg[j]
        if opt in ("--", "-"):
            j += 1
            break
        if opt in ("-O", "-o", "+O", "+o", "--rcfile", "--init-file"):
            j += 2
            continue
        if opt.startswith("--"):
            j += 1
            continue
        if len(opt) >= 2 and opt[0] in ("-", "+"):
            if opt[0] == "-":
                if "c" in opt[1:]:
                    saw_c = True
                if "s" in opt[1:]:
                    saw_s = True
            j += 2 if opt[-1] in ("o", "O") else 1
            continue
        break
    return saw_c, saw_s, j


def _subst_shell_positional_args(
    script: str,
    pos_args: list[str],
    *,
    _depth: int = 0,
) -> str:
    """Sequentially substitute positional args, ``set --``, ``shift``, and loops."""
    has_pos_default = bool(re.search(r"\$\{[@*]:[-=+?]", script))
    if not pos_args and not has_pos_default and not re.search(r"\b(?:set|shift)\b", script):
        return script
    if "$" not in script and not re.search(r"\b(?:for|select|getopts)\b", script):
        return script

    def _subst_one_stmt(stmt: str, arg0: str, cur_pos: list[str]) -> str:
        eff_args = [arg0, *cur_pos]
        if cur_pos:
            _quoted_rest = " ".join(shlex.quote(a) for a in cur_pos)

            def _add_implicit_loop_args(m: re.Match[str]) -> str:
                return f"{m.group(1)} {m.group(2)} in {_quoted_rest}{m.group(3)}"

            stmt = re.sub(
                r"\b(for|select)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(;|\n|$)",
                _add_implicit_loop_args,
                stmt,
            )
        if "$" not in stmt:
            return stmt
        out: list[str] = []
        in_single = False
        in_double = False
        i = 0
        n = len(stmt)

        def _fmt_one(val: str) -> str:
            if in_double:
                return val.replace("\\", "\\\\").replace('"', '\\"')
            return shlex.quote(val)

        while i < n:
            ch = stmt[i]
            if in_single:
                out.append(ch)
                if ch == "'":
                    in_single = False
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                if not in_double or stmt[i + 1] in '$`"\\\n':
                    out.append(stmt[i:i + 2])
                    i += 2
                    continue
                out.append(ch)
                i += 1
                continue
            if ch == "'" and not in_double:
                in_single = True
                out.append(ch)
                i += 1
                continue
            if ch == '"':
                in_double = not in_double
                out.append(ch)
                i += 1
                continue
            if ch == "$" and i + 1 < n:
                nxt = stmt[i + 1]
                if nxt in ("@", "*"):
                    rest = cur_pos
                    if in_double and nxt == "@":
                        if rest:
                            out.append('" "'.join(_fmt_one(a) for a in rest))
                        elif (
                            out
                            and out[-1] == '"'
                            and i + 2 < n
                            and stmt[i + 2] == '"'
                        ):
                            out.pop()
                            in_double = False
                            i += 3
                            continue
                    else:
                        out.append(" ".join(_fmt_one(a) for a in rest) if rest else "")
                    i += 2
                    continue
                if nxt.isascii() and nxt.isdigit():
                    k = int(nxt)
                    out.append(_fmt_one(eff_args[k]) if k < len(eff_args) else "")
                    i += 2
                    continue
                if nxt == "{":
                    close = _find_balanced_brace(stmt, i + 2)
                    if close != -1:
                        inner = stmt[i + 2:close]
                        if inner in ("@", "*"):
                            rest = cur_pos
                            if in_double and inner == "@":
                                if rest:
                                    out.append('" "'.join(_fmt_one(a) for a in rest))
                                elif (
                                    out
                                    and out[-1] == '"'
                                    and close + 1 < n
                                    and stmt[close + 1] == '"'
                                ):
                                    out.pop()
                                    in_double = False
                                    i = close + 2
                                    continue
                            else:
                                out.append(
                                    " ".join(_fmt_one(a) for a in rest) if rest else "",
                                )
                            i = close + 1
                            continue
                        if (
                            inner[:1] in ("@", "*")
                            and inner[1:2] == ":"
                            and inner[2:3] in ("-", "=", "+", "?")
                        ):
                            _op = inner[2]
                            _word = _unquote_shell_word(inner[3:])
                            _rest = cur_pos
                            _is_null = (not _rest) or (len(_rest) == 1 and _rest[0] == "")
                            if _op == "=":
                                _vals: list[str] = []
                            elif _op == "?":
                                _vals = [] if _is_null else list(_rest)
                            elif _op == "+":
                                _vals = [_word] if (not _is_null and _word) else []
                            else:
                                _vals = list(_rest) if not _is_null else ([_word] if _word else [])
                            if in_double and inner[0] == "@":
                                if _vals:
                                    out.append('" "'.join(_fmt_one(a) for a in _vals))
                                elif (
                                    out
                                    and out[-1] == '"'
                                    and close + 1 < n
                                    and stmt[close + 1] == '"'
                                ):
                                    out.pop()
                                    in_double = False
                                    i = close + 2
                                    continue
                            else:
                                out.append(
                                    " ".join(_fmt_one(a) for a in _vals)
                                    if _vals else "",
                                )
                            i = close + 1
                            continue
                        if inner[:1] in ("@", "*") and inner[1:2] == ":":
                            _rest = cur_pos
                            _parts = inner[2:].split(":")
                            _start = (_safe_int(_parts[0]) or 0) if _parts[0] else 0
                            if _start < 0:
                                _sliced = _rest[_start:]
                            elif _start >= len(eff_args):
                                _sliced = []
                            else:
                                _sliced = eff_args[_start:]
                            if len(_parts) > 1 and _parts[1]:
                                _slen = _safe_int(_parts[1])
                                if _slen is not None:
                                    _sliced = _sliced[: max(0, _slen)]
                            if in_double and inner[0] == "@":
                                if _sliced:
                                    out.append('" "'.join(_fmt_one(a) for a in _sliced))
                                elif (
                                    out
                                    and out[-1] == '"'
                                    and close + 1 < n
                                    and stmt[close + 1] == '"'
                                ):
                                    out.pop()
                                    in_double = False
                                    i = close + 2
                                    continue
                            else:
                                out.append(
                                    " ".join(_fmt_one(a) for a in _sliced)
                                    if _sliced else "",
                                )
                            i = close + 1
                            continue
                        if _is_ascii_digits(inner):
                            k_opt = _safe_int(inner)
                            out.append(
                                _fmt_one(eff_args[k_opt])
                                if k_opt is not None and k_opt < len(eff_args)
                                else "",
                            )
                            i = close + 1
                            continue
            out.append(ch)
            i += 1
        return "".join(out)

    arg0 = pos_args[0] if pos_args else ""
    cur_pos: list[str] | None = (
        list(pos_args[1:]) if pos_args else ([] if has_pos_default else None)
    )
    parts: list[str] = []
    prev_end = 0
    stmt_spans = _split_shell_statements_with_spans(script)
    for si, (s_start, s_end) in enumerate(stmt_spans):
        if s_start > prev_end:
            parts.append(script[prev_end:s_start])
        stmt = script[s_start:s_end]
        unwrapped = _unwrap_subshell_stmt(stmt) if _depth < 8 else None
        if unwrapped is not None:
            pre, inner, post = unwrapped
            sub_in = [arg0, *cur_pos] if cur_pos is not None else []
            parts.append(pre + _subst_shell_positional_args(inner, sub_in, _depth=_depth + 1) + post)
            prev_end = s_end
            continue
        in_sub = _stmt_is_pipeline_or_bg(script, stmt_spans, si)
        parsed_segs = _shell_simple_segments_ex(stmt)
        if not parsed_segs:
            parts.append(_subst_one_stmt(stmt, arg0, cur_pos) if cur_pos is not None else stmt)
            prev_end = s_end
            continue
        sseg, _s_redirs, _ssep = parsed_segs[0]
        sidx = _advance_shell_exec_index(sseg, 0)
        sbase = os.path.basename(sseg[sidx]) if sidx < len(sseg) else ""
        if sbase == "set":
            stmt_for_set = (
                _subst_one_stmt(stmt, arg0, cur_pos)
                if cur_pos is not None and "$" in stmt
                else stmt
            )
            if stmt_for_set != stmt:
                reparsed = _shell_simple_segments_ex(stmt_for_set)
                if reparsed:
                    sseg = reparsed[0][0]
                    sidx = _advance_shell_exec_index(sseg, 0)
            saw_ddash = False
            sj = sidx + 1
            while sj < len(sseg) and sseg[sj].startswith(("-", "+")):
                if sseg[sj] == "--":
                    saw_ddash = True
                    sj += 1
                    break
                if sseg[sj] == "-":
                    sj += 1
                    break
                if sseg[sj] in ("-o", "+o") and sj + 1 < len(sseg):
                    sj += 2
                    continue
                sj += 1
            if not in_sub and (saw_ddash or sj < len(sseg)):
                cur_pos = list(sseg[sj:])
            parts.append(stmt)
        elif sbase == "shift":
            if cur_pos is not None and not in_sub:
                k_opt = _safe_int(sseg[sidx + 1]) if sidx + 1 < len(sseg) else 1
                if k_opt is not None and 0 <= k_opt <= len(cur_pos):
                    cur_pos = cur_pos[k_opt:]
            parts.append(stmt)
        elif sbase == "getopts" and sidx + 3 == len(sseg) and cur_pos is not None:
            if cur_pos:
                parts.append(f"{stmt} {' '.join(shlex.quote(a) for a in cur_pos)}")
            else:
                parts.append(stmt)
        else:
            parts.append(_subst_one_stmt(stmt, arg0, cur_pos) if cur_pos is not None else stmt)
        prev_end = s_end
    if prev_end < len(script):
        parts.append(script[prev_end:])
    return "".join(parts)


def _collect_nested_shell_commands(
    text: str,
    *,
    max_depth: int = 8,
    max_payloads: int = 128,
) -> tuple[list[str], bool]:
    """Recursively extract ``-c <script>`` payloads; returns ``(payloads, overflow)``."""
    out: list[str] = []
    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(text, 0)]
    q_idx = 0
    while q_idx < len(queue):
        cur, depth = queue[q_idx]
        q_idx += 1
        scan_texts = [cur]
        if _has_ansic_quoting(cur):
            decoded = _decode_ansi_c(cur)
            if decoded != cur:
                scan_texts.append(decoded)
        for scan_src in scan_texts:
            sub_extracted: list[str] = []
            for sub_body in _reconstruct_command_substitutions(
                scan_src, _approx=False,
            )[0]:
                if sub_body.strip():
                    sub_extracted.append(sub_body)
            for payload in sub_extracted:
                if payload in seen:
                    continue
                if depth >= max_depth or len(out) >= max_payloads:
                    return out, True
                seen.add(payload)
                out.append(payload)
                queue.append((payload, depth + 1))
            for seg, seg_fd_map, _seg_sep in _shell_simple_segments_full(scan_src):
                extracted: list[str] = []
                w_i = 0
                while w_i < len(seg) and (
                    seg[w_i] in _SHELL_PREFIX_KEYWORDS or _is_env_assignment_word(seg[w_i])
                ):
                    w_i += 1
                chain_start = w_i
                saw_unknown_chain = False
                while w_i < len(seg):
                    wtok = seg[w_i]
                    if wtok in _SHELL_PREFIX_KEYWORDS or _is_env_assignment_word(wtok):
                        w_i += 1
                        continue
                    w_base = os.path.basename(wtok)
                    if w_base not in _SHELL_WRAPPER_NAMES:
                        break
                    if w_base == "flock":
                        fk = w_i + 1
                        saw_lock_operand = False
                        while fk < len(seg):
                            fopt = seg[fk]
                            if fopt == "--":
                                fk += 1
                                break
                            if fopt in ("-c", "--command") and fk + 1 < len(seg):
                                extracted.append(seg[fk + 1])
                                fk += 2
                                continue
                            if fopt.startswith("--command="):
                                extracted.append(fopt.split("=", 1)[1])
                                fk += 1
                                continue
                            if (
                                not saw_lock_operand
                                and fopt in ("-w", "-E", "--timeout", "--conflict-exit-code")
                                and fk + 1 < len(seg)
                            ):
                                fk += 2
                                continue
                            if fopt.startswith("-") and fopt != "-":
                                fk += 1
                                continue
                            if not saw_lock_operand:
                                saw_lock_operand = True
                                fk += 1
                                continue
                            break
                    elif w_base == "runuser":
                        rk = w_i + 1
                        ru_saw_u = False
                        ru_saw_mode = False
                        ru_cmd: str | None = None
                        while rk < len(seg):
                            ropt = seg[rk]
                            if ropt in ("-l", "--login", "-f", "--fast"):
                                ru_saw_mode = True
                                rk += 1
                                continue
                            if ropt in ("-s", "--shell") and rk + 1 < len(seg):
                                ru_saw_mode = True
                                rk += 2
                                continue
                            if ropt.startswith("--shell="):
                                ru_saw_mode = True
                                rk += 1
                                continue
                            if ropt in ("-u", "--user") and rk + 1 < len(seg):
                                ru_saw_u = True
                                rk += 2
                                continue
                            if ropt.startswith("--user=") and len(ropt) > len("--user="):
                                ru_saw_u = True
                                rk += 1
                                continue
                            if ropt.startswith("-") and not ropt.startswith("--") and len(ropt) >= 2:
                                rcluster = ropt[1:]
                                r_consumed = False
                                for rci, rcch in enumerate(rcluster):
                                    if rcch in ("l", "f"):
                                        ru_saw_mode = True
                                        continue
                                    if rcch == "c":
                                        ru_saw_mode = True
                                        if rci + 1 < len(rcluster):
                                            ru_cmd = rcluster[rci + 1:]
                                        elif rk + 1 < len(seg):
                                            ru_cmd = seg[rk + 1]
                                        if ru_cmd is None:
                                            rk += 1
                                        r_consumed = True
                                        break
                                    if rcch == "s":
                                        ru_saw_mode = True
                                        rk += 1 if rci + 1 < len(rcluster) else (2 if rk + 1 < len(seg) else 1)
                                        r_consumed = True
                                        break
                                    if rcch == "u":
                                        ru_saw_u = True
                                        rk += 1 if rci + 1 < len(rcluster) else (2 if rk + 1 < len(seg) else 1)
                                        r_consumed = True
                                        break
                                    if rcch in ("g", "G", "w"):
                                        rk += 1 if rci + 1 < len(rcluster) else (2 if rk + 1 < len(seg) else 1)
                                        r_consumed = True
                                        break
                                if ru_cmd is not None:
                                    break
                                if not r_consumed:
                                    rk += 1
                                continue
                            if ropt == "--":
                                if ru_saw_u:
                                    break
                                rk += 1
                                continue
                            if ropt in ("-c", "--command", "--session-command") and rk + 1 < len(seg):
                                ru_saw_mode = True
                                ru_cmd = seg[rk + 1]
                                break
                            if ropt.startswith(("--command=", "--session-command=")):
                                ru_saw_mode = True
                                ru_cmd = ropt.split("=", 1)[1]
                                break
                            rk += 1
                        if ru_cmd is not None and not (ru_saw_u and ru_saw_mode):
                            extracted.append(ru_cmd)
                    elif w_base == "env":
                        ek = w_i + 1
                        while ek < len(seg):
                            eopt = seg[ek]
                            if eopt == "--":
                                break
                            if eopt in ("-S", "--split-string") and ek + 1 < len(seg):
                                extracted.append(_join_env_split_command(seg[ek + 1], seg[ek + 2:]))
                                break
                            if eopt.startswith("--split-string="):
                                extracted.append(_join_env_split_command(eopt.split("=", 1)[1], seg[ek + 1:]))
                                break
                            if eopt.startswith("-S") and len(eopt) > 2:
                                extracted.append(_join_env_split_command(eopt[2:], seg[ek + 1:]))
                                break
                            if eopt in ("-u", "-C", "-P", "-a", "--unset", "--chdir", "--argv0") and ek + 1 < len(seg):
                                ek += 2
                                continue
                            if eopt.startswith("-") and eopt != "-":
                                ek += 1
                                continue
                            if _is_env_assignment_word(eopt):
                                ek += 1
                                continue
                            break
                    elif w_base == "watch":
                        wk = w_i + 1
                        runs_via_exec = False
                        while wk < len(seg):
                            wopt = seg[wk]
                            if wopt == "--":
                                wk += 1
                                break
                            if wopt in _WATCH_ONE_OPTS:
                                wk += 2
                                continue
                            if wopt in ("-x", "--exec"):
                                runs_via_exec = True
                                wk += 1
                                continue
                            if wopt.startswith("-") and wopt != "-":
                                wk += 1
                                continue
                            break
                        if not runs_via_exec and wk < len(seg):
                            # procps `watch` concatenates trailing args with spaces for `sh -c`.
                            extracted.append(" ".join(seg[wk:]))
                    next_wi, w_unknown = _advance_one_shell_wrapper_checked(seg, w_i)
                    if next_wi == w_i:
                        break
                    saw_unknown_chain = saw_unknown_chain or w_unknown
                    w_i = next_wi
                if saw_unknown_chain:
                    _payload_ctxs = _SHELL_BIN_NAMES | {"su", "runuser", "flock", "env"}
                    for _ti in range(chain_start + 1, len(seg)):
                        _tok = seg[_ti]
                        if not any(
                            os.path.basename(t) in _payload_ctxs
                            for t in seg[chain_start:_ti]
                        ):
                            continue
                        if _tok in ("-S", "--split-string") and _ti + 1 < len(seg):
                            extracted.append(_join_env_split_command(seg[_ti + 1], seg[_ti + 2:]))
                        elif _tok.startswith("--split-string="):
                            extracted.append(_join_env_split_command(_tok.split("=", 1)[1], seg[_ti + 1:]))
                        elif _tok.startswith("-S") and len(_tok) > 2:
                            extracted.append(_join_env_split_command(_tok[2:], seg[_ti + 1:]))
                        elif _tok in ("-c", "--command") and _ti + 1 < len(seg):
                            extracted.append(seg[_ti + 1])
                        elif _tok.startswith("--command="):
                            extracted.append(_tok.split("=", 1)[1])
                if w_i < len(seg):
                    idx = w_i
                    base = os.path.basename(seg[idx])
                    if base in _SHELL_BIN_NAMES:
                        saw_c, _saw_s, j = _parse_shell_bin_invocation(seg, idx)
                        if saw_c and j < len(seg):
                            raw_payload = seg[j]
                            extracted.append(raw_payload)
                            pos_args = seg[j + 1:]
                            bound = _subst_shell_positional_args(
                                raw_payload, pos_args,
                            )
                            if bound != raw_payload:
                                extracted.append(bound)
                        else:
                            is_reader, in_fd = _shell_or_dot_input_fd(seg, idx)
                            if is_reader and in_fd is not None and in_fd in seg_fd_map:
                                _rop, _rtgt = seg_fd_map[in_fd]
                                if _rop in ("<<", "<<-", "<<<") and _rtgt.strip():
                                    extracted.append(_rtgt)
                    elif base in (".", "source"):
                        is_reader, in_fd = _shell_or_dot_input_fd(seg, idx)
                        if is_reader and in_fd is not None and in_fd in seg_fd_map:
                            _rop, _rtgt = seg_fd_map[in_fd]
                            if _rop in ("<<", "<<-", "<<<") and _rtgt.strip():
                                extracted.append(_rtgt)
                    elif base == "eval":
                        ej = idx + 1
                        if ej < len(seg) and seg[ej] == "--":
                            ej += 1
                        if ej < len(seg):
                            extracted.append(" ".join(seg[ej:]))
                    elif base in ("su", "runuser"):
                        k = idx + 1
                        while k < len(seg):
                            if seg[k] in ("-c", "--command") and k + 1 < len(seg):
                                extracted.append(seg[k + 1])
                                break
                            if seg[k].startswith("--command="):
                                extracted.append(seg[k].split("=", 1)[1])
                                break
                            k += 1
                    elif base == "trap":
                        t_i = idx + 1
                        while t_i < len(seg):
                            if seg[t_i] == "--":
                                t_i += 1
                                break
                            if seg[t_i] in ("-l", "-p"):
                                t_i = len(seg)
                                break
                            if seg[t_i].startswith("-") and seg[t_i] != "-":
                                t_i += 1
                                continue
                            break
                        if t_i < len(seg) and seg[t_i] != "-":
                            extracted.append(seg[t_i])
                    elif base == "find":
                        k = idx + 1
                        while k < len(seg):
                            if seg[k] in _SHELL_FIND_EXEC_FLAGS:
                                e_idx = _advance_shell_exec_index(seg, k + 1)
                                if (
                                    e_idx < len(seg)
                                    and os.path.basename(seg[e_idx]) in _SHELL_BIN_NAMES
                                ):
                                    saw_c, _saw_s, j = _parse_shell_bin_invocation(seg, e_idx)
                                    if saw_c and j < len(seg):
                                        raw_payload = seg[j]
                                        extracted.append(raw_payload)
                                        end_k = j + 1
                                        while end_k < len(seg) and seg[end_k] not in (";", "+"):
                                            end_k += 1
                                        pos_args = seg[j + 1:end_k]
                                        bound = _subst_shell_positional_args(
                                            raw_payload, pos_args,
                                        )
                                        if bound != raw_payload:
                                            extracted.append(bound)
                            k += 1
                for payload in extracted:
                    if payload in seen:
                        continue
                    if depth >= max_depth or len(out) >= max_payloads:
                        return out, True
                    seen.add(payload)
                    out.append(payload)
                    queue.append((payload, depth + 1))
    return out, False


def _nested_shell_commands(text: str) -> list[str]:
    """Extract ``-c <script>`` payloads from explicit shell invocations."""
    return _collect_nested_shell_commands(text)[0]


def _ansic_span_re() -> re.Pattern[str]:
    return re.compile(r"\$'(?:[^'\\]|\\.)*'")


def _decode_ansi_c_all(text: str) -> str:
    """Decode every ANSI-C ``$'...'`` span, ignoring enclosing quotes.

    Used when a shell command is fed to a shell on stdin (``… | bash``): the
    outer shell passes the quoted span literally and the inner shell decodes it.
    """
    return _ansic_span_re().sub(lambda m: _decode_ansi_c(m.group(0)), text)


_ARRAY_ASSIGN_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)(\+)?=\(")
_ARRAY_REF_RE = re.compile(
    rf"\$\{{([A-Za-z_][A-Za-z0-9_]*)(?:\[([*@]|{_ARITH_SUBSCRIPT_EXPR})\])?(?::(-?[0-9]+)(?::([0-9]+))?)?\}}"
    r"|\$([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])",
)
#: Sentinel key family for array elements whose subscript cannot be evaluated
#: statically (keys ``<= _ARRAY_UNKNOWN_INDEX``). Each undecidable element gets
#: its own slot so candidate values stay separate; reads include them all so an
#: undecidable index fails closed.
_ARRAY_UNKNOWN_INDEX = -(1 << 60)


def _is_unknown_array_key(key: int) -> bool:
    return key <= _ARRAY_UNKNOWN_INDEX


def _next_unknown_array_key(arr: dict[int, str]) -> int:
    unknown = [k for k in arr if _is_unknown_array_key(k)]
    return (min(unknown) - 1) if unknown else _ARRAY_UNKNOWN_INDEX

_ARITH_TOKEN_RE = re.compile(
    r"\s*(?:(0[xX][0-9a-fA-F]+|\d+)|([A-Za-z_][A-Za-z0-9_]*)"
    r"|(\+\+|--|<<|>>|<=|>=|==|!=|&&|\|\||[-+*/%&|^~!()<>?:]))"
)


def _eval_arith_expr(raw: str, scalars: dict[str, str] | None = None) -> int | None:
    """Evaluate a bounded bash arithmetic expression without ``eval``.

    Supports integer/variable operands, ``+ - * / % << >> & | ^ ~ !``, unary
    signs, parentheses, and prefix/postfix ``++``/``--``. Returns ``None`` when
    the expression cannot be evaluated statically.
    """
    s = raw.strip()
    if not s or len(s) > 256:
        return None
    env = scalars if isinstance(scalars, dict) else {}
    tokens: list[tuple[str, str]] = []
    pos = 0
    n = len(s)
    while pos < n:
        if s[pos].isspace():
            pos += 1
            continue
        m = _ARITH_TOKEN_RE.match(s, pos)
        if m is None:
            return None
        pos = m.end()
        if m.group(1) is not None:
            tokens.append(("num", m.group(1)))
        elif m.group(2) is not None:
            tokens.append(("id", m.group(2)))
        else:
            tokens.append(("op", m.group(3)))
    if not tokens:
        return None
    idx = 0

    class _Fail(Exception):
        pass

    def _peek() -> tuple[str, str] | None:
        return tokens[idx] if idx < len(tokens) else None

    def _take() -> tuple[str, str]:
        nonlocal idx
        tok = tokens[idx]
        idx += 1
        return tok

    _rec_depth = [0]

    def _operand_value(tok: tuple[str, str]) -> int:
        kind, val = tok
        if kind == "num":
            if len(val) > 1024:
                raise _Fail
            try:
                if val.lower().startswith("0x"):
                    return int(val, 16)
                if len(val) > 1 and val.startswith("0"):
                    return int(val, 8)
                return int(val)
            except ValueError:
                raise _Fail from None
        if kind == "id":
            rv = env.get(val)
            rv = rv.strip() if isinstance(rv, str) else "0"
            if not rv:
                rv = "0"
            if len(rv) > 1024:
                raise _Fail
            if re.fullmatch(r"[+-]?(?:0|[1-9]\d*)", rv):
                return int(rv)
            raise _Fail
        raise _Fail

    def _primary_inner() -> int:
        tok = _peek()
        if tok is None:
            raise _Fail
        kind, val = tok
        if kind == "op" and val in ("+", "-", "~", "!"):
            _take()
            v = _primary()
            if val == "-":
                return -v
            if val == "~":
                return ~v
            if val == "!":
                return 0 if v else 1
            return v
        if kind == "op" and val in ("++", "--"):
            _take()
            nxt = _peek()
            if nxt is None or nxt[0] != "id":
                raise _Fail
            _take()
            base = _operand_value(nxt)
            newv = base + 1 if val == "++" else base - 1
            env[nxt[1]] = str(newv)
            return newv
        if kind == "op" and val == "(":
            _take()
            v = parse_expr()
            close = _peek()
            if close is None or close != ("op", ")"):
                raise _Fail
            _take()
            return v
        if kind in ("num", "id"):
            _take()
            v = _operand_value(tok)
            nxt = _peek()
            if (
                tok[0] == "id"
                and nxt is not None
                and nxt[0] == "op"
                and nxt[1] in ("++", "--")
            ):
                _take()
                env[tok[1]] = str(v + 1 if nxt[1] == "++" else v - 1)
            return v
        raise _Fail

    def _primary() -> int:
        _rec_depth[0] += 1
        if _rec_depth[0] > 32:
            _rec_depth[0] -= 1
            raise _Fail
        try:
            return _primary_inner()
        finally:
            _rec_depth[0] -= 1

    def parse_mul() -> int:
        v = _primary()
        while True:
            tok = _peek()
            if tok is None or tok[0] != "op" or tok[1] not in ("*", "/", "%"):
                return v
            _take()
            r = _primary()
            if tok[1] == "*":
                v *= r
            elif r == 0:
                raise _Fail
            elif tok[1] == "/":
                q = abs(v) // abs(r)
                v = q if (v >= 0) == (r >= 0) else -q
            else:
                q = abs(v) // abs(r)
                q = q if (v >= 0) == (r >= 0) else -q
                v = v - q * r

    def parse_add() -> int:
        v = parse_mul()
        while True:
            tok = _peek()
            if tok is None or tok[0] != "op" or tok[1] not in ("+", "-"):
                return v
            _take()
            r = parse_mul()
            v = v + r if tok[1] == "+" else v - r

    def parse_shift() -> int:
        v = parse_add()
        while True:
            tok = _peek()
            if tok is None or tok[0] != "op" or tok[1] not in ("<<", ">>"):
                return v
            _take()
            r = parse_add()
            if r < 0 or r > 63:
                raise _Fail
            v = v << r if tok[1] == "<<" else v >> r

    def parse_bitand() -> int:
        v = parse_shift()
        while True:
            tok = _peek()
            if tok is None or tok[0] != "op" or tok[1] != "&":
                return v
            _take()
            v &= parse_shift()

    def parse_bitxor() -> int:
        v = parse_bitand()
        while True:
            tok = _peek()
            if tok is None or tok[0] != "op" or tok[1] != "^":
                return v
            _take()
            v ^= parse_bitand()

    def parse_bitor() -> int:
        v = parse_bitxor()
        while True:
            tok = _peek()
            if tok is None or tok[0] != "op" or tok[1] != "|":
                return v
            _take()
            v |= parse_bitxor()

    def parse_expr() -> int:
        return parse_bitor()

    try:
        result = parse_expr()
        if idx != len(tokens):
            return None
        return result
    except _Fail:
        return None


def _eval_array_subscript(raw_idx: str, scalars: dict[str, str] | None) -> int | None:
    """Evaluate a numeric, identifier, or arithmetic array subscript safely."""
    s = raw_idx.strip()
    digits = s[1:] if s.startswith("-") else s
    if digits.isdigit() and (len(digits) == 1 or not digits.startswith("0")):
        return _safe_int(s)
    return _eval_arith_expr(s, scalars or {})
_FOR_IN_RE = re.compile(r"\b(?:for|select)\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\b")


def _subst_array_refs(
    text: str,
    arrays: dict[str, dict[int, str]],
    *,
    ifs_sep: str,
    scalars: dict[str, str] | None = None,
    overflow: list[bool] | None = None,
) -> str:
    """Substitute sparse Bash array references (``${A[*]}``, ``${A[@]}``, ``${A[k]}``).

    Alternative candidate values (an undecidable subscript, or an element whose
    index could not be evaluated statically) are emitted as bounded variants so
    adjacent references concatenate their candidates combinatorially.
    """
    if not arrays or "$" not in text:
        return text
    out: list[str] = []
    cand_lists: list[list[str]] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)

    def _fmt_one(val: str) -> str:
        if in_double:
            return val.replace("\\", "\\\\").replace('"', '\\"')
        return shlex.quote(val)

    def _tail_after(pos: int) -> str:
        m2 = re.match(r"[A-Za-z0-9_.\-/]*", text[pos:])
        return m2.group(0) if m2 else ""

    def _emit_alternatives(cands: list[str]) -> None:
        dedup = list(dict.fromkeys(cands))
        if not dedup:
            return
        formatted = [(_fmt_one(c) if (c or in_double) else "") for c in dedup]
        if len(formatted) == 1:
            out.append(formatted[0])
            return
        idx = len(cand_lists)
        cand_lists.append(formatted)
        out.append(f"\x00P{idx}\x00")

    def _slice_sparse(elems: dict[int, str], sl_start: str | None, sl_len: str | None) -> list[str]:
        if not elems:
            return []
        unknown_vals = [
            v for k, v in elems.items() if _is_unknown_array_key(k) and v
        ]
        items = sorted(
            (k, v) for k, v in elems.items() if not _is_unknown_array_key(k)
        )
        if sl_start is not None:
            st = _safe_int(sl_start)
            if st is None:
                return list(unknown_vals)
            eff_start = (items[-1][0] + 1 + st) if (st < 0 and items) else st
            vals = [v for k, v in items if k >= eff_start]
        else:
            vals = [v for _k, v in items]
        if sl_len is not None:
            ln = _safe_int(sl_len)
            if ln is None:
                return list(unknown_vals)
            vals = vals[: max(0, ln)]
        # Undecidable-index elements are never dropped by a slice: the real
        # index could fall in range, so fail closed and include them.
        return [*vals, *unknown_vals]

    def _slice_str(val: str, sl_start: str | None, sl_len: str | None) -> str:
        if sl_start is None:
            return val
        st = _safe_int(sl_start)
        if st is None:
            return ""
        res = val[st:]
        if sl_len is not None:
            ln = _safe_int(sl_len)
            res = res[: max(0, ln)] if ln is not None else ""
        return res

    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if not in_double or text[i + 1] in '$`"\\\n':
                out.append(text[i:i + 2])
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if ch == "$":
            m = _ARRAY_REF_RE.match(text, i)
            if m is not None:
                name = m.group(1) or m.group(5)
                sub = m.group(2)
                sl_start = m.group(3)
                sl_len = m.group(4)
                if name in arrays:
                    elems = arrays[name]
                    if sub == "@":
                        sliced = _slice_sparse(elems, sl_start, sl_len)
                        if in_double:
                            if sliced:
                                out.append('" "'.join(_fmt_one(e) for e in sliced))
                            elif (
                                out
                                and out[-1] == '"'
                                and m.end() < n
                                and text[m.end()] == '"'
                            ):
                                out.pop()
                                in_double = False
                                i = m.end() + 1
                                continue
                        else:
                            out.append(" ".join(shlex.quote(e) for e in sliced))
                    elif sub == "*":
                        sliced = _slice_sparse(elems, sl_start, sl_len)
                        out.append(_fmt_one(ifs_sep.join(sliced)))
                    elif sub is not None:
                        k_opt = _eval_array_subscript(sub, scalars)
                        real_keys = [k for k in elems if not _is_unknown_array_key(k)]
                        unknown_vals = [
                            v for k, v in elems.items()
                            if _is_unknown_array_key(k) and v
                        ]
                        if k_opt is None:
                            cands = [v for v in elems.values() if v]
                            if len(cands) < 256:
                                cands.append("")
                        elif not real_keys:
                            cands = [*unknown_vals, ""]
                        elif k_opt < 0:
                            eff_k = max(real_keys) + 1 + k_opt
                            cands = [elems.get(eff_k, "")]
                        else:
                            cands = [elems.get(k_opt, "")]
                        if unknown_vals and k_opt is not None and real_keys:
                            cands.extend(v for v in unknown_vals if v not in cands)
                            if "" not in cands:
                                cands.append("")
                        cands = [_slice_str(c, sl_start, sl_len) for c in cands]
                        _emit_alternatives(cands)
                    else:
                        val0 = elems.get(0, "")
                        _unknown_vals = [
                            v for k, v in elems.items()
                            if _is_unknown_array_key(k) and v
                        ]
                        cands = ([val0] if val0 else []) + [
                            v for v in _unknown_vals if v != val0
                        ]
                        if _unknown_vals and "" not in cands:
                            cands.append("")
                        cands = [_slice_str(c, sl_start, sl_len) for c in cands]
                        _emit_alternatives(cands)
                    i = m.end()
                    continue
        out.append(ch)
        i += 1
    res = "".join(out)
    if not cand_lists:
        return res
    _total = 1
    for _opts in cand_lists:
        _total *= max(1, len(_opts))
        if _total > 32:
            break
    if _total > 32 and overflow is not None:
        overflow[0] = True
    variants = [res]
    for idx, opts in enumerate(cand_lists):
        marker = f"\x00P{idx}\x00"
        nxt: list[str] = []
        for v in variants:
            for opt in opts:
                nv = v.replace(marker, opt) if marker in v else v
                if nv not in nxt:
                    nxt.append(nv)
                if len(nxt) >= 32:
                    break
            if len(nxt) >= 32:
                break
        variants = nxt
    if len(variants) <= 1:
        return variants[0] if variants else res
    return ("; " if (not in_single and not in_double) else " ").join(variants)


def _parse_bash_compound_array_items(inner: str) -> list[tuple[str | None, bool, str]]:
    """Parse Bash compound array literal elements preserving explicit subscripts."""
    items: list[tuple[str | None, bool, str]] = []
    i = 0
    n = len(inner)
    while i < n:
        while i < n and inner[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        raw_idx: str | None = None
        item_append = False
        if inner[i] == "[":
            bd = 1
            j = i + 1
            bs = False
            bdq = False
            while j < n and bd > 0:
                cj = inner[j]
                if bs:
                    if cj == "'":
                        bs = False
                    j += 1
                    continue
                if bdq:
                    if cj == "\\" and j + 1 < n and inner[j + 1] in '$`"\\\n':
                        j += 2
                        continue
                    if cj == '"':
                        bdq = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'":
                    bs = True
                elif cj == '"':
                    bdq = True
                elif cj == "[":
                    bd += 1
                elif cj == "]":
                    bd -= 1
                j += 1
            if bd == 0:
                if inner[j:j + 2] == "+=":
                    raw_idx = inner[i + 1:j - 1]
                    item_append = True
                    i = j + 2
                elif inner[j:j + 1] == "=":
                    raw_idx = inner[i + 1:j - 1]
                    i = j + 1
        val_parts: list[str] = []
        while i < n and inner[i] not in " \t\r\n":
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                if inner[i + 1] != "\n":
                    val_parts.append(inner[i + 1])
                i += 2
                continue
            if ch == "'":
                i += 1
                while i < n and inner[i] != "'":
                    val_parts.append(inner[i])
                    i += 1
                if i < n:
                    i += 1
                continue
            if ch == '"':
                i += 1
                while i < n and inner[i] != '"':
                    if inner[i] == "\\" and i + 1 < n and inner[i + 1] in '$`"\\\n':
                        if inner[i + 1] != "\n":
                            val_parts.append(inner[i + 1])
                        i += 2
                        continue
                    val_parts.append(inner[i])
                    i += 1
                if i < n:
                    i += 1
                continue
            if ch == "$" and i + 1 < n and inner[i + 1] == "'":
                j = i + 2
                while j < n:
                    if inner[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if inner[j] == "'":
                        j += 1
                        break
                    j += 1
                val_parts.append(inner[i:j])
                i = j
                continue
            if ch == "$" and i + 1 < n and inner[i + 1] == "(":
                pd = 1
                j = i + 2
                while j < n and pd > 0:
                    if inner[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if inner[j] == "(":
                        pd += 1
                    elif inner[j] == ")":
                        pd -= 1
                    j += 1
                val_parts.append(inner[i:j])
                i = j
                continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if inner[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if inner[j] == "`":
                        j += 1
                        break
                    j += 1
                val_parts.append(inner[i:j])
                i = j
                continue
            val_parts.append(ch)
            i += 1
        items.append((raw_idx, item_append, "".join(val_parts)))
    return items


def _expand_arrays_scoped(
    cur: str,
    env_base: dict[str, str],
    init_arrays: dict[str, dict[int, str]] | None = None,
    init_scalars: dict[str, str] | None = None,
    _depth: int = 0,
    overflow: list[bool] | None = None,
) -> tuple[str, bool]:
    """Expand sparse Bash arrays, ``read -a``, ``mapfile``, and ``IFS=`` with scope isolation."""
    unquoted_cur = _unquoted_char_mask(cur)
    cur_arrays: dict[str, dict[int, str]] = (
        {k: dict(v) for k, v in init_arrays.items()} if init_arrays else {}
    )
    cur_scalars: dict[str, str] = dict(init_scalars) if init_scalars else {}
    ifs_sep = " "
    saw_change = False
    arr_parts: list[str] = []
    pos = 0
    stmt_spans = _split_shell_statements_with_spans(cur)

    for si, (s_start, s_end) in enumerate(stmt_spans):
        if s_start > pos:
            chunk = cur[pos:s_start]
            arr_parts.append(
                _subst_array_refs(
                    chunk, cur_arrays, ifs_sep=ifs_sep,
                    scalars=cur_scalars, overflow=overflow,
                )
                if cur_arrays
                else chunk,
            )
        stmt = cur[s_start:s_end]
        unwrapped = _unwrap_subshell_stmt(stmt) if _depth < 8 else None
        if unwrapped is not None:
            pre, inner, post = unwrapped
            sub_out, sub_changed = _expand_arrays_scoped(
                inner, env_base, cur_arrays, cur_scalars, _depth + 1,
                overflow=overflow,
            )
            if sub_changed:
                saw_change = True
            arr_parts.append(pre + sub_out + post)
            pos = s_end
            continue

        in_sub = _stmt_is_pipeline_or_bg(cur, stmt_spans, si)
        stmt_events: list[tuple[str, int, int, str, bool, object]] = []

        for sc_start, sc_end, scm in _leading_statement_assign_matches(
            stmt, s_start, unquoted_cur, _SINGLE_SCALAR_ASSIGN_RE,
        ):
            if sc_end < len(cur) and cur[sc_end] == "(":
                continue
            stmt_events.append((
                "scalar", sc_start, sc_end, scm.group(1), bool(scm.group(2)), scm.group(3),
            ))

        for ea_start, ea_end, em in _leading_statement_assign_matches(
            stmt, s_start, unquoted_cur, _ARRAY_ELEM_ASSIGN_RE,
        ):
            stmt_events.append((
                "arr_elem", ea_start, ea_end, em.group(1), bool(em.group(3)), (em.group(2), em.group(4)),
            ))

        for am in _ARRAY_ASSIGN_RE.finditer(stmt):
            if not unquoted_cur[s_start + am.start(1)]:
                continue
            # Ensure the array literal itself is in leading position (not an echo arg).
            lead_check = _leading_statement_assign_matches(
                stmt, s_start, unquoted_cur, _ARRAY_ASSIGN_HEAD_RE,
            )
            if not any(ls == s_start + am.start(1) for ls, _le, _lm in lead_check):
                continue
            aname = am.group(1)
            is_append = bool(am.group(2))
            j = am.end()
            depth = 1
            arr_s = False
            arr_d = False
            while j < len(stmt) and depth > 0:
                cj = stmt[j]
                if arr_s:
                    if cj == "'":
                        arr_s = False
                    j += 1
                    continue
                if arr_d:
                    if cj == "\\" and j + 1 < len(stmt) and stmt[j + 1] in '$`"\\\n':
                        j += 2
                        continue
                    if cj == '"':
                        arr_d = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < len(stmt):
                    j += 2
                    continue
                if cj == "'":
                    arr_s = True
                elif cj == '"':
                    arr_d = True
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            if depth != 0:
                continue
            inner = stmt[am.end():j - 1]
            parsed_items = _parse_bash_compound_array_items(inner)
            stmt_events.append((
                "arr_assign", s_start + am.start(1), s_start + j, aname, is_append, parsed_items,
            ))

        parsed_segs = _shell_simple_segments_ex(stmt)
        if parsed_segs:
            rseg, r_redirs, _rsep = parsed_segs[0]
            ridx = _advance_shell_exec_index(rseg, 0)
            if ridx < len(rseg):
                rbase = os.path.basename(rseg[ridx])
                here_vals = [tgt for op, tgt in r_redirs if op in ("<<<", "<")]
                if rbase == "read" and here_vals:
                    r_parsed = _parse_read_invocation(rseg, ridx, cur_scalars.get("IFS"))
                    if r_parsed is not None and r_parsed[1] is not None:
                        _rv, arr_name, delim, nchars, exact_n, eff_ifs = r_parsed
                        hval = here_vals[-1]
                        if "$" in hval:
                            hval = _expand_grok_shell_env(hval, {**env_base, **cur_scalars})
                        _rm, arr_elems = _apply_read_chunk(
                            hval,
                            delim=delim,
                            nchars=nchars,
                            exact_n=exact_n,
                            eff_ifs=eff_ifs,
                            target_vars=[],
                            arr_name=arr_name,
                        )
                        _kwm = re.search(r"\bread\b", stmt)
                        stmt_events.append((
                            "arr_read",
                            s_start + (_kwm.start() if _kwm else 0),
                            s_end,
                            arr_name,
                            False,
                            (arr_elems or [], None),
                        ))
                elif rbase in ("mapfile", "readarray") and here_vals:
                    origin: int | None = None
                    skip_n = 0
                    count_n = 0
                    mf_delim = "\n"
                    rj = ridx + 1
                    while rj < len(rseg):
                        ropt = rseg[rj]
                        if ropt == "--":
                            rj += 1
                            break
                        if not ropt.startswith("-") or ropt == "-":
                            break
                        cluster = ropt[1:]
                        ck = 0
                        consumed = False
                        while ck < len(cluster):
                            cch = cluster[ck]
                            if cch in ("O", "s", "n", "d", "u", "c", "C"):
                                if ck + 1 < len(cluster):
                                    carg = cluster[ck + 1:]
                                    rj += 1
                                elif rj + 1 < len(rseg):
                                    carg = rseg[rj + 1]
                                    rj += 2
                                else:
                                    carg = ""
                                    rj += 1
                                if cch == "O":
                                    ov = _safe_int(carg)
                                    origin = max(0, ov) if ov is not None else 0
                                elif cch == "s":
                                    sv = _safe_int(carg)
                                    skip_n = max(0, sv) if sv is not None else 0
                                elif cch == "n":
                                    cv = _safe_int(carg)
                                    count_n = max(0, cv) if cv is not None else 0
                                elif cch == "d":
                                    mf_delim = carg[:1]
                                consumed = True
                                break
                            ck += 1
                        if not consumed:
                            rj += 1
                    arr_name = (
                        rseg[rj]
                        if rj < len(rseg) and rseg[rj].isidentifier()
                        else "MAPFILE"
                    )
                    if arr_name.isidentifier():
                        hval = here_vals[-1]
                        if "$" in hval:
                            hval = _expand_grok_shell_env(hval, {**env_base, **cur_scalars})
                        sep_mf = mf_delim if mf_delim else "\x00"
                        if hval.endswith(sep_mf):
                            hval = hval[:-len(sep_mf)]
                        lines = hval.split(sep_mf)
                        lines = lines[skip_n:]
                        if count_n > 0:
                            lines = lines[:count_n]
                        _mkw = re.search(r"\b(?:mapfile|readarray)\b", stmt)
                        stmt_events.append((
                            "arr_read",
                            s_start + (_mkw.start() if _mkw else 0),
                            s_end,
                            arr_name,
                            False,
                            (lines, origin),
                        ))

        for im in re.finditer(r"(?:^|[;\s&|])IFS=([^\s;&|]*)", stmt):
            key_pos = s_start + im.end() - len(im.group(1)) - 4
            if key_pos >= 0 and not unquoted_cur[key_pos]:
                continue
            rhs_val = im.group(1)
            new_sep = "" if rhs_val in ("", "''", '""') else _unquote_shell_word(rhs_val)[:1]
            stmt_events.append(("ifs", s_start + im.start(), s_start + im.end(), new_sep, False, None))

        if not stmt_events:
            out_stmt = (
                _subst_array_refs(
                    stmt, cur_arrays, ifs_sep=ifs_sep,
                    scalars=cur_scalars, overflow=overflow,
                )
                if cur_arrays
                else stmt
            )
            if out_stmt != stmt:
                saw_change = True
            arr_parts.append(out_stmt)
            pos = s_end
            continue

        stmt_events.sort(key=lambda ev: (ev[1], ev[2]))
        lpos = s_start
        for ekind, ev_start, ev_end, ename, is_append, payload in stmt_events:
            if ev_start < lpos:
                continue
            if ev_start > lpos:
                chunk = cur[lpos:ev_start]
                sub_chunk = (
                    _subst_array_refs(
                        chunk, cur_arrays, ifs_sep=ifs_sep,
                        scalars=cur_scalars, overflow=overflow,
                    )
                    if cur_arrays
                    else chunk
                )
                if sub_chunk != chunk:
                    saw_change = True
                arr_parts.append(sub_chunk)
            if not in_sub:
                if ekind == "scalar":
                    assert isinstance(payload, str)
                    sval = _eval_local_assign_rhs(payload, cur_scalars, base_env=env_base)
                    new_sval = (cur_scalars.get(ename, "") + sval) if is_append else sval
                    cur_scalars[ename] = new_sval
                    if ename == "IFS":
                        ifs_sep = new_sval[:1] if new_sval else ""
                    if ename in cur_arrays:
                        arr = dict(cur_arrays[ename])
                        arr[0] = (arr.get(0, "") + sval) if is_append else sval
                        cur_arrays[ename] = arr
                        saw_change = True
                elif ekind == "arr_assign":
                    assert isinstance(payload, list)
                    arr = dict(cur_arrays.get(ename, {})) if is_append else {}
                    _real_ks = [k for k in arr if not _is_unknown_array_key(k)]
                    next_idx = (max(_real_ks) + 1) if _real_ks else 0
                    has_unknown = any(_is_unknown_array_key(k) for k in arr)

                    def _add_cmp_unknown(arr_map: dict[int, str], val: str) -> None:
                        if any(_is_unknown_array_key(k) and v == val for k, v in arr_map.items()):
                            return
                        if sum(1 for k in arr_map if _is_unknown_array_key(k)) >= 64:
                            if overflow is not None:
                                overflow[0] = True
                            return
                        arr_map[_next_unknown_array_key(arr_map)] = val

                    for _raw_idx, _item_append, _raw_val in payload:
                        _elem_val = (
                            _eval_local_assign_rhs(_raw_val, cur_scalars, base_env=env_base)
                            if "$" in _raw_val
                            else _raw_val
                        )
                        if _raw_idx is not None:
                            _idx_k = _eval_array_subscript(_raw_idx, cur_scalars)
                            if _idx_k is None:
                                if _item_append:
                                    _prev_vals = list(dict.fromkeys(v for v in arr.values() if v))
                                    _add_cmp_unknown(arr, _elem_val)
                                    for _pv in _prev_vals:
                                        _add_cmp_unknown(arr, _pv + _elem_val)
                                else:
                                    _add_cmp_unknown(arr, _elem_val)
                                has_unknown = True
                            elif _idx_k < 0:
                                _rks = [k for k in arr if not _is_unknown_array_key(k)]
                                if _rks:
                                    _tk = max(_rks) + 1 + _idx_k
                                    if _tk >= 0:
                                        arr[_tk] = (arr.get(_tk, "") + _elem_val) if _item_append else _elem_val
                                        next_idx = _tk + 1
                                        has_unknown = False
                                if _item_append:
                                    for _uv in list(dict.fromkeys(v for k, v in arr.items() if _is_unknown_array_key(k) and v)):
                                        _add_cmp_unknown(arr, _uv + _elem_val)
                            elif _idx_k in arr or len(arr) < 256:
                                _uvs = (
                                    list(dict.fromkeys(v for k, v in arr.items() if _is_unknown_array_key(k) and v))
                                    if _item_append
                                    else []
                                )
                                arr[_idx_k] = (arr.get(_idx_k, "") + _elem_val) if _item_append else _elem_val
                                for _uv in _uvs:
                                    _add_cmp_unknown(arr, _uv + _elem_val)
                                next_idx = _idx_k + 1
                                has_unknown = False
                            elif overflow is not None:
                                overflow[0] = True
                        elif has_unknown:
                            if _elem_val:
                                _add_cmp_unknown(arr, _elem_val)
                        elif next_idx in arr or len(arr) < 256:
                            arr[next_idx] = _elem_val
                            next_idx += 1
                        elif overflow is not None:
                            overflow[0] = True
                    cur_arrays[ename] = arr
                    saw_change = True
                elif ekind == "arr_elem":
                    assert isinstance(payload, tuple)
                    raw_idx, raw_rhs = payload
                    idx_k = _eval_array_subscript(raw_idx, cur_scalars)
                    elem_val = _eval_local_assign_rhs(raw_rhs, cur_scalars, base_env=env_base)
                    arr = dict(cur_arrays.get(ename, {}))

                    def _add_unknown_val(arr_map: dict[int, str], val: str) -> None:
                        if any(_is_unknown_array_key(k) and v == val for k, v in arr_map.items()):
                            return
                        if sum(1 for k in arr_map if _is_unknown_array_key(k)) >= 64:
                            if overflow is not None:
                                overflow[0] = True
                            return
                        arr_map[_next_unknown_array_key(arr_map)] = val

                    if idx_k is None:
                        # Undecidable subscript: fail closed by storing in its own
                        # unknown slot (and concatenating against existing values on `+=`).
                        if is_append:
                            _existing_vals = list(dict.fromkeys(v for v in arr.values() if v))
                            _add_unknown_val(arr, elem_val)
                            for _ev in _existing_vals:
                                _add_unknown_val(arr, _ev + elem_val)
                        else:
                            _add_unknown_val(arr, elem_val)
                        cur_arrays[ename] = arr
                        saw_change = True
                    elif idx_k < 0:
                        _unk_vals = (
                            list(dict.fromkeys(
                                v for k, v in arr.items() if _is_unknown_array_key(k) and v
                            ))
                            if is_append
                            else []
                        )
                        real_keys = [k for k in arr if not _is_unknown_array_key(k)]
                        if real_keys:
                            target_k = max(real_keys) + 1 + idx_k
                            if target_k >= 0:
                                arr[target_k] = (arr.get(target_k, "") + elem_val) if is_append else elem_val
                        for _uv in _unk_vals:
                            _add_unknown_val(arr, _uv + elem_val)
                        cur_arrays[ename] = arr
                        saw_change = True
                    elif idx_k in arr or len(arr) < 256:
                        _unk_vals = (
                            list(dict.fromkeys(
                                v for k, v in arr.items() if _is_unknown_array_key(k) and v
                            ))
                            if is_append
                            else []
                        )
                        arr[idx_k] = (arr.get(idx_k, "") + elem_val) if is_append else elem_val
                        for _uv in _unk_vals:
                            _add_unknown_val(arr, _uv + elem_val)
                        cur_arrays[ename] = arr
                        saw_change = True
                    elif overflow is not None:
                        overflow[0] = True
                elif ekind == "arr_read":
                    assert isinstance(payload, tuple)
                    lines, origin = payload
                    if len(lines) > 256 and overflow is not None:
                        overflow[0] = True
                    if origin is not None:
                        arr = dict(cur_arrays.get(ename, {}))
                        for offset, val in enumerate(lines[:256]):
                            if (origin + offset) in arr or len(arr) < 256:
                                arr[origin + offset] = val
                            elif overflow is not None:
                                overflow[0] = True
                        cur_arrays[ename] = arr
                    else:
                        cur_arrays[ename] = {i: v for i, v in enumerate(lines[:256])}
                    saw_change = True
                elif ekind == "ifs":
                    ifs_sep = ename
                    cur_scalars["IFS"] = ename
            arr_parts.append(cur[ev_start:ev_end])
            lpos = ev_end
        if lpos < s_end:
            tail_s = cur[lpos:s_end]
            sub_tail = (
                _subst_array_refs(
                    tail_s, cur_arrays, ifs_sep=ifs_sep,
                    scalars=cur_scalars, overflow=overflow,
                )
                if cur_arrays
                else tail_s
            )
            if sub_tail != tail_s:
                saw_change = True
            arr_parts.append(sub_tail)
        pos = s_end

    if pos < len(cur):
        tail = cur[pos:]
        sub_tail = (
            _subst_array_refs(
                tail, cur_arrays, ifs_sep=ifs_sep,
                scalars=cur_scalars, overflow=overflow,
            )
            if cur_arrays
            else tail
        )
        if sub_tail != tail:
            saw_change = True
        arr_parts.append(sub_tail)
    return "".join(arr_parts), saw_change


def _expand_shell_bindings(
    cmd: str,
    *,
    base_env: dict[str, str] | None = None,
    overflow: list[bool] | None = None,
) -> list[str]:
    """Expand assignments, cmdsubs, ``printf -v``, ``read <<<``, ``for``, and arrays."""
    seeds: list[str] = [cmd]
    if _has_ansic_quoting(cmd):
        dec = _decode_ansi_c(cmd)
        if dec != cmd:
            seeds.append(dec)
    for s in list(seeds):
        subs, recon = _reconstruct_command_substitutions(s)
        if subs and recon and recon != s and recon not in seeds:
            seeds.append(recon)

    results: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        if val not in seen and len(results) < 16:
            seen.add(val)
            results.append(val)

    for seed in seeds:
        for var in _expand_local_shell_assignments_variants(seed, base_env=base_env):
            _add(var)

    env_base = dict(base_env) if base_env else {}
    qi = 0
    while qi < len(results) and len(results) < 16:
        cur = results[qi]
        qi += 1
        unquoted_cur = _unquoted_char_mask(cur)
        # `set -- args` and `shift [N]` bind positional parameters sequentially.
        if re.search(r"\b(?:set|shift)\b", cur):
            _set_subst = _subst_shell_positional_args(cur, [])
            if _set_subst != cur:
                _add(_set_subst)

        # while [assigns] read ... / until ! [assigns] read ...; do BODY; done <<< T
        for _lkw, _ls, _le, _do_start, _do_end, _done_start, _done_end in _extract_balanced_loops(
            cur, unquoted_cur,
        ):
            if _lkw not in ("while", "until"):
                continue
            _cond = cur[_le:_do_start].strip().rstrip(";").strip()
            _parsed_c = _shell_simple_segments_ex(_cond)
            if not _parsed_c:
                continue
            _cseg, _cr, _cs = _parsed_c[0]
            _coff = 0
            _saw_bang = False
            while _coff < len(_cseg) and _cseg[_coff] == "!":
                _saw_bang = not _saw_bang
                _coff += 1
            if _lkw == "until" and not _saw_bang:
                continue
            if _lkw == "while" and _saw_bang:
                continue
            _cidx = _advance_shell_exec_index(_cseg, _coff)
            if _cidx >= len(_cseg) or os.path.basename(_cseg[_cidx]) != "read":
                continue
            _feed = _scan_here_string_after_done(cur, _done_end)
            if not _feed:
                continue
            _rparsed = _parse_read_invocation(_cseg, _cidx, None)
            if _rparsed is None:
                continue
            _rvars, _arr_name, _delim, _nchars, _exact_n, _eff_ifs = _rparsed
            _feed_exp = (
                _expand_grok_shell_env(_feed, env_base)
                if "$" in _feed else _feed
            )
            _wbody = cur[_do_end:_done_start].strip()
            if not _wbody:
                continue
            _sep = _delim if _delim else "\x00"
            if _exact_n and _nchars is not None and _nchars > 0:
                _chunks = [_feed_exp[k:k + _nchars] for k in range(0, len(_feed_exp), _nchars)][:8]
            else:
                _chunks = [c for c in _feed_exp.split(_sep)][:8]
            for _chunk in _chunks:
                if not _chunk and len(_chunks) > 1:
                    continue
                _rmap, _arr_elems = _apply_read_chunk(
                    _chunk,
                    delim=_delim,
                    nchars=_nchars,
                    exact_n=_exact_n,
                    eff_ifs=_eff_ifs,
                    target_vars=_rvars,
                    arr_name=_arr_name,
                )
                if _arr_name is not None and _arr_elems is not None:
                    _add(_subst_array_refs(
                        _wbody,
                        {_arr_name: {i: v for i, v in enumerate(_arr_elems)}},
                        ifs_sep=" ",
                        overflow=overflow,
                    ))
                elif _rmap:
                    _add(_subst_local_shell_vars(
                        _wbody, _rmap, base_env=base_env,
                    ))

        # for/select VAR in words; do body; done (only outside quotes)
        for _lkw2, _ls2, _le2, _ds2, _de2, _dns2, _dne2 in _extract_balanced_loops(
            cur, unquoted_cur,
        ):
            if _lkw2 not in ("for", "select"):
                continue
            if len(results) >= 16:
                break
            _hdr2 = cur[_le2:_ds2].strip().rstrip(";").strip()
            _fm2 = re.match(
                r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+in\b(.*)$",
                _hdr2,
                re.DOTALL,
            )
            if _fm2 is None:
                continue
            fvar = _fm2.group(1)
            words_str = _fm2.group(2).strip()
            body = cur[_de2:_dns2].strip()
            _post_done = cur[_dne2:]
            _fw_list = _shell_split_fragments(words_str)[:16]
            if body:
                for fw in _fw_list:
                    _add(_subst_local_shell_vars(body, {fvar: fw}, base_env=base_env))
            if _post_done and "$" in _post_done and _fw_list:
                _add(_subst_local_shell_vars(
                    _post_done, {fvar: _fw_list[-1]}, base_env=base_env,
                ))

        # Scoped left-to-right sparse Bash arrays, read -a, mapfile, and IFS=
        _arr_out, _arr_changed = _expand_arrays_scoped(
            cur, env_base, overflow=overflow,
        )
        if _arr_changed and _arr_out != cur:
            _add(_arr_out)

    return results if results else [cmd]


def _exported_env_from_command(
    cmd: str,
    base_env: dict[str, str],
) -> dict[str, str]:
    """Collect persistent env bindings exported by an outer shell command."""
    return _exported_env_and_nested_cmds(
        cmd, base_env, max_depth=0, max_payloads=0,
    )[0]


def _exported_env_and_nested_cmds(
    cmd: str,
    base_env: dict[str, str],
    *,
    max_depth: int,
    max_payloads: int,
) -> tuple[dict[str, str], list[tuple[str, dict[str, str]]], bool]:
    """Collect persistent exports and per-statement child envs for nested commands."""
    env: dict[str, str] = {}
    local_vars: dict[str, str] = {}
    nested_with_env: list[tuple[str, dict[str, str]]] = []
    seen_nested: dict[str, list[dict[str, str]]] = {}
    overflow = False
    _stmt_spans = _split_shell_statements_with_spans(cmd)
    _paren_spans, _live_loop_spans, _dead_loop_spans = _shell_scope_spans(cmd)

    def _stmt_scoped(si: int, s_start: int, s_end: int) -> bool:
        if _unwrap_subshell_stmt(cmd[s_start:s_end]) is not None:
            return True
        if any(a <= s_start < b for a, b in _dead_loop_spans):
            return True
        if s_end < len(cmd):
            _sep = cmd[s_end]
            if _sep in "|&" and cmd[s_end:s_end + 2] not in ("||", "&&"):
                return True
        if si > 0:
            _prev_end = _stmt_spans[si - 1][1]
            if (
                _prev_end < len(cmd)
                and cmd[_prev_end] == "|"
                and cmd[_prev_end:_prev_end + 2] != "||"
            ):
                return True
        return False

    def _record_nested(stmt_text: str, seg_env: dict[str, str]) -> None:
        nonlocal overflow
        if max_depth <= 0 or max_payloads <= 0:
            return
        rem = max_payloads - len(nested_with_env)
        if rem <= 0:
            overflow = True
            return
        payloads, st_ov = _collect_nested_shell_commands(
            stmt_text, max_depth=max_depth, max_payloads=rem,
        )
        if st_ov:
            overflow = True
            return
        for pl in payloads:
            prior_envs = seen_nested.setdefault(pl, [])
            if seg_env in prior_envs:
                continue
            if len(nested_with_env) >= max_payloads:
                overflow = True
                return
            prior_envs.append(seg_env)
            nested_with_env.append((pl, seg_env))

    for _si_e, (s_start, s_end) in enumerate(_stmt_spans):
        stmt = cmd[s_start:s_end]
        scoped = _stmt_scoped(_si_e, s_start, s_end)
        parsed = _shell_simple_segments_ex(stmt)
        if not parsed:
            continue
        seg, _redirs, _sep = parsed[0]
        idx = _advance_shell_exec_index(seg, 0)
        if idx >= len(seg):
            if not scoped:
                for tok in seg:
                    if _is_env_assignment_word(tok):
                        name, rhs = tok.split("=", 1)
                        is_plus = name.endswith("+")
                        if is_plus:
                            name = name[:-1]
                        if name.isidentifier():
                            merged = {**base_env, **local_vars, **env}
                            val = _eval_local_assign_rhs(rhs, merged)
                            new_v = (merged.get(name, "") + val) if is_plus else val
                            local_vars[name] = new_v
                            if name in env:
                                env[name] = new_v
            continue
        base = os.path.basename(seg[idx])
        if base == "unset" and not scoped:
            for tok in seg[idx + 1:]:
                if tok.startswith("-") or tok == "--":
                    continue
                if tok.isidentifier():
                    local_vars.pop(tok, None)
                    env.pop(tok, None)
            continue
        if base == "read" and not scoped:
            _r_here = [tgt for op, tgt in _redirs if op == "<<<"]
            if _r_here:
                _rp = _parse_read_invocation(seg, idx, None)
                if _rp is not None:
                    _rvs, _arrn, _delim, _nch, _ex, _eifs = _rp
                    _hv = _r_here[-1]
                    if "$" in _hv:
                        _hv = _expand_grok_shell_env(
                            _hv, {**base_env, **local_vars, **env},
                        )
                    _rmap, _arr_elems = _apply_read_chunk(
                        _hv, delim=_delim, nchars=_nch, exact_n=_ex,
                        eff_ifs=_eifs, target_vars=_rvs, arr_name=_arrn,
                    )
                    if _arrn is None:
                        local_vars.update(_rmap)
        if (
            base == "printf"
            and not scoped
            and idx + 2 < len(seg)
            and seg[idx + 1] == "-v"
        ):
            _pn = seg[idx + 2]
            _prem = seg[idx + 3:]
            if _pn.isidentifier() and _prem:
                _prem_exp = [
                    _expand_grok_shell_env(
                        t, {**base_env, **local_vars, **env},
                    ) if "$" in t else t
                    for t in _prem
                ]
                local_vars[_pn] = _approx_sub_output(
                    "printf " + " ".join(shlex.quote(t) for t in _prem_exp),
                )
        if base in ("export", "declare", "typeset"):
            is_export = base == "export"
            fj = idx + 1
            while fj < len(seg) and seg[fj].startswith(("-", "+")):
                fopt = seg[fj]
                if fopt == "--":
                    fj += 1
                    break
                if base in ("declare", "typeset") and "x" in fopt[1:] and fopt.startswith("-"):
                    is_export = True
                fj += 1
            if not is_export or scoped:
                continue
            for tok in seg[fj:]:
                if "=" in tok:
                    name, rhs = tok.split("=", 1)
                    is_plus = name.endswith("+")
                    if is_plus:
                        name = name[:-1]
                    if name.isidentifier():
                        merged = {**base_env, **local_vars, **env}
                        val = _eval_local_assign_rhs(rhs, merged)
                        full_val = (merged.get(name, "") + val) if is_plus else val
                        local_vars[name] = full_val
                        env[name] = full_val
                elif tok.isidentifier():
                    if tok in local_vars:
                        env[tok] = local_vars[tok]
                    elif tok in base_env:
                        env[tok] = base_env[tok]
            continue
        k = 0
        while k < len(seg) and seg[k] in _SHELL_PREFIX_KEYWORDS:
            k += 1
        seg_env: dict[str, str] = {**base_env, **env}
        while k < len(seg) and _is_env_assignment_word(seg[k]):
            tok = seg[k]
            name, rhs = tok.split("=", 1)
            if name.endswith("+"):
                name = name[:-1]
            if name.isidentifier():
                seg_env[name] = _eval_local_assign_rhs(
                    rhs, {**base_env, **local_vars, **seg_env},
                )
            k += 1
        if k < len(seg) and os.path.basename(seg[k]) == "env":
            j = k + 1
            after_ddash = False
            while j < len(seg):
                tok = seg[j]
                if not after_ddash and tok == "--":
                    after_ddash = True
                    j += 1
                    continue
                if not after_ddash and tok in ("-u", "--unset") and j + 1 < len(seg):
                    seg_env.pop(seg[j + 1], None)
                    j += 2
                    continue
                if not after_ddash and tok.startswith("--unset="):
                    seg_env.pop(tok.split("=", 1)[1], None)
                    j += 1
                    continue
                if not after_ddash and tok in ("-i", "--ignore-environment", "-"):
                    seg_env.clear()
                    j += 1
                    continue
                if not after_ddash and tok in ("-C", "-P", "-a", "--chdir", "--argv0") and j + 1 < len(seg):
                    j += 2
                    continue
                if _is_env_assignment_word(tok):
                    name, rhs = tok.split("=", 1)
                    if name.endswith("+"):
                        name = name[:-1]
                    if name.isidentifier():
                        seg_env[name] = _eval_local_assign_rhs(
                            rhs, {**base_env, **local_vars, **seg_env},
                        )
                    j += 1
                    continue
                if not after_ddash and tok.startswith("-") and tok != "-":
                    j += 1
                    continue
                break
        _record_nested(stmt, seg_env)
    return env, nested_with_env, overflow


def _expand_cmds_with_nested(
    cmds: Iterable[str],
    *,
    base_env: dict[str, str],
    max_depth: int = 8,
    max_payloads: int = 128,
) -> tuple[list[str], set[str], bool]:
    """Expand local bindings, arrays, and nested ``-c`` payloads via bounded BFS."""
    all_cmds: list[str] = []
    seen_all: set[str] = set()
    nested_set: set[str] = set()
    seen_nested_raw: set[tuple[str, str]] = set()
    queue: list[tuple[str, int, dict[str, str]]] = []
    _arr_overflow: list[bool] = [False]
    for c in cmds:
        for exp in _expand_shell_bindings(c, base_env=base_env, overflow=_arr_overflow):
            if exp not in seen_all:
                seen_all.add(exp)
                all_cmds.append(exp)
                queue.append((exp, 0, base_env))
    q_idx = 0
    while q_idx < len(queue):
        cur, depth, cur_env_in = queue[q_idx]
        q_idx += 1
        rem_depth = max(0, max_depth - depth)
        rem_payloads = max(0, max_payloads - len(seen_nested_raw))
        exported, stmt_payloads, st_overflow = _exported_env_and_nested_cmds(
            cur, cur_env_in, max_depth=rem_depth, max_payloads=rem_payloads,
        )
        if st_overflow:
            return all_cmds, nested_set, True
        cur_env = {**cur_env_in, **exported} if exported else cur_env_in
        payload_pairs: list[tuple[str, dict[str, str]]] = list(stmt_payloads)
        seen_pl_strs = {pl for pl, _pe in payload_pairs}
        rem_after_stmt = max(0, max_payloads - len(seen_nested_raw))
        extra_payloads, overflow = _collect_nested_shell_commands(
            cur, max_depth=rem_depth, max_payloads=rem_after_stmt,
        )
        if overflow:
            return all_cmds, nested_set, True
        for ep in extra_payloads:
            if ep not in seen_pl_strs:
                seen_pl_strs.add(ep)
                payload_pairs.append((ep, cur_env))
        for payload, pl_env in payload_pairs:
            candidates = [payload]
            if pl_env != cur_env_in and "$" in payload:
                expanded = _expand_grok_shell_env(payload, pl_env)
                if expanded != payload:
                    candidates.append(expanded)
            for payload_c in candidates:
                env_key = repr(sorted(pl_env.items())) if pl_env != cur_env_in else ""
                rk = (payload_c, env_key)
                if rk in seen_nested_raw:
                    continue
                if len(seen_nested_raw) >= max_payloads:
                    return all_cmds, nested_set, True
                seen_nested_raw.add(rk)
                if payload_c not in seen_all:
                    seen_all.add(payload_c)
                    all_cmds.append(payload_c)
                    nested_set.add(payload_c)
                    queue.append((payload_c, depth + 1, pl_env))
                else:
                    nested_set.add(payload_c)
                for exp in _expand_shell_bindings(
                    payload_c, base_env=pl_env, overflow=_arr_overflow,
                ):
                    if exp not in seen_all:
                        seen_all.add(exp)
                        all_cmds.append(exp)
                        nested_set.add(exp)
                        queue.append((exp, depth + 1, pl_env))
    return all_cmds, nested_set, bool(_arr_overflow[0])


def _extract_local_path_entries(
    cmd: str,
    effective_homes: tuple[str, ...],
    source_dir: Path | None,
    base_env: dict[str, str],
) -> tuple[list[str], bool]:
    """Extract ``PATH`` directories assigned locally inside shell command ``cmd``."""
    entries: list[str] = []
    seen: set[str] = set()
    unresolved_rel = False
    local_vars: dict[str, str] = {}

    def _subst_vars(raw_val: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            var = m.group(1) or m.group(2)
            if var in local_vars:
                return local_vars[var]
            if var in base_env:
                return base_env[var]
            return m.group(0)

        return _SHELL_VAR_REF_RE.sub(_repl, raw_val)

    def _record_path_value(raw_val: str, *, is_append: bool) -> None:
        nonlocal unresolved_rel
        val = _subst_vars(raw_val)
        if is_append:
            prev = local_vars.get("PATH", base_env.get("PATH", ""))
            val = f"{prev}{val}"
        local_vars["PATH"] = val
        if not val:
            return
        for pe in val.split(os.pathsep):
            if not pe:
                unresolved_rel = True
                continue
            if pe == "~":
                for h in effective_homes:
                    if h.startswith("/") and h not in seen:
                        seen.add(h)
                        entries.append(h)
            elif pe.startswith("~/"):
                tail = pe[2:]
                for h in effective_homes:
                    if h.startswith("/"):
                        cand = f"{h.rstrip('/')}/{tail}"
                        if cand not in seen:
                            seen.add(cand)
                            entries.append(cand)
            elif pe.startswith("~"):
                with contextlib.suppress(RuntimeError, OSError, UnicodeError, ValueError):
                    exp_u = os.path.expanduser(pe)
                    if exp_u.startswith("/") and exp_u not in seen:
                        seen.add(exp_u)
                        entries.append(exp_u)
            elif pe.startswith("/"):
                if pe not in seen:
                    seen.add(pe)
                    entries.append(pe)
            else:
                unresolved_rel = True
                if source_dir is not None:
                    cand = str(source_dir / pe)
                    if cand not in seen:
                        seen.add(cand)
                        entries.append(cand)

    def _consume_assignment(tok: str) -> bool:
        if "=" not in tok:
            return False
        lhs, rhs = tok.split("=", 1)
        is_append = lhs.endswith("+")
        name = lhs[:-1] if is_append else lhs
        if not name.isidentifier():
            return False
        if name == "PATH":
            _record_path_value(rhs, is_append=is_append)
        else:
            val = _subst_vars(rhs)
            if is_append:
                val = local_vars.get(name, base_env.get(name, "")) + val
            local_vars[name] = val
        return True

    for seg, _in_redirs, _sep in _shell_simple_segments_ex(cmd):
        i = 0
        n = len(seg)
        while i < n:
            tok = seg[i]
            if tok in _SHELL_PREFIX_KEYWORDS:
                i += 1
                continue
            if _consume_assignment(tok):
                i += 1
                continue
            base = os.path.basename(tok)
            if base in ("export", "local", "declare", "typeset"):
                j = i + 1
                while j < n:
                    op = seg[j]
                    if op == "--":
                        j += 1
                        continue
                    if op.startswith(("-", "+")) and "=" not in op:
                        j += 1
                        continue
                    _consume_assignment(op)
                    j += 1
                break
            if base in ("env", "sudo"):
                i += 1
                val_opts = (
                    ("-u", "-C", "-S", "--unset", "--chdir", "--split-string")
                    if base == "env"
                    else ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U")
                )
                while i < n:
                    opt = seg[i]
                    if opt == "--":
                        i += 1
                        break
                    if opt in val_opts:
                        i += 2
                        continue
                    if opt.startswith("-") and opt != "-":
                        i += 1
                        continue
                    if _consume_assignment(opt):
                        i += 1
                        continue
                    break
                continue
            if base in _SHELL_WRAPPER_NAMES:
                next_i = _advance_one_shell_wrapper(seg, i)
                if next_i == i:
                    break
                i = next_i
                continue
            break
    return entries, unresolved_rel


def _glob_target_matches_owned_symlink(
    raw_pat: str,
    base_dirs: tuple[Path, ...],
    our_lstat: os.stat_result | None,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    spec_name: str,
    *,
    effective_homes: tuple[str, ...] = (),
    fs_case_insensitive: bool = False,
) -> bool:
    """True when glob/brace executable target ``raw_pat`` matches an owned script/symlink."""
    if our_lstat is not None and not stat.S_ISREG(our_lstat.st_mode):
        return False
    if not raw_pat or "\x00" in raw_pat or not (
        _segment_has_glob(raw_pat) or "{" in raw_pat or "}" in raw_pat
    ):
        return False
    expanded = _expand_shell_braces(raw_pat, limit=16)
    if expanded is None:
        return False
    for pat in expanded:
        if not pat or pat.endswith("/") or "$" in pat or "`" in pat:
            continue
        if "/" in pat:
            parent_str, leaf_pat = pat.rsplit("/", 1)
            if not parent_str:
                parent_str = "/"
            if _segment_has_glob(parent_str):
                continue
            parent_cands: list[Path] = []
            if parent_str == "~":
                parent_cands.extend(Path(h) for h in effective_homes if h.startswith("/"))
            elif parent_str.startswith("~/"):
                tail = parent_str[2:]
                parent_cands.extend(
                    Path(f"{h.rstrip('/')}/{tail}")
                    for h in effective_homes if h.startswith("/")
                )
            elif parent_str.startswith("~"):
                with contextlib.suppress(RuntimeError, OSError, UnicodeError, ValueError):
                    exp_u = os.path.expanduser(parent_str)
                    if exp_u.startswith("/"):
                        parent_cands.append(Path(exp_u))
            elif parent_str.startswith("/"):
                parent_cands.append(Path(parent_str))
            else:
                parent_cands.extend(d / parent_str for d in base_dirs)
        else:
            leaf_pat = pat
            parent_cands = list(base_dirs)
        if not leaf_pat:
            continue
        leaf_has_glob = _segment_has_glob(leaf_pat)
        leaf_has_extglob = _segment_has_extglob(leaf_pat)
        leaf_allows_dot = leaf_pat.startswith((".", "'", '"', "\\")) or leaf_has_extglob
        for pdir in parent_cands:
            if not leaf_has_glob:
                cand = pdir / leaf_pat
                if _is_symlink_to_owned_script(
                    cand,
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec_name,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
                continue
            try:
                entries = os.listdir(pdir)
            except OSError:
                continue
            checked = 0
            for entry in entries:
                if entry.startswith(".") and not leaf_allows_dot:
                    continue
                matched = (
                    _pattern_can_match_leaf(
                        leaf_pat,
                        entry,
                        fs_case_insensitive=fs_case_insensitive,
                        allow_pure_dynamic=False,
                    )
                    if leaf_has_extglob
                    else _posix_glob_segment_matches(
                        leaf_pat, entry, fs_case_insensitive=fs_case_insensitive,
                    )
                )
                if not matched:
                    continue
                checked += 1
                if checked > 256:
                    return True
                cand = pdir / entry
                if _is_symlink_to_owned_script(
                    cand,
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec_name,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
                if (
                    _leaf_matches_spec(
                        entry,
                        spec_name,
                        full_candidate_path=cand,
                        our_lstat=our_lstat,
                        fs_case_insensitive=fs_case_insensitive,
                    )
                    and _parent_matches_hooks_dir(
                        pdir,
                        target_parents,
                        target_parent_inode,
                        fs_case_insensitive=fs_case_insensitive,
                    )
                ):
                    return True
    return False


_SAFE_ARG_EXES = (
    _SHELL_BIN_NAMES
    | _SHELL_PREFIX_KEYWORDS
    | {
        "for", "select", "case", "esac", "in", "function",
        "eval", "cd", "pushd", "popd",
        "echo", "printf", ":", "true", "false", "test", "[", "[[",
        "grep", "egrep", "fgrep", "cat", "head", "tail", "sort",
        "uniq", "wc", "cut", "tr", "ls", "stat", "date", "pwd",
        "dirname", "basename", "readlink", "realpath", "file",
        "id", "whoami", "sleep", "seq", "yes", "find", "xargs",
        "getopts", "read", "mapfile", "readarray", "set", "shift",
        "export", "declare", "typeset", "readonly", "local", "unset",
        "return", "break", "continue", "exit", "wait", "let",
        "rm", "rmdir", "cp", "mv", "mkdir", "touch", "chmod", "chown",
        "chgrp", "ln", "tee", "dd", "md5sum", "sha1sum", "sha256sum",
        "sha512sum", "diff", "cmp", "comm", "base64", "base32",
        # Filesystem / data utilities that never execute an operand.
        "cksum", "od", "xxd", "hexdump", "nl", "expand",
        "unexpand", "fold", "fmt", "paste", "join", "shuf",
        "gzip", "gunzip", "zcat", "bzip2", "xz",
        "mktemp", "umask", "ulimit", "type", "hash", "which",
    }
)


def _seg_is_safe_arg_exe(seg: list[str], idx: int) -> bool:
    """True when ``seg[idx]`` is a modelled/inert command that won't exec operands."""
    base = os.path.basename(seg[idx])
    if base not in _SAFE_ARG_EXES:
        return False
    if base == "sort":
        for tok in seg[idx + 1:]:
            if tok == "--":
                break
            if tok.startswith("--co"):
                return False
    return True


def _iter_unmodelled_wrapper_operands(text: str) -> Iterable[str]:
    """Yield operand strings passed to commands outside ``_SAFE_ARG_EXES``."""
    for _seg_w, _redirs_w, _sep_w in _shell_simple_segments_ex(text):
        _sidx = _advance_shell_exec_index(_seg_w, 0)
        if _sidx >= len(_seg_w) or _seg_is_safe_arg_exe(_seg_w, _sidx):
            continue
        for _sw in _seg_w[_sidx + 1:]:
            if not _sw or "\n" in _sw or "\x00" in _sw:
                continue
            yield _sw
            if _sw.startswith("-") and "=" in _sw:
                _val = _sw.split("=", 1)[1]
                yield _val
                # Nested `opt=prefix=value` (e.g. tar --checkpoint-action=exec=CMD).
                for _part in _val.split("="):
                    if _part and _part != _val:
                        yield _part
            elif _sw.startswith("-") and not _sw.startswith("--") and len(_sw) > 2:
                # Attached short-option argument; a flag cluster may precede the
                # operand-taking letter (e.g. tar -cI/program, -cvI/program).
                for _k in range(2, min(len(_sw), 128)):
                    yield _sw[_k:]


def _has_cwd_shifted_script_or_symlink_exec(
    cmd: str,
    spec: HookScriptSpec,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    effective_homes: tuple[str, ...],
    our_lstat: os.stat_result | None,
    *,
    fs_case_insensitive: bool = False,
    initial_cwds: tuple[Path, ...] = (),
    initial_prev_cwds: tuple[Path, ...] = (),
    initial_cdpath: tuple[Path, ...] = (),
    initial_cdpath_exported: bool = False,
    harness_root_inodes: set[tuple[int, int]] | frozenset[tuple[int, int]] = frozenset(),
    _depth: int = 0,
) -> bool:
    """True when ``cd``/``pushd``/``env -C`` shifts cwd so a relative exec hits our script."""
    if _depth > 8:
        return True
    cur_cwds: list[Path] = list(initial_cwds)
    prev_cwds: list[Path] = list(initial_prev_cwds)
    cwd_stack: list[
        tuple[
            list[Path],
            list[Path],
            list[tuple[list[Path] | None, str | None]],
            dict[str, list[Path]],
            list[Path],
            bool,
        ]
    ] = []
    dir_stack: list[tuple[list[Path] | None, str | None]] = []
    local_dir_vals: dict[str, list[Path]] = {}
    cdpath_dirs: list[Path] = list(initial_cdpath)
    cdpath_exported: bool = initial_cdpath_exported
    prev_sep = ""

    def _resolve_dir_targets(
        raw_dir: str,
        base_cwds: list[Path],
        prev_dirs: list[Path] = (),
    ) -> list[Path]:
        if not raw_dir or "\x00" in raw_dir:
            return []
        out: list[Path] = []
        seen: set[Path] = set()

        def _add(p: Path) -> None:
            if p not in seen and len(out) < 16:
                seen.add(p)
                out.append(p)

        if "$" in raw_dir:
            # Shell-local directory variables (`launchdir=$PWD; cd "$launchdir"`).
            _lvar_exprs: list[tuple[str, str]] = []
            for _lvar in local_dir_vals:
                _lvar_exprs.append((f"${{{_lvar}}}", _lvar))
                _lvar_exprs.append((f"${_lvar}", _lvar))
            for _lexpr, _lvar in sorted(_lvar_exprs, key=lambda x: -len(x[0])):
                if raw_dir == _lexpr:
                    for _lv in local_dir_vals[_lvar]:
                        _add(_lv)
                    return out
                if raw_dir.startswith(_lexpr + "/"):
                    _ltail = raw_dir[len(_lexpr) + 1:]
                    if not _ltail or ".." in _ltail.split("/"):
                        continue
                    for _lv in local_dir_vals[_lvar]:
                        _add(Path(os.path.normpath(str(_lv / _ltail))))
                    return out
            if ("PWD" in raw_dir or "OLDPWD" in raw_dir) and (base_cwds or prev_dirs):
                for d in (base_cwds or [None]):
                    for pd in (prev_dirs or [None]):
                        env_cwd: dict[str, str] = {}
                        if d is not None:
                            env_cwd["PWD"] = str(d)
                        if pd is not None:
                            env_cwd["OLDPWD"] = str(pd)
                        exp_d = _expand_grok_shell_env(raw_dir, env_cwd)
                        if exp_d == raw_dir or "$" in exp_d or "\x00" in exp_d:
                            continue
                        if exp_d.startswith("/"):
                            norm_d = Path(os.path.normpath(exp_d))
                            _add(norm_d)
                            raw_p = Path(exp_d)
                            if raw_p != norm_d:
                                _add(raw_p)
            return out
        if raw_dir == "~":
            for h in effective_homes:
                if h.startswith("/"):
                    _add(Path(h))
        elif raw_dir.startswith("~/"):
            tail = raw_dir[2:]
            for h in effective_homes:
                if h.startswith("/"):
                    _add(Path(os.path.normpath(f"{h.rstrip('/')}/{tail}")))
        elif raw_dir.startswith("~"):
            with contextlib.suppress(RuntimeError, OSError, UnicodeError, ValueError):
                exp_u = os.path.expanduser(raw_dir)
                if exp_u.startswith("/"):
                    _add(Path(os.path.normpath(exp_u)))
        elif raw_dir.startswith("/"):
            _add(Path(os.path.normpath(raw_dir)))
        else:
            for base_d in base_cwds:
                _add(Path(os.path.normpath(str(base_d / raw_dir))))
        return out

    def _check_rel_target(
        target: str,
        dirs: list[Path],
        prev_dirs: list[Path] = (),
    ) -> bool:
        if not target or "\x00" in target:
            return False
        if "$" in target and ("PWD" in target or "OLDPWD" in target) and (dirs or prev_dirs):
            p_cands = dirs or [None]
            o_cands = prev_dirs or [None]
            for d in p_cands:
                for pd in o_cands:
                    env_cwd: dict[str, str] = {}
                    if d is not None:
                        env_cwd["PWD"] = str(d)
                    if pd is not None:
                        env_cwd["OLDPWD"] = str(pd)
                    exp_t = _expand_grok_shell_env(target, env_cwd)
                    if exp_t == target or not exp_t.startswith("/"):
                        continue
                    if _segment_has_glob(exp_t) or "{" in exp_t or "}" in exp_t:
                        if _glob_target_matches_owned_symlink(
                            exp_t,
                            tuple(dirs),
                            our_lstat,
                            target_parents,
                            target_parent_inode,
                            spec.name,
                            effective_homes=effective_homes,
                            fs_case_insensitive=fs_case_insensitive,
                        ):
                            return True
                    else:
                        exp_p = Path(exp_t)
                        if _is_symlink_to_owned_script(
                            exp_p,
                            our_lstat,
                            target_parents,
                            target_parent_inode,
                            spec.name,
                            fs_case_insensitive=fs_case_insensitive,
                        ):
                            return True
                        if (
                            _leaf_matches_spec(
                                exp_t,
                                spec.name,
                                full_candidate_path=exp_p,
                                our_lstat=our_lstat,
                                fs_case_insensitive=fs_case_insensitive,
                            )
                            and _parent_matches_hooks_dir(
                                exp_p.parent,
                                target_parents,
                                target_parent_inode,
                                fs_case_insensitive=fs_case_insensitive,
                            )
                        ):
                            return True
        if target.startswith(("/", "~", "$")):
            return False
        if _segment_has_glob(target) or "{" in target or "}" in target:
            return _glob_target_matches_owned_symlink(
                target,
                tuple(dirs),
                our_lstat,
                target_parents,
                target_parent_inode,
                spec.name,
                effective_homes=effective_homes,
                fs_case_insensitive=fs_case_insensitive,
            )
        for d in dirs:
            cand = d / target
            if _is_symlink_to_owned_script(
                cand,
                our_lstat,
                target_parents,
                target_parent_inode,
                spec.name,
                fs_case_insensitive=fs_case_insensitive,
            ):
                return True
            if (
                _leaf_matches_spec(
                    target,
                    spec.name,
                    full_candidate_path=cand,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                )
                and _parent_matches_hooks_dir(
                    cand.parent,
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ):
                return True
        return False

    def _resolve_stack_entry(
        entry: tuple[list[Path] | None, str | None],
    ) -> list[Path]:
        e_paths, e_raw = entry
        if e_raw == "-":
            return list(prev_cwds)
        if e_raw is not None:
            return _resolve_dir_targets(e_raw, cur_cwds, prev_cwds)
        return list(e_paths or [])

    def _parse_cdpath_val(raw_val: str) -> list[Path]:
        out_cp: list[Path] = []
        for _cp_ent in raw_val.split(":"):
            if _cp_ent in ("", "."):
                for _cd in cur_cwds:
                    if _cd not in out_cp and len(out_cp) < 16:
                        out_cp.append(_cd)
                continue
            for _cp_dir in _resolve_dir_targets(_cp_ent, cur_cwds, prev_cwds):
                if _cp_dir not in out_cp and len(out_cp) < 16:
                    out_cp.append(_cp_dir)
        return out_cp

    pipe_stages: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
    for seg, fd_map, sep_after in _shell_simple_segments_full(
        cmd, keep_group_markers=True,
    ):
        if not seg and not fd_map and sep_after == "(":
            cwd_stack.append((
                list(cur_cwds),
                list(prev_cwds),
                list(dir_stack),
                {k: list(v) for k, v in local_dir_vals.items()},
                list(cdpath_dirs),
                cdpath_exported,
            ))
            if prev_sep != "|":
                prev_sep = ""
                pipe_stages = []
            continue
        if not seg and not fd_map and sep_after == ")":
            if cwd_stack:
                (
                    cur_cwds,
                    prev_cwds,
                    _saved_dir_stack,
                    _saved_dir_vals,
                    _saved_cdpath,
                    cdpath_exported,
                ) = cwd_stack.pop()
                dir_stack = list(_saved_dir_stack)
                local_dir_vals = {
                    k: list(v) for k, v in _saved_dir_vals.items()
                }
                cdpath_dirs = list(_saved_cdpath)
            prev_sep = ""
            pipe_stages = []
            continue
        if prev_sep != "|":
            pipe_stages = []
        in_subshell_sep = prev_sep == "|" or sep_after in ("|", "&")
        prev_sep = sep_after
        seg_cwds: list[Path] = list(cur_cwds)
        pending_dir_vals: dict[str, list[Path]] = {}
        pending_cdpath: list[Path] | None = None
        i = 0
        n = len(seg)
        while i < n:
            tok = seg[i]
            if tok in _SHELL_PREFIX_KEYWORDS:
                i += 1
                continue
            if _is_env_assignment_word(tok):
                if "=" in tok:
                    _aname, _aval = tok.split("=", 1)
                    _aname = _aname.rstrip("+")
                    if _aname == "CDPATH":
                        pending_cdpath = _parse_cdpath_val(_aval)
                    elif _aname.isidentifier() and _aval:
                        _adirvals = _resolve_dir_targets(_aval, cur_cwds, prev_cwds)
                        if _adirvals:
                            pending_dir_vals[_aname] = _adirvals[:16]
                i += 1
                continue
            base = os.path.basename(tok)
            if base == "env":
                i += 1
                while i < n:
                    opt = seg[i]
                    if opt == "--":
                        i += 1
                        break
                    if opt in ("-C", "--chdir") and i + 1 < n:
                        resolved = _resolve_dir_targets(seg[i + 1], seg_cwds, prev_cwds)
                        if resolved:
                            seg_cwds = resolved
                        i += 2
                        continue
                    if opt.startswith("--chdir="):
                        resolved = _resolve_dir_targets(opt.split("=", 1)[1], seg_cwds, prev_cwds)
                        if resolved:
                            seg_cwds = resolved
                        i += 1
                        continue
                    if opt.startswith("-C") and len(opt) > 2:
                        resolved = _resolve_dir_targets(opt[2:], seg_cwds, prev_cwds)
                        if resolved:
                            seg_cwds = resolved
                        i += 1
                        continue
                    if opt in ("-u", "-S", "--unset", "--split-string"):
                        i += 2
                        continue
                    if opt.startswith("-") and opt != "-":
                        i += 1
                        continue
                    if _is_env_assignment_word(opt):
                        i += 1
                        continue
                    break
                continue
            if base in _SHELL_WRAPPER_NAMES:
                next_i = _advance_one_shell_wrapper(seg, i)
                if next_i == i:
                    break
                i = next_i
                continue
            break
        if i >= n:
            if not in_subshell_sep:
                if pending_dir_vals:
                    local_dir_vals.update(pending_dir_vals)
                if pending_cdpath is not None:
                    cdpath_dirs = pending_cdpath
            if _find_xargs_exec_pos(seg) < 0:
                continue
        cmd_tok = seg[i] if i < n else ""
        cmd_base = os.path.basename(cmd_tok) if cmd_tok else ""
        if cmd_base in ("export", "declare", "typeset", "local", "readonly") and not in_subshell_sep:
            _is_export_cmd = cmd_base == "export" or (
                cmd_base in ("declare", "typeset")
                and any(
                    _f.startswith("-") and not _f.startswith("--") and "x" in _f[1:]
                    for _f in seg[i + 1:]
                )
            )
            for _dtok in seg[i + 1:]:
                if _dtok == "CDPATH" and _is_export_cmd:
                    cdpath_exported = True
                    continue
                if _is_env_assignment_word(_dtok) and "=" in _dtok:
                    _dname, _dval = _dtok.split("=", 1)
                    _dname = _dname.rstrip("+")
                    if _dname == "CDPATH":
                        cdpath_dirs = _parse_cdpath_val(_dval)
                        if _is_export_cmd:
                            cdpath_exported = True
                    elif _dname.isidentifier() and _dval:
                        _ddirs = _resolve_dir_targets(_dval, cur_cwds, prev_cwds)
                        if _ddirs:
                            local_dir_vals[_dname] = _ddirs[:16]
            pipe_stages = []
            continue
        if cmd_base == "unset" and not in_subshell_sep:
            for _utok in seg[i + 1:]:
                if _utok == "CDPATH":
                    cdpath_dirs = []
                    cdpath_exported = False
                elif _utok in local_dir_vals:
                    local_dir_vals.pop(_utok, None)
            pipe_stages = []
            continue
        if cmd_base in ("cd", "pushd", "popd"):
            pipe_stages = []
            if in_subshell_sep:
                continue
            j = i + 1
            no_cd = False
            while j < n:
                opt = seg[j]
                if opt == "--":
                    j += 1
                    break
                if opt in ("-L", "-P", "-e", "-@"):
                    j += 1
                    continue
                if opt == "-n":
                    no_cd = True
                    j += 1
                    continue
                if opt.startswith("-") and opt != "-" and all(c in "LPen@" for c in opt[1:]):
                    if "n" in opt[1:]:
                        no_cd = True
                    j += 1
                    continue
                break
            if cmd_base in ("pushd", "popd") and j < n and seg[j].startswith(("+", "-")) and ("$" in seg[j] or "`" in seg[j]):
                _known_cwds: list[Path] = []
                _cand_lists: list[list[Path]] = [cur_cwds, prev_cwds]
                for _entry in dir_stack:
                    _cand_lists.append(_resolve_stack_entry(_entry))
                for _h in effective_homes:
                    if _h.startswith("/"):
                        _cand_lists.append([Path(_h)])
                for _lst in _cand_lists:
                    for _d in _lst:
                        if _d not in _known_cwds:
                            _known_cwds.append(_d)
                cur_cwds = _known_cwds[:32]
                continue
            if cmd_base == "popd":
                total_dirs = 1 + len(dir_stack)
                pop_pos: int | None = 0
                if j < n and re.fullmatch(r"[+-][0-9]+", seg[j]):
                    _k_val = _safe_int(seg[j][1:])
                    if _k_val is None:
                        pop_pos = None
                    elif seg[j].startswith("+"):
                        pop_pos = _k_val
                    else:
                        pop_pos = total_dirs - 1 - _k_val
                if (
                    pop_pos is None
                    or pop_pos < 0
                    or pop_pos >= total_dirs
                    or total_dirs <= 1
                ):
                    continue
                if pop_pos == 0:
                    if no_cd:
                        dir_stack.pop()
                    else:
                        entry = dir_stack[-1]
                        _p_existing = [
                            p for p in _resolve_stack_entry(entry) if p.is_dir()
                        ]
                        if _p_existing:
                            dir_stack.pop()
                            prev_cwds = list(cur_cwds)
                            cur_cwds = _p_existing[:16]
                else:
                    dir_stack.pop(len(dir_stack) - pop_pos)
                continue
            if cmd_base == "pushd":
                if j >= n:
                    if no_cd or not dir_stack:
                        continue
                    _top = dir_stack[-1]
                    _top_existing = [
                        p for p in _resolve_stack_entry(_top) if p.is_dir()
                    ]
                    if _top_existing:
                        dir_stack[-1] = (list(cur_cwds), None)
                        prev_cwds = list(cur_cwds)
                        cur_cwds = _top_existing[:16]
                    continue
                if re.fullmatch(r"[+-][0-9]+", seg[j]):
                    total_dirs = 1 + len(dir_stack)
                    _k_val = _safe_int(seg[j][1:])
                    if _k_val is None:
                        continue
                    rot_pos = _k_val if seg[j].startswith("+") else (total_dirs - 1 - _k_val)
                    if rot_pos < 0 or rot_pos >= total_dirs:
                        continue
                    full_stack: list[tuple[list[Path] | None, str | None]] = [
                        (list(cur_cwds), None),
                        *reversed(dir_stack),
                    ]
                    rotated = full_stack[rot_pos:] + full_stack[:rot_pos]
                    if no_cd:
                        dir_stack = list(reversed(rotated[1:]))
                    else:
                        _rot_existing = [
                            p for p in _resolve_stack_entry(rotated[0]) if p.is_dir()
                        ]
                        if _rot_existing:
                            prev_cwds = list(cur_cwds)
                            cur_cwds = _rot_existing[:16]
                            dir_stack = list(reversed(rotated[1:]))
                    continue
                if no_cd:
                    _raw_target = seg[j]
                    if (
                        _raw_target
                        and _raw_target != "-"
                        and not _raw_target.startswith(("/", "~", "$"))
                        and not any(ch in _raw_target for ch in "*?[]`")
                        and "{" not in _raw_target
                    ):
                        dir_stack.append((None, _raw_target))
                    elif _raw_target == "-":
                        # `pushd -n -` pushes OLDPWD lazily: bash resolves it at
                        # popd time, after any intervening `cd`.
                        dir_stack.append((None, "-"))
                    else:
                        dir_stack.append((
                            _resolve_dir_targets(_raw_target, cur_cwds, prev_cwds),
                            None,
                        ))
                    continue
                if seg[j] == "-" and prev_cwds:
                    _target_cwds = list(prev_cwds)
                    _pushd_ok = True
                elif seg[j] != "-":
                    _new_cwds = _resolve_dir_targets(seg[j], cur_cwds, prev_cwds)
                    _dyn_t = any(ch in seg[j] for ch in "*?[]$`") or "{" in seg[j]
                    _existing = [p for p in _new_cwds if p.is_dir()]
                    if _existing:
                        _target_cwds = _existing[:16]
                        _pushd_ok = True
                    elif _dyn_t and _new_cwds:
                        _target_cwds = list(dict.fromkeys([*cur_cwds, *_new_cwds]))[:16]
                        _pushd_ok = True
                    else:
                        _pushd_ok = False
                else:
                    _pushd_ok = False
                if not _pushd_ok:
                    continue
                dir_stack.append((list(cur_cwds), None))
                prev_cwds = list(cur_cwds)
                cur_cwds = list(_target_cwds)
                continue
            if no_cd:
                continue
            if j >= n:
                new_cwds = [Path(h) for h in effective_homes if h.startswith("/")]
                if new_cwds:
                    prev_cwds = list(cur_cwds)
                    cur_cwds = new_cwds[:16]
            elif seg[j] == "-" and prev_cwds:
                prev_cwds, cur_cwds = list(cur_cwds), list(prev_cwds)
            elif seg[j] != "-":
                eff_cdpath = pending_cdpath if pending_cdpath is not None else cdpath_dirs
                _cd_arg = seg[j]
                _cd_use_cdpath = (
                    bool(eff_cdpath)
                    and not _cd_arg.startswith(("/", "~", "-", "$"))
                    and _cd_arg not in (".", "..")
                    and not _cd_arg.startswith(("./", "../"))
                )
                new_cwds: list[Path] = []
                _existing: list[Path] = []
                if _cd_use_cdpath:
                    for _cp_d in eff_cdpath:
                        _cand_cp = Path(os.path.normpath(str(_cp_d / _cd_arg)))
                        if _cand_cp not in new_cwds and len(new_cwds) < 16:
                            new_cwds.append(_cand_cp)
                        if _cand_cp.is_dir() and _cand_cp not in _existing:
                            _existing.append(_cand_cp)
                            if len(cur_cwds) <= 1:
                                break
                if not _existing:
                    for _cand_rel in _resolve_dir_targets(_cd_arg, cur_cwds, prev_cwds):
                        if _cand_rel not in new_cwds and len(new_cwds) < 16:
                            new_cwds.append(_cand_rel)
                    _existing = [p for p in new_cwds if p.is_dir()]
                _dyn_t = any(ch in _cd_arg for ch in "*?[]$`") or "{" in _cd_arg
                if _existing:
                    prev_cwds = list(cur_cwds)
                    cur_cwds = _existing[:16]
                elif _dyn_t and new_cwds:
                    prev_cwds = list(cur_cwds)
                    cur_cwds = list(dict.fromkeys([*cur_cwds, *new_cwds]))[:16]
            continue
        if seg_cwds and cmd_base == "find":
            find_cmd_str = shlex.join(seg[i:])
            for d in seg_cwds:
                if _find_command_can_execute_script(
                    find_cmd_str,
                    spec.name,
                    target_parents,
                    target_parent_inode,
                    harness_root_inodes,
                    effective_homes,
                    d,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
        targets: list[str] = [cmd_tok] if cmd_tok else []
        if seg_cwds and cmd_tok and not _seg_is_safe_arg_exe(seg, i):
            for _op in seg[i + 1:]:
                targets.append(_op)
                if _op.startswith("-") and "=" in _op:
                    targets.append(_op.split("=", 1)[1])
        _xp = _find_xargs_exec_pos(seg)
        if seg_cwds and _xp >= 0 and _xargs_segment_can_execute(
            seg, _xp, _SHELL_BIN_NAMES | {".", "source", "eval"},
        ):
            _saw_af_c, _arg_files_c, _cj_c, _repl_c = _parse_xargs_arg_files(seg, _xp)
            _x_pipe_read = False
            if _saw_af_c:
                for _af_c in _arg_files_c:
                    _af_fd_c = _xargs_arg_file_fd(_af_c)
                    if _af_fd_c is None:
                        continue
                    if _af_fd_c in fd_map and not _fd_inherits_stdin(fd_map, _af_fd_c):
                        _op, rtarget = fd_map[_af_fd_c]
                        if _op in ("<", "<>", "<<<"):
                            targets.append(rtarget)
                        elif _op in ("<<", "<<-"):
                            targets.extend(_shell_split_fragments(rtarget))
                            targets.extend(
                                ln.strip() for ln in rtarget.splitlines() if ln.strip()
                            )
                    elif _fd_inherits_stdin(fd_map, _af_fd_c) and pipe_stages:
                        _x_pipe_read = True
            else:
                if 0 in fd_map and not _fd_inherits_stdin(fd_map, 0):
                    _op, rtarget = fd_map[0]
                    if _op in ("<", "<>", "<<<"):
                        targets.append(rtarget)
                    elif _op in ("<<", "<<-"):
                        targets.extend(_shell_split_fragments(rtarget))
                        targets.extend(
                            ln.strip() for ln in rtarget.splitlines() if ln.strip()
                        )
                elif _fd_inherits_stdin(fd_map, 0) and pipe_stages:
                    _x_pipe_read = True
            if _x_pipe_read:
                for _pk, p_seg, _p_fd_map, fwd_redirs, emits_own in _connected_pipe_producers_ex(
                    [*pipe_stages, (seg, fd_map, sep_after)], len(pipe_stages),
                ):
                    for p_op, p_tgt in fwd_redirs:
                        if p_op in ("<<", "<<-"):
                            targets.extend(_shell_split_fragments(p_tgt))
                            targets.extend(
                                ln.strip() for ln in p_tgt.splitlines() if ln.strip()
                            )
                        elif p_op in ("<", "<>", "<<<"):
                            targets.append(p_tgt)
                    if emits_own and p_seg:
                        targets.extend(p_seg)
                        _xp_approx = _approx_sub_output(
                            shlex.join(p_seg), preserve_newlines=True,
                        )
                        if _xp_approx.strip():
                            targets.extend(_shell_split_fragments(_xp_approx))
        if cmd_base in (".", "source") or cmd_base in _SHELL_BIN_NAMES:
            _saw_c_sh = False
            _saw_s_sh = False
            _j_sh = i + 1
            _child_cdpath = (
                tuple(pending_cdpath)
                if pending_cdpath is not None
                else (tuple(cdpath_dirs) if cdpath_exported else ())
            )
            _child_cdpath_exp = bool(_child_cdpath)
            if cmd_base in _SHELL_BIN_NAMES:
                _saw_c_sh, _saw_s_sh, _j_sh = _parse_shell_bin_invocation(seg, i)
                if _saw_c_sh and _j_sh < n and _has_cwd_shifted_script_or_symlink_exec(
                    seg[_j_sh],
                    spec,
                    target_parents,
                    target_parent_inode,
                    effective_homes,
                    our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    initial_cwds=tuple(seg_cwds),
                    initial_prev_cwds=tuple(prev_cwds),
                    initial_cdpath=_child_cdpath,
                    initial_cdpath_exported=_child_cdpath_exp,
                    harness_root_inodes=harness_root_inodes,
                    _depth=_depth + 1,
                ):
                    return True
            else:
                if _j_sh < n and seg[_j_sh] == "--":
                    _j_sh += 1
            _same_shell = cmd_base in (".", "source")
            _rec_cdpath = tuple(cdpath_dirs) if _same_shell else _child_cdpath
            _rec_cdpath_exp = cdpath_exported if _same_shell else _child_cdpath_exp
            _consumed_fds = _shell_or_dot_consumed_fds(seg, i, _depth=_depth)
            if _consumed_fds:
                for in_fd in _consumed_fds:
                    if in_fd == -1:
                        continue
                    if in_fd in fd_map and not _fd_inherits_stdin(fd_map, in_fd):
                        op, rtarget = fd_map[in_fd]
                        if op in ("<", "<>") and seg_cwds:
                            targets.append(rtarget)
                        elif op in ("<<", "<<-", "<<<") and _has_cwd_shifted_script_or_symlink_exec(
                            rtarget,
                            spec,
                            target_parents,
                            target_parent_inode,
                            effective_homes,
                            our_lstat,
                            fs_case_insensitive=fs_case_insensitive,
                            initial_cwds=tuple(seg_cwds),
                            initial_prev_cwds=tuple(prev_cwds),
                            initial_cdpath=_rec_cdpath,
                            initial_cdpath_exported=_rec_cdpath_exp,
                            harness_root_inodes=harness_root_inodes,
                            _depth=_depth + 1,
                        ):
                            return True
                    elif _fd_inherits_stdin(fd_map, in_fd) and pipe_stages:
                        for _pk, p_seg, _p_fd_map, fwd_redirs, emits_own in _connected_pipe_producers_ex(
                            [*pipe_stages, (seg, fd_map, sep_after)], len(pipe_stages),
                        ):
                            for p_op, p_tgt in fwd_redirs:
                                if p_op in ("<<", "<<-", "<<<"):
                                    if _has_cwd_shifted_script_or_symlink_exec(
                                        p_tgt,
                                        spec,
                                        target_parents,
                                        target_parent_inode,
                                        effective_homes,
                                        our_lstat,
                                        fs_case_insensitive=fs_case_insensitive,
                                        initial_cwds=tuple(seg_cwds),
                                        initial_prev_cwds=tuple(prev_cwds),
                                        initial_cdpath=_rec_cdpath,
                                        initial_cdpath_exported=_rec_cdpath_exp,
                                        harness_root_inodes=harness_root_inodes,
                                        _depth=_depth + 1,
                                    ):
                                        return True
                                elif p_op in ("<", "<>") and seg_cwds:
                                    targets.append(p_tgt)
                            if emits_own and p_seg:
                                if not all(
                                    _stage_is_identity_passthrough(
                                        pipe_stages[m][0], pipe_stages[m][1],
                                    )
                                    for m in range(_pk + 1, len(pipe_stages))
                                ):
                                    targets.extend(p_seg)
                                approx_out = _approx_sub_output(
                                    shlex.join(p_seg), preserve_newlines=True,
                                )
                                if approx_out.strip() and _has_cwd_shifted_script_or_symlink_exec(
                                    approx_out,
                                    spec,
                                    target_parents,
                                    target_parent_inode,
                                    effective_homes,
                                    our_lstat,
                                    fs_case_insensitive=fs_case_insensitive,
                                    initial_cwds=tuple(seg_cwds),
                                    initial_prev_cwds=tuple(prev_cwds),
                                    initial_cdpath=_rec_cdpath,
                                    initial_cdpath_exported=_rec_cdpath_exp,
                                    harness_root_inodes=harness_root_inodes,
                                    _depth=_depth + 1,
                                ):
                                    return True
            elif not _saw_c_sh and not _saw_s_sh and _j_sh < n and seg_cwds:
                targets.append(seg[_j_sh])
        elif cmd_base == "eval" and i + 1 < n:
            if _has_cwd_shifted_script_or_symlink_exec(
                " ".join(seg[i + 1:]),
                spec,
                target_parents,
                target_parent_inode,
                effective_homes,
                our_lstat,
                fs_case_insensitive=fs_case_insensitive,
                initial_cwds=tuple(seg_cwds),
                initial_prev_cwds=tuple(prev_cwds),
                initial_cdpath=tuple(cdpath_dirs),
                initial_cdpath_exported=cdpath_exported,
                harness_root_inodes=harness_root_inodes,
                _depth=_depth + 1,
            ):
                return True
        if seg_cwds:
            for t in targets:
                if _check_rel_target(t, seg_cwds, prev_cwds):
                    return True
        if sep_after == "|":
            pipe_stages.append((seg, fd_map, sep_after))
        else:
            pipe_stages = []
    return False


def _xargs_segment_can_execute(
    seg: list[str],
    x_pos: int,
    exec_bins: frozenset[str],
    *,
    _depth: int = 0,
) -> bool:
    """True when the ``xargs`` invocation at ``seg[x_pos]`` can execute input paths."""
    if _depth > 8:
        return True
    _saw_af, _arg_files, j, repl_str = _parse_xargs_arg_files(seg, x_pos)
    n = len(seg)
    if j >= n:
        return False
    x_idx = _advance_shell_exec_index(seg, j)
    if x_idx >= n:
        return (
            x_idx > j
            and os.path.basename(seg[j]) in _SHELL_WRAPPER_NAMES
            and _advance_shell_exec_index([*seg[j:], "__XARGS_TARGET__"], 0) == n - j
        )
    xtok = seg[x_idx]
    xbase = os.path.basename(xtok)
    repl_markers = (repl_str,) if repl_str else ()
    if any(m in xtok for m in repl_markers) or "$" in xtok or "`" in xtok:
        return True
    if xbase in exec_bins:
        if xbase in _SHELL_BIN_NAMES:
            saw_c, saw_s, op_j = _parse_shell_bin_invocation(seg, x_idx)
            if saw_c:
                if op_j >= n:
                    return True
                return (
                    any(m in seg[op_j] for m in repl_markers)
                    or _command_has_dynamic_execution((seg[op_j],), _depth=_depth + 1)
                )
            if saw_s:
                return False
            if op_j >= n:
                return True
            return (
                any(m in seg[op_j] for m in repl_markers)
                or "$" in seg[op_j]
                or "`" in seg[op_j]
            )
        return True
    return not _seg_is_safe_arg_exe(seg, x_idx)


def _has_executing_xargs(text: str) -> bool:
    """True when ``text`` contains a non-``find`` segment with executing ``xargs``."""
    exec_bins = _SHELL_BIN_NAMES | {".", "source", "eval"}
    for seg, fd_map, _sep in _shell_simple_segments_full(text):
        idx = _advance_shell_exec_index(seg, 0)
        if idx < len(seg) and os.path.basename(seg[idx]) == "find":
            continue
        x_pos = _find_xargs_exec_pos(seg)
        if (
            x_pos >= 0
            and _xargs_segment_can_execute(seg, x_pos, exec_bins)
            and _xargs_reads_any_live_input(seg, x_pos, fd_map)
        ):
            return True
    return False


def _stdin_shell_ansi_c_texts(text: str) -> list[str]:
    """Return producer texts actually fed to stdin-reading shell invocations."""
    segments = _shell_simple_segments_full(text)
    out: list[str] = []
    pipelines: list[list[tuple[list[str], dict[int, tuple[str, str]], str]]] = []
    cur_pipe: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
    for item in segments:
        cur_pipe.append(item)
        if item[2] != "|":
            pipelines.append(cur_pipe)
            cur_pipe = []
    if cur_pipe:
        pipelines.append(cur_pipe)
    for pipe in pipelines:
        for p_i, (seg, fd_map, _sep) in enumerate(pipe):
            idx = _advance_shell_exec_index(seg, 0)
            if idx >= len(seg):
                continue
            for in_fd in _shell_or_dot_consumed_fds(seg, idx):
                if in_fd in fd_map and not _fd_inherits_stdin(fd_map, in_fd):
                    if fd_map[in_fd][0] == "<<<":
                        out.append(fd_map[in_fd][1])
                    continue
                if _fd_inherits_stdin(fd_map, in_fd) and p_i > 0:
                    for _k, prev_words, _prev_fd_map, _fwd, emits_own in _connected_pipe_producers_ex(pipe, p_i):
                        if not emits_own or not prev_words:
                            continue
                        p_idx = _advance_shell_exec_index(prev_words, 0)
                        p_base = os.path.basename(prev_words[p_idx]) if p_idx < len(prev_words) else ""
                        if p_base in ("echo", "printf", ":"):
                            continue
                        out.append(" ".join(prev_words))
    return out


def _shell_executable_fragments(
    text: str,
    *,
    _depth: int = 0,
    include_stdin_redir: bool = True,
) -> set[str]:
    """Collect words appearing in executable position inside shell command ``text``."""
    out: set[str] = set()
    for seg, fd_map, _sep in _shell_simple_segments_full(text):
        w_start = 0
        while w_start < len(seg) and (
            seg[w_start] in _SHELL_PREFIX_KEYWORDS or _is_env_assignment_word(seg[w_start])
        ):
            w_start += 1
        idx, saw_unknown = _advance_shell_exec_index_checked(seg, w_start)
        if saw_unknown:
            out.update(seg[w_start + 1:])
        if idx >= len(seg):
            continue
        tok = seg[idx]
        out.add(tok)
        base = os.path.basename(tok)
        if base in (".", "source"):
            is_reader, in_fd = _shell_or_dot_input_fd(seg, idx)
            if is_reader and in_fd is not None:
                if in_fd in fd_map:
                    op, target = fd_map[in_fd]
                    if include_stdin_redir and op in ("<", "<>"):
                        out.add(target)
                    elif op in ("<<<", "<<", "<<-") and _depth < 4:
                        out.update(
                            _shell_executable_fragments(
                                target,
                                _depth=_depth + 1,
                                include_stdin_redir=include_stdin_redir,
                            )
                        )
            else:
                j = idx + 1
                if j < len(seg) and seg[j] == "--":
                    j += 1
                if j < len(seg):
                    out.add(seg[j])
        elif base in _SHELL_BIN_NAMES:
            saw_c, saw_s, j = _parse_shell_bin_invocation(seg, idx)
            if saw_c and j < len(seg) and _depth < 4:
                out.update(
                    _shell_executable_fragments(
                        seg[j],
                        _depth=_depth + 1,
                        include_stdin_redir=include_stdin_redir,
                    )
                )
                for cfd in _shell_body_consumed_fds(seg[j], _depth=_depth + 1):
                    if cfd in fd_map:
                        op, target = fd_map[cfd]
                        if include_stdin_redir and op in ("<", "<>"):
                            out.add(target)
                        elif op in ("<<<", "<<", "<<-") and _depth < 4:
                            out.update(
                                _shell_executable_fragments(
                                    target,
                                    _depth=_depth + 1,
                                    include_stdin_redir=include_stdin_redir,
                                )
                            )
            else:
                is_reader, in_fd = _shell_or_dot_input_fd(seg, idx)
                if is_reader and in_fd is not None:
                    if in_fd in fd_map:
                        op, target = fd_map[in_fd]
                        if include_stdin_redir and op in ("<", "<>"):
                            out.add(target)
                        elif op in ("<<<", "<<", "<<-") and _depth < 4:
                            out.update(
                                _shell_executable_fragments(
                                    target,
                                    _depth=_depth + 1,
                                    include_stdin_redir=include_stdin_redir,
                                )
                            )
                elif not saw_c and not saw_s and j < len(seg):
                    out.add(seg[j])
        elif base == "eval" and _depth < 4:
            ej = idx + 1
            if ej < len(seg) and seg[ej] == "--":
                ej += 1
            operands = seg[ej:]
            if operands:
                out.update(
                    _shell_executable_fragments(
                        " ".join(operands),
                        _depth=_depth + 1,
                        include_stdin_redir=include_stdin_redir,
                    )
                )
        elif base == "find":
            k = idx + 1
            while k < len(seg):
                if seg[k] in _SHELL_FIND_EXEC_FLAGS:
                    e_idx = _advance_shell_exec_index(seg, k + 1)
                    if e_idx < len(seg):
                        etok = seg[e_idx]
                        out.add(etok)
                        if os.path.basename(etok) in _SHELL_BIN_NAMES:
                            saw_c, _saw_s, j = _parse_shell_bin_invocation(seg, e_idx)
                            if saw_c and j < len(seg) and _depth < 4:
                                out.update(
                                    _shell_executable_fragments(
                                        seg[j],
                                        _depth=_depth + 1,
                                        include_stdin_redir=include_stdin_redir,
                                    )
                                )
                            elif not saw_c and j < len(seg):
                                out.add(seg[j])
                k += 1
    return out


def _shell_cwd_script_operands(text: str, *, _depth: int = 0) -> set[str]:
    """Collect script operands opened relative to cwd independently of ``PATH``."""
    out: set[str] = set()
    for seg, fd_map, _sep in _shell_simple_segments_full(text):
        idx = _advance_shell_exec_index(seg, 0)
        if idx >= len(seg):
            continue
        base = os.path.basename(seg[idx])
        if base in _SHELL_BIN_NAMES:
            saw_c, saw_s, j = _parse_shell_bin_invocation(seg, idx)
            if saw_c and j < len(seg) and _depth < 4:
                out.update(_shell_cwd_script_operands(seg[j], _depth=_depth + 1))
                for cfd in _shell_body_consumed_fds(seg[j], _depth=_depth + 1):
                    if cfd in fd_map:
                        op, target = fd_map[cfd]
                        if op in ("<", "<>"):
                            out.add(target)
                        elif op in ("<<<", "<<", "<<-") and _depth < 4:
                            out.update(
                                _shell_cwd_script_operands(target, _depth=_depth + 1)
                            )
            else:
                is_reader, in_fd = _shell_or_dot_input_fd(seg, idx)
                if is_reader and in_fd is not None:
                    if in_fd in fd_map:
                        op, target = fd_map[in_fd]
                        if op in ("<", "<>"):
                            out.add(target)
                        elif op in ("<<<", "<<", "<<-") and _depth < 4:
                            out.update(
                                _shell_cwd_script_operands(target, _depth=_depth + 1)
                            )
                elif not saw_c and not saw_s and j < len(seg):
                    out.add(seg[j])
        elif base in (".", "source"):
            is_reader, in_fd = _shell_or_dot_input_fd(seg, idx)
            if is_reader and in_fd is not None:
                if in_fd in fd_map:
                    op, target = fd_map[in_fd]
                    if op in ("<", "<>"):
                        out.add(target)
                    elif op in ("<<<", "<<", "<<-") and _depth < 4:
                        out.update(
                            _shell_cwd_script_operands(target, _depth=_depth + 1)
                        )
            else:
                j = idx + 1
                if j < len(seg) and seg[j] == "--":
                    j += 1
                if j < len(seg):
                    out.add(seg[j])
        elif base == "eval" and _depth < 4:
            operands = seg[idx + 1:]
            if operands:
                out.update(
                    _shell_cwd_script_operands(" ".join(operands), _depth=_depth + 1)
                )
    return out


def _find_branch_excludes_spec(
    branch: list[str],
    spec_name: str,
    *,
    fs_case_insensitive: bool,
    candidate_paths: tuple[str, ...] = (),
) -> bool:
    """True only when an un-negated top-level predicate in ``branch`` excludes ``spec_name``."""
    depth = 0
    negated = False
    i = 0
    n = len(branch)
    while i < n:
        tok = branch[i]
        if tok == "(":
            depth += 1
            negated = False
            i += 1
            continue
        if tok == ")":
            depth -= 1
            if depth < 0:
                return False
            negated = False
            i += 1
            continue
        if depth == 0 and tok in ("!", "-not"):
            negated = not negated
            i += 1
            continue
        if depth == 0 and tok in ("-a", "-and"):
            negated = False
            i += 1
            continue
        if tok in _SHELL_FIND_NAME_FLAGS and i + 1 < n:
            pat = branch[i + 1]
            if depth == 0 and not negated:
                if tok == "-name":
                    if not _pattern_can_match_leaf(
                        pat,
                        spec_name,
                        fs_case_insensitive=False,
                        allow_pure_dynamic=False,
                    ):
                        return True
                elif tok == "-iname":
                    if not _pattern_can_match_leaf(
                        pat,
                        spec_name,
                        fs_case_insensitive=True,
                        allow_pure_dynamic=False,
                    ):
                        return True
                elif tok in ("-path", "-ipath"):
                    ci = tok == "-ipath"
                    if candidate_paths:
                        if not any(
                            _pattern_can_match_leaf(
                                pat,
                                cp,
                                fs_case_insensitive=ci,
                                allow_pure_dynamic=True,
                            )
                            for cp in candidate_paths
                        ):
                            return True
                    elif (
                        not pat.endswith(("*", "?"))
                        and not _pattern_can_match_leaf(
                            pat.rsplit("/", 1)[-1],
                            spec_name,
                            fs_case_insensitive=ci,
                            allow_pure_dynamic=False,
                        )
                    ):
                        return True
            negated = False
            i += 2
            continue
        negated = False
        i += 1
    return False


def _find_command_can_execute_script(
    text: str,
    spec_name: str,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    harness_root_inodes: set[tuple[int, int]],
    effective_homes: tuple[str, ...],
    source_dir: Path | None,
    *,
    our_lstat: os.stat_result | None = None,
    fs_case_insensitive: bool = False,
) -> bool:
    """Sound analyzer for ``find`` commands that can reach and execute ``spec_name``."""
    segments = _shell_simple_segments_ex(text)
    exec_bins = _SHELL_BIN_NAMES | {".", "source", "eval"}
    for s_idx, (seg, _in_redirs, sep_after) in enumerate(segments):
        idx = _advance_shell_exec_index(seg, 0)
        if idx >= len(seg) or os.path.basename(seg[idx]) != "find":
            continue
        roots: list[str] = []
        follow_symlinks = False
        follow_cmdline = False
        k = idx + 1
        while k < len(seg):
            tok = seg[k]
            if tok == "-L":
                follow_symlinks = True
                follow_cmdline = True
                k += 1
                continue
            if tok == "-H":
                follow_symlinks = False
                follow_cmdline = True
                k += 1
                continue
            if tok == "-P":
                follow_symlinks = False
                follow_cmdline = False
                k += 1
                continue
            if tok in ("-E", "-s", "-X", "-x"):
                k += 1
                continue
            if tok.startswith("-O") and (len(tok) == 2 or _is_ascii_digits(tok[2:])):
                k += 1 if len(tok) > 2 else 2
                continue
            if tok == "-D" and k + 1 < len(seg):
                k += 2
                continue
            if tok == "-f" and k + 1 < len(seg):
                roots.append(seg[k + 1])
                k += 2
                continue
            break
        while k < len(seg):
            tok = seg[k]
            if tok.startswith("-") or tok in ("!", "(", ","):
                break
            roots.append(tok)
            k += 1
        if not roots:
            roots = ["."]

        expr = seg[k:]
        has_explicit_action = False
        exec_action_prefixes: list[list[str]] = []
        output_action_prefixes: list[list[str]] = []
        all_branches: list[list[str]] = []
        cur_branch: list[str] = []
        top_prefix: list[str] = []
        p_depth = 0
        e_i = 0
        while e_i < len(expr):
            tok = expr[e_i]
            if tok == "(":
                if p_depth == 0:
                    top_prefix = list(cur_branch)
                p_depth += 1
                cur_branch.append(tok)
                e_i += 1
                continue
            if tok == ")":
                p_depth -= 1
                cur_branch.append(tok)
                e_i += 1
                continue
            if p_depth == 0 and tok in ("-o", "-or", ","):
                all_branches.append(list(cur_branch))
                cur_branch = []
                e_i += 1
                continue
            if tok in _SHELL_FIND_EXEC_FLAGS:
                has_explicit_action = True
                act_end = e_i + 1
                while act_end < len(expr) and expr[act_end] not in (";", "+"):
                    act_end += 1
                e_idx = _advance_shell_exec_index(expr, e_i + 1)
                can_exec = False
                if e_idx < act_end:
                    etok = expr[e_idx]
                    ebase = os.path.basename(etok)
                    if "{}" in etok or "$" in etok or "`" in etok:
                        can_exec = True
                    elif ebase in _SHELL_BIN_NAMES:
                        saw_c, saw_s, op_j = _parse_shell_bin_invocation(
                            expr[:act_end], e_idx,
                        )
                        if saw_c:
                            can_exec = op_j < act_end and (
                                "{}" in expr[op_j]
                                or (
                                    ("$" in expr[op_j] or "`" in expr[op_j])
                                    and any(
                                        "{}" in t or "$" in t or "`" in t
                                        for t in expr[op_j + 1:act_end]
                                    )
                                )
                            )
                        elif not saw_s and op_j < act_end:
                            can_exec = (
                                "{}" in expr[op_j]
                                or "$" in expr[op_j]
                                or "`" in expr[op_j]
                            )
                    elif ebase in exec_bins and any(
                        "{}" in t or "$" in t or "`" in t
                        for t in expr[e_idx + 1:act_end]
                    ):
                        can_exec = True
                elif any(
                    "{}" in t or "$" in t or "`" in t
                    for t in expr[e_i + 1:act_end]
                ):
                    can_exec = True
                if can_exec:
                    guard_prefix = list(cur_branch) if p_depth == 0 else list(top_prefix)
                    exec_action_prefixes.append(guard_prefix)
                e_i = act_end + 1
                continue
            if tok in _FIND_EXPLICIT_ACTIONS:
                has_explicit_action = True
                if tok in _FIND_OUTPUT_ACTIONS:
                    guard_prefix = list(cur_branch) if p_depth == 0 else list(top_prefix)
                    output_action_prefixes.append(guard_prefix)
                if tok in ("-printf", "-fprint", "-fprint0", "-fls") and e_i + 1 < len(expr):
                    e_i += 2
                    continue
                if tok == "-fprintf" and e_i + 2 < len(expr):
                    e_i += 3
                    continue
                e_i += 1
                continue
            if tok in _SHELL_FIND_NAME_FLAGS and e_i + 1 < len(expr):
                cur_branch.append(tok)
                cur_branch.append(expr[e_i + 1])
                e_i += 2
                continue
            cur_branch.append(tok)
            e_i += 1
        all_branches.append(list(cur_branch))

        piped_exec = False
        p_i = s_idx
        p_sep = sep_after
        while p_sep == "|" and p_i + 1 < len(segments):
            p_i += 1
            nseg, n_in_redirs, p_sep = segments[p_i]
            x_pos = _find_xargs_exec_pos(nseg)
            if x_pos >= 0:
                if not n_in_redirs and _xargs_segment_can_execute(
                    nseg, x_pos, exec_bins,
                ):
                    piped_exec = True
                    break
                continue
            n_idx = _advance_shell_exec_index(nseg, 0)
            if n_idx < len(nseg):
                nbase = os.path.basename(nseg[n_idx])
                if nbase in _SHELL_BIN_NAMES:
                    saw_c, saw_s, j = _parse_shell_bin_invocation(nseg, n_idx)
                    if not saw_c and (saw_s or j >= len(nseg)) and not n_in_redirs:
                        piped_exec = True
                        break
                elif nbase in ("read", "mapfile", "readarray") and not n_in_redirs:
                    piped_exec = True
                    break

        candidate_prefixes = list(exec_action_prefixes)
        if piped_exec:
            candidate_prefixes.extend(
                output_action_prefixes if has_explicit_action else all_branches
            )
        if not candidate_prefixes and p_depth == 0:
            continue

        parsed_depths: list[int] = []
        dynamic_maxdepth = False
        m_i = 0
        while m_i < len(expr):
            mtok = expr[m_i]
            if mtok in _SHELL_FIND_EXEC_FLAGS:
                m_i += 1
                while m_i < len(expr) and expr[m_i] not in (";", "+"):
                    m_i += 1
                m_i += 1
                continue
            if mtok in (
                *_SHELL_FIND_NAME_FLAGS,
                "-path", "-ipath", "-wholename", "-iwholename",
                "-regex", "-iregex",
                "-printf", "-fprint", "-fprint0", "-fls",
            ) and m_i + 1 < len(expr):
                m_i += 2
                continue
            if mtok == "-fprintf" and m_i + 2 < len(expr):
                m_i += 3
                continue
            if mtok == "-maxdepth" and m_i + 1 < len(expr):
                val = expr[m_i + 1]
                parsed_d = _safe_int(val) if _is_ascii_digits(val) else None
                if parsed_d is not None:
                    parsed_depths.append(parsed_d)
                else:
                    dynamic_maxdepth = True
                m_i += 2
                continue
            m_i += 1
        max_depth: int | None = (
            max(parsed_depths)
            if parsed_depths and not dynamic_maxdepth
            else None
        )

        root_can_reach = False
        resolved_roots: list[tuple[str, bool]] = []
        seen_root_dirs: set[tuple[str, bool]] = set()
        root_rel_prefix: dict[str, str] = {}
        for r in roots:
            if not r or "\x00" in r:
                continue
            follow_this_root = follow_cmdline or r.endswith("/")
            cpaths: list[str] = []
            if r.startswith("~") and not r.startswith("~/"):
                with contextlib.suppress(RuntimeError, OSError, UnicodeError, ValueError):
                    exp_u = os.path.expanduser(r)
                    if exp_u.startswith("/"):
                        cpaths.append(exp_u)
            else:
                matched_home_prefix = False
                for prefix in ("~/", "$HOME/", "${HOME}/"):
                    if r == prefix[:-1]:
                        cpaths.extend(h for h in effective_homes if h.startswith("/"))
                        matched_home_prefix = True
                        break
                    if r.startswith(prefix):
                        tail = r[len(prefix):]
                        cpaths.extend(
                            f"{h.rstrip('/')}/{tail}"
                            for h in effective_homes if h.startswith("/")
                        )
                        matched_home_prefix = True
                        break
                if not matched_home_prefix:
                    if r.startswith("/"):
                        cpaths.append(r)
                    elif source_dir is not None and "$" not in r:
                        cp_rel = str(source_dir / r)
                        cpaths.append(cp_rel)
                        root_rel_prefix[cp_rel] = r
            for cp in cpaths:
                rkey = (cp, follow_this_root)
                if "$" not in cp and "\x00" not in cp and rkey not in seen_root_dirs:
                    seen_root_dirs.add(rkey)
                    resolved_roots.append(rkey)
            if root_can_reach:
                continue
            if (
                r in (".", "__GROK_RUNTIME_SET__")
                or _is_unanchored_workspace_path(r)
                or "$" in r
                or not r.startswith(("/", "~", "__GROK_RUNTIME_SET__"))
            ):
                if max_depth is None or max_depth >= 1:
                    root_can_reach = True
                continue
            for cpath in cpaths:
                if "$" in cpath or "\x00" in cpath:
                    if max_depth is None or max_depth >= 1:
                        root_can_reach = True
                    break
                c_is_dir_symlink = False
                if not follow_this_root:
                    with contextlib.suppress(OSError, UnicodeEncodeError, ValueError):
                        c_lst = os.lstat(cpath)
                        c_is_dir_symlink = stat.S_ISLNK(c_lst.st_mode)
                if c_is_dir_symlink:
                    continue
                if _leaf_matches_spec(
                    cpath,
                    spec_name,
                    full_candidate_path=Path(cpath),
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                ) and _parent_matches_hooks_dir(
                    os.path.dirname(cpath),
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    root_can_reach = True
                    break
                if _parent_matches_hooks_dir(
                    cpath,
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    if max_depth is None or max_depth >= 1:
                        root_can_reach = True
                        break
                elif _dir_contains_hooks_dir(cpath, target_parents):
                    min_req_depth: int | None = None
                    c_bases = [os.path.normpath(cpath)]
                    if follow_this_root:
                        with contextlib.suppress(OSError, UnicodeEncodeError, ValueError):
                            c_bases.append(os.path.normpath(os.path.realpath(cpath)))
                    for tp in target_parents:
                        tp_bases = [os.path.normpath(tp)]
                        with contextlib.suppress(OSError, UnicodeEncodeError, ValueError):
                            tp_bases.append(os.path.normpath(os.path.realpath(tp)))
                        for cb in c_bases:
                            for tb in tp_bases:
                                with contextlib.suppress(ValueError):
                                    rel = os.path.relpath(tb, cb)
                                    if not rel.startswith(".."):
                                        req = 1 if rel == "." else len(Path(rel).parts) + 1
                                        if min_req_depth is None or req < min_req_depth:
                                            min_req_depth = req
                    if max_depth is None or min_req_depth is None or max_depth >= min_req_depth:
                        root_can_reach = True
                        break
                if harness_root_inodes and (max_depth is None or max_depth >= 2):
                    with contextlib.suppress(OSError, UnicodeEncodeError, ValueError):
                        c_st = os.stat(cpath) if follow_this_root else os.lstat(cpath)
                        if (
                            stat.S_ISDIR(c_st.st_mode)
                            and (c_st.st_dev, c_st.st_ino) in harness_root_inodes
                        ):
                            root_can_reach = True
                            break
        if our_lstat is not None and stat.S_ISREG(our_lstat.st_mode):
            max_entries = 65_536
            seen_entries = 0
            visited_dirs: set[tuple[int, int]] = set()
            dir_queue: list[tuple[str, int, str]] = []
            for d_str, follow_this_root in resolved_roots:
                if _is_symlink_to_owned_script(
                    Path(d_str),
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec_name,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    if p_depth != 0:
                        return True
                    d_cpaths = [d_str, _normalize_dot_segments(d_str)]
                    if d_str in root_rel_prefix:
                        d_cpaths.append(root_rel_prefix[d_str])
                    for prefix in candidate_prefixes:
                        if not _find_branch_excludes_spec(
                            prefix,
                            Path(d_str).name,
                            fs_case_insensitive=fs_case_insensitive,
                            candidate_paths=tuple(d_cpaths),
                        ):
                            return True
                if max_depth == 0:
                    continue
                try:
                    d_st = os.stat(d_str) if follow_this_root else os.lstat(d_str)
                except (OSError, UnicodeEncodeError, ValueError) as e:
                    if isinstance(e, OSError) and e.errno in (errno.ENOENT, errno.ENOTDIR):
                        continue
                    if root_can_reach:
                        return True
                    continue
                if not stat.S_ISDIR(d_st.st_mode):
                    continue
                d_key = (d_st.st_dev, d_st.st_ino)
                if d_key not in visited_dirs:
                    visited_dirs.add(d_key)
                    dir_queue.append((d_str, 1, d_str))
            dq_i = 0
            while dq_i < len(dir_queue):
                cur_dir, cur_depth, walk_root = dir_queue[dq_i]
                dq_i += 1
                try:
                    with os.scandir(cur_dir) as it:
                        for de in it:
                            seen_entries += 1
                            if seen_entries > max_entries:
                                return True
                            try:
                                is_sym = de.is_symlink()
                                same_ino = not is_sym and de.inode() == our_lstat.st_ino
                            except (OSError, UnicodeEncodeError, ValueError):
                                is_sym = False
                                same_ino = False
                            if (is_sym or same_ino) and _is_symlink_to_owned_script(
                                Path(de.path),
                                our_lstat,
                                target_parents,
                                target_parent_inode,
                                spec_name,
                                fs_case_insensitive=fs_case_insensitive,
                            ):
                                if p_depth != 0:
                                    return True
                                de_cpaths = [de.path, _normalize_dot_segments(de.path)]
                                if cur_dir.endswith("/"):
                                    de_cpaths.append(f"{cur_dir}{de.name}")
                                rel_r = root_rel_prefix.get(walk_root)
                                if rel_r is not None:
                                    with contextlib.suppress(ValueError):
                                        rel_tail = os.path.relpath(de.path, walk_root)
                                        if not rel_tail.startswith(".."):
                                            de_cpaths.append(
                                                f"{rel_r.rstrip('/')}/{rel_tail}",
                                            )
                                for prefix in candidate_prefixes:
                                    if not _find_branch_excludes_spec(
                                        prefix,
                                        de.name,
                                        fs_case_insensitive=fs_case_insensitive,
                                        candidate_paths=tuple(de_cpaths),
                                    ):
                                        return True
                            if max_depth is None or cur_depth < max_depth:
                                try:
                                    is_sub = de.is_dir(follow_symlinks=follow_symlinks)
                                except (OSError, UnicodeEncodeError, ValueError):
                                    continue
                                if is_sub:
                                    try:
                                        sub_st = os.stat(de.path)
                                        sub_key = (sub_st.st_dev, sub_st.st_ino)
                                    except (OSError, UnicodeEncodeError, ValueError):
                                        continue
                                    if sub_key not in visited_dirs:
                                        visited_dirs.add(sub_key)
                                        dir_queue.append((de.path, cur_depth + 1, walk_root))
                except (OSError, UnicodeEncodeError, ValueError) as e:
                    if isinstance(e, OSError) and e.errno in (errno.ENOENT, errno.ENOTDIR):
                        continue
                    if root_can_reach:
                        return True
                    continue
        if not root_can_reach:
            continue

        if p_depth != 0:
            return True
        spec_cpaths: tuple[str, ...] = ()
        if (
            target_parents
            and all(r.startswith(("/", "~")) and "$" not in r for r in roots)
        ):
            sc_list: list[str] = []
            for tp in target_parents:
                full = f"{tp.rstrip('/')}/{spec_name}"
                sc_list.append(full)
                norm = _normalize_dot_segments(full)
                if norm != full:
                    sc_list.append(norm)
            spec_cpaths = tuple(sc_list)
        for prefix in candidate_prefixes:
            if not _find_branch_excludes_spec(
                prefix,
                spec_name,
                fs_case_insensitive=fs_case_insensitive,
                candidate_paths=spec_cpaths,
            ):
                return True
    return False


_PRINTF_SPEC_RE = re.compile(r"%(?:%|([+-0 #]*\d*(?:\.\d+)?[a-zA-Z]))")


def _approx_sub_output(
    sub: str,
    *,
    _depth: int = 0,
    preserve_newlines: bool = False,
) -> str:
    """Best-effort approximation of a substitution's stdout for path reassembly."""
    if _depth < 4 and ("$(" in sub or "`" in sub):
        _, sub = _reconstruct_command_substitutions(sub, _depth=_depth + 1)
    if _has_ansic_quoting(sub):
        sub = _decode_ansi_c(sub)
    parts: list[str] = []
    for seg, _in_redirs, _sep in _shell_simple_segments_ex(sub):
        idx = _advance_shell_exec_index(seg, 0)
        if idx >= len(seg):
            continue
        base = os.path.basename(seg[idx])
        if (
            len(seg) == 1
            and base in ("cat", "tee", "head", "tail", "sort", "uniq")
            and parts
        ):
            continue
        if base == "printf":
            j = idx + 1
            while j < len(seg):
                opt = seg[j]
                if opt == "--":
                    j += 1
                    break
                if opt == "-v" and j + 1 < len(seg):
                    j += 2
                    continue
                break
            if j >= len(seg):
                continue
            fmt = seg[j]
            args = seg[j + 1:]
            if not args:
                parts.append(_eval_shell_escapes(fmt))
                continue
            fmt_decoded = _eval_shell_escapes(fmt)
            arg_i = 0
            rendered_chunks: list[str] = []

            def _sub_fmt(m: re.Match[str], _args: list[str] = args) -> str:
                nonlocal arg_i
                spec_tok = m.group(1)
                if spec_tok is None:
                    return "%"
                if arg_i < len(_args):
                    val = _args[arg_i]
                    arg_i += 1
                    if spec_tok.endswith("b"):
                        return _eval_shell_escapes(val)
                    if spec_tok[-1] in "di":
                        return val if _is_ascii_digits(val.lstrip("+-")) else "0"
                    return val
                return ""

            for _ in range(min(max(len(args), 1), 4096)):
                prev_i = arg_i
                chunk = _PRINTF_SPEC_RE.sub(_sub_fmt, fmt_decoded)
                rendered_chunks.append(chunk)
                if arg_i >= len(args) or arg_i == prev_i:
                    break
            parts.append("".join(rendered_chunks))
            continue
        if base == "echo":
            j = idx + 1
            interpret_esc = True
            no_newline = False
            while j < len(seg) and seg[j] in ("-n", "-e", "-E", "-ne", "-en"):
                if seg[j] in ("-n", "-ne", "-en"):
                    no_newline = True
                if seg[j] in ("-e", "-ne", "-en"):
                    interpret_esc = True
                elif seg[j] == "-E":
                    interpret_esc = False
                j += 1
            args = seg[j:]
            if args:
                rendered = args[0] if len(args) == 1 else " ".join(args)
                if interpret_esc:
                    rendered = _eval_shell_escapes(rendered)
                parts.append(rendered if no_newline else rendered + "\n")
            elif not no_newline:
                parts.append("\n")
            continue
        if base in ("cat", "head", "tail"):
            _hs_vals = [tgt for op, tgt in _in_redirs if op in ("<<<", "<<", "<<-")]
            if _hs_vals:
                lines = _hs_vals[-1].splitlines()
                if base == "cat":
                    chosen = lines
                else:
                    raw_n: str | None = None
                    hj = idx + 1
                    while hj < len(seg):
                        hopt = seg[hj]
                        if hopt == "--":
                            break
                        if hopt in ("-n", "--lines") and hj + 1 < len(seg):
                            raw_n = seg[hj + 1].strip()
                            hj += 2
                            continue
                        if hopt.startswith("--lines="):
                            raw_n = hopt.split("=", 1)[1].strip()
                            hj += 1
                            continue
                        if hopt.startswith("-n") and len(hopt) > 2:
                            raw_n = hopt[2:].strip()
                            hj += 1
                            continue
                        if hopt.startswith("-") and len(hopt) > 1 and hopt[1:].isascii() and hopt[1:].isdigit():
                            raw_n = hopt[1:].strip()
                            hj += 1
                            continue
                        hj += 1
                    if raw_n is None:
                        line_n = 10
                        chosen = lines[:line_n] if base == "head" else lines[-line_n:]
                    elif base == "tail" and raw_n.startswith("+"):
                        start_1 = _safe_int(raw_n[1:])
                        chosen = lines[max(0, start_1 - 1):] if start_1 is not None else lines
                    elif base == "head" and raw_n.startswith("-"):
                        drop_n = _safe_int(raw_n[1:])
                        chosen = lines if drop_n is None or drop_n <= 0 else lines[:-drop_n]
                    else:
                        parsed_n = _safe_int(raw_n.lstrip("+-"))
                        line_n = max(0, parsed_n) if parsed_n is not None else 10
                        chosen = lines[:line_n] if base == "head" else (lines[-line_n:] if line_n > 0 else [])
                parts.append("\n".join(chosen) + ("\n" if chosen else ""))
                continue
        parts.append(" ".join(seg) + "\n")
    joined = "".join(parts).rstrip("\n")
    return joined if preserve_newlines else joined.replace("\n", " ")


def _executing_pipeline_raw_producers_ex(text: str) -> list[tuple[str, bool, bool]]:
    """Return ``(raw_producer, consumer_is_xargs, is_direct_passthrough)`` tuples.

    Splits on top-level command separators (``;``, ``&&``, ``||``, ``&``, ``\\n``)
    first so an unrelated pipeline never contaminates another pipeline in the
    same command string.
    """
    cmd_lists: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_backtick = False
    paren_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(text[i:i + 2])
            i += 2
            continue
        if ch == "`":
            in_backtick = not in_backtick
            buf.append(ch)
            i += 1
            continue
        if not in_backtick:
            if ch == "'":
                in_single = True
                buf.append(ch)
                i += 1
                continue
            if ch == '"':
                in_double = True
                buf.append(ch)
                i += 1
                continue
            if ch == "(":
                paren_depth += 1
                buf.append(ch)
                i += 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
                i += 1
                continue
            if paren_depth == 0:
                if ch in (";", "\n"):
                    cmd_lists.append("".join(buf))
                    buf = []
                    i += 1
                    continue
                if ch == "&":
                    prev_c = text[i - 1] if i > 0 else ""
                    next_c = text[i + 1] if i + 1 < n else ""
                    if prev_c in "<>" or next_c == ">":
                        buf.append(ch)
                        i += 1
                        continue
                    cmd_lists.append("".join(buf))
                    buf = []
                    i += 2 if next_c == "&" else 1
                    continue
                if ch == "|" and i + 1 < n and text[i + 1] == "|":
                    cmd_lists.append("".join(buf))
                    buf = []
                    i += 2
                    continue
        buf.append(ch)
        i += 1
    cmd_lists.append("".join(buf))

    out: list[tuple[str, bool]] = []
    exec_bins = _SHELL_BIN_NAMES | {".", "source", "eval"}
    for item in cmd_lists:
        if "|" not in item:
            continue
        raw_stages: list[str] = []
        sbuf: list[str] = []
        in_s = False
        in_d = False
        in_bt = False
        pd = 0
        j = 0
        m = len(item)
        while j < m:
            ch = item[j]
            if in_s:
                sbuf.append(ch)
                if ch == "'":
                    in_s = False
                j += 1
                continue
            if in_d:
                sbuf.append(ch)
                if ch == "\\" and j + 1 < m:
                    sbuf.append(item[j + 1])
                    j += 2
                    continue
                if ch == '"':
                    in_d = False
                j += 1
                continue
            if ch == "\\" and j + 1 < m:
                sbuf.append(item[j:j + 2])
                j += 2
                continue
            if ch == "`":
                in_bt = not in_bt
                sbuf.append(ch)
                j += 1
                continue
            if not in_bt:
                if ch == "'":
                    in_s = True
                    sbuf.append(ch)
                    j += 1
                    continue
                if ch == '"':
                    in_d = True
                    sbuf.append(ch)
                    j += 1
                    continue
                if ch == "(":
                    pd += 1
                    sbuf.append(ch)
                    j += 1
                    continue
                if ch == ")" and pd > 0:
                    pd -= 1
                    sbuf.append(ch)
                    j += 1
                    continue
                if pd == 0 and ch == "|":
                    raw_stages.append("".join(sbuf))
                    sbuf = []
                    j += 1
                    continue
            sbuf.append(ch)
            j += 1
        raw_stages.append("".join(sbuf))
        if len(raw_stages) < 2:
            continue
        parsed_in: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
        parsed_out: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
        for raw_st in raw_stages:
            pst = _shell_simple_segments_full(raw_st)
            parsed_in.append(pst[0] if pst else ([], {}, ""))
            parsed_out.append(pst[-1] if pst else ([], {}, ""))
        for p_i in range(1, len(raw_stages)):
            seg, fd_map, _sep = parsed_in[p_i]
            is_exec_xargs, is_stdin_shell = _stage_pipe_consumer_kind(
                seg, fd_map, exec_bins=exec_bins,
            )
            if not (is_exec_xargs or is_stdin_shell):
                continue
            for k, _p_seg, _p_fd_map, _fwd, emits_own in _connected_pipe_producers_ex(
                parsed_out, p_i,
            ):
                if emits_own:
                    is_direct = all(
                        _stage_is_identity_passthrough(
                            parsed_out[m][0], parsed_out[m][1],
                        )
                        for m in range(k + 1, p_i)
                    )
                    out.append((raw_stages[k], is_exec_xargs, is_direct))
    return out


def _executing_pipeline_raw_producers(text: str) -> list[str]:
    """Return raw producer stage texts feeding stdin-reading shells or executing ``xargs``."""
    return [raw for raw, _is_x, _is_dir in _executing_pipeline_raw_producers_ex(text)]


def _reconstruct_command_substitutions(
    text: str,
    *,
    _depth: int = 0,
    _approx: bool = True,
) -> tuple[list[str], str]:
    """Extract live command/process substitutions and splice approximate output.

    Respects single quotes (copying them verbatim) and skips arithmetic
    expansion ``$((...))`` so unrelated strings never trigger false positives.
    """
    subs: list[str] = []
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if not in_double or text[i + 1] in '$`"\\\n':
                out.append(text[i:i + 2])
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if ch == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    break
                j += 1
            if j >= n:
                sub = text[i + 1:]
                subs.append(sub)
                if _approx:
                    if in_double:
                        out.append(_approx_sub_output(sub, _depth=_depth, preserve_newlines=True))
                    elif _is_preceded_by_assign_eq(out):
                        _ap = _approx_sub_output(sub, _depth=_depth, preserve_newlines=True)
                        out.append(shlex.quote(_ap) if any(c in _ap for c in " \t\n;&|'\"") else _ap)
                    else:
                        out.append(_approx_sub_output(sub, _depth=_depth))
                break
            sub = text[i + 1:j]
            subs.append(sub)
            if _approx:
                if in_double:
                    out.append(_approx_sub_output(sub, _depth=_depth, preserve_newlines=True))
                elif _is_preceded_by_assign_eq(out):
                    _ap = _approx_sub_output(sub, _depth=_depth, preserve_newlines=True)
                    out.append(shlex.quote(_ap) if any(c in _ap for c in " \t\n;&|'\"") else _ap)
                else:
                    out.append(_approx_sub_output(sub, _depth=_depth))
            i = j + 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            if i + 2 < n and text[i + 2] == "(":
                j = i + 3
                depth = 2
                while j < n and depth > 0:
                    if text[j] == "(":
                        depth += 1
                    elif text[j] == ")":
                        depth -= 1
                    j += 1
                out.append(text[i:j])
                i = j
                continue
            j = i + 2
            depth = 1
            sub_s = False
            sub_d = False
            while j < n and depth > 0:
                cj = text[j]
                if sub_s:
                    if cj == "'":
                        sub_s = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'" and not sub_d:
                    sub_s = True
                elif cj == '"':
                    sub_d = not sub_d
                elif not sub_d:
                    if cj == "(":
                        depth += 1
                    elif cj == ")":
                        depth -= 1
                j += 1
            sub = text[i + 2:max(i + 2, j - 1)]
            subs.append(sub)
            if _approx:
                if in_double:
                    out.append(_approx_sub_output(sub, _depth=_depth, preserve_newlines=True))
                elif _is_preceded_by_assign_eq(out):
                    _ap = _approx_sub_output(sub, _depth=_depth, preserve_newlines=True)
                    out.append(shlex.quote(_ap) if any(c in _ap for c in " \t\n;&|'\"") else _ap)
                else:
                    out.append(_approx_sub_output(sub, _depth=_depth))
            i = j
            continue
        if not in_double and ch in "<>" and i + 1 < n and text[i + 1] == "(":
            j = i + 2
            depth = 1
            sub_s = False
            sub_d = False
            while j < n and depth > 0:
                cj = text[j]
                if sub_s:
                    if cj == "'":
                        sub_s = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'" and not sub_d:
                    sub_s = True
                elif cj == '"':
                    sub_d = not sub_d
                elif not sub_d:
                    if cj == "(":
                        depth += 1
                    elif cj == ")":
                        depth -= 1
                j += 1
            sub = text[i + 2:max(i + 2, j - 1)]
            subs.append(sub)
            if _approx:
                if ch == "<":
                    _joined_out = "".join(out)
                    _rstripped = _joined_out.rstrip(" \t")
                    if _rstripped.endswith("<") and not _rstripped.endswith("<<"):
                        out = [_rstripped[:-1]]
                        _ap = _approx_sub_output(sub, _depth=_depth, preserve_newlines=True)
                        out.append("<<< " + shlex.quote(_ap))
                        i = j
                        continue
                out.append(_approx_sub_output(sub, _depth=_depth))
            i = j
            continue
        out.append(ch)
        i += 1
    return subs, "".join(out)


def _command_substitution_texts(text: str) -> list[str]:
    """Extract inner texts of live ``$(...)``, backtick, and process substitutions."""
    return _reconstruct_command_substitutions(text)[0]


_SIMPLE_SHELL_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b",
    "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}


def _read_shell_escape(text: str, i: int) -> tuple[str, int]:
    """Decode the backslash escape at ``text[i]``; return ``(decoded, next_i)``."""
    n = len(text)
    if i + 1 >= n:
        return "\\", i + 1
    esc = text[i + 1]
    if esc == "x":
        h = ""
        j = i + 2
        while j < n and len(h) < 2 and text[j] in "0123456789abcdefABCDEF":
            h += text[j]
            j += 1
        if h:
            return chr(int(h, 16)), j
    if esc in "uU":
        width = 4 if esc == "u" else 8
        h = ""
        j = i + 2
        while j < n and len(h) < width and text[j] in "0123456789abcdefABCDEF":
            h += text[j]
            j += 1
        if h:
            try:
                return chr(int(h, 16)), j
            except (ValueError, OverflowError):
                return "", j
    if esc in "01234567":
        o = ""
        j = i + 1
        if esc == "0":
            # POSIX `\0ddd`: up to three octal digits after the leading `0`.
            j = i + 2
            while j < n and len(o) < 3 and text[j] in "01234567":
                o += text[j]
                j += 1
            return (chr(int(o, 8)) if o else "\x00"), j
        while j < n and len(o) < 3 and text[j] in "01234567":
            o += text[j]
            j += 1
        return chr(int(o, 8)), j
    if esc == "c":
        return "", i + 2
    if esc in _SIMPLE_SHELL_ESCAPES:
        return _SIMPLE_SHELL_ESCAPES[esc], i + 2
    return esc, i + 2


def _eval_shell_escapes(text: str) -> str:
    """Decode C-style backslash escapes (printf %b / echo -e / ANSI-C subset)."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            decoded, i = _read_shell_escape(text, i)
            out.append(decoded)
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _decode_ansi_c(text: str) -> str:
    """Best-effort decode of unquoted shell ``$'...'`` ANSI-C quoted segments."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            decoded: list[str] = []
            while j < n and text[j] != "'":
                sch = text[j]
                if sch == "\\" and j + 1 < n:
                    esc = text[j + 1]
                    if esc == "x":
                        hex_digits = text[j + 2:j + 4]
                        if len(hex_digits) == 2 and all(c in "0123456789abcdefABCDEF" for c in hex_digits):
                            decoded.append(chr(int(hex_digits, 16)))
                            j += 4
                            continue
                    elif esc in "uU":
                        width = 4 if esc == "u" else 8
                        hex_digits = ""
                        k = j + 2
                        while (
                            k < n and len(hex_digits) < width
                            and text[k] in "0123456789abcdefABCDEF"
                        ):
                            hex_digits += text[k]
                            k += 1
                        if hex_digits:
                            try:
                                decoded.append(chr(int(hex_digits, 16)))
                            except (ValueError, OverflowError):
                                decoded.append("\\" + esc)
                            j = k
                            continue
                    elif esc in "01234567":
                        oct_digits = text[j + 1:j + 4]
                        end = 0
                        while end < len(oct_digits) and oct_digits[end] in "01234567":
                            end += 1
                        try:
                            decoded.append(chr(int(oct_digits[:end], 8)))
                        except (ValueError, OverflowError):
                            decoded.append("\\" + esc)
                        j += 1 + end
                        continue
                    simple = {
                        "n": "\n", "t": "\t", "r": "\r", "a": "\a",
                        "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
                        "v": "\v", "\\": "\\", "'": "'", '"': '"',
                        "?": "?",
                    }
                    decoded.append(simple.get(esc, esc))
                    j += 2
                    continue
                decoded.append(sch)
                j += 1
            if j >= n:
                out.append(text[i:])
                break
            # Preserve the word boundary: an ANSI-C quoted span is one word
            # even when its decoded value contains spaces or shell syntax.
            out.append(shlex.quote("".join(decoded)))
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _shell_trigger_variants(text: str, *, check_ansic: bool = True) -> list[str] | None:
    """Spellings of ``text`` with IFS/brace word-boundary tricks normalized.

    Returns ``None`` when a construct (ANSI-C quoting, unresolvable brace) cannot
    be evaluated — the caller must fail closed.
    """
    if check_ansic and _has_ansic_quoting(text):
        return None
    bases = [text]
    if _SHELL_IFS_REF_RE.search(text):
        bases.append(_SHELL_IFS_REF_RE.sub(" ", text))
    out: list[str] = []
    for base in bases:
        expanded = _expand_shell_braces(base, limit=16)
        if expanded is None:
            return None
        for item in expanded:
            if item not in out:
                out.append(item)
    return out


_SHELL_CD_EVAL_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_.-])(?:cd|pushd|eval)(?:\s|$|[)'\";&|])"
    r"|(?:^|[^A-Za-z0-9_.-])env\s+(?:.*\s)?(?:-C|--chdir(?:=|\s))"
)
_SHELL_SPECIAL_PARAM_RE = re.compile(r"\$(?:[0-9@*#?!$_-]|\{[0-9@*#?!$_-])")
#: Shell constructs that bind or transform a variable without ``NAME=`` —
#: ``for``/``select``/``read``/``printf -v``, ``${VAR:=...}``, ``${VAR@Q}``.
_SHELL_BINDING_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_.-])(?:for|select)\s+[A-Za-z_][A-Za-z0-9_]*\s+in\b"
    r"|(?:^|[^A-Za-z0-9_.-])(?:read|mapfile|readarray|getopts)\b"
    r"|(?:^|[^A-Za-z0-9_.-])printf\s+-v\b"
    r"|\$\{[A-Za-z_][A-Za-z0-9_]*(?::?=|@[A-Za-z])"
)
#: Wrappers that select and execute a file by name/pattern rather than by an
#: explicit path (`find -name … -exec {} \;`, `find … | xargs`).
_SHELL_EXEC_WRAPPER_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_.-])xargs\b"
)
#: Dynamic tilde forms (`~+`, `~-`, `~N`) resolve against the shell's cwd, not
#: `$HOME`; we do not model them, so any in-scope use fails closed.
_SHELL_TILDE_DYNAMIC_RE = re.compile(
    r"(?:^|[\s;|&('\"=:])~(?:[+-]|\d+(?:/|\b))"
)


def _strip_array_literal_rhs(text: str) -> str:
    """Replace balanced unquoted ``NAME[+]=([balanced])`` with ``NAME=``."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_s = False
    in_d = False
    while i < n:
        ch = text[i]
        if in_s:
            out.append(ch)
            if ch == "'":
                in_s = False
            i += 1
            continue
        if in_d:
            if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                out.append(text[i:i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_d = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch == "'":
            in_s = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_d = True
            out.append(ch)
            i += 1
            continue
        hm = _ARRAY_ASSIGN_HEAD_RE.match(text, i)
        if hm is not None and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            j = hm.end()
            depth = 1
            arr_s = False
            arr_d = False
            while j < n and depth > 0:
                cj = text[j]
                if arr_s:
                    if cj == "'":
                        arr_s = False
                    j += 1
                    continue
                if arr_d:
                    if cj == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                        j += 2
                        continue
                    if cj == '"':
                        arr_d = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'":
                    arr_s = True
                elif cj == '"':
                    arr_d = True
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                out.append(text[i:hm.end() - 1])
                i = j
                continue
        out.append(ch)
        i += 1
    return "".join(out)


_DYN_EXEC_SKIP_KWS = _SHELL_PREFIX_KEYWORDS | frozenset({
    "for", "select", "case", "in", "esac", "fi", "done", "then", "else", "elif", "do", "{", "}", "(", "coproc",
})
def _expand_live_static_printer_subs(text: str) -> str:
    """Expand live (non-single-quoted) static ``echo``/``printf``/``:`` substitutions."""
    if "$(" not in text and "`" not in text:
        return text
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)

    def _try_expand(inner: str) -> str | None:
        if any(c in inner for c in ";|&\n$`"):
            return None
        psegs = _shell_simple_segments_ex(inner)
        if len(psegs) != 1 or not psegs[0][0]:
            return None
        if os.path.basename(psegs[0][0][0]) not in ("echo", "printf", ":"):
            return None
        val = _approx_sub_output(inner)
        if in_double:
            return val.replace("\\", "\\\\").replace('"', '\\"')
        return val

    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if not in_double or text[i + 1] in '$`"\\\n':
                out.append(text[i:i + 2])
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if ch == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    break
                j += 1
            if j < n:
                repl = _try_expand(text[i + 1:j])
                if repl is not None:
                    out.append(repl)
                    i = j + 1
                    continue
            out.append(text[i:min(n, j + 1)])
            i = min(n, j + 1)
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            if i + 2 < n and text[i + 2] == "(":
                j = i + 3
                depth = 2
                while j < n and depth > 0:
                    if text[j] == "(":
                        depth += 1
                    elif text[j] == ")":
                        depth -= 1
                    j += 1
                out.append(text[i:j])
                i = j
                continue
            j = i + 2
            depth = 1
            sub_s = False
            sub_d = False
            while j < n and depth > 0:
                cj = text[j]
                if sub_s:
                    if cj == "'":
                        sub_s = False
                    j += 1
                    continue
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == "'" and not sub_d:
                    sub_s = True
                elif cj == '"':
                    sub_d = not sub_d
                elif not sub_d:
                    if cj == "(":
                        depth += 1
                    elif cj == ")":
                        depth -= 1
                j += 1
            if depth == 0:
                repl = _try_expand(text[i + 2:j - 1])
                if repl is not None:
                    out.append(repl)
                    i = j
                    continue
            out.append(text[i:j])
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _command_has_dynamic_execution(
    seed_cmds: Iterable[str],
    *,
    _depth: int = 0,
) -> bool:
    """True when any pre-substitution command executes a dynamic word or script.

    Part of the sound monotonic fail-closed taint invariant: if a handler
    command (or its nested ``-c`` / command-substitution bodies) both
    references a managed script/alias and executes a dynamic command word
    (``"$P"``, ``"${A[k]}"``, ``"$OPTARG"``, ``"$1"``, ``"$@"``, ``"$(...)"``,
    ``eval "$X"``, ``source "$X"``, ``sh "$X"``, or ``xargs "$X"``), classify as
    ``"ambiguous"`` rather than trying to prove non-reachability across shell
    state transitions.
    """
    if _depth > 8:
        return True
    queue: list[tuple[str, int]] = []
    seen: set[str] = set()
    for sc in seed_cmds:
        if sc and sc not in seen:
            seen.add(sc)
            queue.append((sc, 0))
    qi = 0
    while qi < len(queue):
        cur, depth = queue[qi]
        qi += 1
        if depth > 8 or len(seen) > 128:
            return True
        nested, overflow = _collect_nested_shell_commands(
            _expand_live_static_printer_subs(cur),
            max_depth=max(0, 8 - depth),
            max_payloads=max(0, 128 - len(seen)),
        )
        if overflow:
            return True
        subs = _reconstruct_command_substitutions(cur, _approx=False)[0]
        for nxt in (*nested, *subs):
            if not nxt or nxt in seen:
                continue
            if len(seen) >= 128:
                return True
            seen.add(nxt)
            queue.append((nxt, depth + 1))
        pipe_has_dynamic = False
        for seg, fd_map, _sep in _shell_simple_segments_full(_strip_array_literal_rhs(cur)):
            seg_has_dynamic = any("$" in tok or "`" in tok for tok in seg) or any(
                "$" in tgt or "`" in tgt for _op, tgt in fd_map.values()
            )
            prev_pipe_dynamic = pipe_has_dynamic
            pipe_has_dynamic = (pipe_has_dynamic or seg_has_dynamic) if _sep == "|" else False
            k = 0
            n = len(seg)
            skip_header = False
            while k < n:
                tok = seg[k]
                if tok in ("for", "select", "case"):
                    skip_header = True
                    break
                if tok == "function":
                    k += 2
                    continue
                if _is_env_assignment_word(tok):
                    _aname = tok.split("=", 1)[0]
                    if _aname in ("PATH", "IFS") and ("$" in tok or "`" in tok):
                        return True
                    k += 1
                    continue
                if tok in _DYN_EXEC_SKIP_KWS:
                    k += 1
                    continue
                if (
                    tok.endswith(")")
                    and len(tok) > 1
                    and "$" not in tok
                    and "`" not in tok
                ):
                    k += 1
                    continue
                break
            if skip_header or k >= n:
                continue
            x_pos = _find_xargs_exec_pos(seg)
            if x_pos >= 0:
                _saw_arg_file, _arg_files, xj, _repl_s = _parse_xargs_arg_files(seg, x_pos)
                _can_exec_xargs = _xargs_segment_can_execute(
                    seg, x_pos, _SHELL_BIN_NAMES | {".", "source", "eval"},
                    _depth=_depth + 1,
                )
                if _can_exec_xargs:
                    for _a_operand in _arg_files:
                        if any(m in _a_operand for m in ("$", "`", "<(", ">(")):
                            return True
                        _af_fd = _xargs_arg_file_fd(_a_operand)
                        if _af_fd is not None and (
                            (_fd_inherits_stdin(fd_map, _af_fd) and prev_pipe_dynamic)
                            or (
                                _af_fd in fd_map
                                and fd_map[_af_fd][0] in ("<<<", "<<", "<<-", "<", "<>")
                                and ("$" in fd_map[_af_fd][1] or "`" in fd_map[_af_fd][1])
                            )
                        ):
                            return True
                    if not _saw_arg_file and _fd_inherits_stdin(fd_map, 0) and prev_pipe_dynamic:
                        return True
                if xj < n and ("$" in seg[xj] or "`" in seg[xj]):
                    return True
            cmd_idx = _advance_shell_exec_index(seg, k)
            if cmd_idx >= n:
                continue
            cmd_word = seg[cmd_idx]
            base = os.path.basename(cmd_word)
            if "$" in cmd_word or "`" in cmd_word:
                return True
            if not _seg_is_safe_arg_exe(seg, cmd_idx) and any(
                "$" in tok or "`" in tok for tok in seg[cmd_idx + 1:]
            ):
                return True
            if base == "eval":
                ej = cmd_idx + 1
                if ej < n and seg[ej] == "--":
                    ej += 1
                if any("$" in tok or "`" in tok for tok in seg[ej:]):
                    return True
            elif base in (".", "source"):
                sj = cmd_idx + 1
                if sj < n and seg[sj] == "--":
                    sj += 1
                if sj < n and ("$" in seg[sj] or "`" in seg[sj]):
                    return True
                for in_fd in _shell_or_dot_consumed_fds(seg, cmd_idx, _depth=_depth + 1):
                    if (
                        (_fd_inherits_stdin(fd_map, in_fd) and prev_pipe_dynamic)
                        or (
                            in_fd in fd_map
                            and fd_map[in_fd][0] in ("<<<", "<<", "<<-", "<", "<>")
                            and ("$" in fd_map[in_fd][1] or "`" in fd_map[in_fd][1])
                        )
                    ):
                        return True
            elif base in _SHELL_BIN_NAMES:
                saw_c, saw_s, j = _parse_shell_bin_invocation(seg, cmd_idx)
                if not saw_c and not saw_s and j < n and ("$" in seg[j] or "`" in seg[j]):
                    return True
                for in_fd in _shell_or_dot_consumed_fds(seg, cmd_idx, _depth=_depth + 1):
                    if (
                        (_fd_inherits_stdin(fd_map, in_fd) and prev_pipe_dynamic)
                        or (
                            in_fd in fd_map
                            and fd_map[in_fd][0] in ("<<<", "<<", "<<-", "<", "<>")
                            and ("$" in fd_map[in_fd][1] or "`" in fd_map[in_fd][1])
                        )
                    ):
                        return True
            elif base == "find":
                for fj in range(cmd_idx + 1, n - 1):
                    if seg[fj] in ("-exec", "-execdir", "-ok", "-okdir") and (
                        "$" in seg[fj + 1] or "`" in seg[fj + 1]
                    ):
                        return True
            elif base == "trap":
                tj = cmd_idx + 1
                trap_list = False
                while tj < n:
                    topt = seg[tj]
                    if topt == "--":
                        tj += 1
                        break
                    if topt in ("-p", "-l"):
                        trap_list = True
                        tj += 1
                        continue
                    if topt.startswith("-") and topt != "-":
                        if "p" in topt[1:] or "l" in topt[1:]:
                            trap_list = True
                        tj += 1
                        continue
                    break
                if (
                    not trap_list
                    and tj < n
                    and seg[tj] != "-"
                    and ("$" in seg[tj] or "`" in seg[tj])
                ):
                    return True
    return False


_PARAM_DEFAULT_ALT_RE = re.compile(
    r"\$\{(?:[A-Za-z_][A-Za-z0-9_]*:?[-+=]|(?:[@*0-9]|#[A-Za-z0-9_@*]*):?[-+])([^}]+)\}",
)


def _command_mentions_owned_alias(
    texts: Iterable[str],
    handler_env: dict[str, str] | None,
    alias_matcher: Callable[[str], bool],
) -> bool:
    """True when any fragment or sub-token in ``texts`` / ``handler_env`` resolves to our script."""
    expanded_texts: list[tuple[str, int]] = []
    seen_texts: set[str] = set()
    for t in texts:
        if isinstance(t, str) and t and t not in seen_texts:
            if len(seen_texts) >= 128:
                break
            seen_texts.add(t)
            expanded_texts.append((t, 0))
    ti = 0
    while ti < len(expanded_texts) and len(seen_texts) < 128:
        cur, depth = expanded_texts[ti]
        ti += 1
        if depth >= 8:
            continue
        nested, _overflow = _collect_nested_shell_commands(
            cur,
            max_depth=max(0, 8 - depth),
            max_payloads=max(0, 128 - len(seen_texts)),
        )
        subs = _reconstruct_command_substitutions(cur, _approx=False)[0]
        for nxt in (*nested, *subs):
            if nxt and nxt not in seen_texts:
                if len(seen_texts) >= 128:
                    break
                seen_texts.add(nxt)
                expanded_texts.append((nxt, depth + 1))
    probes: list[str] = []
    for t, _d in expanded_texts:
        probes.extend(_shell_split_fragments(t))
    if isinstance(handler_env, dict):
        probes.extend(v for v in handler_env.values() if isinstance(v, str) and v)
    seen: set[str] = set()
    for frag in probes:
        if not frag or frag in seen:
            continue
        seen.add(frag)
        if alias_matcher(frag):
            return True
        if "${" in frag:
            for pm in _PARAM_DEFAULT_ALT_RE.finditer(frag):
                pval = pm.group(1).strip().strip("'\"")
                if pval and pval not in seen:
                    seen.add(pval)
                    if alias_matcher(pval):
                        return True
        if any(sep in frag for sep in ("\n", ":", ",", "=")):
            for sub in re.split(r"[\n:,=]+", frag):
                sub_s = sub.strip().strip("'\"")
                if sub_s and sub_s not in seen:
                    seen.add(sub_s)
                    if alias_matcher(sub_s):
                        return True
    return False


def _is_grok_shell_command(cmd: str) -> bool:
    """True when Grok Build's ``runner_command.rs:141-148`` routes ``cmd`` to ``sh -c``."""
    return any(ch in cmd for ch in _GROK_SHELL_METACHARS) or cmd.startswith("~")


def _has_dynamic_shell_script_ref(
    command: str,
    runtime_cmds: list[str],
    runtime_env: dict[str, str],
    spec: HookScriptSpec,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    *,
    load_cmd: str | None = None,
    handler_env: dict[str, str] | None = None,
    parent_forms: set[str] | None = None,
    effective_homes: tuple[str, ...] = (),
    source_dir: Path | None = None,
    our_lstat: os.stat_result | None = None,
    fs_case_insensitive: bool = False,
    relative_home_unresolved: bool = False,
) -> bool:
    """Sound monotonic fail-closed over-approximation for dynamic script invocations.

    Returns ``True`` (forcing ``"ambiguous"``) when:
    - The script stem, hooks dir, or a symlink/hard-link alias appears alongside
      dynamic execution (``"$P"``, ``"${A[k]}"``, ``"$OPTARG"``, ``"$1"``,
      ``"$@"``, ``"$(...)"``, ``eval "$X"``, ``source "$X"``, ``sh "$X"``, or
      ``xargs "$X"``) — fail-closed monotonic taint invariant so script removal
      never deletes an active target across shell state transitions; or
    - Any explicit glob/brace/substitution/``cd``/``find``/``PATH``/``env``
      reference can resolve to ``spec.name`` under our hooks dir.

    Non-executing data references to static commands (e.g. ``echo ~/mywrap``,
    ``echo ~/mywrap | grep foo``) continue returning ``False`` (``"foreign"``).
    """
    effective_load_cmd = command if load_cmd is None else load_cmd
    # ``~+``/``~-``/``~N`` resolve against the shell's cwd, not ``$HOME``; the
    # resolver does not model them, so any appearance fails closed.
    if any(
        _SHELL_TILDE_DYNAMIC_RE.search(c) for c in (command, effective_load_cmd, *runtime_cmds)
    ):
        return True
    stem = Path(spec.name).stem
    needle = stem.casefold() if fs_case_insensitive else stem
    expanded_cmds, _exp_nested, exp_overflow = _expand_cmds_with_nested(
        (command, effective_load_cmd, *runtime_cmds),
        base_env=runtime_env,
    )
    _raw_cdpath = (handler_env or {}).get("CDPATH") or runtime_env.get("CDPATH", "")
    _initial_cdpath: tuple[Path, ...] = tuple(
        Path(os.path.normpath(_cp_e))
        for _cp_e in _raw_cdpath.split(":")
        if _cp_e.startswith("/")
    ) if _raw_cdpath else ()
    _initial_cdpath_exp = bool(_initial_cdpath)
    if exp_overflow and (
        _command_has_dynamic_execution((command, effective_load_cmd, *runtime_cmds))
        or any(tok in ("cd", "pushd") for tok in _shell_split_fragments(command))
    ):
        return True
    runtime_expanded_cmds, rt_nested_set, rt_overflow = _expand_cmds_with_nested(
        runtime_cmds,
        base_env=runtime_env,
    )
    if rt_overflow and (
        _command_has_dynamic_execution(runtime_cmds)
        or any(
            tok in ("cd", "pushd")
            for rc in runtime_cmds
            for tok in _shell_split_fragments(rc)
        )
    ):
        return True

    def _alias_path_matches(raw_frag: str) -> bool:
        """True when ``raw_frag`` resolves to a symlink/hard-link of our script."""
        if our_lstat is None or not stat.S_ISREG(our_lstat.st_mode):
            return False
        if not raw_frag or "\x00" in raw_frag or len(raw_frag) > 4096:
            return False
        frag = raw_frag
        if "$" in frag:
            with contextlib.suppress(OSError, ValueError, RuntimeError, UnicodeError):
                frag = _expand_grok_shell_env(frag, runtime_env)
        if "$" in frag or "\x00" in frag:
            return False
        cands: list[str] = []
        if frag.startswith("/"):
            cands.append(frag)
        elif frag.startswith("~"):
            with contextlib.suppress(RuntimeError, OSError, UnicodeError, ValueError):
                exp = os.path.expanduser(frag)
                if exp.startswith("/"):
                    cands.append(exp)
            if frag == "~" or frag.startswith("~/"):
                for h in effective_homes:
                    if h.startswith("/"):
                        cands.append(h.rstrip("/") + frag[1:])
        elif source_dir is not None and frag:
            cands.append(str(source_dir / frag))
        for c in cands:
            try:
                if _is_symlink_to_owned_script(
                    Path(c),
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec.name,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
            except (OSError, ValueError, UnicodeEncodeError):
                continue
        return False

    if "PATH" in runtime_env:
        raw_path = runtime_env["PATH"]
    elif isinstance(handler_env, dict) and isinstance(handler_env.get("PATH"), str):
        raw_path = handler_env["PATH"]
    else:
        raw_path = os.environ.get("PATH", "")
    raw_path_entries = raw_path.split(os.pathsep) if raw_path else []
    resolved_path_entries: list[str] = []
    unresolved_rel_path = False
    for _pe in raw_path_entries:
        if _pe.startswith("/"):
            resolved_path_entries.append(_pe)
        else:
            unresolved_rel_path = True
            if _pe and source_dir is not None:
                resolved_path_entries.append(str(source_dir / _pe))
    load_is_shell = _is_grok_shell_command(effective_load_cmd)
    if not load_is_shell and not any(_is_grok_shell_command(rc) for rc in runtime_cmds):
        return False
    home_norm_set = {
        os.path.normpath(h) for h in effective_homes if h
    } | {"/"}
    harness_root_inodes: set[tuple[int, int]] = set()
    has_find = any("find" in c for c in expanded_cmds)
    has_non_find_wrapper = any(
        os.path.basename(seg[_advance_shell_exec_index(seg, 0)]) != "find"
        and _find_xargs_exec_pos(seg) >= 0
        for c in expanded_cmds
        for seg in _shell_simple_segments(c)
        if _advance_shell_exec_index(seg, 0) < len(seg)
    )
    if has_find or has_non_find_wrapper:
        for tp in target_parents:
            tp_parent = Path(tp).parent
            if (
                tp_parent == tp_parent.parent
                or os.path.normpath(str(tp_parent)) in home_norm_set
            ):
                continue
            with contextlib.suppress(OSError, UnicodeEncodeError, ValueError):
                hp_st = os.stat(tp_parent)
                if stat.S_ISDIR(hp_st.st_mode):
                    harness_root_inodes.add((hp_st.st_dev, hp_st.st_ino))
    rt_path_cache: dict[str, tuple[tuple[str, ...], bool]] = {}

    def _cand_path_info(cand_str: str) -> tuple[tuple[str, ...], bool]:
        cached = rt_path_cache.get(cand_str)
        if cached is not None:
            return cached
        local_paths, local_unres = _extract_local_path_entries(
            cand_str, effective_homes, source_dir, runtime_env,
        )
        combined_paths = tuple(dict.fromkeys([*resolved_path_entries, *local_paths]))
        info = (combined_paths, unresolved_rel_path or local_unres)
        rt_path_cache[cand_str] = info
        return info

    for rt_cand in runtime_expanded_cmds:
        rt_is_shell = (
            load_is_shell
            or rt_cand in rt_nested_set
            or any(ch in rt_cand for ch in _GROK_SHELL_METACHARS)
            or rt_cand.startswith("~")
        )
        cand_paths, cand_unres_rel = (
            _cand_path_info(rt_cand)
            if rt_is_shell
            else (tuple(resolved_path_entries), unresolved_rel_path)
        )
        rt_exec_frags = _shell_executable_fragments(rt_cand) if rt_is_shell else set()
        rt_cwd_ops = _shell_cwd_script_operands(rt_cand) if rt_is_shell else set()
        if rt_is_shell:
            for nfrag in rt_exec_frags | rt_cwd_ops:
                if _fragment_matches_companion_script(
                    nfrag,
                    spec,
                    HARNESS_LAYOUTS["cursor"],
                    target_parents,
                    target_parent_inode,
                    source_dir=source_dir,
                    effective_homes=effective_homes,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
        if rt_is_shell and _has_cwd_shifted_script_or_symlink_exec(
            rt_cand,
            spec,
            target_parents,
            target_parent_inode,
            effective_homes,
            our_lstat,
            fs_case_insensitive=fs_case_insensitive,
            initial_cdpath=_initial_cdpath,
            initial_cdpath_exported=_initial_cdpath_exp,
            harness_root_inodes=harness_root_inodes,
        ):
            return True
        seen_frags: set[str] = set()
        for frag in (*_shell_split_fragments(rt_cand), *rt_exec_frags, *rt_cwd_ops):
            if frag in seen_frags:
                continue
            seen_frags.add(frag)
            if (
                rt_is_shell
                and (frag in rt_exec_frags or frag in rt_cwd_ops)
                and (_segment_has_glob(frag) or "{" in frag or "}" in frag)
                and _glob_target_matches_owned_symlink(
                    frag,
                    (source_dir,) if source_dir is not None else (),
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec.name,
                    effective_homes=effective_homes,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ):
                return True
            if _shell_path_pattern_can_match_script(
                frag,
                spec.name,
                target_parents,
                target_parent_inode,
                effective_homes=effective_homes,
                source_dir=source_dir,
                path_entries=cand_paths,
                is_shell_exec=rt_is_shell,
                unresolved_rel_path=cand_unres_rel,
                in_exec_pos=(frag in rt_exec_frags),
                is_cwd_operand=(frag in rt_cwd_ops),
                fs_case_insensitive=fs_case_insensitive,
            ):
                return True
    haystacks = [*expanded_cmds]
    for cand in expanded_cmds:
        haystacks.extend(_shell_split_fragments(cand))
    if isinstance(handler_env, dict):
        haystacks.extend(v for v in handler_env.values() if isinstance(v, str))
    hay = "\n".join(haystacks)
    if fs_case_insensitive:
        hay = hay.casefold()
    effective_parent_forms = target_parents if parent_forms is None else parent_forms
    parents_norm = [
        _normalize_dot_segments(p).casefold() if fs_case_insensitive
        else _normalize_dot_segments(p)
        for p in effective_parent_forms if p
    ]

    def _token_mentions_hooks_dir(tok: str) -> bool:
        tok_cmp = tok.casefold() if fs_case_insensitive else tok
        tok_norm = _normalize_dot_segments(tok_cmp)
        for p in parents_norm:
            start = 0
            while True:
                idx = tok_norm.find(p, start)
                if idx == -1:
                    break
                end = idx + len(p)
                after = tok_norm[end:]
                for stop_i, ch in enumerate(after):
                    if ch in " \t\r\n;|&()<>":
                        after = after[:stop_i]
                        break
                if not after:
                    return True
                if after.startswith("/"):
                    leaf_after = after[1:]
                    if not leaf_after or "/" in leaf_after:
                        return True
                    if _pattern_can_match_leaf(
                        leaf_after,
                        spec.name,
                        fs_case_insensitive=fs_case_insensitive,
                        allow_pure_dynamic=True,
                    ):
                        return True
                    start = end
                    continue
                return True
        return False

    mentions_hooks_dir = any(_token_mentions_hooks_dir(tok) for tok in haystacks)
    def _frag_mentions_script_leaf(frag: str, *, in_exec_pos: bool) -> bool:
        if not _fragment_leaf_can_match_spec(
            frag,
            spec.name,
            fs_case_insensitive=fs_case_insensitive,
        ):
            return False
        leaf = frag.rsplit("/", 1)[-1]
        return in_exec_pos or not _is_generic_wildcard_leaf(leaf)

    # A dynamic leaf (``./hooks/tortoise-session-en?.sh``) never spells the
    # full stem or hooks dir, so keep it in scope for the cd/eval checks below
    # while ignoring generic non-executable wildcards (``*.sh``, ``*``).
    mentions_script_leaf = any(
        _frag_mentions_script_leaf(frag, in_exec_pos=(frag in cand_exec_frags))
        for cand in expanded_cmds
        for cand_exec_frags in (_shell_executable_fragments(cand),)
        for frag in (*_shell_split_fragments(cand), *cand_exec_frags)
    )
    trigger_texts = [
        text
        for cand in expanded_cmds
        for text in (cand, *_shell_split_fragments(cand))
    ]
    ansic_cands = list(expanded_cmds)
    ansic_cand_set = set(ansic_cands)
    # ANSI-C quoting can encode the whole script path; decode only actual
    # top-level / nested `sh -c` commands instead of dequoted data strings.
    def _ansic_has_script_evidence(decoded: str) -> bool:
        decoded_cmp = decoded.casefold() if fs_case_insensitive else decoded
        decoded_exec_frags = _shell_executable_fragments(decoded)
        return (
            needle in decoded_cmp
            or _token_mentions_hooks_dir(decoded)
            or any(
                _frag_mentions_script_leaf(f, in_exec_pos=(f in decoded_exec_frags))
                for f in (*_shell_split_fragments(decoded), *decoded_exec_frags)
            )
        )

    for text in ansic_cands:
        if not _has_ansic_quoting(text):
            continue
        _decoded_top = _decode_ansi_c(text)
        if _ansic_has_script_evidence(_decoded_top):
            return True
        if our_lstat is not None and stat.S_ISREG(our_lstat.st_mode):
            for _dw in (
                _shell_executable_fragments(_decoded_top)
                | _shell_cwd_script_operands(_decoded_top)
            ):
                if _alias_path_matches(_dw):
                    return True
    def _shell_code_executes_script(code: str, _depth: int = 0) -> bool:
        if _depth > 3 or not code:
            return False
        variants: list[str] = [code]
        decoded = _decode_ansi_c_all(code)
        if decoded != code:
            variants.append(decoded)
        esc_decoded = _eval_shell_escapes(code)
        if esc_decoded != code and esc_decoded not in variants:
            variants.append(esc_decoded)
        for v in list(variants):
            for exp_v in _expand_local_shell_assignments_variants(v, base_env=runtime_env):
                if exp_v not in variants and len(variants) < 32:
                    variants.append(exp_v)
        for c in variants:
            if (
                our_lstat is not None
                and stat.S_ISREG(our_lstat.st_mode)
                and _has_cwd_shifted_script_or_symlink_exec(
                    c,
                    spec,
                    target_parents,
                    target_parent_inode,
                    effective_homes,
                    our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    initial_cdpath=_initial_cdpath,
                    initial_cdpath_exported=_initial_cdpath_exp,
                    harness_root_inodes=harness_root_inodes,
                )
            ):
                return True
            frags = set(_shell_executable_fragments(c)) | set(_shell_cwd_script_operands(c))
            for _w_op in _iter_unmodelled_wrapper_operands(c):
                frags.add(_w_op)
                _w_parts = _shell_split_fragments(_w_op)
                if not (_w_parts and os.path.basename(_w_parts[0]) in _SAFE_ARG_EXES):
                    frags.update(_w_parts)
            for _f in frags:
                if not _f:
                    continue
                if _alias_path_matches(_f) or _fragment_matches_companion_script(
                    _f,
                    spec,
                    HARNESS_LAYOUTS["cursor"],
                    target_parents,
                    target_parent_inode,
                    source_dir=source_dir,
                    effective_homes=effective_homes,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    check_symlink=True,
                ):
                    return True
                if _shell_path_pattern_can_match_script(
                    _f,
                    spec.name,
                    target_parents,
                    target_parent_inode,
                    effective_homes=effective_homes,
                    source_dir=source_dir,
                    path_entries=tuple(resolved_path_entries),
                    is_shell_exec=True,
                    unresolved_rel_path=unresolved_rel_path,
                    in_exec_pos=True,
                    fs_case_insensitive=fs_case_insensitive,
                ):
                    return True
            if _command_has_dynamic_execution((c,)) and (
                _ansic_has_script_evidence(c)
                or _command_mentions_owned_alias((c,), handler_env, _alias_path_matches)
            ):
                return True
            for _sub_raw, _sub_xargs, _sub_direct in _executing_pipeline_raw_producers_ex(c):
                _sub_approx = _approx_sub_output(_sub_raw, preserve_newlines=True)
                if _sub_xargs:
                    if _ansic_has_script_evidence(_sub_approx) or any(
                        _alias_path_matches(_sw)
                        for _sw in (
                            *_shell_split_fragments(_sub_raw),
                            *_shell_split_fragments(_sub_approx),
                        )
                    ):
                        return True
                elif _sub_direct and _is_pure_static_printer(_sub_raw):
                    if _shell_code_executes_script(_sub_approx, _depth=_depth + 1):
                        return True
                elif _ansic_has_script_evidence(_sub_approx):
                    return True
                else:
                    _dec_sub_approx = _decode_ansi_c_all(_sub_approx)
                    if _dec_sub_approx != _sub_approx and _ansic_has_script_evidence(_dec_sub_approx):
                        return True
        return False

    # Only decode quoted ANSI-C spans from producers actually piped or
    # here-stringed into a stdin-reading shell invocation.
    for text in ansic_cands:
        for stdin_src in _stdin_shell_ansi_c_texts(text):
            if _is_pure_static_printer(stdin_src):
                continue
            if _shell_code_executes_script(stdin_src):
                return True
            for _sw in _shell_split_fragments(stdin_src):
                if _alias_path_matches(_sw):
                    return True
            for _sw in _shell_split_fragments(
                _approx_sub_output(stdin_src, preserve_newlines=True),
            ):
                if _alias_path_matches(_sw):
                    return True
            # Producer args can be reassembled into the script path
            # (`printf '%s%s' dir/tortoise- session-end.sh | sh`).
            _words = _shell_split_fragments(stdin_src)
            for _joined in (
                "".join(_words), "/".join(_words), " ".join(_words),
            ):
                if _shell_code_executes_script(_joined):
                    return True
            decoded_all = _decode_ansi_c_all(stdin_src)
            if decoded_all != stdin_src and _ansic_has_script_evidence(decoded_all):
                return True
    # Piped producers actually feeding a stdin-reading shell or executing
    # `xargs` stage are evaluated per independent pipeline so unrelated
    # pipelines never contaminate each other.
    for text in expanded_cmds:
        for _raw_prod, _consumer_is_xargs, _is_direct in _executing_pipeline_raw_producers_ex(text):
            _approx = _approx_sub_output(_raw_prod, preserve_newlines=True)
            if not _consumer_is_xargs and _is_direct and _is_pure_static_printer(_raw_prod):
                if _shell_code_executes_script(_approx):
                    return True
                continue
            if _ansic_has_script_evidence(_approx):
                return True
            _dec_approx = _decode_ansi_c_all(_approx)
            if _dec_approx != _approx and _ansic_has_script_evidence(_dec_approx):
                return True
            if (
                our_lstat is not None
                and stat.S_ISREG(our_lstat.st_mode)
                and _has_cwd_shifted_script_or_symlink_exec(
                    _approx,
                    spec,
                    target_parents,
                    target_parent_inode,
                    effective_homes,
                    our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    initial_cdpath=_initial_cdpath,
                    initial_cdpath_exported=_initial_cdpath_exp,
                    harness_root_inodes=harness_root_inodes,
                )
            ):
                return True
            for _aw in (
                *_shell_split_fragments(_raw_prod),
                *_shell_split_fragments(_approx),
            ):
                if _alias_path_matches(_aw):
                    return True
    _pipe_exec_bins = _SHELL_BIN_NAMES | {".", "source", "eval"}
    for text in expanded_cmds:
        _hd_pipelines: list[list[tuple[list[str], dict[int, tuple[str, str]], str]]] = []
        _hd_cur: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
        for _hd_item in _shell_simple_segments_full(text):
            _hd_cur.append(_hd_item)
            if _hd_item[2] != "|":
                _hd_pipelines.append(_hd_cur)
                _hd_cur = []
        if _hd_cur:
            _hd_pipelines.append(_hd_cur)
        for _hd_pipe in _hd_pipelines:
            for _hd_i in range(1, len(_hd_pipe)):
                _hd_seg, _hd_fd_map, _hd_sep = _hd_pipe[_hd_i]
                _is_exec_xargs, _is_stdin_shell = _stage_pipe_consumer_kind(
                    _hd_seg, _hd_fd_map, exec_bins=_pipe_exec_bins,
                )
                if not (_is_exec_xargs or _is_stdin_shell):
                    continue
                for _pk, _prev_seg, _prev_fd_map, _fwd_redirs, _emits_own in _connected_pipe_producers_ex(_hd_pipe, _hd_i):
                    for _p_op, _p_tgt in _fwd_redirs:
                        if _is_exec_xargs or _p_op in ("<", "<>"):
                            if _ansic_has_script_evidence(_p_tgt):
                                return True
                            for _pw in (
                                *_shell_split_fragments(_p_tgt),
                                *(ln.strip() for ln in _p_tgt.splitlines() if ln.strip()),
                            ):
                                if _alias_path_matches(_pw) or _fragment_matches_companion_script(
                                    _pw,
                                    spec,
                                    HARNESS_LAYOUTS["cursor"],
                                    target_parents,
                                    target_parent_inode,
                                    source_dir=source_dir,
                                    effective_homes=effective_homes,
                                    our_lstat=our_lstat,
                                    fs_case_insensitive=fs_case_insensitive,
                                    check_symlink=True,
                                ):
                                    return True
                        else:
                            if (
                                _p_op in ("<<", "<<-")
                                and our_lstat is not None
                                and stat.S_ISREG(our_lstat.st_mode)
                                and _has_cwd_shifted_script_or_symlink_exec(
                                    _p_tgt,
                                    spec,
                                    target_parents,
                                    target_parent_inode,
                                    effective_homes,
                                    our_lstat,
                                    fs_case_insensitive=fs_case_insensitive,
                                    initial_cdpath=_initial_cdpath,
                                    initial_cdpath_exported=_initial_cdpath_exp,
                                    harness_root_inodes=harness_root_inodes,
                                )
                            ):
                                return True
                            for _ef in (
                                *_shell_executable_fragments(_p_tgt),
                                *_iter_unmodelled_wrapper_operands(_p_tgt),
                            ):
                                if _alias_path_matches(_ef) or _fragment_matches_companion_script(
                                    _ef,
                                    spec,
                                    HARNESS_LAYOUTS["cursor"],
                                    target_parents,
                                    target_parent_inode,
                                    source_dir=source_dir,
                                    effective_homes=effective_homes,
                                    our_lstat=our_lstat,
                                    fs_case_insensitive=fs_case_insensitive,
                                    check_symlink=True,
                                ):
                                    return True
    # Command/process substitution can reassemble the script path across
    # quoted words, adjacent substitutions, or literal suffixes. Reconstruct
    # live substitutions (skipping single quotes and `$((...))` arithmetic)
    # rather than matching short substrings against unrelated commands.
    for text in expanded_cmds:
        subs, reconstructed = _reconstruct_command_substitutions(text)
        if not subs:
            continue
        if _ansic_has_script_evidence(reconstructed):
            return True
        for rec_cand in _expand_local_shell_assignments_variants(
            reconstructed, base_env=runtime_env,
        ):
            if rec_cand != reconstructed and _ansic_has_script_evidence(rec_cand):
                return True
            rec_exec_frags = _shell_executable_fragments(rec_cand)
            rec_cwd_ops = _shell_cwd_script_operands(rec_cand)
            for rfrag in rec_exec_frags | rec_cwd_ops:
                if _fragment_matches_companion_script(
                    rfrag,
                    spec,
                    HARNESS_LAYOUTS["cursor"],
                    target_parents,
                    target_parent_inode,
                    source_dir=source_dir,
                    effective_homes=effective_homes,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    check_symlink=True,
                ):
                    return True
            if our_lstat is None or stat.S_ISREG(our_lstat.st_mode):
                rec_paths, _rec_unres = _cand_path_info(rec_cand)
                for rfrag in _shell_executable_fragments(
                    rec_cand, include_stdin_redir=False,
                ):
                    if (
                        not rfrag
                        or "/" in rfrag
                        or "\x00" in rfrag
                        or rfrag.startswith(("$", "~"))
                    ):
                        continue
                    for p in rec_paths:
                        if _is_symlink_to_owned_script(
                            Path(p) / rfrag,
                            our_lstat,
                            target_parents,
                            target_parent_inode,
                            spec.name,
                            fs_case_insensitive=fs_case_insensitive,
                        ):
                            return True
        for sub_text in subs:
            _sub_words = _shell_split_fragments(sub_text)
            for _joined in (
                sub_text,
                _approx_sub_output(sub_text),
                "".join(_sub_words),
                "/".join(_sub_words),
                " ".join(_sub_words),
            ):
                if _joined and _ansic_has_script_evidence(_joined):
                    return True
    # External symlink aliases invoked in executable position via PATH
    # (e.g. ``PATH="$HOME:/usr/bin" exec wrapper.sh`` where
    # ``wrapper.sh -> ~/.cursor/hooks/tortoise-session-end.sh``).
    if our_lstat is None or stat.S_ISREG(our_lstat.st_mode):
        for cand_cmd in runtime_expanded_cmds:
            cand_is_shell = (
                load_is_shell
                or cand_cmd in rt_nested_set
                or any(ch in cand_cmd for ch in _GROK_SHELL_METACHARS)
                or cand_cmd.startswith("~")
            )
            if not cand_is_shell:
                continue
            cand_paths, _cand_unres_rel = _cand_path_info(cand_cmd)
            path_exec_frags = _shell_executable_fragments(
                cand_cmd, include_stdin_redir=False,
            )
            for frag in path_exec_frags:
                if (
                    not frag
                    or "/" in frag
                    or "\x00" in frag
                    or frag.startswith(("$", "~"))
                ):
                    continue
                for p in cand_paths:
                    if _is_symlink_to_owned_script(
                        Path(p) / frag,
                        our_lstat,
                        target_parents,
                        target_parent_inode,
                        spec.name,
                        fs_case_insensitive=fs_case_insensitive,
                    ):
                        return True
    if has_find and any(
        _find_command_can_execute_script(
            c,
            spec.name,
            target_parents,
            target_parent_inode,
            harness_root_inodes,
            effective_homes,
            source_dir,
            our_lstat=our_lstat,
            fs_case_insensitive=fs_case_insensitive,
        )
        for c in expanded_cmds
    ):
        return True
    if not mentions_hooks_dir and not mentions_script_leaf and needle not in hay:
        has_cd_eval = any(_SHELL_CD_EVAL_RE.search(t) for t in trigger_texts)
        if not mentions_hooks_dir and (has_cd_eval or has_non_find_wrapper):
            found_alias = False
            for cand in expanded_cmds:
                if found_alias:
                    break
                for frag in _shell_split_fragments(cand):
                    if not frag or "\x00" in frag or any(ch in frag for ch in "*?[]"):
                        continue
                    cpaths: list[str] = []
                    if frag.startswith("~") and not frag.startswith("~/"):
                        with contextlib.suppress(
                            RuntimeError, OSError, UnicodeError, ValueError,
                        ):
                            exp_u = os.path.expanduser(frag)
                            if exp_u.startswith("/"):
                                cpaths.append(exp_u)
                    else:
                        matched_home_prefix = False
                        for prefix in ("~/", "$HOME/", "${HOME}/"):
                            if frag == prefix[:-1]:
                                cpaths.extend(
                                    h for h in effective_homes if h.startswith("/")
                                )
                                matched_home_prefix = True
                                break
                            if frag.startswith(prefix):
                                tail = frag[len(prefix):]
                                cpaths.extend(
                                    f"{h.rstrip('/')}/{tail}"
                                    for h in effective_homes if h.startswith("/")
                                )
                                matched_home_prefix = True
                                break
                        if not matched_home_prefix:
                            if "$" in frag:
                                continue
                            if frag.startswith("/"):
                                cpaths.append(frag)
                            elif source_dir is not None:
                                cpaths.append(str(source_dir / frag))
                    for cpath in cpaths:
                        if "$" in cpath or "\x00" in cpath:
                            continue
                        if _parent_matches_hooks_dir(
                            cpath,
                            target_parents,
                            target_parent_inode,
                            fs_case_insensitive=fs_case_insensitive,
                        ):
                            mentions_hooks_dir = True
                            found_alias = True
                            break
                        if has_non_find_wrapper and harness_root_inodes:
                            with contextlib.suppress(
                                OSError, UnicodeEncodeError, ValueError,
                            ):
                                c_st = os.stat(cpath)
                                if (
                                    stat.S_ISDIR(c_st.st_mode)
                                    and (c_st.st_dev, c_st.st_ino) in harness_root_inodes
                                ):
                                    mentions_hooks_dir = True
                                    found_alias = True
                                    break
                    if found_alias:
                        break
    if our_lstat is not None and stat.S_ISREG(our_lstat.st_mode):
        for cand in expanded_cmds:
            for _ef in _shell_executable_fragments(cand):
                if _alias_path_matches(_ef):
                    return True
    for cand in expanded_cmds:
        for _w_op in _iter_unmodelled_wrapper_operands(cand):
            if _has_cwd_shifted_script_or_symlink_exec(
                _w_op,
                spec,
                target_parents,
                target_parent_inode,
                effective_homes,
                our_lstat,
                fs_case_insensitive=fs_case_insensitive,
                initial_cdpath=_initial_cdpath,
                initial_cdpath_exported=_initial_cdpath_exp,
                harness_root_inodes=harness_root_inodes,
            ):
                return True
            _w_subs = [_w_op]
            _w_parts = _shell_split_fragments(_w_op)
            if not (
                _w_parts and os.path.basename(_w_parts[0]) in _SAFE_ARG_EXES
            ):
                _w_subs.extend(_w_parts)
            for _w_sub in _w_subs:
                if not _w_sub:
                    continue
                if _alias_path_matches(_w_sub) or _fragment_matches_companion_script(
                    _w_sub,
                    spec,
                    HARNESS_LAYOUTS["cursor"],
                    target_parents,
                    target_parent_inode,
                    source_dir=source_dir,
                    effective_homes=effective_homes,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    check_symlink=True,
                ):
                    return True
    def _feed_matches_our_script(_frag: str) -> bool:
        for _fw in _shell_split_fragments(_frag):
            if _alias_path_matches(_fw):
                return True
            if _fragment_matches_companion_script(
                _fw,
                spec,
                HARNESS_LAYOUTS["cursor"],
                target_parents,
                target_parent_inode,
                source_dir=source_dir,
                effective_homes=effective_homes,
                our_lstat=our_lstat,
                fs_case_insensitive=fs_case_insensitive,
            ):
                return True
        return False

    def _embedded_feed_hits(
        text: str,
        persist_map: dict[int, str],
    ) -> bool:
        for _eseg, _efd, _esep in _shell_simple_segments_full(text):
            for _ew in _eseg:
                if _feed_matches_our_script(_ew):
                    return True
                _efd_num = _parse_fd_path(_ew)
                if _efd_num is None and "=" in _ew:
                    _efd_num = _parse_fd_path(_ew.split("=", 1)[1])
                if _efd_num is not None:
                    _eres = _resolve_fd_feed_target(_efd_num, _efd, persist_map)
                    if _eres and _feed_matches_our_script(_eres):
                        return True
                for _ebody in _extract_process_sub_bodies(_ew):
                    if _embedded_feed_hits(_ebody, persist_map):
                        return True
            _ers0 = _resolve_fd_feed_target(0, _efd, persist_map)
            if _ers0 and _feed_matches_our_script(_ers0):
                return True
            for _eop, _etgt in _efd.values():
                if _eop in ("<", "<>") and _feed_matches_our_script(_etgt):
                    return True
        return False

    def _sub_reads_file_or_execs_alias(sub_body: str) -> bool:
        for sseg, sredirs, _ssep in _shell_simple_segments_ex(sub_body):
            sidx = _advance_shell_exec_index(sseg, 0)
            if sidx < len(sseg) and os.path.basename(sseg[sidx]) in ("echo", "printf", ":"):
                for _ef in _shell_executable_fragments(_approx_sub_output(sub_body)):
                    if _alias_path_matches(_ef):
                        return True
            else:
                for _w in sseg[sidx:]:
                    if _feed_matches_our_script(_w):
                        return True
                for _op_s, _tgt_s in sredirs:
                    if _op_s in ("<", "<>") and _feed_matches_our_script(_tgt_s):
                        return True
        return False

    # Feed analysis (stdin/heredoc/xargs inputs) runs even when the script name
    # appears literally in the command: a heredoc body or `xargs -a` file can
    # carry the exact installed path, which `_alias_path_matches` alone
    # (symlink/hardlink aliases only) would miss.
    def _append_pipe_feeds_af(
        pipe_stages_af: list[tuple[list[str], dict[int, tuple[str, str]], str]],
        seg_af: list[str],
        fd_map_af: dict[int, tuple[str, str]],
        sep_af: str,
        direct_feeds: list[str],
        persist_af: dict[int, str],
        *,
        pipe_origin_persist: dict[int, str] | None = None,
        for_shell: bool = False,
    ) -> None:
        _origin_p = persist_af if pipe_origin_persist is None else pipe_origin_persist
        for _pk, _p_seg_af, _p_fd_af, _fwd_af, _emits_af in _connected_pipe_producers_ex(
            [*pipe_stages_af, (seg_af, fd_map_af, sep_af)],
            len(pipe_stages_af),
        ):
            _stage_p = _origin_p if _pk == 0 else persist_af
            _p_idx = _advance_shell_exec_index(_p_seg_af, 0)
            _p_base = os.path.basename(_p_seg_af[_p_idx]) if _p_idx < len(_p_seg_af) else ""
            _is_direct_af = all(
                _stage_is_identity_passthrough(
                    pipe_stages_af[m][0], pipe_stages_af[m][1],
                )
                for m in range(_pk + 1, len(pipe_stages_af))
            )
            _skip_static_printer = (
                for_shell
                and _is_direct_af
                and _p_base in ("echo", "printf", ":")
                and _is_pure_static_printer(shlex.join(_p_seg_af))
            )
            if _emits_af and not _skip_static_printer:
                direct_feeds.extend(_p_seg_af)
            for _f_op, _f_tgt in _fwd_af:
                if for_shell and _f_op in ("<<<", "<<", "<<-"):
                    continue
                direct_feeds.append(_f_tgt)
                if _f_op in ("<", "<>"):
                    _dev_res = _resolve_dev_fd_operand(_f_tgt, _stage_p)
                    if _dev_res != _f_tgt:
                        direct_feeds.append(_dev_res)
            if _p_base not in _NON_STDIN_PIPE_PRODUCERS:
                _r_fds = _parse_cat_operands(_p_seg_af, _p_idx)[0] if _p_base == "cat" else [0]
                for _rfd in _r_fds:
                    _p_res = _resolve_fd_feed_target(_rfd, _p_fd_af, _stage_p)
                    if _p_res:
                        direct_feeds.append(_p_res)
            if _p_base not in ("true", "false", ":", "sleep") and not _skip_static_printer:
                for _ptok_af in _p_seg_af:
                    _pfd_af = _parse_fd_path(_ptok_af)
                    if _pfd_af is None and "=" in _ptok_af:
                        _pfd_af = _parse_fd_path(_ptok_af.split("=", 1)[1])
                    if _pfd_af is not None:
                        _pres_af = _resolve_fd_feed_target(
                            _pfd_af, _p_fd_af, _stage_p,
                        )
                        if _pres_af:
                            direct_feeds.append(_pres_af)

    _xargs_exec_bins = _SHELL_BIN_NAMES | {".", "source", "eval"}
    for cand in expanded_cmds:
        _direct_feeds: list[str] = []
        _sub_feeds: list[str] = []
        _pipe_stages_af: list[tuple[list[str], dict[int, tuple[str, str]], str]] = []
        _persist_fd_af: dict[int, str] = {}
        _persist_fd_stack: list[dict[int, str]] = []
        _cond_depth = 0
        _cond_brace_depth = 0
        _brace_cond_stack: list[bool] = []
        _saw_func_hdr = False
        _prev_sep_af = ""
        _pipe_origin_persist_af: dict[int, str] = {}
        for _seg_af, _fd_map_af, _sep_af in _shell_simple_segments_full(
            cand, keep_group_markers=True,
        ):
            if not _seg_af and not _fd_map_af and _sep_af == "(":
                _persist_fd_stack.append(dict(_persist_fd_af))
                if _prev_sep_af != "|":
                    _prev_sep_af = ""
                    _pipe_stages_af = []
                continue
            if not _seg_af and not _fd_map_af and _sep_af == ")":
                if _persist_fd_stack:
                    _persist_fd_af = _persist_fd_stack.pop()
                _prev_sep_af = ""
                _pipe_stages_af = []
                continue
            _prev_sep_before = _prev_sep_af
            _came_from_pipe_af = _prev_sep_before == "|"
            if not _came_from_pipe_af:
                _pipe_origin_persist_af = dict(_persist_fd_af)
                _pipe_stages_af = []
            _prev_sep_af = _sep_af
            _stage_persist_af = (
                {k: v for k, v in _persist_fd_af.items() if k != 0}
                if _came_from_pipe_af
                else _persist_fd_af
            )
            if _seg_af:
                _lead_kw = _seg_af[0]
                if _lead_kw in ("if", "case", "while", "until", "for", "select"):
                    _cond_depth += 1
                elif _lead_kw in ("fi", "esac", "done"):
                    _cond_depth = max(0, _cond_depth - 1)
                if _lead_kw == "function" or (
                    len(_seg_af) == 1 and _seg_af[0].isidentifier() and _sep_af == ""
                ):
                    _saw_func_hdr = True
                if _lead_kw == "{":
                    _brace_is_cond = _prev_sep_before in ("&&", "||") or _saw_func_hdr
                    _brace_cond_stack.append(_brace_is_cond)
                    if _brace_is_cond:
                        _cond_brace_depth += 1
                    _saw_func_hdr = False
                elif _lead_kw == "}" and _brace_cond_stack:
                    if _brace_cond_stack.pop():
                        _cond_brace_depth = max(0, _cond_brace_depth - 1)
                elif _lead_kw != "{" and _sep_af not in ("", "("):
                    _saw_func_hdr = False
            _is_cond_exec = (
                _prev_sep_before in ("&&", "||")
                or _cond_depth > 0
                or _cond_brace_depth > 0
            )
            _xargs_pos_af = _find_xargs_exec_pos(_seg_af)
            if (
                _xargs_pos_af >= 0
                and _xargs_segment_can_execute(
                    _seg_af, _xargs_pos_af, _xargs_exec_bins,
                )
            ):
                _saw_arg_file_af, _arg_files_af, _xj_af, _xr_af = _parse_xargs_arg_files(
                    _seg_af, _xargs_pos_af,
                )
                for _axarg in _arg_files_af:
                    if not _axarg:
                        continue
                    _af_fd = _xargs_arg_file_fd(_axarg)
                    if _af_fd is not None:
                        _ax_fd_pair = _fd_map_af.get(_af_fd)
                        _ax_resolved: str | None = None
                        if (
                            _ax_fd_pair
                            and _ax_fd_pair[0] in ("<", "<>", "<<<", "<<", "<<-")
                            and not (
                                _ax_fd_pair[0] in ("<", "<>")
                                and _parse_fd_path(_ax_fd_pair[1]) is not None
                            )
                        ):
                            _direct_feeds.append(_ax_fd_pair[1])
                            if _ax_fd_pair[0] in ("<", "<>"):
                                _ax_dev_res = _resolve_dev_fd_operand(
                                    _ax_fd_pair[1], _stage_persist_af,
                                )
                                if _ax_dev_res != _ax_fd_pair[1]:
                                    _direct_feeds.append(_ax_dev_res)
                            _ax_resolved = ""
                        else:
                            _ax_resolved = _resolve_fd_feed_target(
                                _af_fd, _fd_map_af, _stage_persist_af,
                            )
                        if _ax_resolved:
                            _direct_feeds.append(_ax_resolved)
                        elif (
                            _ax_resolved is None
                            and _fd_inherits_stdin(_fd_map_af, _af_fd)
                            and _pipe_stages_af
                        ):
                            _append_pipe_feeds_af(
                                _pipe_stages_af, _seg_af, _fd_map_af, _sep_af,
                                _direct_feeds, _stage_persist_af,
                                pipe_origin_persist=_pipe_origin_persist_af,
                            )
                    else:
                        _direct_feeds.append(_axarg)
                        if _axarg.startswith(("<(", ">(")) and _axarg.endswith(")"):
                            _direct_feeds.append(_axarg[2:-1])
                if not _saw_arg_file_af:
                    _ax_stdin_pair = _fd_map_af.get(0)
                    _ax_stdin_resolved: str | None = None
                    if (
                        _ax_stdin_pair
                        and _ax_stdin_pair[0] in ("<", "<>", "<<<", "<<", "<<-")
                        and not (
                            _ax_stdin_pair[0] in ("<", "<>")
                            and _parse_fd_path(_ax_stdin_pair[1]) is not None
                        )
                    ):
                        _direct_feeds.append(_ax_stdin_pair[1])
                        if _ax_stdin_pair[0] in ("<", "<>"):
                            _ax_dev0 = _resolve_dev_fd_operand(
                                _ax_stdin_pair[1], _stage_persist_af,
                            )
                            if _ax_dev0 != _ax_stdin_pair[1]:
                                _direct_feeds.append(_ax_dev0)
                        _ax_stdin_resolved = ""
                    else:
                        _ax_stdin_resolved = _resolve_fd_feed_target(
                            0, _fd_map_af, _stage_persist_af,
                        )
                    if _ax_stdin_resolved:
                        _direct_feeds.append(_ax_stdin_resolved)
                    elif (
                        _ax_stdin_resolved is None
                        and _fd_inherits_stdin(_fd_map_af, 0)
                        and _pipe_stages_af
                    ):
                        _append_pipe_feeds_af(
                            _pipe_stages_af, _seg_af, _fd_map_af, _sep_af,
                            _direct_feeds, _stage_persist_af,
                            pipe_origin_persist=_pipe_origin_persist_af,
                        )
            if (
                _seg_af
                and any(os.path.basename(_tk) == "exec" for _tk in _seg_af)
                and _advance_shell_exec_index(_seg_af, 0) >= len(_seg_af)
                and _sep_af not in ("|", "&")
                and not _came_from_pipe_af
            ):
                def _set_persist_fd(
                    _fk: int,
                    _fv: str,
                    _pmap: dict[int, str] = _persist_fd_af,
                    _cond: bool = _is_cond_exec,
                ) -> None:
                    if _cond and _fk in _pmap:
                        _merged = list(dict.fromkeys([
                            *_pmap[_fk].splitlines(),
                            *_fv.splitlines(),
                        ]))
                        _pmap[_fk] = "\n".join(_merged)
                    else:
                        _pmap[_fk] = _fv

                def _del_persist_fd(
                    _fk: int,
                    _pmap: dict[int, str] = _persist_fd_af,
                    _cond: bool = _is_cond_exec,
                ) -> None:
                    if not _cond:
                        _pmap.pop(_fk, None)

                for _fd_k, (_op_k, _tgt_k) in _fd_map_af.items():
                    if _op_k in ("<", "<>", "<<<", "<<", "<<-"):
                        _set_persist_fd(
                            _fd_k,
                            _resolve_dev_fd_operand(_tgt_k, _persist_fd_af),
                        )
                    elif _op_k in ("<&", ">&"):
                        if _tgt_k == "-":
                            _del_persist_fd(_fd_k)
                        elif _is_ascii_digits(_tgt_k):
                            _src_fd = _safe_int(_tgt_k)
                            _src_cands: list[str] = []
                            if _src_fd is not None and _src_fd in _persist_fd_af:
                                _pr = _resolve_dev_fd_operand(
                                    _persist_fd_af[_src_fd], _persist_fd_af,
                                )
                                if _pr:
                                    _src_cands.append(_pr)
                            if _src_fd is not None and _src_fd in _fd_map_af:
                                _s_op, _s_tgt = _fd_map_af[_src_fd]
                                if _s_op in ("<", "<>", "<<<", "<<", "<<-"):
                                    _sr = _resolve_dev_fd_operand(
                                        _s_tgt, _persist_fd_af,
                                    )
                                    if _sr and _sr not in _src_cands:
                                        _src_cands.append(_sr)
                                elif _s_op in ("<&", ">&") and _is_ascii_digits(_s_tgt):
                                    _sr = _resolve_fd_feed_target(
                                        _src_fd, _fd_map_af, _persist_fd_af,
                                    )
                                    if _sr and _sr not in _src_cands:
                                        _src_cands.append(_sr)
                            if _src_cands:
                                _set_persist_fd(_fd_k, "\n".join(_src_cands))
                            else:
                                _del_persist_fd(_fd_k)
                        elif _persist_fd_af:
                            _set_persist_fd(
                                _fd_k,
                                "\n".join(dict.fromkeys(_persist_fd_af.values())),
                            )
                    else:
                        _del_persist_fd(_fd_k)
            _idx_af = _advance_shell_exec_index(_seg_af, 0)
            if _idx_af >= len(_seg_af):
                if _sep_af == "|":
                    _pipe_stages_af.append((_seg_af, _fd_map_af, _sep_af))
                else:
                    _pipe_stages_af = []
                continue
            _base_af = os.path.basename(_seg_af[_idx_af])
            for _tok_af in _seg_af:
                if "<(" in _tok_af or ">(" in _tok_af:
                    for _ps_body_af in _extract_process_sub_bodies(_tok_af):
                        if _embedded_feed_hits(_ps_body_af, _stage_persist_af):
                            return True
            if _base_af in _SHELL_BIN_NAMES:
                for _tok_af in _seg_af:
                    if _tok_af.startswith(("BASH_ENV=", "ENV=")):
                        _direct_feeds.append(_tok_af.split("=", 1)[1])
                _saw_c_af, _saw_s_af, _j_af = _parse_shell_bin_invocation(
                    _seg_af, _idx_af,
                )
                if _saw_c_af and _j_af < len(_seg_af):
                    for _c_seg, _c_redirs, _c_sep in _shell_simple_segments_ex(
                        _seg_af[_j_af],
                    ):
                        _c_idx = _advance_shell_exec_index(_c_seg, 0)
                        if _c_idx < len(_c_seg) and any(
                            _m in _c_seg[_c_idx]
                            for _m in ("$(", "`", "<(", ">(")
                        ):
                            _sub_feeds.extend(
                                _reconstruct_command_substitutions(
                                    _c_seg[_c_idx], _approx=False,
                                )[0],
                            )
                    for _in_fd_af in _shell_body_consumed_fds(_seg_af[_j_af]):
                        if _in_fd_af == -1:
                            _direct_feeds.extend(_stage_persist_af.values())
                            continue
                        _in_pair_af = _fd_map_af.get(_in_fd_af)
                        if _in_pair_af and _in_pair_af[0] in ("<<<", "<<", "<<-"):
                            continue
                        _c_res_af = _resolve_fd_feed_target(
                            _in_fd_af, _fd_map_af, _stage_persist_af,
                        )
                        if _c_res_af:
                            _direct_feeds.append(_c_res_af)
                        elif _fd_inherits_stdin(_fd_map_af, _in_fd_af) and _pipe_stages_af:
                            _append_pipe_feeds_af(
                                _pipe_stages_af, _seg_af, _fd_map_af, _sep_af,
                                _direct_feeds, _stage_persist_af,
                                pipe_origin_persist=_pipe_origin_persist_af,
                                for_shell=True,
                            )
                else:
                    _is_rdr_af, _in_fd_af = _shell_or_dot_input_fd(_seg_af, _idx_af)
                    _resolved_feed_af: str | None = None
                    if _is_rdr_af and _in_fd_af is not None:
                        _in_pair_af = _fd_map_af.get(_in_fd_af)
                        if _in_pair_af and _in_pair_af[0] in ("<<<", "<<", "<<-"):
                            _resolved_feed_af = ""
                        else:
                            _resolved_feed_af = _resolve_fd_feed_target(
                                _in_fd_af, _fd_map_af, _stage_persist_af,
                            )
                            if _resolved_feed_af:
                                _direct_feeds.append(_resolved_feed_af)
                    if _resolved_feed_af is not None:
                        pass
                    elif (
                        _is_rdr_af
                        and _in_fd_af is not None
                        and _fd_inherits_stdin(_fd_map_af, _in_fd_af)
                        and _pipe_stages_af
                    ):
                        _append_pipe_feeds_af(
                            _pipe_stages_af, _seg_af, _fd_map_af, _sep_af,
                            _direct_feeds, _stage_persist_af,
                            pipe_origin_persist=_pipe_origin_persist_af,
                            for_shell=True,
                        )
                    elif (
                        not _saw_c_af
                        and not _saw_s_af
                        and _j_af < len(_seg_af)
                        and _seg_af[_j_af].lstrip().startswith(
                            ("$(", "`", "<(", ">("),
                        )
                    ):
                        _sub_feeds.extend(
                            _reconstruct_command_substitutions(
                                _seg_af[_j_af], _approx=False,
                            )[0],
                        )
                    elif (
                        not _saw_c_af
                        and 0 in _stage_persist_af
                        and (_saw_s_af or _j_af >= len(_seg_af))
                    ):
                        _direct_feeds.append(_stage_persist_af[0])
            elif _base_af == "eval":
                _ev_j_af = _idx_af + 1
                if _ev_j_af < len(_seg_af) and _seg_af[_ev_j_af] == "--":
                    _ev_j_af += 1
                if _ev_j_af < len(_seg_af):
                    _ev_text = " ".join(_seg_af[_ev_j_af:])
                    for _in_fd_af in _shell_body_consumed_fds(_ev_text):
                        if _in_fd_af == -1:
                            _direct_feeds.extend(_stage_persist_af.values())
                            continue
                        _in_pair_af = _fd_map_af.get(_in_fd_af)
                        if _in_pair_af and _in_pair_af[0] in ("<<<", "<<", "<<-"):
                            continue
                        _ev_res_af = _resolve_fd_feed_target(
                            _in_fd_af, _fd_map_af, _stage_persist_af,
                        )
                        if _ev_res_af:
                            _direct_feeds.append(_ev_res_af)
                        elif _fd_inherits_stdin(_fd_map_af, _in_fd_af) and _pipe_stages_af:
                            _append_pipe_feeds_af(
                                _pipe_stages_af, _seg_af, _fd_map_af, _sep_af,
                                _direct_feeds, _stage_persist_af,
                                pipe_origin_persist=_pipe_origin_persist_af,
                                for_shell=True,
                            )
                    for _c_seg, _c_redirs, _c_sep in _shell_simple_segments_ex(_ev_text):
                        _c_idx = _advance_shell_exec_index(_c_seg, 0)
                        if _c_idx < len(_c_seg) and any(
                            _m in _c_seg[_c_idx]
                            for _m in ("$(", "`", "<(", ">(")
                        ):
                            _sub_feeds.extend(
                                _reconstruct_command_substitutions(
                                    _c_seg[_c_idx], _approx=False,
                                )[0],
                            )
            elif _base_af in (".", "source"):
                _is_rdr_af, _in_fd_af = _shell_or_dot_input_fd(_seg_af, _idx_af)
                _dot_resolved_af: str | None = None
                if _is_rdr_af and _in_fd_af is not None:
                    _dot_pair_af = _fd_map_af.get(_in_fd_af)
                    if _dot_pair_af and _dot_pair_af[0] in ("<<<", "<<", "<<-"):
                        _dot_resolved_af = ""
                    else:
                        _dot_resolved_af = _resolve_fd_feed_target(
                            _in_fd_af, _fd_map_af, _stage_persist_af,
                        )
                if _dot_resolved_af:
                    _direct_feeds.append(_dot_resolved_af)
                elif (
                    _dot_resolved_af is None
                    and _is_rdr_af
                    and _in_fd_af is not None
                    and _fd_inherits_stdin(_fd_map_af, _in_fd_af)
                    and _pipe_stages_af
                ):
                    _append_pipe_feeds_af(
                        _pipe_stages_af, _seg_af, _fd_map_af, _sep_af,
                        _direct_feeds, _stage_persist_af,
                        pipe_origin_persist=_pipe_origin_persist_af,
                        for_shell=True,
                    )
                else:
                    _src_j_af = _idx_af + 1
                    if _src_j_af < len(_seg_af) and _seg_af[_src_j_af] == "--":
                        _src_j_af += 1
                    if (
                        _src_j_af < len(_seg_af)
                        and _seg_af[_src_j_af].lstrip().startswith(
                            ("$(", "`", "<(", ">("),
                        )
                    ):
                        _sub_feeds.extend(
                            _reconstruct_command_substitutions(
                                _seg_af[_src_j_af], _approx=False,
                            )[0],
                        )
            if _sep_af == "|":
                _pipe_stages_af.append((_seg_af, _fd_map_af, _sep_af))
            else:
                _pipe_stages_af = []
        for _df in _direct_feeds:
            if _feed_matches_our_script(_df):
                return True
        for _sf in _sub_feeds:
            if _sub_reads_file_or_execs_alias(_sf):
                return True
    if needle not in hay and not mentions_hooks_dir and not mentions_script_leaf:
        return (
            our_lstat is not None
            and stat.S_ISREG(our_lstat.st_mode)
            and _command_mentions_owned_alias(
                (*expanded_cmds, command, effective_load_cmd, *runtime_cmds),
                handler_env,
                _alias_path_matches,
            )
            and _command_has_dynamic_execution(
                (command, effective_load_cmd, *runtime_cmds),
            )
        )
    if relative_home_unresolved and any(
        "~" in c or "HOME" in c
        for c in (command, effective_load_cmd, *runtime_cmds)
    ):
        return True
    if any(
        _SHELL_SPECIAL_PARAM_RE.search(c) and _command_has_dynamic_execution((c,))
        for c in expanded_cmds
    ):
        return True
    for text in trigger_texts:
        variants = _shell_trigger_variants(text, check_ansic=(text in ansic_cand_set))
        if variants is None:
            text_cmp = text.casefold() if fs_case_insensitive else text
            if needle in text_cmp or _fragment_leaf_can_match_spec(
                text,
                spec.name,
                fs_case_insensitive=fs_case_insensitive,
            ):
                return True
            variants = [text]
            if _SHELL_IFS_REF_RE.search(text):
                variants.append(_SHELL_IFS_REF_RE.sub(" ", text))
        for variant in variants:
            for probe in (variant, _unquote_shell_word(variant)):
                if (
                    _SHELL_ASSIGN_RE.search(probe)
                    or "$(" in probe
                    or "`" in probe
                    or _SHELL_CD_EVAL_RE.search(probe)
                    or _SHELL_BINDING_RE.search(probe)
                    or _has_executing_xargs(probe)
                    or _SHELL_TILDE_DYNAMIC_RE.search(probe)
                ):
                    return True
    want_spec = spec.name.casefold() if fs_case_insensitive else spec.name
    for cand_cmd in runtime_expanded_cmds:
        is_shell_exec = (
            load_is_shell
            or cand_cmd in rt_nested_set
            or any(ch in cand_cmd for ch in _GROK_SHELL_METACHARS)
            or cand_cmd.startswith("~")
        )
        cand_paths, cand_unres_rel = (
            _cand_path_info(cand_cmd)
            if is_shell_exec
            else (tuple(resolved_path_entries), unresolved_rel_path)
        )
        cand_exec_frags = _shell_executable_fragments(cand_cmd) if is_shell_exec else set()
        cand_cwd_ops = _shell_cwd_script_operands(cand_cmd) if is_shell_exec else set()
        seen_cfrags: set[str] = set()
        for frag in (*_shell_split_fragments(cand_cmd), *cand_exec_frags, *cand_cwd_ops):
            if frag in seen_cfrags:
                continue
            seen_cfrags.add(frag)
            frag_cmp = frag.casefold() if fs_case_insensitive else frag
            if "$" in frag and needle in frag_cmp:
                return True
            if "$" in frag and _token_mentions_hooks_dir(frag):
                return True
            if (
                is_shell_exec
                and frag in cand_exec_frags
                and _is_unanchored_workspace_path(frag)
                and not _segment_has_glob(frag)
                and not any(ch in frag for ch in "{}")
                and _leaf_matches_spec(
                    frag,
                    spec.name,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ):
                return True
            if (
                is_shell_exec
                and "/" not in frag
                and frag_cmp == want_spec
                and (
                    (cand_unres_rel and frag in cand_exec_frags)
                    or frag in cand_cwd_ops
                    or (
                        frag in cand_exec_frags
                        and any(
                            _parent_matches_hooks_dir(
                                p,
                                target_parents,
                                target_parent_inode,
                                fs_case_insensitive=fs_case_insensitive,
                            )
                            for p in cand_paths
                        )
                    )
                )
            ):
                return True
    return False


def _has_unresolved_script_modifier_ref(
    command: str,
    runtime_cmds: list[str],
    runtime_env: dict[str, str],
    spec: HookScriptSpec,
    target_parents: set[str],
    *,
    fs_case_insensitive: bool = False,
) -> bool:
    """Conservative fallback when a shell modifier still leaves ``$`` unresolved."""
    all_cmds = [command, *runtime_cmds]
    if not any(tok in c for c in all_cmds for tok in ("${", "$(", "`")):
        return False
    if not any("$" in c for c in runtime_cmds):
        return False
    stem = Path(spec.name).stem
    needle = stem.casefold() if fs_case_insensitive else stem
    for src in all_cmds:
        for braced_name, bare_name in re.findall(
            r"\$\{!?([A-Za-z_][A-Za-z0-9_]*)|\$([A-Za-z_][A-Za-z0-9_]*)",
            src,
        ):
            var = braced_name or bare_name
            if not var or var in _GROK_RUNNER_ALWAYS_SET_ENV:
                continue
            val = runtime_env.get(var)
            if not val:
                continue
            if var == "HOME":
                try:
                    resolved_val = str(Path(val).resolve())
                except (OSError, ValueError, RuntimeError):
                    resolved_val = val
                if not any(
                    p.startswith(resolved_val.rstrip("/") + "/")
                    for p in target_parents
                ):
                    continue
            hay = val.casefold() if fs_case_insensitive else val
            if needle in hay:
                return True
    return False


def _path_leaf_is_spec(raw_path: str, spec_name: str) -> bool:
    """True when ``raw_path`` names ``spec_name`` exactly without a trailing slash."""
    return (
        bool(raw_path)
        and not raw_path.endswith("/")
        and raw_path.rsplit("/", 1)[-1] == spec_name
    )


def _is_case_insensitive_fs(path: Path) -> bool:
    """Write-free probe whether ``path`` sits on a case-insensitive filesystem."""
    if not _is_valid_fs_path_str(str(path)):
        return False
    cur = path
    while True:
        name = cur.name
        swapped_name = name.swapcase()
        if swapped_name and swapped_name != name:
            try:
                st_orig = os.lstat(cur)
            except (OSError, UnicodeEncodeError, ValueError):
                st_orig = None
            if st_orig is not None:
                try:
                    st_swap = os.lstat(cur.parent / swapped_name)
                except (OSError, UnicodeEncodeError, ValueError):
                    return False
                if (st_orig.st_dev, st_orig.st_ino) == (st_swap.st_dev, st_swap.st_ino):
                    if stat.S_ISDIR(st_orig.st_mode) or st_orig.st_nlink <= 1:
                        return True
                    try:
                        entries = os.listdir(cur.parent)
                    except OSError:
                        if cur.parent == cur:
                            return False
                        cur = cur.parent
                        continue
                    return not (name in entries and swapped_name in entries)
                return False
        if cur.parent == cur:
            return False
        cur = cur.parent


def _leaf_matches_spec(
    raw_path: str,
    spec_name: str,
    *,
    full_candidate_path: Path | None = None,
    our_lstat: os.stat_result | None = None,
    fs_case_insensitive: bool = False,
) -> bool:
    """True when ``raw_path`` names ``spec_name`` (or a same-inode case variant)."""
    if not raw_path or raw_path.endswith("/"):
        return False
    leaf = raw_path.rsplit("/", 1)[-1]
    if leaf == spec_name:
        return True
    if unicodedata.normalize("NFD", leaf).casefold() != unicodedata.normalize(
        "NFD", spec_name,
    ).casefold():
        return False
    if our_lstat is not None and full_candidate_path is not None:
        try:
            cand_lstat = os.lstat(full_candidate_path)
        except (OSError, ValueError):
            return False
        return (cand_lstat.st_dev, cand_lstat.st_ino) == (
            our_lstat.st_dev, our_lstat.st_ino,
        )
    return fs_case_insensitive


def _parent_matches_hooks_dir(
    raw_parent: str | Path,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    *,
    fs_case_insensitive: bool = False,
) -> bool:
    """True when ``raw_parent`` refers to the same directory as our hooks dir.

    Never applies lexical ``os.path.normpath`` when ``".."`` is present so a
    symlinked subdirectory followed by ``..`` obeys POSIX resolution rather than
    collapsing lexically.
    """
    parent_str = str(raw_parent)
    if "\x00" in parent_str:
        return False
    try:
        st = os.stat(raw_parent)
    except (OSError, ValueError):
        st = None
    if (
        st is not None
        and target_parent_inode is not None
        and (st.st_dev, st.st_ino) == target_parent_inode
    ):
        return True
    folded_targets = (
        {unicodedata.normalize("NFD", p).casefold() for p in target_parents}
        if fs_case_insensitive
        else None
    )
    try:
        resolved_str = str(Path(raw_parent).resolve())
        if resolved_str in target_parents:
            return True
        if folded_targets is not None and (
            unicodedata.normalize("NFD", resolved_str).casefold() in folded_targets
        ):
            return True
    except (OSError, ValueError, RuntimeError):
        pass
    if ".." not in Path(raw_parent).parts:
        normed = os.path.normpath(parent_str)
        if normed in target_parents:
            return True
        if folded_targets is not None and (
            unicodedata.normalize("NFD", normed).casefold() in folded_targets
        ):
            return True
    return False


def _is_symlink_to_owned_script(
    cand_path: Path,
    our_lstat: os.stat_result | None,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    spec_name: str,
    *,
    fs_case_insensitive: bool = False,
) -> bool:
    """True when ``cand_path`` is a symlink resolving to our owned regular script."""
    if our_lstat is not None and not stat.S_ISREG(our_lstat.st_mode):
        return False
    cand_str = str(cand_path)
    if not _is_valid_fs_path_str(cand_str):
        return False
    try:
        lst = os.lstat(cand_path)
    except (OSError, UnicodeEncodeError, ValueError):
        return False
    if our_lstat is not None and (
        (lst.st_dev, lst.st_ino) == (our_lstat.st_dev, our_lstat.st_ino)
    ):
        # Hard link of (or symlink to) the owned script under another basename.
        return True
    if not stat.S_ISLNK(lst.st_mode):
        return False
    if our_lstat is not None:
        try:
            st = os.stat(cand_path)
        except (OSError, UnicodeEncodeError, ValueError):
            return False
        return stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (
            our_lstat.st_dev, our_lstat.st_ino,
        )
    try:
        resolved = cand_path.resolve(strict=False)
    except (OSError, RuntimeError, UnicodeEncodeError, ValueError):
        return False
    return _leaf_matches_spec(
        str(resolved),
        spec_name,
        fs_case_insensitive=fs_case_insensitive,
    ) and _parent_matches_hooks_dir(
        resolved.parent,
        target_parents,
        target_parent_inode,
        fs_case_insensitive=fs_case_insensitive,
    )


def _fragment_matches_companion_script(
    frag: str,
    spec: HookScriptSpec,
    layout: HarnessLayout,
    target_parents: set[str],
    target_parent_inode: tuple[int, int] | None,
    *,
    source_dir: Path | None = None,
    override_home: str | None = None,
    effective_homes: tuple[str, ...] = (),
    our_lstat: os.stat_result | None = None,
    fs_case_insensitive: bool = False,
    check_symlink: bool = True,
) -> bool:
    """True when ``frag`` names our script under our hooks directory."""
    if not frag or frag.endswith("/"):
        return False
    if frag.startswith("/"):
        full_cand = Path(frag)
        return (
            _leaf_matches_spec(
                frag,
                spec.name,
                full_candidate_path=full_cand,
                our_lstat=our_lstat,
                fs_case_insensitive=fs_case_insensitive,
            )
            and _parent_matches_hooks_dir(
                os.path.dirname(frag),
                target_parents,
                target_parent_inode,
                fs_case_insensitive=fs_case_insensitive,
            )
        ) or (
            check_symlink
            and _is_symlink_to_owned_script(
                full_cand,
                our_lstat,
                target_parents,
                target_parent_inode,
                spec.name,
                fs_case_insensitive=fs_case_insensitive,
            )
        )
    if frag.startswith("~") and not frag.startswith("~/"):
        try:
            expanded = os.path.expanduser(frag)
        except (RuntimeError, OSError, UnicodeError, ValueError):
            expanded = ""
        if expanded.startswith("/"):
            expanded = _normalize_dot_segments(expanded)
            full_cand = Path(expanded)
            if (
                _leaf_matches_spec(
                    expanded,
                    spec.name,
                    full_candidate_path=full_cand,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                )
                and _parent_matches_hooks_dir(
                    os.path.dirname(expanded),
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ) or (
                check_symlink
                and _is_symlink_to_owned_script(
                    full_cand,
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec.name,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ):
                return True
        return False
    if frag.startswith("~/"):
        for home_dir in effective_homes:
            if not home_dir.startswith("/"):
                continue
            full_str = f"{home_dir.rstrip('/')}/{frag[2:]}"
            full_cand = Path(full_str)
            if (
                _leaf_matches_spec(
                    frag,
                    spec.name,
                    full_candidate_path=full_cand,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                )
                and _parent_matches_hooks_dir(
                    os.path.dirname(full_str),
                    target_parents,
                    target_parent_inode,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ) or (
                check_symlink
                and _is_symlink_to_owned_script(
                    full_cand,
                    our_lstat,
                    target_parents,
                    target_parent_inode,
                    spec.name,
                    fs_case_insensitive=fs_case_insensitive,
                )
            ):
                return True
        if not effective_homes and override_home is None and layout.root_home_default:
            want_tail = os.path.normpath(
                f"{layout.root_home_default}/{layout.hooks_dir}/{spec.name}"
            )
            return os.path.normpath(frag[2:]) == want_tail
        return False
    if override_home is None and not effective_homes and layout.root_home_default:
        want_tail = os.path.normpath(
            f"{layout.root_home_default}/{layout.hooks_dir}/{spec.name}"
        )
        for prefix in ("$HOME/", "${HOME}/"):
            if frag.startswith(prefix):
                return os.path.normpath(frag[len(prefix):]) == want_tail
    if frag.startswith(("$", "~")):
        return False
    if source_dir is not None:
        full_cand = source_dir / frag
        return (
            _leaf_matches_spec(
                frag,
                spec.name,
                full_candidate_path=full_cand,
                our_lstat=our_lstat,
                fs_case_insensitive=fs_case_insensitive,
            )
            and _parent_matches_hooks_dir(
                full_cand.parent,
                target_parents,
                target_parent_inode,
                fs_case_insensitive=fs_case_insensitive,
            )
        ) or (
            check_symlink
            and _is_symlink_to_owned_script(
                full_cand,
                our_lstat,
                target_parents,
                target_parent_inode,
                spec.name,
                fs_case_insensitive=fs_case_insensitive,
            )
        )
    return False


def _classify_companion_handler_command(
    command: object,
    expected_command: str,
    spec: HookScriptSpec,
    layout: HarnessLayout,
    root: Path,
    *,
    handler_env: dict[str, str] | None = None,
    source_dir: Path | None = None,
) -> Literal["exclusive", "ambiguous", "foreign"]:
    """Classify a Grok companion handler command as exclusive, ambiguous, or foreign.

    - ``"exclusive"``: exact ``expected_command``, or (when unexpanded and
      ``spec.command_args`` is empty) a bare/single-quoted/safe-double-quoted
      spelling of our script path (``abs_str``, parent-resolved ``resolved_str``
      without ``$``, or a canonical ``source_dir``-relative path resolving to
      our hooks dir) with no redirects, wrappers, expansions, or extra
      arguments. Never resolves the script leaf itself, so an in-root symlink
      ``tortoise-session-end.sh -> audit.sh`` cannot steal ownership of ``audit.sh``.
    - ``"ambiguous"``: references our script path (including normalized aliases
      such as ``./hooks/tortoise-session-end.sh``, handler-level or process
      ``env`` expansions, shell modifier forms, non-canonical ``source_dir``-relative
      paths, same-inode case variants, and quoted redirects such as
      ``shlex.quote(script) + ">/dev/null"``) inside a compound command,
      redirect, arithmetic expansion, wrapper, or with extra arguments; also
      fails closed (monotonic taint invariant) whenever our script or an owned
      symlink/hard-link alias appears alongside dynamic command execution.
    - ``"foreign"``: unrelated command or non-executing data reference to a
      static command (including workspace-owned
      ``$CLAUDE_PROJECT_DIR/hooks/tortoise-session-end.sh``, Grok-local
      ``hooks/tortoise-session-end.sh`` under ``$GROK_HOME/hooks/``, and symlink
      targets with a different basename such as ``audit.sh``) — leave untouched.
    """
    if not isinstance(command, str):
        return "foreign"
    # A NUL byte is a malformed command/prefix: fs calls on a path built from
    # it raise ValueError, so fail closed instead of raising.
    if "\x00" in command or (
        isinstance(handler_env, dict)
        and any(isinstance(v, str) and "\x00" in v for v in handler_env.values())
    ):
        return "ambiguous"
    root_path = Path(root)
    override_home = (
        handler_env.get("HOME")
        if isinstance(handler_env, dict) and isinstance(handler_env.get("HOME"), str)
        else None
    )
    fallback_home = (
        str(root_path.parent)
        if (
            layout.root_home_default
            and root_path.name == layout.root_home_default
            and root_path.parent.is_absolute()
        )
        else None
    )
    if override_home is not None:
        raw_homes: list[str] = [override_home]
    else:
        raw_homes = [h for h in (os.environ.get("HOME"), fallback_home) if h]
    # Shell commands (`sh -c`) run with cwd = ctx.workspace_root
    # (`runner_command.rs:218`), which is unknown at static-check time; keep any
    # source_dir normalization for matching and flag relative HOME for scoped
    # fail-closed checks inside `_has_dynamic_shell_script_ref`.
    homes: list[str] = []
    relative_home_unresolved = False
    for h in raw_homes:
        cand = h
        if h and not h.startswith("/"):
            relative_home_unresolved = True
            if source_dir is not None:
                cand = _normalize_dot_segments(os.path.join(str(source_dir), h))
        if cand not in homes:
            homes.append(cand)
    effective_homes = tuple(homes)
    load_cmd, extra_cmds, runtime_env = _expand_grok_handler_env(
        command, handler_env, fallback_home=fallback_home,
    )
    env_expanded = load_cmd != command
    if not env_expanded and command == expected_command:
        return "exclusive"
    abs_path = layout.hooks_root(root_path) / spec.name
    abs_str = str(abs_path)
    try:
        resolved_parent = abs_path.parent.resolve()
        resolved_str = str(resolved_parent / spec.name)
    except (OSError, ValueError, RuntimeError):
        resolved_parent = abs_path.parent
        resolved_str = abs_str
    target_parents = {
        os.path.normpath(str(abs_path.parent)),
        os.path.normpath(str(resolved_parent)),
    }
    target_parent_inode: tuple[int, int] | None = None
    try:
        pst = os.stat(abs_path.parent)
        target_parent_inode = (pst.st_dev, pst.st_ino)
    except OSError:
        target_parent_inode = None
    try:
        our_lstat: os.stat_result | None = os.lstat(abs_path)
    except (OSError, ValueError):
        our_lstat = None
    fs_case_insensitive = _is_case_insensitive_fs(abs_path)
    exact_targets: list[str] = [abs_str]
    if resolved_str != abs_str and "$" not in resolved_str:
        exact_targets.append(resolved_str)
    load_is_shell = _is_grok_shell_command(load_cmd)
    if not env_expanded and not spec.command_args:
        for cand in exact_targets:
            if not _is_grok_shell_command(cand) and load_cmd == cand:
                return "exclusive"
            if load_is_shell:
                if load_cmd == shlex.quote(cand):
                    return "exclusive"
                if "'" not in cand and load_cmd == f"'{cand}'":
                    return "exclusive"
                if not any(ch in cand for ch in '$`"\\') and load_cmd == f'"{cand}"':
                    return "exclusive"
        if (
            source_dir is not None
            and not load_cmd.startswith(("/", "~"))
            and not _is_grok_shell_command(load_cmd)
            and not any(ch in load_cmd for ch in "'\"\\")
            and _path_leaf_is_spec(load_cmd, spec.name)
            and load_cmd == os.path.normpath(load_cmd)
            and _parent_matches_hooks_dir(
                (source_dir / load_cmd).parent,
                target_parents,
                target_parent_inode,
                fs_case_insensitive=fs_case_insensitive,
            )
        ):
            return "exclusive"
    candidates = [load_cmd, *extra_cmds]
    for cand_cmd in candidates:
        if not _is_grok_shell_command(cand_cmd):
            if _fragment_matches_companion_script(
                cand_cmd,
                spec,
                layout,
                target_parents,
                target_parent_inode,
                source_dir=source_dir,
                override_home=override_home,
                effective_homes=effective_homes,
                our_lstat=our_lstat,
                fs_case_insensitive=fs_case_insensitive,
            ):
                return "ambiguous"
            continue
        for frag in _shell_executable_fragments(cand_cmd):
            if _fragment_matches_companion_script(
                frag,
                spec,
                layout,
                target_parents,
                target_parent_inode,
                source_dir=source_dir,
                override_home=override_home,
                effective_homes=effective_homes,
                our_lstat=our_lstat,
                fs_case_insensitive=fs_case_insensitive,
                check_symlink=True,
            ):
                return "ambiguous"
        # An alias path passed as an operand to an unmodelled command could be
        # executed by that command (strace/doas/pkexec/chroot/busybox/awk/sed/...).
        for _sw in _iter_unmodelled_wrapper_operands(cand_cmd):
            _cls_cdpath = tuple(
                Path(os.path.normpath(_cp_e))
                for _cp_e in (handler_env or {}).get("CDPATH", "").split(":")
                if _cp_e.startswith("/")
            )
            if _has_cwd_shifted_script_or_symlink_exec(
                _sw,
                spec,
                target_parents,
                target_parent_inode,
                effective_homes,
                our_lstat,
                fs_case_insensitive=fs_case_insensitive,
                initial_cdpath=_cls_cdpath,
                initial_cdpath_exported=bool(_cls_cdpath),
            ):
                return "ambiguous"
            _sw_subs = [_sw]
            _sw_parts = _shell_split_fragments(_sw)
            if not (
                _sw_parts and os.path.basename(_sw_parts[0]) in _SAFE_ARG_EXES
            ):
                _sw_subs.extend(_sw_parts)
            for _sw_sub in _sw_subs:
                if not _sw_sub:
                    continue
                if _fragment_matches_companion_script(
                    _sw_sub,
                    spec,
                    layout,
                    target_parents,
                    target_parent_inode,
                    source_dir=source_dir,
                    override_home=override_home,
                    effective_homes=effective_homes,
                    our_lstat=our_lstat,
                    fs_case_insensitive=fs_case_insensitive,
                    check_symlink=True,
                ):
                    return "ambiguous"
    runtime_cmds = extra_cmds if extra_cmds else [load_cmd]
    # Shell `~`/`$HOME` spellings do not appear as the absolute target parent.
    parent_forms = set(target_parents)
    for parent in target_parents:
        for home_dir in effective_homes:
            home_norm = os.path.normpath(home_dir)
            home_name = Path(home_norm).name
            user_tilde = f"~{home_name}" if home_name else None
            if parent == home_norm:
                parent_forms.add("~")
                if user_tilde:
                    parent_forms.add(user_tilde)
            elif parent.startswith(home_norm + os.sep):
                rel = parent[len(home_norm) + 1:]
                parent_forms.add("~/" + rel)
                if user_tilde:
                    parent_forms.add(f"{user_tilde}/{rel}")
    if layout.root_home_default:
        rel = os.path.normpath(f"{layout.root_home_default}/{layout.hooks_dir}")
        parent_forms.update({"~/" + rel, "$HOME/" + rel, "${HOME}/" + rel})
    if _has_dynamic_shell_script_ref(
        command,
        runtime_cmds,
        runtime_env,
        spec,
        target_parents,
        target_parent_inode,
        load_cmd=load_cmd,
        handler_env=handler_env,
        parent_forms=parent_forms,
        effective_homes=effective_homes,
        source_dir=source_dir,
        our_lstat=our_lstat,
        fs_case_insensitive=fs_case_insensitive,
        relative_home_unresolved=relative_home_unresolved,
    ):
        return "ambiguous"
    if _has_unresolved_script_modifier_ref(
        command,
        runtime_cmds,
        runtime_env,
        spec,
        target_parents,
        fs_case_insensitive=fs_case_insensitive,
    ):
        return "ambiguous"
    return "foreign"


def _companion_entry_handlers(
    entry: object,
    expected_command: str,
    spec: HookScriptSpec,
    layout: HarnessLayout,
    root: Path,
    *,
    source_dir: Path | None = None,
) -> tuple[list[dict], list[dict]]:
    """Return ``(exclusive_handlers, ambiguous_handlers)`` in a Grok MatcherGroup."""
    if not isinstance(entry, dict):
        return [], []
    children = entry.get("hooks")
    if not isinstance(children, list):
        return [], []
    exclusive: list[dict] = []
    ambiguous: list[dict] = []
    for child in children:
        if not isinstance(child, dict) or child.get("type") != "command":
            continue
        child_env = child.get("env") if isinstance(child.get("env"), dict) else None
        cls = _classify_companion_handler_command(
            child.get("command"),
            expected_command,
            spec,
            layout,
            root,
            handler_env=child_env,
            source_dir=source_dir,
        )
        if cls == "exclusive":
            exclusive.append(child)
        elif cls == "ambiguous":
            ambiguous.append(child)
    return exclusive, ambiguous


def _entry_command_dicts(entry: object, script_name: str | None = None,
                         hooks_dir: str | None = None,
                         root: str | os.PathLike[str] | None = None,
                         *, flat: bool = False,
                         ) -> list[dict]:
    """EVERY child command dict in ``entry`` that invokes our script.

    A wrapper entry may hold the same command more than once; checking only
    the first would leave the second untimed (Claude Code cancels it at its
    1.5 s default) while ``detect_install`` reported the install current.

    ``flat`` selects the Cursor shape: the ENTRY ITSELF is the command dict
    (``{"command": …}``), with no ``hooks`` array.  That is not a cosmetic
    difference — Cursor's validator rejects a nested entry and invalidates the
    whole ``hooks.json``, so reading a flat entry as "not ours" would append a
    duplicate that breaks the file, and writing a nested one would silently
    disable every Cursor hook (#3819).
    """
    if not isinstance(entry, dict):
        return []

    def _ok(item: object) -> bool:
        # A handler must be a properly-typed child command: Claude Code's
        # schema requires ``{"type": "command", "command": …}`` inside an
        # entry's ``hooks`` array.  Anything else (a missing ``type``, a
        # non-string command) is silently ignored by the harness, so treating
        # it as ours would report a broken install as current.
        if not isinstance(item, dict):
            return False
        if item.get("type") != "command":
            return False
        command = item.get("command")
        if not isinstance(command, str):
            return False
        return script_name is None or _invokes_script(
            command, script_name, hooks_dir, root
        )

    if flat:
        # Cursor's schema accepts ``type`` omitted (defaults to "command") or
        # "command"; anything else (a prompt hook) is not a command hook.
        if entry.get("type") not in (None, "command"):
            return []
        command = entry.get("command")
        if not isinstance(command, str):
            return []
        if script_name is not None and not _invokes_script(
            command, script_name, hooks_dir, root
        ):
            return []
        return [entry]

    inner = entry.get("hooks")
    if isinstance(inner, list):
        return [item for item in inner if _ok(item)]
    return []


def _entry_command_dict(entry: object, script_name: str | None = None,
                        hooks_dir: str | None = None,
                        root: str | os.PathLike[str] | None = None,
                        *, flat: bool = False) -> dict | None:
    """The dict carrying ``command`` for a nested (matcher) entry.

    Claude Code requires ``{"type": "command", "command": …}`` inside an
    entry's ``hooks`` array (a ``hookMatcher``); a flat ``{type, command}`` at
    the EVENT level — and a handler missing its ``type`` — is silently ignored
    by the harness, so neither counts as our registration (a ``None`` return
    makes ``_merge_settings`` append a valid matcher).  A wrapper entry may
    hold MULTIPLE commands — when ``script_name`` is given, the FIRST child
    command invoking our script is returned, never blindly ``hooks[0]`` (which
    would miss a hook that is not first and leave the load-bearing ``timeout``
    unset).  Returns ``None`` for anything malformed rather than raising —
    malformed entries are treated as foreign and left untouched.

    ``flat`` is Cursor's entry shape — the entry IS the command dict (#3819).
    """
    if not isinstance(entry, dict):
        return None
    if flat:
        found = _entry_command_dicts(entry, script_name, hooks_dir, root,
                                     flat=True)
        return found[0] if found else None

    inner = entry.get("hooks")
    if isinstance(inner, list):
        for item in inner:
            if isinstance(item, dict) and item.get("type") == "command":
                command = item.get("command")
                if isinstance(command, str) and (
                        script_name is None or _invokes_script(
                            command, script_name, hooks_dir, root)):
                    return item
    # A FLAT ``{"type", "command"}`` at the EVENT level (no ``hooks`` array) is
    # silently ignored by Claude Code — it is NOT a registration, so it must
    # not be treated as ours (that would leave the install non-functional
    # while reporting it current).  It is left untouched as a foreign entry.
    return None


def _entry_is_ours(entry: object, script_name: str,
                   hooks_dir: str | None = None,
                   root: str | os.PathLike[str] | None = None,
                   *, flat: bool = False) -> bool:
    """True when an entry invokes our ``script_name`` under ``hooks_dir``."""
    return _entry_command_dict(entry, script_name, hooks_dir, root,
                               flat=flat) is not None


def registered_commands(root: str | os.PathLike[str],
                        harness: str = "claude",
                        ) -> list[tuple[str, str]]:
    """Every ``(event, command)`` the harness will RUN for this installed seam.

    Reads the harness's OWN registration file through the SAME loader helpers
    ``detect_install`` classifies with (``_entry_command_dicts`` /
    ``_entry_is_ours``), so the command ``tortoise session verify`` fires is
    byte-identical to the one ``detect_install`` judged current — no second
    parser that could disagree about which entry is ours.

    Returns ``[]`` for a scripts-only layout (no settings file), an absent
    file, an unreadable/malformed file, or when no entry invokes our script.
    Read-only; never raises for a user file (a malformed file is simply no
    registration to report).
    """
    layout = get_layout(harness)
    settings_path = layout.settings_path(Path(root))
    if settings_path is None:
        return []
    data, _refusal = _load_settings(
        settings_path, layout.hook_container)
    if not isinstance(data, dict):
        return []
    hooks = data.get(layout.hook_container)
    if not isinstance(hooks, dict):
        return []
    commands: list[tuple[str, str]] = []
    for spec in layout.scripts:
        entries = hooks.get(spec.event)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            for inner in _entry_command_dicts(
                    entry, spec.name, layout.hooks_dir, Path(root),
                    flat=layout.flat_entry):
                command = inner.get("command")
                if isinstance(command, str) and command.strip():
                    commands.append((spec.event, command))
    return commands


def _load_settings(path: Path | None,
                   container: str = "hooks") -> tuple[dict | None, str | None]:
    """Load a settings file.  Returns ``(data, error)`` — never raises.

    ``container`` is the layout's top-level key for the event map
    (``HarnessLayout.hook_container``): ``"hooks"`` for every nested/flat
    document, ``"tortoise"`` for Antigravity's hook-name-keyed one. It only
    decides WHICH key the shape check below reads — the document is otherwise
    validated identically, so a named-hook document cannot slip past a check
    the ``"hooks"`` document is held to.

    "Never raises" is the contract the entry points that route through this
    loader state in their own words (``registered_commands`` and
    ``detect_install``: a malformed file is simply no registration / itself a
    finding; ``upgrade_install``: refuse, never raise), so the boundary below
    must cover the PARSER's raise-set, not one member of it (#3928).
    """
    if path is None:
        return {}, None
    if not path.exists():
        return {}, None
    if not path.is_file():
        # A directory/FIFO/socket at the settings path must never be READ
        # (a FIFO read blocks forever) — report it as drift to refuse on.
        return None, f"{path} is not a regular file — refusing to touch it"
    try:
        raw = path.read_bytes()
    except OSError as e:
        # An unreadable file — a diagnostic must never traceback; report it as
        # drift to refuse on.
        return None, (f"{path} could not be read "
                      f"({e.__class__.__name__}) — refusing to touch it")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # Decoding with ``errors="replace"`` would silently rewrite unrelated
        # values (and foreign hook commands) on the merge write-back — refuse
        # instead of losing the user's bytes.
        return None, f"{path} is not valid UTF-8 — refusing to touch it"
    try:
        data = json.loads(text)
    except ValueError:
        return None, f"{path} is not valid JSON — refusing to touch it"
    except MemoryError:
        raise  # resource exhaustion is not a refusal; the caller allocates
    except Exception as e:
        # A syntactically VALID document can still defeat the parser: deep
        # nesting raises ``RecursionError`` (a ``RuntimeError``, not a
        # ``ValueError``), and the previous one-member handler let it unwind
        # ``detect_install``/``upgrade_install``/``registered_commands`` and
        # reach ``session_verify`` — the entry points whose documented
        # contract is a refusal (#3928).  Deliberately NOT a second
        # enumerated tuple: a finite enumeration is refutable by the next
        # unenumerated member, which is how ``RecursionError`` escaped
        # ``capture_install``'s old ``except OSError`` (#3999) and the CLI's
        # (#4024 P2-2).  The class name is carried in the message because
        # the document IS valid JSON — "not valid JSON" would misdirect the
        # user to the syntax of a file that has none to fix.
        return None, (f"{path} could not be parsed as JSON "
                      f"({e.__class__.__name__}) — refusing to touch it")
    if not isinstance(data, dict):
        return None, f"{path} top level is not a JSON object — refusing to touch it"
    hooks = data.get(container)
    if hooks is not None and not isinstance(hooks, dict):
        return None, (f'{path} "{container}" is not a JSON object — refusing '
                      "to touch it")
    return data, None


def _read_bytes(path: Path) -> bytes | None:
    """``path.read_bytes()`` or ``None`` on ``OSError`` (never raises)."""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _has_owner_exec_bit(st_mode: int) -> bool:
    """True when the OWNER's exec bit is set — the bit that decides whether
    the harness, running as the install's owner, can execute the hook.

    The ONE exec-bit predicate both surfaces share (#4000 R33).  The
    drift/upgrade half here (``detect_install`` + ``upgrade_install``) and the
    install half (``capture_install``) each grew their own ``st_mode & 0o111``
    test, and "any exec bit" is a silent false success for ``0o601``/``0o410``:
    a non-owner exec bit is the ONLY exec bit there, so the owner still cannot
    run the hook while ``detect_install`` returned ``[]`` (status reported it
    current), ``upgrade_install`` planned no write (its mode-only repair was
    skipped as unnecessary), and only ``capture_install`` — fixed first —
    repaired it.  One definition, both callers, so the two halves cannot
    diverge again.

    ``stat.S_IXUSR`` and ``0o100`` are the same bit; the named constant is
    used so the *ownership decision* has exactly one spelling in this
    codebase.  The repair/rewrite target modes below still OR in ``0o111``
    (``_target_mode`` and the differing-file replacement paths): those add
    exec bits rather than test them, so they always set the owner bit and
    cannot reintroduce the any-exec-bit fail-open this predicate exists to
    close.
    """
    return bool(st_mode & stat.S_IXUSR)


def _artifact_requires_exec_bit(name: str) -> bool:
    """Whether the harness executes this artifact directly, so its OWNER exec
    bit is part of the install contract.

    A Windows companion (``.ps1``) is invoked as ``powershell.exe -File
    <path>`` — never executed directly — and Windows ``st_mode`` carries no
    POSIX exec bits while ``os.chmod`` cannot set them (#16787): grading a
    ``.ps1`` with ``_has_owner_exec_bit`` made ``detect_install`` never clean
    and ``install_capture`` never idempotent on the platform it targets.
    """
    return Path(name).suffix.lower() != ".ps1"


def _target_mode(installed: Path) -> int:
    """Mode for a rewritten hook: 0755 for a fresh copy, else the existing
    mode plus exec bits (a script installed 0700 stays 0700, not 0755)."""
    if installed.exists():
        try:
            return (installed.stat().st_mode & 0o777) | 0o111
        except OSError:
            return 0o755
    return 0o755


def _is_timeout_budget(value: object) -> bool:
    """True when ``value`` is a usable per-hook timeout budget.

    A ``float`` counts: ``120.0`` is a real budget.  The ONE predicate both
    surfaces share — ``_settings_findings``/``_merge_settings`` here and
    ``capture_install.merge_capture_hooks`` — because testing ``int`` alone
    made ``tortoise hooks status`` report BLOCKING drift on a float timeout
    the installer deliberately preserved, and ``tortoise hooks upgrade`` then
    LOWERED it to 60: the opposite of the module's "never lowered" promise.
    ``bool`` is excluded explicitly (``True`` is an ``int``).

    The value must also be FINITE: ``json.loads`` happily accepts a bare
    ``NaN``/``Infinity`` literal, and a NaN budget is not a budget — nothing
    can be compared against it (``nan < 60`` is False), so the old
    ``isinstance``-only test let a ``"timeout": NaN`` through as "already
    budgeted" and left the hook to Claude Code's 1.5 s default (#3808 R15).
    Passing the widened float gate without this check is what made the
    non-finite form survive every surface that shares this predicate.

    An ``int`` larger than a double must ALSO come back ``False``, not raise:
    ``json.loads`` parses an integer literal of any magnitude as an
    arbitrary-precision ``int``, and ``math.isfinite`` coerces its argument to
    a C double, so a >308-digit ``"timeout"`` raises ``OverflowError`` — a
    CLI traceback out of install/status/upgrade on a perfectly valid
    ``settings.json``.  A budget no double can hold is not a budget (Claude
    Code's own ``JSON.parse`` reads it as ``Infinity``), and the shared
    predicate is the single gate all three surfaces read (#3808 R16).
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _expected_entry(layout: HarnessLayout, spec: HookScriptSpec,
                    root: str | os.PathLike[str] | None) -> str:
    """Human hint for the entry ``_merge_settings`` would write."""
    command = _spec_command(layout, spec, root)
    if spec.timeout is None:
        return command
    return f"{command} with timeout {spec.timeout}"


#: Cursor's known hook steps (`r6o` in Cursor 3.20.21's bundle).  Cursor's
#: validator iterates EVERY key under `hooks` and rejects the WHOLE file on an
#: unknown one, so a flat document is invalid if it names a step Cursor does
#: not know.
_FLAT_KNOWN_EVENTS = frozenset({
    "beforeShellExecution", "beforeMCPExecution", "afterShellExecution",
    "afterMCPExecution", "beforeReadFile", "afterFileEdit",
    "beforeTabFileRead", "afterTabFileEdit", "stop", "beforeSubmitPrompt",
    "afterAgentResponse", "afterAgentThought", "sessionStart", "sessionEnd",
    "preCompact", "subagentStart", "subagentStop", "preToolUse",
    "postToolUse", "postToolUseFailure", "workspaceOpen",
})


def _is_positive_int_value(value: object) -> bool:
    """True for a JSON positive integer the way JS ``Number.isInteger`` sees
    it — an ``int >= 1``, or an integral ``float`` (``1.0`` is a valid Cursor
    ``version``; ``json.loads`` yields a Python float for ``1.0``).
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 1
    if isinstance(value, float):
        return value.is_integer() and value >= 1
    return False


#: Regex syntax Python accepts but JS ``new RegExp`` REJECTS — a definite
#: JS-invalid matcher (refuse).  Inline flags and scoped flag removal (``(?i``,
#: ``(?-i:``), atomic groups (``(?>``), possessive quantifiers (``*+ ++ ?+
#: {m,n}+``), and Python's own group syntax compile in Python and throw in JS,
#: so accepting them would let a Cursor-invalid file through.  The possessive
#: alternative requires an UNESCAPED quantifier char (``\++`` is valid in both
#: engines).
_PYTHON_ONLY_REGEX = re.compile(
    r"\(\?(?:P<|P=|#|\(|-|[imsxaLu])"    # Python group syntax / inline flags
    r"|\(\?>"                            # atomic group
    r"|(?<!\\)(?:[*+?]|\{\d+(?:,\d*)?\})\+"  # possessive quantifier
)

#: Regex syntax JS ``new RegExp`` accepts but Python ``re`` REJECTS.  Used only
#: when Python cannot compile a matcher: if one of these is present the matcher
#: is ASSUMED JS-valid (do not block a valid Cursor config); otherwise a compile
#: failure is a genuine refusal (both engines reject it).
_JS_ONLY_REGEX = re.compile(r"\(\?<[A-Za-z_]|\\[pP]\{|\\k<|\\u\{")


def _flat_entry_is_harness_valid(entry: object) -> bool:
    """True when ``entry`` is a script object Cursor's ``hooks.json``
    validator (``Uvd``/``Fvd``/``Bvd``/``Ovd`` in 3.20.21) ACCEPTS.

    Cursor rejects the WHOLE document on a single bad entry, so a flat merge
    that appends beside a nested/malformed entry is a silent no-capture —
    which is why this predicate gates the merge.  It mirrors Cursor's own
    field checks (command/prompt shape, ``matcher`` regex, numeric positive
    ``timeout``, integer/null ``loop_limit``, boolean ``failClosed``, prompt
    ``model``) rather than a subset: a partial validator CERTIFIES a foreign
    entry Cursor will reject (#3819).

    Presence, not ``None``, is the test.  Cursor checks ``e.field !== void 0``
    then ``typeof``, so an explicit JSON ``null`` is present-and-wrong and is
    REJECTED (``typeof null`` is ``"object"``) — except ``loop_limit``, which
    Cursor explicitly allows to be ``null``.
    """
    if not isinstance(entry, dict):
        return False
    has_type = "type" in entry
    htype = entry.get("type")
    if htype == "prompt":
        prompt = entry.get("prompt")
        if not (isinstance(prompt, str) and prompt.strip()):
            return False
        if "model" in entry and not (
                isinstance(entry["model"], str) and entry["model"].strip()):
            return False
    elif htype == "command" or not has_type:
        if not isinstance(entry.get("command"), str):
            return False
    else:
        return False
    if "matcher" in entry:
        matcher = entry["matcher"]
        if not isinstance(matcher, str):
            return False
        if matcher not in ("", "*"):
            # The two regex engines cannot be mirrored exactly, so judge only
            # the SAFE direction: a Python-only construct is a definite
            # JS-invalid matcher (REFUSE).  If Python cannot compile it, accept
            # ONLY when the matcher carries a known JS-only construct
            # (``(?<name>…)``, ``\p{L}``); a compile failure with no such
            # marker means both engines reject it (REFUSE).  Never raise — a
            # deeply nested pattern raises RecursionError, not re.error.
            if _PYTHON_ONLY_REGEX.search(matcher):
                return False
            compiled = False
            with contextlib.suppress(Exception):
                re.compile(matcher)
                compiled = True
            if not compiled and not _JS_ONLY_REGEX.search(matcher):
                return False
    if "timeout" in entry:
        timeout = entry["timeout"]
        if (isinstance(timeout, bool)
                or not isinstance(timeout, (int, float)) or timeout <= 0):
            return False
    if "loop_limit" in entry:
        loop_limit = entry["loop_limit"]
        if loop_limit is not None and (
                isinstance(loop_limit, bool)
                or not _is_positive_int_value(loop_limit)):
            return False
    fail_closed_present = "failClosed" in entry
    return not (fail_closed_present
                and not isinstance(entry["failClosed"], bool))


def _flat_version_refusal(data: dict) -> str | None:
    """A populated refusal when ``data`` lacks a valid positive-integer
    ``version`` (JS ``Number.isInteger``), else ``None``."""
    version = data.get("version")
    if not _is_positive_int_value(version):
        return (f'needs a positive integer "version" (found {version!r}) — '
                "Cursor rejects the WHOLE file without it")
    return None


def _flat_structure_refusal(data: dict) -> str | None:
    """A populated refusal when ``data`` has a structural problem Cursor's
    validator rejects (an unknown event, a non-list event, an unparseable
    entry) — ANYWHERE under ``hooks`` — else ``None``.

    Deliberately INDEPENDENT of ``version``: a document can have both a bad
    version and a structural defect, and the structural one is a manual fix
    (``upgrade`` must refuse, not "repair" the version and leave the file
    rejected) — so the two are reported as distinct findings.
    """
    hooks = data.get("hooks")
    if hooks is None:
        return None
    if not isinstance(hooks, dict):
        return '"hooks" is not a JSON object'
    for event, entries in hooks.items():
        if event not in _FLAT_KNOWN_EVENTS:
            return (f'unknown hook type {event!r} — Cursor rejects the WHOLE '
                    "file on an unknown step")
        if not isinstance(entries, list):
            return f'"{event}" entries are not a list'
        for idx, entry in enumerate(entries):
            if not _flat_entry_is_harness_valid(entry):
                return (f'a "{event}" entry at index {idx} is not a script object Cursor '
                        "can parse")
    return None


#: The field Antigravity's hook definition carries to switch a hook off WITHOUT
#: removing it — ``"enabled": false`` (docs ``antigravity.google/docs/hooks``,
#: "Set to false to disable the hook without removing it. Defaults to true").
#: A named-hook document (``harness.hook_container != "hooks"``) therefore has a
#: state in which our registration is PRESENT and the client will NEVER RUN it.
#: ⛔ Nothing else in this module could see that state, and both readers would
#: call it healthy: ``detect_install`` finds the command, and
#: ``session_verify`` FIRES THE SCRIPT ITSELF (``HEADLESS_FIRABLE``) and reports
#: the session captured — a false PASS over an inert seam.
_HOOK_ENABLED_KEY = "enabled"


def _named_hook_disabled(layout: HarnessLayout, data: dict) -> bool:
    """Whether a NAMED-hook document holds our hook switched off.

    Always ``False`` for the event-keyed documents (``hook_container ==
    "hooks"``): Claude/Codex/Cursor have no per-hook ``enabled`` sibling — their
    ``hooks`` value IS the event map — so reading one there would be inventing
    a field the harness never writes.
    """
    if layout.hook_container == "hooks":
        return False
    container = data.get(layout.hook_container)
    if not isinstance(container, dict):
        return False
    return container.get(_HOOK_ENABLED_KEY) is False


def _command_opens_shell_command_string(
        tokens: list[tuple[str, bool, bool]], index: int) -> bool:
    """Whether the CURRENT command opened a shell command string before
    ``tokens[index]`` — i.e. a shell word followed by one of its `-c` flags.

    The token at ``index`` is a quoted span; this answers "is it that string?".
    A shell's options may sit between the two (`bash -e -c`, `bash --norc -c`),
    and a launcher may precede them (`env bash -e -c`), so this scans the current
    command instead of looking two tokens back — the adjacency test it replaces
    certified every one of those compounds as ours.
    """
    sees_shell = False
    for j in range(index):
        tok, quoted, _lead = tokens[j]
        if not quoted and (tok in _SEPARATORS or tok in _GROUP):
            sees_shell = False  # a new command started: forget the shell
            continue
        # ⛔ THE SHELL WORD MAY ITSELF BE QUOTED. `_as_launcher` deliberately
        # accepts a quoted launcher (`'/bin/bash' -c …`), so skipping every
        # quoted token here made that spelling certify as ours while bash ran
        # the string. Only the FLAG keeps its unquoted requirement, matching
        # `_invokes_script`, which does not recurse into a quoted `-c`.
        word = tok.rsplit("/", 1)[-1]
        if word in _SHELLS:
            sees_shell = True
        elif (sees_shell and not quoted and _is_shell_command_flag(tok)):
            return True
    return False


def _named_container_is_all_ours(layout: HarnessLayout, container: object,
                                 root: str | os.PathLike[str] | None) -> bool:
    """Whether every handler in a NAMED hook's event lists is one of OUR scripts.

    ⛔ THIS IS THE OWNERSHIP TEST FOR SWITCHING A HOOK BACK ON. Antigravity's
    ``enabled`` is a property of the hook NAME, so a user's own hook that happens
    to be called ``tortoise`` (the most natural name for a hand-written install)
    is the same container ours lives in. Flipping it on without checking what is
    INSIDE would silently start a script Tortoise never wrote — and nothing would
    say so. A container we cannot classify (a non-list event, a handler with no
    string command) is not one we may switch on either: "cannot tell" resolves to
    "leave it alone".

    An EMPTY container is all-ours (vacuously): it holds no foreign handler, so
    re-arming it only affects the definition we created.

    ⛔ ``absolute_command`` LAYOUTS RUN FROM THE AGENT'S CWD. A relative or
    ``$VAR``-prefixed command in such a layout resolves against the cwd, not
    the install root, so it is declined outright (``require_absolute``) —
    certifying it would switch on a script at a path this module cannot prove
    is ours.
    """
    if not isinstance(container, dict):
        return False
    for event, entries in container.items():
        if event == _HOOK_ENABLED_KEY:
            continue
        if not isinstance(entries, list):
            return False
        for entry in entries:
            # ⛔ AN ENTRY WE CANNOT READ IS NOT AN ENTRY WE MAY SWITCH ON. A bare
            # string, a nested wrapper, a prompt hook — `_entry_command_dicts`
            # yields NOTHING for all of them, and the loop below would then add
            # no evidence either way and call the container ours. "Cannot tell"
            # resolves to "leave it alone", which is what this docstring says
            # and what the rest of the guard block already does for every
            # interpreter it is about to execute.
            inners = list(_entry_command_dicts(entry, flat=layout.flat_entry))
            if not inners:
                return False
            for inner in inners:
                command = inner.get("command")
                if not isinstance(command, str):
                    return False
                # ⛔ ONE HANDLER PER ENTRY, OR WE CANNOT CERTIFY IT. The question
                # `_invokes_script` answers is "does this line EXECUTE our hook",
                # which a COMPOUND line ("/usr/local/bin/theirs.sh && <our hook>")
                # satisfies — so a shape-blind "ours" verdict would switch the
                # definition back on and start the user's script. This is the
                # missing half, asked of the SAME TOKENIZER (never a second
                # parser: a substring or hand-rolled scan got this wrong twice —
                # it called a shlex-quoted path chained, and it missed a compound
                # hidden inside double quotes, where bash still substitutes).
                tokens = _split_command(command)
                if not tokens:
                    return False  # unterminated quote: nothing executes
                # ⛔ ARITHMETIC IS NOT INERT, AND THE TOKENIZER DROPS IT. bash
                # substitutes inside `$(( … ))` — `$(( 1 + $(theirs) ))` RUNS
                # theirs — and `_split_command` removes the whole expansion from
                # the stream, so no token-level test can see it. `(( … ))` (the
                # arithmetic COMMAND) disappears the same way. Neither shape
                # belongs in a hook registration, so "cannot tell" → refuse.
                if "$((" in command or "((" in command:
                    return False
                # ⛔ TWO SHAPES A HOOK REGISTRATION NEVER NEEDS AND A DENYLIST
                # CANNOT FOLLOW. `eval`/`.`/`source` RE-PARSE their arguments, so
                # a quoted separator after them is not inert (`eval <ours> ';'
                # theirs` runs theirs) — they cannot be prefix-transparent. And
                # `$'…'` (ANSI-C quoting) can encode any separator invisibly to
                # the token text. Both decline.
                if any(not q and t.rsplit("/", 1)[-1] in _REPARSING_COMMANDS
                       for t, q, _ in tokens):
                    return False
                if any("'" in t[1:] and t.startswith("$") for t, _, _ in tokens):
                    return False
                for index, (tok, quoted, lead_literal) in enumerate(tokens):
                    ours_here = any(
                        _token_is_our_script(tok, spec.name, layout.hooks_dir,
                                             root, lead_literal=lead_literal,
                                             require_absolute=layout.absolute_command)
                        for spec in layout.scripts)
                    if quoted:
                        # ⛔ A QUOTED SPAN IS NOT AUTOMATICALLY INERT, AND NOT
                        # AUTOMATICALLY LIVE — it depends what is inside it:
                        #   * our own (`shlex.quote`d) path → ours, separators
                        #     inside it are literal;
                        #   * `$(…)` / a backtick → bash SUBSTITUTES inside
                        #     double quotes, so a command runs as an argument;
                        #   * `;`/`|`/`&`/newline → inert in an ARGUMENT, but
                        #     live in a shell's `-c` COMMAND STRING;
                        #   * anything else → an ordinary argument.
                        # Refusing every quoted span with `&` (the first cut)
                        # made a legitimate registration impossible to re-arm;
                        # accepting every quoted span certified a compound
                        # hidden in `bash -c "…"`.
                        if ours_here:
                            continue
                        if "$(" in tok or "`" in tok:
                            return False
                        # ⛔ NOT AN INDEX LOOKBACK. `bash -e -c "…; …"`, `bash
                        # --norc -c …`, `env bash -e -c …` put options between
                        # the shell and `-c`; an adjacency test missed every one
                        # of them and certified the compound as ours. The
                        # question is "did a shell's command-string flag open
                        # this command?", answered by the tokens of the CURRENT
                        # command only.
                        if (_command_opens_shell_command_string(tokens, index)
                                and any(ch in tok for ch in
                                        (";", "|", "&", "\n"))):
                            return False
                        continue
                    if tok in _SEPARATORS or tok == "`":
                        # ⛔ ONLY THE DESCRIPTOR-DUP SPELLING, FOR ANY FD. The
                        # test must be an EXACT, UNQUOTED `N>` operator followed
                        # by an fd number: a PREFIX regex also matched
                        # `>/dev/null` (so `<hook> >/dev/null & theirs` passed),
                        # and membership in `_REDIRECT_OPS` only covers fds 1/2
                        # (so a hand-edited `<hook> 3>&1` could never converge).
                        if tok == "&" and index >= 1:
                            prev_tok, prev_quoted, _ = tokens[index - 1]
                            next_tok = (tokens[index + 1][0]
                                        if index + 1 < len(tokens) else "")
                            if (not prev_quoted
                                    and re.fullmatch(r"\d*>", prev_tok)
                                    and _is_ascii_digits(next_tok)):
                                continue
                        return False
                    # ⛔ SUBSTITUTION IS NOT OWN-TOKEN. `_split_command` only
                    # emits a STANDALONE `$`/`<`/`>` when the character starts a
                    # token; mid-token (`x=$(…)`, `--tag=$(…)`) and `${…:-$(…)}`
                    # spellings arrive glued to their neighbour, and an
                    # equality test missed all of them (a foreign script ran
                    # while the container certified as ours).
                    if "$(" in tok or "`" in tok:
                        return False
                    if tok[-1:] in ("$", "<", ">") \
                            and index + 1 < len(tokens) \
                            and tokens[index + 1][0] == "(" \
                            and not tokens[index + 1][1]:
                        # `x=$(…)`, `<(...)`, `>(...)`: a command runs too.
                        return False
                if not any(_invokes_script(command, spec.name,
                                           layout.hooks_dir, root,
                                           require_absolute=layout.absolute_command)
                           for spec in layout.scripts):
                    return False
    return True


def _settings_findings(layout: HarnessLayout, data: dict,
                       root: str | os.PathLike[str] | None = None,
                       ) -> list[Finding]:
    hooks = data.get(layout.hook_container) or {}
    findings: list[Finding] = []
    if _named_hook_disabled(layout, data):
        # ⛔ WHO OWNS THE CONTAINER DECIDES WHO REPAIRS IT. When it also holds a
        # handler Tortoise did not write, switching the definition on would
        # start that script — a decision only the user can make — so the state
        # is reported under its OWN kind, with the reason in the message.
        # ⛔ IT IS NOT A `MANUAL_FIX_KINDS` MEMBER: `hooks upgrade` still runs
        # for it (it merges our handlers beside theirs and declines only the
        # re-arm), so suppressing the recommendation would steer the user away
        # from the command that does the part it can do.
        ours_only = _named_container_is_all_ours(
            layout, data.get(layout.hook_container), root)
        findings.append(Finding(
            "settings-hook-disabled" if ours_only
            else "settings-hook-disabled-foreign",
            f"{layout.harness} hooks.json holds our hook "
            f"{layout.hook_container!r} with \"enabled\": false — the harness "
            "will never run it, so this seam captures nothing"
            + ("" if ours_only else ". That definition also holds a handler "
               "Tortoise did not write, so `hooks upgrade` merges our "
               "registration beside it and leaves the definition off — "
               "re-enabling it (which starts their script too) is your call"),
        ))
    if layout.flat_entry_cursor_contract:
        # Cursor's validator rejects the WHOLE document — after which NO hook
        # fires — on a missing/non-positive `version`, an unknown event key, a
        # non-list event value, or any entry it cannot parse (verified live
        # against Cursor 3.20.21, #3819).  The STRUCTURAL defect is reported
        # separately and is a manual fix (`upgrade` refuses on it); only a bad
        # version alone is repairable by `upgrade`.
        structure = _flat_structure_refusal(data)
        if structure:
            findings.append(Finding(
                "settings-unreadable-entry",
                f"{layout.harness} hooks.json {structure}"))
        version = _flat_version_refusal(data)
        if version:
            findings.append(Finding(
                "settings-invalid-version",
                f"{layout.harness} hooks.json {version}"))
    for spec in layout.scripts:
        # #15816: inject-only scripts are present-only optional — if the script
        # is not installed on disk (e.g. user ran `install <h> --uninstall` or
        # capture-only install), its absent settings entry is NOT drift.
        if (spec.optional_on_upgrade and root is not None
                and not (layout.hooks_root(Path(root)) / spec.name).exists()
                and not (layout.hooks_root(Path(root)) / spec.name).is_symlink()):
            continue
        entries = hooks.get(spec.event)
        expected_entry = _expected_entry(layout, spec, root)
        if entries is None:
            findings.append(Finding(
                "missing-hook-entry",
                f"no {spec.event} hook entry in settings (expected "
                f"{expected_entry})",
                script=spec.name, event=spec.event,
            ))
            continue
        if not isinstance(entries, list):
            findings.append(Finding(
                "unreadable-settings",
                f'{spec.event} is not a list — refusing to touch it',
                script=spec.name, event=spec.event,
            ))
            continue
        if layout.flat_entry_cursor_contract:
            # (The whole-document refusal above already covers every event, so
            # this is only reached when the document is valid.)
            pass
        ours = [e for e in entries
                if _entry_is_ours(e, spec.name, layout.hooks_dir, root,
                                  flat=layout.flat_entry)]
        if not ours:
            findings.append(Finding(
                "missing-hook-entry",
                f"{spec.event} has no entry invoking {spec.name} (expected "
                f"{expected_entry})",
                script=spec.name, event=spec.event,
            ))
            continue
        expected_command = _spec_command(layout, spec, root)
        expected_windows = _spec_windows_command(layout, spec, root)
        for entry in ours:
            for inner in _entry_command_dicts(entry, spec.name,
                                              layout.hooks_dir, root,
                                              flat=layout.flat_entry):
                # The harness runs the command from its own cwd, so a relative
                # or stale-path registration is a silent no-capture — flag it
                # as drift `upgrade` repairs (Claude's
                # ``$CLAUDE_PROJECT_DIR`` form is deliberately left alone, so
                # this is gated on the absolute-command layout).
                if (layout.absolute_command
                        and inner.get("command") != expected_command):
                    findings.append(Finding(
                        "settings-stale-command",
                        f"{spec.event} entry for {spec.name} runs "
                        f"{inner.get('command')!r}; expected the absolute "
                        f"path {expected_command!r} ({layout.harness} "
                        "resolves the command from its own cwd)",
                        script=spec.name, event=spec.event,
                    ))
                elif (not layout.absolute_command
                        and _repair_command_args(inner.get("command", ""), spec) is not None):
                    findings.append(Finding(
                        "settings-stale-command",
                        f"{spec.event} entry for {spec.name} runs "
                        f"{inner.get('command')!r}; missing required args "
                        f"{' '.join(spec.command_args)!r}",
                        script=spec.name, event=spec.event,
                    ))
                if (expected_windows is not None
                        and inner.get("commandWindows") != expected_windows):
                    findings.append(Finding(
                        "settings-stale-command",
                        f"{spec.event} entry for {spec.name} has "
                        f"commandWindows={inner.get('commandWindows')!r}; "
                        f"expected {expected_windows!r}",
                        script=spec.name, event=spec.event,
                    ))
                if spec.timeout is None:
                    continue  # this harness resolves no timeout key
                timeout = inner.get("timeout")
                if not _is_timeout_budget(timeout):
                    findings.append(Finding(
                        "settings-no-timeout",
                        f"{spec.event} entry for {spec.name} has no numeric "
                        f'"timeout" (#3754: Claude Code cancels the hook at '
                        f"its 1.5s default) — expected {spec.timeout}",
                        script=spec.name, event=spec.event,
                    ))
                elif timeout < spec.timeout:
                    findings.append(Finding(
                        "settings-low-timeout",
                        f"{spec.event} timeout={timeout}s is below the "
                        f"required {spec.timeout}s for {spec.name}",
                        script=spec.name, event=spec.event,
                    ))
    return findings


def _symlink_in_path(root: Path, target: Path) -> Path | None:
    """First symlink component strictly BELOW ``root`` on the way to ``target``.

    ``root`` itself may resolve through a symlinked alias (macOS ``/tmp`` →
    ``/private/tmp``), so it is not examined — only the install's own
    components. ANY symlink below root is refused, including one whose target
    is inside the project: ``os.replace`` would silently convert a
    symlink-based install into a stale regular-file copy.
    """
    try:
        rel_parts = target.relative_to(root).parts
    except ValueError:
        rel_parts = target.parts
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return cur
    return None


def _probe_writable(path: Path) -> None:
    """Raise ``OSError`` unless ``path``'s parent dir can be written to.

    Run for EVERY target before the first real write so an unwritable
    directory aborts the upgrade atomically instead of leaving the script half
    repaired and the settings (load-bearing #3801) half untouched.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=".tortoise-probe")
    os.close(fd)
    os.unlink(name)


def _preflight_dir_probe(target: Path) -> str | None:
    """Write-free check that ``target.parent`` can exist and be written to.

    Walks up to the nearest existing ancestor; refuses if that ancestor is
    not a directory (e.g. ``GROK_HOME=/dev/null``) or is not writable.
    Safe to run during ``dry_run=True`` because it creates nothing.
    """
    d = target.parent
    anc = d
    while not anc.exists() and not anc.is_symlink() and anc != anc.parent:
        anc = anc.parent
    if not anc.is_dir():
        return f"cannot write {d}: {anc} is not a directory"
    probe = d if (d.exists() or d.is_symlink()) else anc
    if not os.access(probe, os.W_OK):
        return f"cannot write {d}: directory is not writable"
    return None


class _GrokJsonCompatError(Exception):
    """Internal signal for JSON constructs rejected by Grok's ``serde_json`` parser."""


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _is_hex4(text: str, start: int) -> bool:
    return (
        start + 4 <= len(text)
        and all(ch in _HEX_DIGITS for ch in text[start:start + 4])
    )


def _grok_raw_json_scan_refusal(text: str) -> str | None:
    """Single-pass raw JSON scan catching defects lost after Python dict decoding.

    Detects nesting beyond ``serde_json``'s default recursion limit and UTF-16
    lone surrogates (including inside earlier duplicate-key values discarded by
    ``json.loads``) without allocating a deep AST.
    """
    surrogate_err: str | None = None
    in_string = False
    escape = False
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if escape:
                escape = False
                if ch == "u" and _is_hex4(text, i + 1):
                    code = int(text[i + 1:i + 5], 16)
                    if 0xD800 <= code <= 0xDBFF:
                        if (
                            text[i + 5:i + 7] == "\\u"
                            and _is_hex4(text, i + 7)
                            and 0xDC00 <= int(text[i + 7:i + 11], 16) <= 0xDFFF
                        ):
                            i += 11
                            continue
                        if surrogate_err is None:
                            surrogate_err = (
                                "contains an invalid UTF-16 lone surrogate string, "
                                "which Grok Build rejects"
                            )
                        i += 5
                        continue
                    if 0xDC00 <= code <= 0xDFFF:
                        if surrogate_err is None:
                            surrogate_err = (
                                "contains an invalid UTF-16 lone surrogate string, "
                                "which Grok Build rejects"
                            )
                        i += 5
                        continue
                    i += 5
                    continue
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > _GROK_JSON_MAX_DEPTH:
                return f"exceeds Grok Build JSON nesting limit ({_GROK_JSON_MAX_DEPTH})"
        elif ch in "}]":
            depth -= 1
        i += 1
    return surrogate_err


def _parse_grok_settings_bytes(
    path: Path,
    raw: bytes,
) -> tuple[dict | None, str | None, str | None]:
    """Decode and validate raw Grok Build JSON hook file bytes."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"{path} is not valid UTF-8 — refusing to touch it", "unreadable-settings"

    def _parse_constant(_c: str) -> float:
        raise _GrokJsonCompatError(
            "contains a non-finite JSON number (NaN/Infinity), which Grok Build rejects"
        )

    def _parse_float(s: str) -> float:
        val = float(s)
        if not math.isfinite(val):
            raise _GrokJsonCompatError(
                "contains a non-finite JSON number (NaN/Infinity), which Grok Build rejects"
            )
        return val

    def _parse_int(s: str) -> int | float:
        if s == "-0":
            return -0.0
        val = int(s)
        if val < _GROK_I64_MIN or val > _GROK_U64_MAX:
            try:
                as_f = float(val)
            except OverflowError as exc:
                raise _GrokJsonCompatError(
                    "contains an out-of-range JSON number, which Grok Build rejects"
                ) from exc
            if not math.isfinite(as_f):
                raise _GrokJsonCompatError(
                    "contains an out-of-range JSON number, which Grok Build rejects"
                )
        return val

    raw_compat = _grok_raw_json_scan_refusal(text)
    if raw_compat is not None and "nesting limit" in raw_compat:
        return None, f"{path} {raw_compat}", "settings-unreadable-entry"
    try:
        data = json.loads(
            text,
            parse_int=_parse_int,
            parse_float=_parse_float,
            parse_constant=_parse_constant,
        )
    except _GrokJsonCompatError as e:
        return None, f"{path} {e}", "settings-unreadable-entry"
    except ValueError:
        return None, f"{path} is not valid JSON — refusing to touch it", "unreadable-settings"
    except MemoryError:
        raise
    except Exception as e:
        return (
            None,
            f"{path} could not be parsed as JSON ({e.__class__.__name__}) — refusing to touch it",
            "unreadable-settings",
        )
    if raw_compat is not None:
        return None, f"{path} {raw_compat}", "settings-unreadable-entry"
    if not isinstance(data, dict):
        return None, f"{path} top level is not a JSON object — refusing to touch it", "unreadable-settings"
    return data, None, None


def _load_grok_settings(
    path: Path | None,
) -> tuple[dict | None, str | None, str | None]:
    """Load a Grok Build JSON hook file preserving ``serde_json 1.0.149`` rejections.

    Returns ``(data, error, finding_kind)`` — never raises.  Unlike the generic
    ``_load_settings``, validates raw tokens before duplicate keys collapse,
    rejects non-finite floats and ``f64``-overflowing integers during decode,
    and decodes integer ``-0`` as ``-0.0`` so ``timeout: -0`` fails integer
    validation just as it does in Grok Build.
    """
    if path is None or not path.exists():
        return {}, None, None
    if not path.is_file():
        return None, f"{path} is not a regular file — refusing to touch it", "unreadable-settings"
    try:
        raw = path.read_bytes()
    except OSError as e:
        return (
            None,
            f"{path} could not be read ({e.__class__.__name__}) — refusing to touch it",
            "unreadable-settings",
        )
    return _parse_grok_settings_bytes(path, raw)


def _grok_json_compat_refusal(obj: object) -> str | None:
    """Reject JSON values accepted by Python but rejected by Grok's ``serde_json`` parser.

    Checks the entire document (including foreign top-level keys and unknown
    events) for non-finite floats, out-of-range numbers that overflow ``f64``,
    UTF-16 lone surrogates in keys or string values, and nesting beyond
    ``serde_json``'s default recursion limit.
    """
    stack: list[tuple[object, int]] = [
        (obj, 1 if isinstance(obj, (dict, list)) else 0),
    ]
    while stack:
        cur, depth = stack.pop()
        if isinstance(cur, dict):
            if depth > _GROK_JSON_MAX_DEPTH:
                return f"exceeds Grok Build JSON nesting limit ({_GROK_JSON_MAX_DEPTH})"
            for k, v in cur.items():
                if isinstance(k, str):
                    try:
                        k.encode("utf-8")
                    except UnicodeEncodeError:
                        return "contains an invalid UTF-16 lone surrogate string, which Grok Build rejects"
                stack.append((v, depth + 1 if isinstance(v, (dict, list)) else depth))
        elif isinstance(cur, list):
            if depth > _GROK_JSON_MAX_DEPTH:
                return f"exceeds Grok Build JSON nesting limit ({_GROK_JSON_MAX_DEPTH})"
            for item in cur:
                stack.append((item, depth + 1 if isinstance(item, (dict, list)) else depth))
        elif isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError:
                return "contains an invalid UTF-16 lone surrogate string, which Grok Build rejects"
        elif isinstance(cur, float):
            if not math.isfinite(cur):
                return "contains a non-finite JSON number (NaN/Infinity), which Grok Build rejects"
        elif isinstance(cur, int) and not isinstance(cur, bool):
            if cur < _GROK_I64_MIN or cur > _GROK_U64_MAX:
                try:
                    as_float = float(cur)
                except OverflowError:
                    return "contains an out-of-range JSON number, which Grok Build rejects"
                if not math.isfinite(as_float):
                    return "contains an out-of-range JSON number, which Grok Build rejects"
    return None


# ── detection ───────────────────────────────────────────────────────────


def _grok_matcher_group_refusal(data: dict) -> str | None:
    """Validate Grok Build's nested ``MatcherGroup`` hook file schema.

    Mirrors ``xai-grok-hooks/src/config.rs`` (``HooksMap::assemble`` with
    ``GroupErrorPolicy::Fail`` and ``RawHandler`` serde deserialization):
    whole-document ``serde_json`` incompatibilities are rejected before
    filtering, explicit ``"hooks": null`` is rejected, unknown event names are
    skipped before group deserialization, all ``RawHandler`` fields are
    type-checked independently of ``type``, and ``timeout: 0`` is accepted as
    the event default while negative, boolean, floating-point, and
    ``u64``-overflowing values are refused. Unknown string ``type`` values are
    preserved because upstream ``build_specs`` rejects only that handler and
    continues loading valid siblings.
    """
    compat_err = _grok_json_compat_refusal(data)
    if compat_err is not None:
        return compat_err
    if "hooks" not in data:
        return None
    hooks = data["hooks"]
    if not isinstance(hooks, dict):
        return '"hooks" is not a JSON object'
    for event, groups in hooks.items():
        if event not in _GROK_KNOWN_EVENT_KEYS:
            continue
        if not isinstance(groups, list):
            return f'"{event}" entries are not a list'
        for g_idx, group in enumerate(groups):
            if not isinstance(group, dict):
                return f'a "{event}" matcher group at index {g_idx} is not a JSON object'
            if "matcher" in group and group["matcher"] is not None and not isinstance(
                group["matcher"], str
            ):
                return f'a "{event}" matcher must be a string or null'
            handlers = group.get("hooks")
            if not isinstance(handlers, list):
                return (
                    f'a "{event}" entry at index {g_idx} is missing the nested "hooks" list '
                    "required by Grok Build"
                )
            for h_idx, handler in enumerate(handlers):
                if not isinstance(handler, dict):
                    return f'a "{event}" handler at index {g_idx}.{h_idx} is not a JSON object'
                htype = handler.get("type")
                if not isinstance(htype, str):
                    return (
                        f'a "{event}" handler at index {g_idx}.{h_idx} is missing '
                        'string "type"'
                    )
                if "command" in handler and handler["command"] is not None and not isinstance(
                    handler["command"], str
                ):
                    return f'a "{event}" handler "command" must be a string or null'
                if isinstance(handler.get("command"), str) and "\x00" in handler["command"]:
                    return (
                        f'a "{event}" handler at index {g_idx}.{h_idx} has a NUL '
                        'byte in "command"'
                    )
                if "url" in handler and handler["url"] is not None and not isinstance(
                    handler["url"], str
                ):
                    return f'a "{event}" handler "url" must be a string or null'
                if isinstance(handler.get("url"), str) and "\x00" in handler["url"]:
                    return (
                        f'a "{event}" handler at index {g_idx}.{h_idx} has a NUL '
                        'byte in "url"'
                    )
                if "timeout" in handler and handler["timeout"] is not None:
                    timeout = handler["timeout"]
                    if (
                        isinstance(timeout, bool)
                        or not isinstance(timeout, int)
                        or timeout < 0
                        or timeout > _GROK_U64_MAX
                    ):
                        return f'a "{event}" handler "timeout" must be an unsigned 64-bit integer'
                if "env" in handler and handler["env"] is not None:
                    env = handler["env"]
                    if not isinstance(env, dict) or not all(
                        isinstance(k, str) and isinstance(v, str)
                        for k, v in env.items()
                    ):
                        return f'a "{event}" handler "env" must map strings to strings'
                    if any("\x00" in k or "\x00" in v for k, v in env.items()):
                        return (
                            f'a "{event}" handler at index {g_idx}.{h_idx} has a NUL '
                            'byte in "env"'
                        )
                if htype == "command":
                    cmd = handler.get("command")
                    if not isinstance(cmd, str) or not cmd.strip():
                        return f'a "{event}" command handler needs a non-empty "command"'
                elif htype == "http":
                    url = handler.get("url")
                    if not isinstance(url, str) or not url.strip():
                        return f'a "{event}" http handler needs a non-empty "url"'
    return None


def _is_unconditional_grok_matcher(entry: object) -> bool:
    """True when a Grok Build ``MatcherGroup`` matches unconditionally.

    Mirrors ``xai-grok-hooks/src/matcher.rs``: absent, ``null``, ``""``, and
    ``"*"`` compile to ``MatcherKind::All``.
    """
    if not isinstance(entry, dict):
        return False
    matcher = entry.get("matcher")
    return matcher is None or matcher in ("", "*")


def _merge_owned_companion_handler_configs(
    handlers: list[dict],
    expected_command: str,
) -> tuple[dict | None, str | None]:
    """Merge compatible config fields across owned companion handlers.

    Returns ``(merged_handler, None)`` when all non-null handler fields agree
    (unioning disjoint ``env`` keys), or ``(None, conflict_reason)`` when two
    owned handlers carry incompatible values so callers refuse rather than
    silently discarding user settings.
    """
    merged: dict = {"type": "command", "command": expected_command}
    merged_env: dict[str, str] = {}
    saw_env_dict = False
    for handler in handlers:
        for k, v in handler.items():
            if k in ("type", "command") or v is None:
                continue
            if k == "env":
                saw_env_dict = True
                for ek, ev in v.items():
                    if ek in merged_env and merged_env[ek] != ev:
                        return (
                            None,
                            f'conflicting "env" value for {ek!r}',
                        )
                    merged_env[ek] = ev
            else:
                if k in merged and merged[k] != v:
                    if k == "timeout":
                        return (
                            None,
                            f'conflicting "timeout" values ({merged[k]!r} vs {v!r})',
                        )
                    return (
                        None,
                        f"conflicting {k!r} values",
                    )
                merged[k] = v
    if merged_env:
        merged["env"] = merged_env
    elif saw_env_dict:
        merged["env"] = {}
    return merged, None


def _dir_contains_hooks_dir(dir_path: str, target_parents: set[str]) -> bool:
    """True when ``dir_path`` is an ancestor of (or equal to) a hooks dir."""
    try:
        c_real = os.path.normpath(os.path.realpath(dir_path))
    except (OSError, UnicodeEncodeError, ValueError):
        c_real = os.path.normpath(dir_path)
    c_norm = os.path.normpath(dir_path)
    if c_real == "/" or c_norm == "/":
        return True
    for tp in target_parents:
        tp_norm = os.path.normpath(tp)
        try:
            tp_real = os.path.normpath(os.path.realpath(tp))
        except (OSError, UnicodeEncodeError, ValueError):
            tp_real = tp_norm
        for cand in (c_real, c_norm):
            prefix = cand.rstrip("/") + "/"
            if tp_real == cand or tp_real.startswith(prefix):
                return True
            if tp_norm == cand or tp_norm.startswith(prefix):
                return True
    return False


def _recorded_companion_overlap_refusal(
    layout: HarnessLayout,
    root: Path,
    primary_root: Path | None,
    home: Path | None,
) -> str:
    """Overlap refusal for the default/recorded companion roots beyond the primary one.

    Removal visits every candidate root (~/.grok default plus ledger-recorded
    custom roots); a status/install/upgrade check that only looks at the
    primary root reports clean for a state removal refuses.
    """
    companion = layout.companion
    if companion is None or home is None:
        return ""
    candidates: list[Path] = []
    try:
        default_home = Path(home).expanduser()
        if default_home.is_absolute():
            with contextlib.suppress(OSError, RuntimeError):
                default_home = default_home.resolve(strict=True)
            if ".." not in default_home.parts:
                candidates.append(default_home / companion.root_home_default)
    except (RuntimeError, OSError, UnicodeEncodeError, ValueError):
        pass
    recorded, rec_err = _read_recorded_companion_roots(home)
    if rec_err is None:
        candidates.extend(recorded)
    for cand in candidates:
        if primary_root is not None and cand == primary_root:
            continue
        overlap = _companion_overlap_refusal(layout, root, cand, home=home)
        if overlap:
            return f"{overlap} (via companion root {cand})"
    return ""


def _secondary_companion_findings(
    layout: HarnessLayout,
    root: Path,
    companion_root: Path,
    *,
    home: Path | None = None,
    overlap_home: Path | None = None,
) -> list[Finding]:
    """Findings for secondary companion roots and discoverable referencing copies."""
    companion = layout.companion
    if companion is None:
        return []
    if overlap_home is None:
        overlap_home = (
            home if home is not None else _real_home_for_companion_root(layout, root)
        )
    findings: list[Finding] = []
    secondary_roots: list[Path] = []
    recorded_roots: list[Path] = []
    if overlap_home is not None:
        try:
            dh: Path | None = Path(overlap_home).expanduser()
        except (RuntimeError, OSError, UnicodeEncodeError, ValueError):
            dh = None
        if dh is not None and dh.is_absolute():
            with contextlib.suppress(OSError, RuntimeError):
                dh = dh.resolve(strict=True)
            if ".." not in dh.parts:
                secondary_roots.append(dh / companion.root_home_default)
        recorded_roots, rec_err = _read_recorded_companion_roots(overlap_home)
        if rec_err is None:
            secondary_roots.extend(recorded_roots)
    seen_roots: set[str] = {os.path.normpath(str(companion_root))}
    seen_comp_keys: set[tuple[int, int, str]] = set()
    _primary_key = _companion_hardlink_entry_key(
        companion.registration_path(companion_root)
    )
    if _primary_key is not None:
        seen_comp_keys.add(_primary_key)
    refusal_kinds = frozenset({
        "settings-unreadable-entry",
        "not-a-regular-file",
        "unreadable-settings",
        "symlinked-settings",
    })
    for sec_root in secondary_roots:
        sec_norm = os.path.normpath(str(sec_root))
        if sec_norm in seen_roots or _same_dir_path(sec_root, companion_root):
            continue
        seen_roots.add(sec_norm)
        sec_comp = companion.registration_path(sec_root)
        # A dotfiles symlink resolving to the same companion entry the primary
        # root already covers is not a second registration.
        sec_key = _companion_hardlink_entry_key(sec_comp)
        if sec_key is not None:
            if sec_key in seen_comp_keys:
                continue
            seen_comp_keys.add(sec_key)
        sec_state, _sec_detail = _companion_path_state(sec_root, sec_comp)
        if sec_state == "non_dir_ancestor":
            continue
        has_sec_reg = os.path.lexists(sec_comp)
        if not has_sec_reg:
            with contextlib.suppress(OSError, ValueError):
                disc_state, _disc_detail = _companion_dir_discoverability(
                    sec_comp,
                    file_present=False,
                    follow_dir_symlink=(sec_state == "symlink"),
                )
                has_sec_reg = disc_state in (
                    "wrong_case", "duplicate", "unreadable",
                )
            if not has_sec_reg and sec_state != "symlink":
                # A registration-less root can still carry a corrupt target
                # lock that removal refuses.
                if os.path.lexists(
                    sec_root / COMPANION_TARGET_LOCK_NAME
                ):
                    _sec_tlock, _sec_tlock_err = (
                        _resolve_companion_target_lock_path(
                            sec_root, create=False,
                        )
                    )
                    if _sec_tlock_err is not None:
                        findings.append(Finding(
                            "unreadable-settings", _sec_tlock_err,
                            blocking=True, source="companion",
                        ))
                continue
        has_sec_lock = os.path.lexists(sec_root / COMPANION_TARGET_LOCK_NAME)
        if has_sec_reg or has_sec_lock:
            _sec_tlock, sec_tlock_err = _resolve_companion_target_lock_path(
                sec_root, create=False,
            )
            if sec_tlock_err is not None:
                findings.append(Finding(
                    "unreadable-settings",
                    sec_tlock_err,
                    blocking=True,
                    source="companion",
                ))
        for sec_finding in _companion_settings_findings(
            layout, root, sec_root, home=home, _include_secondary=False,
        ):
            if sec_finding.kind not in refusal_kinds:
                continue
            if sec_finding.kind == "symlinked-settings" and not has_sec_reg:
                continue
            findings.append(sec_finding)
    cand_roots = [companion_root, *secondary_roots]
    covered_keys: set[tuple[int, int, str]] = set()
    for cr in cand_roots:
        cp = companion.registration_path(cr)
        key = _companion_hardlink_entry_key(cp)
        if key is not None:
            covered_keys.add(key)
        try:
            cstate, _cdetail = _companion_path_state(cr, cp)
        except OSError:
            cstate = "absent"
        if cstate == "absent":
            with contextlib.suppress(OSError, ValueError):
                dstate, ddetail = _companion_dir_discoverability(
                    cp, file_present=False,
                )
                if dstate == "wrong_case":
                    wkey = _companion_hardlink_entry_key(cp.parent / str(ddetail))
                    if wkey is not None:
                        covered_keys.add(wkey)
    ref_files = _companion_discoverable_referencing_files(
        layout, root, overlap_home, layout.scripts,
        extra_roots=[r for r in cand_roots],
        covered_entries=covered_keys,
        require_unreadable=True,
        recorded_roots=recorded_roots,
    )
    if ref_files:
        findings.append(Finding(
            "settings-unreadable-entry",
            f"discoverable Grok hook file(s) {', '.join(ref_files)} still reference "
            "Tortoise hook script(s) — removal or upgrade would leave active "
            "registrations (or duplicate invocations); remove or update those "
            "file(s) manually, then re-run",
            blocking=True,
            source="companion",
        ))
    return findings


def _companion_settings_findings(
    layout: HarnessLayout,
    root: Path,
    companion_root: Path,
    *,
    home: Path | None = None,
    _include_secondary: bool = True,
) -> list[Finding]:
    """Drift findings for ``layout.companion`` (e.g. ``$GROK_HOME/hooks/tortoise.json``)."""
    companion = layout.companion
    assert companion is not None
    comp_path = companion.registration_path(companion_root)
    findings: list[Finding] = []
    overlap_home = (
        home if home is not None else _real_home_for_companion_root(layout, root)
    )
    overlap = _companion_overlap_refusal(
        layout, root, companion_root, home=overlap_home,
    )
    if overlap:
        findings.append(Finding("not-a-regular-file", overlap, source="companion"))
        return findings
    recorded_overlap = _recorded_companion_overlap_refusal(
        layout, root, companion_root, overlap_home,
    )
    if recorded_overlap:
        findings.append(Finding(
            "not-a-regular-file", recorded_overlap, source="companion",
        ))
        return findings
    if overlap_home is not None:
        try:
            default_home = Path(overlap_home).expanduser()
        except (RuntimeError, OSError, UnicodeEncodeError, ValueError):
            default_home = None
        if default_home is not None:
            with contextlib.suppress(OSError, RuntimeError):
                default_home = default_home.resolve(strict=True)
        default_root = (
            default_home / companion.root_home_default
            if default_home is not None else None
        )
        needs_record, ledger_err = _preflight_record_companion_root(
            overlap_home, companion_root,
            default_root if default_root is not None else Path("/nonexistent-default"),
        )
        if ledger_err is not None:
            findings.append(Finding(
                "unreadable-settings", ledger_err, blocking=True, source="companion",
            ))
        elif needs_record:
            findings.append(Finding(
                "missing-companion-root-record",
                f"custom Grok companion root {companion_root} is not recorded in "
                f"{overlap_home / COMPANION_ROOTS_RELPATH} — run "
                "`tortoise hooks upgrade` so removal cleans it even with "
                "$GROK_HOME unset",
                blocking=True,
                source="companion",
            ))
    state, detail = _companion_path_state(companion_root, comp_path)
    if state == "symlink":
        findings.append(Finding(
            "symlinked-settings",
            f"{detail} is a symlink — Grok Build rejects symlinked hook paths "
            "and upgrade leaves symlinks untouched",
            blocking=True,
            source="companion",
        ))
        return findings
    if state == "non_dir_ancestor":
        findings.append(Finding(
            "not-a-regular-file",
            f"{comp_path} cannot exist: {detail} is not a directory — "
            "point $GROK_HOME at a directory or unset it",
            source="companion",
        ))
        return findings
    if state == "error":
        findings.append(Finding(
            "unreadable-settings",
            str(detail),
            source="companion",
        ))
        return findings
    if _include_secondary:
        _tlock, target_lock_err = _resolve_companion_target_lock_path(
            companion_root, create=True,
        )
        if target_lock_err is not None:
            findings.append(Finding(
                "unreadable-settings",
                target_lock_err,
                blocking=True,
                source="companion",
            ))
    disc_state, disc_detail = _companion_dir_discoverability(
        comp_path, file_present=(state == "present"),
    )
    if disc_state == "unreadable":
        findings.append(Finding(
            "unreadable-settings",
            str(disc_detail),
            source="companion",
        ))
        return findings
    if disc_state == "duplicate":
        findings.append(Finding(
            "settings-unreadable-entry",
            _companion_duplicate_message(comp_path, disc_detail),
            source="companion",
        ))
        return findings
    wrong_name: str | None = None
    comp_src_path = comp_path
    if disc_state == "wrong_case":
        wrong_name = str(disc_detail)
        comp_src_path = comp_path.parent / wrong_name
        leaf = _companion_leaf_refusal(comp_src_path)
        if leaf is not None:
            kind, detail = leaf
            findings.append(Finding(
                kind, detail,
                blocking=True,
                source="companion",
            ))
            return findings
    if state == "present" or wrong_name is not None:
        try:
            st = os.lstat(comp_src_path)
        except OSError as e:
            findings.append(Finding(
                "unreadable-settings",
                f"cannot inspect {comp_src_path} ({e.__class__.__name__}: {e})",
                source="companion",
            ))
            return findings
        if not stat.S_ISREG(st.st_mode):
            findings.append(Finding(
                "not-a-regular-file",
                f"{comp_src_path} exists and is not a regular file",
                source="companion",
            ))
            return findings
        if st.st_nlink > 1:
            extra_dirs, extra_files, unreadable_sources = _known_companion_hooks_sources(
                layout, root, overlap_home,
            )
            sib_aliases = _companion_discoverable_hardlink_aliases(
                comp_src_path,
                st,
                extra_dirs=extra_dirs,
                extra_files=extra_files,
                unreadable_sources=unreadable_sources,
            )
            if sib_aliases:
                findings.append(Finding(
                    "settings-unreadable-entry",
                    f"{comp_src_path} shares a hard-link inode with discoverable Grok "
                    f"hook file(s) {', '.join(sib_aliases)} — removing or rewriting "
                    f"{comp_src_path.name} would leave those alias(es) active; unlink or "
                    "remove them manually",
                    source="companion",
                ))
                return findings
            findings.append(Finding(
                "settings-hardlinked",
                f"{comp_src_path} has hard-link aliases (st_nlink={st.st_nlink}) — "
                "Grok Build sandbox rejects hard-linked hook files; run "
                "`tortoise hooks upgrade` to rewrite atomically",
                source="companion",
            ))
    comp_data, comp_error, comp_err_kind = _load_grok_settings(comp_src_path)
    if comp_error is not None:
        findings.append(Finding(
            comp_err_kind or "unreadable-settings",
            comp_error,
            source="companion",
        ))
        return findings
    data = comp_data or {}
    refusal = _grok_matcher_group_refusal(data)
    if refusal is not None:
        findings.append(Finding(
            "settings-unreadable-entry",
            f"{comp_path} {refusal}",
            source="companion",
        ))
        return findings
    if wrong_name is not None:
        if (
            not _is_grok_discoverable_json_name(wrong_name)
            and _companion_has_foreign_handlers(
                layout, comp_data or {}, root, comp_path,
            )
        ):
            findings.append(Finding(
                "settings-unreadable-entry",
                f"{comp_src_path} uses non-canonical filename casing "
                f"({disc_detail!r}) and holds handlers Tortoise did not write — "
                f"renaming it to {comp_path.name!r} would make them discoverable "
                "by Grok Build; move the foreign entries to a separate file, "
                "then run `tortoise hooks upgrade`",
                source="companion",
            ))
        else:
            findings.append(Finding(
                "settings-case-mismatch",
                f"{comp_src_path} uses non-canonical filename "
                f"casing ({disc_detail!r}) — Grok Build discovery requires lowercase "
                f"'.json'; run `tortoise hooks upgrade` to rename to {comp_path.name!r}",
                source="companion",
            ))
    comp_hooks = data.get("hooks") or {}
    for spec in layout.scripts:
        if (spec.optional_on_upgrade
                and not (layout.hooks_root(root) / spec.name).exists()
                and not (layout.hooks_root(root) / spec.name).is_symlink()):
            continue
        aliases = companion.event_aliases_for(spec.event)
        if not aliases:
            continue
        canonical_event = aliases[0]
        try:
            expected_command = _companion_spec_command(layout, spec, root)
        except ValueError as e:
            findings.append(Finding(
                "settings-unreadable-entry",
                str(e),
                script=spec.name,
                event=canonical_event,
                source="companion",
            ))
            continue
        unconditional_ours: list[tuple[str, dict]] = []
        restricted_ours: list[tuple[str, dict, str]] = []
        ambiguous_ours: list[dict] = []
        for ev_key in aliases:
            entries = comp_hooks.get(ev_key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                matched, ambiguous = _companion_entry_handlers(
                    entry, expected_command, spec, layout, root,
                    source_dir=comp_path.parent,
                )
                if ambiguous:
                    ambiguous_ours.extend(ambiguous)
                if not matched:
                    continue
                if _is_unconditional_grok_matcher(entry):
                    for inner in matched:
                        unconditional_ours.append((ev_key, inner))
                else:
                    matcher_val = str(entry.get("matcher"))
                    for inner in matched:
                        restricted_ours.append((ev_key, inner, matcher_val))
        all_owned = [
            *(inner for _, inner in unconditional_ours),
            *(inner for _, inner, _ in restricted_ours),
        ]
        if ambiguous_ours:
            findings.append(Finding(
                "settings-unreadable-entry",
                f"{canonical_event} in {comp_path} invokes {spec.name} inside "
                "a compound or wrapped command — split it into separate "
                "handlers so Tortoise can manage its registration safely",
                script=spec.name,
                event=canonical_event,
                source="companion",
            ))
            continue
        if len(all_owned) > 1:
            _merged, conflict = _merge_owned_companion_handler_configs(
                all_owned, expected_command,
            )
            if conflict is not None:
                findings.append(Finding(
                    "settings-unreadable-entry",
                    f"{canonical_event} in {comp_path} has multiple entries for "
                    f"{spec.name} with {conflict} — resolve the duplicate "
                    "manually before upgrading",
                    script=spec.name,
                    event=canonical_event,
                    source="companion",
                ))
                continue
        if not unconditional_ours:
            if restricted_ours:
                ev_key, _inner, matcher_val = restricted_ours[0]
                findings.append(Finding(
                    "missing-hook-entry",
                    f"{ev_key} in {comp_path} only invokes {spec.name} under "
                    f"restrictive matcher {matcher_val!r} — Grok Build tests "
                    f"matchers on {canonical_event} and may skip capture",
                    script=spec.name, event=canonical_event, source="companion",
                ))
            else:
                findings.append(Finding(
                    "missing-hook-entry",
                    f"no {canonical_event} hook entry in {comp_path} (expected "
                    f'{{"hooks": [{{"type": "command", "command": {expected_command!r}}}]}})',
                    script=spec.name, event=canonical_event, source="companion",
                ))
            continue
        if len(all_owned) > 1:
            findings.append(Finding(
                "settings-duplicate-entry",
                f"{canonical_event} in {comp_path} has {len(all_owned)} "
                f"entries invoking {spec.name} across aliases/matchers — "
                "Grok Build can execute duplicates when matchers differ; "
                "run `tortoise hooks upgrade` to consolidate",
                script=spec.name,
                event=canonical_event,
                source="companion",
            ))
        for ev_key, inner in unconditional_ours:
            if inner.get("command") != expected_command:
                findings.append(Finding(
                    "settings-stale-command",
                    f"{ev_key} entry for {spec.name} in {comp_path} runs "
                    f"{inner.get('command')!r}; expected {expected_command!r}",
                    script=spec.name, event=ev_key, source="companion",
                ))
    # Our script referenced under any OTHER known Grok event (e.g. Stop) is a
    # state removal refuses; status must not report it clean.
    for spec in layout.scripts:
        mapped = set(companion.event_aliases_for(spec.event))
        if not mapped:
            continue
        try:
            expected_command = _companion_spec_command(layout, spec, root)
        except ValueError:
            continue
        for other_ev in sorted(comp_hooks):
            if other_ev not in _GROK_KNOWN_EVENT_KEYS or other_ev in mapped:
                continue
            entries = comp_hooks.get(other_ev)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                exclusive, ambiguous = _companion_entry_handlers(
                    entry, expected_command, spec, layout, root,
                    source_dir=comp_path.parent,
                )
                if exclusive or ambiguous:
                    findings.append(Finding(
                        "settings-unreadable-entry",
                        f"{comp_path} also references {spec.name} under "
                        f"{other_ev} — remove that entry manually",
                        script=spec.name,
                        event=other_ev,
                        source="companion",
                    ))
                    break
    if _include_secondary:
        findings.extend(_secondary_companion_findings(
            layout, root, companion_root, home=home, overlap_home=overlap_home,
        ))
    return findings

def _merge_companion_settings(
    layout: HarnessLayout,
    data: dict,
    actions: list[str],
    root: Path,
    comp_path: Path,
    *,
    skip_missing_specs: frozenset[str] = frozenset(),
) -> bool:
    """Merge nested MatcherGroup entries into ``layout.companion``'s document."""
    companion = layout.companion
    assert companion is not None
    changed = False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    for spec in layout.scripts:
        if spec.name in skip_missing_specs:
            continue
        aliases = companion.event_aliases_for(spec.event)
        if not aliases:
            continue
        canonical_event = aliases[0]
        expected_command = _companion_spec_command(layout, spec, root)
        # Pass 1: collect and validate ALL owned handler configs before mutating.
        mapped = set(aliases)
        for other_ev in sorted(hooks):
            if other_ev not in _GROK_KNOWN_EVENT_KEYS or other_ev in mapped:
                continue
            other_entries = hooks.get(other_ev)
            if not isinstance(other_entries, list):
                continue
            for entry in other_entries:
                other_exc, other_amb = _companion_entry_handlers(
                    entry, expected_command, spec, layout, root,
                    source_dir=comp_path.parent,
                )
                if other_exc or other_amb:
                    raise ValueError(
                        f"{comp_path} also references {spec.name} under "
                        f"{other_ev} — remove that entry manually"
                    )
        all_owned: list[dict] = []
        for ev_key in aliases:
            entries = hooks.get(ev_key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                exclusive, ambiguous = _companion_entry_handlers(
                    entry, expected_command, spec, layout, root,
                    source_dir=comp_path.parent,
                )
                if ambiguous:
                    raise ValueError(
                        f"{comp_path} invokes {spec.name} in {canonical_event} "
                        "inside a compound or wrapped command — split it into "
                        "separate handlers before running Tortoise"
                    )
                all_owned.extend(exclusive)
        merged_handler: dict | None = None
        if all_owned:
            merged_handler, conflict = _merge_owned_companion_handler_configs(
                all_owned, expected_command,
            )
            if conflict is not None:
                raise ValueError(
                    f"{comp_path} has multiple {canonical_event} entries for "
                    f"{spec.name} with {conflict} — resolve manually"
                )
        # Pass 2: consolidate to one unconditional owned handler, preserving foreign siblings.
        kept_unconditional: tuple[str, dict] | None = None
        for ev_key in aliases:
            entries = hooks.get(ev_key)
            if not isinstance(entries, list):
                continue
            kept_entries: list = []
            list_changed = False
            for entry in entries:
                matched, _ambiguous = _companion_entry_handlers(
                    entry, expected_command, spec, layout, root,
                    source_dir=comp_path.parent,
                )
                if not matched:
                    kept_entries.append(entry)
                    continue
                children = entry.get("hooks")
                if _is_unconditional_grok_matcher(entry):
                    if kept_unconditional is None:
                        kept_unconditional = (ev_key, matched[0])
                        if len(matched) > 1 and isinstance(children, list):
                            extras = matched[1:]
                            remaining = [
                                child for child in children
                                if not any(child is mine for mine in extras)
                            ]
                            kept_entries.append({**entry, "hooks": remaining})
                            actions.append(
                                f"settings: removed duplicate {ev_key} entry for "
                                f"{spec.name} in {comp_path}"
                            )
                            list_changed = True
                            changed = True
                        else:
                            kept_entries.append(entry)
                        continue
                    remaining = (
                        [child for child in children if not any(child is mine for mine in matched)]
                        if isinstance(children, list)
                        else []
                    )
                    if remaining:
                        kept_entries.append({**entry, "hooks": remaining})
                    actions.append(
                        f"settings: removed duplicate {ev_key} entry for "
                        f"{spec.name} in {comp_path}"
                    )
                    list_changed = True
                    changed = True
                    continue
                remaining = (
                    [child for child in children if not any(child is mine for mine in matched)]
                    if isinstance(children, list)
                    else []
                )
                if remaining:
                    kept_entries.append({**entry, "hooks": remaining})
                actions.append(
                    f"settings: removed {ev_key} entry for {spec.name} from "
                    f"restrictive matcher {entry.get('matcher')!r} in {comp_path}"
                )
                list_changed = True
                changed = True
            if list_changed:
                if kept_entries:
                    hooks[ev_key] = kept_entries
                else:
                    hooks.pop(ev_key, None)
        # Pass 3: write the merged handler configuration (preserving all compatible fields).
        if kept_unconditional is None:
            entries = hooks.get(canonical_event)
            if not isinstance(entries, list):
                entries = []
                hooks[canonical_event] = entries
            if merged_handler is not None:
                promoted = merged_handler
                actions.append(
                    f"settings: promoted {canonical_event} entry for {spec.name} "
                    f"to unconditional group in {comp_path}"
                )
            else:
                promoted = {"type": "command", "command": expected_command}
                actions.append(
                    f"settings: added {canonical_event} entry for {spec.name} in {comp_path}"
                )
            entries.append({"hooks": [promoted]})
            changed = True
            continue
        ev_key, inner = kept_unconditional
        assert merged_handler is not None
        if inner != merged_handler:
            old_cmd = inner.get("command")
            if old_cmd != expected_command:
                actions.append(
                    f"settings: repaired {ev_key} command for {spec.name} "
                    f"in {comp_path} ({old_cmd!r} -> {expected_command!r})"
                )
            else:
                actions.append(
                    f"settings: preserved merged config for {ev_key} "
                    f"{spec.name} in {comp_path}"
                )
            inner.clear()
            inner.update(merged_handler)
            changed = True
    return changed


def detect_install(root: str | os.PathLike[str], harness: str = "claude",
                   *, home: Path | None = None,
                   ) -> list[Finding]:
    """Report drift between the shipped hooks and the install at ``root``.

    Read-only.  Returns ``[]`` for a current install; findings are ordered
    scripts-then-settings.  Never raises for a malformed user file — a
    malformed file is itself a finding.
    """
    layout = get_layout(harness)
    root = Path(root)
    findings: list[Finding] = []
    hooks_root = layout.hooks_root(root)

    # A symlinked hooks DIRECTORY (`.claude/hooks` → the repo's claude-hooks/)
    # is the natural dev install and tracks the source; upgrade refuses it, so
    # warn here or status/doctor would say "current" while upgrade refuses.
    dir_link = _symlink_in_path(root, hooks_root)
    if dir_link is not None:
        findings.append(Finding(
            "symlinked-install",
            f"{dir_link} is a symlink — upgrade leaves symlinked installs "
            "untouched (unlink it, or point --dir at the real install)",
            blocking=False,
        ))

    for spec in layout.scripts:
        artifacts = [(spec.name, spec.source)]
        if spec.windows_source is not None and spec.windows_name:
            artifacts.append((spec.windows_name, spec.windows_source))
        for script_name, source in artifacts:
            expected = read_hook_version(source)
            installed = hooks_root / script_name
            if installed.is_symlink() and not installed.exists():
                # A BROKEN symlink: `.exists()` follows the link, so it would fall
                # through to `missing-script` and the status hint would recommend
                # an `upgrade` that refuses (symlinks are never written through).
                findings.append(Finding(
                    "symlinked-script",
                    f"{installed} is a broken symlink — remove or re-point it; "
                    "upgrade leaves symlinks untouched",
                    script=script_name,
                ))
                continue
            if not installed.exists():
                if spec.optional_on_upgrade:
                    continue
                findings.append(Finding(
                    "missing-script",
                    f"{installed} is not installed",
                    script=script_name,
                ))
                continue
            if not installed.is_file():
                # A directory / FIFO / socket at the script path is drift, and
                # reading it (FIFO) could block — report without reading.
                findings.append(Finding(
                    "not-a-regular-file",
                    f"{installed} exists and is not a regular file",
                    script=script_name,
                ))
                continue
            if expected is None:
                # Repo defect (pinned by tests) — not this install's problem.
                continue
            if installed.is_symlink():
                # A symlink install tracks the source automatically and upgrade
                # deliberately leaves it alone — note it so `status`/`doctor` do
                # not imply an upgrade is possible.
                findings.append(Finding(
                    "symlinked-script",
                    f"{installed} is a symlink — upgrade leaves symlinked installs "
                    "untouched (it already tracks the source)",
                    script=script_name, blocking=False,
                ))
            if not os.access(installed, os.R_OK):
                findings.append(Finding(
                    "not-readable",
                    f"{installed} is not readable — chmod it so the hook can run",
                    script=script_name,
                ))
            if (_artifact_requires_exec_bit(script_name)
                    and not _has_owner_exec_bit(installed.stat().st_mode)):
                # The exec-bit check applies to symlinks too: `stat` follows the
                # link, and an unexecutable target cannot be run by the harness.
                # Upgrade cannot repair a symlink (it refuses them), so this kind
                # is manual — name the resolved target.
                if installed.is_symlink():
                    findings.append(Finding(
                        "not-executable-symlink",
                        f"{installed} resolves to {installed.resolve()}, which is "
                        "not executable — chmod +x that file",
                        script=script_name,
                    ))
                else:
                    findings.append(Finding(
                        "not-executable",
                        f"{installed} is not executable — the harness cannot run "
                        "it",
                        script=script_name,
                    ))
            found = read_hook_version(installed)
            if found is None:
                if not os.access(installed, os.R_OK):
                    pass  # already reported as `not-readable` above
                elif _looks_like_our_script(installed):
                    findings.append(Finding(
                        "unversioned-script",
                        f"{installed} carries no {HOOK_VERSION_TOKEN} marker "
                        f"(expected {expected}) — installed before #3795",
                        script=script_name,
                    ))
                else:
                    # A foreign hook at OUR path — upgrade refuses it, so flag it
                    # as manual rather than as a pre-#3795 Tortoise copy that
                    # `upgrade` can repair.
                    findings.append(Finding(
                        "foreign-script",
                        f"{installed} is not a Tortoise hook — move it aside to "
                        "let Tortoise install its own",
                        script=script_name,
                    ))
            elif found < expected:
                findings.append(Finding(
                    "stale-script",
                    f"{installed} is {HOOK_VERSION_TOKEN} {found}, "
                    f"current is {expected}",
                    script=script_name,
                ))
            elif found > expected:
                findings.append(Finding(
                    "ahead-script",
                    f"{installed} is {HOOK_VERSION_TOKEN} {found}, newer than "
                    f"this CLI's {expected} — not downgraded",
                    script=script_name, blocking=False,
                ))
            elif installed.read_bytes() != source.read_bytes():
                findings.append(Finding(
                    "modified-script",
                    f"{installed} marker matches ({found}) but its bytes differ "
                    "from the shipped hook (local edit) — upgrade backs it up "
                    "to .bak before restoring",
                    script=script_name,
                ))

    settings_path = layout.settings_path(root)
    if settings_path is None:
        return findings  # scripts-only harness — no settings half
    # A symlinked settings.json is invisible to the per-file reads (they follow
    # the link) but upgrade refuses it — note it so status/doctor do not
    # report clean while upgrade refuses.
    settings_link = _symlink_in_path(root, settings_path)
    if settings_link is not None:
        findings.append(Finding(
            "symlinked-settings",
            f"{settings_link} is a symlink — upgrade leaves symlinked "
            "installs untouched",
            blocking=False,
        ))
    data, error = _load_settings(settings_path, layout.hook_container)
    if error is not None:
        findings.append(Finding("unreadable-settings", error))
    else:
        findings.extend(_settings_findings(layout, data or {}, root))
    try:
        companion_root = _companion_root(layout, root, home)
    except ValueError as e:
        findings.append(Finding("unreadable-settings", str(e), source="companion"))
        companion_root = None
    if companion_root is not None:
        findings.extend(
            _companion_settings_findings(layout, root, companion_root, home=home)
        )
    return findings


def _grade_optional_artifact(installed: Path, source: Path,
                             harness: str) -> list[Finding]:
    """Grade a PRESENT-ONLY sibling artifact (Pi's read seam, #2119).

    ``[]`` when the file is absent — an optional seam that was never installed
    is not drift (see the call site).  When it IS present the classification is
    the same vocabulary :func:`detect_artifact_install` uses for the primary
    artifact, minus the checks that need ownership sniffing the optional half
    does not warrant: a stale/incompatible read seam is repaired by the same
    one command, so the finding only has to name it and say so.

    ⛔ "OWNERSHIP SNIFFING" IS NOT WHAT THE THREE STRUCTURAL CHECKS ARE
    (#11584 review, round 2). An earlier version of this docstring justified
    dropping them and they are NOT droppable — none needs ownership evidence,
    and each one changes the VERDICT a user acts on:

    * an UNREADABLE seam (``chmod 000``) fell through to the markerless branch,
      where ``read_hook_version`` and ``_looks_like_our_script`` both swallow the
      ``OSError`` — so a perfectly good Tortoise seam that merely lost its read
      bit was reported ``foreign-artifact``, whose advice is "move it aside",
      instead of the primary's ``not-readable`` ("chmod it");
    * a SYMLINK whose target is byte-identical graded ``[]`` — CLEAN — while
      ``tortoise install``/``upgrade`` refuse that same leaf through
      ``_symlink_escape``, so status said current and the repair said
      "Refusing: … resolves to … outside the install home". That is the #5351
      "advice the installer contradicts" class, which the primary's own comment
      spells out ("without this note `doctor` would recommend `tortoise install
      <harness>` for a command that refuses");
    * a BROKEN symlink graded ``not-a-regular-file`` ("is not a regular file")
      where the primary says "is a broken symlink — remove or re-point it".

    The ``-artifact`` kind names are SHARED with the primary on purpose: the
    manual-fix predicate (:func:`is_manual_fix`) then covers both artifacts
    with one entry, and a caller that groups by kind groups the pair together.
    """
    try:
        if not installed.exists() and not installed.is_symlink():
            return []
    except OSError:  # pragma: no cover - an unreadable parent is not our call
        return []
    findings: list[Finding] = []
    if installed.is_symlink() and not installed.exists():
        # `.exists()` follows the link, so a broken pointer would otherwise fall
        # through to `not-a-regular-file` and name the wrong shape and remedy.
        return [Finding(
            "symlinked-artifact",
            f"{installed} is a broken symlink — remove or re-point it",
            script=source.name,
        )]
    if not installed.is_file():
        return [Finding(
            "not-a-regular-file",
            f"{installed} exists and is not a regular file",
            script=source.name,
        )]
    expected = read_hook_version(source)
    if expected is None:
        return []  # repo defect (pinned by tests), not this install's problem
    if installed.is_symlink():
        # A note, never a reason to skip the version checks below: the grader
        # reads the RESOLVED bytes, and a symlink to an older checkout IS stale.
        findings.append(Finding(
            "symlinked-artifact",
            f"{installed} is a symlink — it tracks its target, so a stale "
            "target is reported below; re-point or copy it to upgrade",
            script=source.name, blocking=False,
        ))
    if not os.access(installed, os.R_OK):
        # BEFORE the markerless branch, which would otherwise read the swallowed
        # `OSError` as "not ours" and send the user to move aside their own file.
        findings.append(Finding(
            "not-readable",
            f"{installed} is not readable — chmod it so the seam can load",
            script=source.name,
        ))
        return findings
    found = read_hook_version(installed)
    if found is None:
        # ⛔ THE PRIMARY ARTIFACT'S TWO-WAY SPLIT, not one branch (review finding
        # 4): a markerless file is either OURS from before the contract
        # (`unversioned-artifact` — reinstall repairs it) or NOT OURS
        # (`foreign-artifact` — reinstall REFUSES it, because
        # `_foreign_install_refusal` and `_uninstall_pi_volunteer` both refuse a
        # file they cannot prove they wrote). Collapsing them sent a user with
        # someone else's extension at this path to a command that fails without
        # naming the one step that works — the "installer-command clause the
        # installer would refuse" class (#5351).
        if _looks_like_our_script(installed):
            return [*findings, Finding(
                "unversioned-artifact",
                f"{installed} carries no {HOOK_VERSION_TOKEN} marker "
                f"(expected {expected}) — it was installed before the version "
                f"contract, so the read seam runs with older logic; reinstall "
                f"with `tortoise install {harness}`",
                script=source.name,
            )]
        return [*findings, Finding(
            "foreign-artifact",
            f"{installed} is not a Tortoise read seam — move it aside, then "
            f"re-run `tortoise install {harness}` to install ours",
            script=source.name,
        )]
    if found < expected:
        return [*findings, Finding(
            "stale-artifact",
            f"{installed} is {HOOK_VERSION_TOKEN} {found}, current is "
            f"{expected} — the per-turn read seam runs older logic; "
            f"reinstall with `tortoise install {harness}`",
            script=source.name,
        )]
    if found > expected:
        return [*findings, Finding(
            "ahead-artifact",
            f"{installed} is {HOOK_VERSION_TOKEN} {found}, newer than this "
            f"CLI's {expected}; `tortoise install {harness}` would replace it "
            f"with {expected}",
            script=source.name, blocking=False,
        )]
    try:
        if installed.read_bytes() != source.read_bytes():
            return [*findings, Finding(
                "modified-artifact",
                f"{installed} marker matches ({found}) but its bytes differ "
                "from the shipped read seam (local edit)",
                script=source.name,
            )]
    except OSError:  # pragma: no cover - read raced a delete; nothing to say
        return findings
    return findings


def detect_artifact_install(root: str | os.PathLike[str],
                            harness: str) -> list[Finding]:
    """Report drift for a NON-shell capture seam — the artifact half.

    The sibling of :func:`detect_install` for a harness in
    :data:`ARTIFACT_CONTRACTS`: ONE shipped artifact, no ``hooks_dir`` and no
    registration file, so the checks that need those (symlink-in-path,
    settings, exec bit) do not apply.  The checks it DOES share are the same
    ones: missing / not-a-regular-file / not-readable / foreign / unversioned /
    stale / ahead / modified — the same classification ``detect_install``
    applies, so ``session verify`` reports a stale Pi seam exactly as it
    reports a stale Claude one (#4680) instead of the old presence-only check
    that could not tell them apart.

    Kind names are suffixed ``-artifact`` rather than ``-script`` ONLY for the
    seam-specific kinds (``missing``/``unversioned``/``stale``/``ahead``/
    ``modified``/``symlinked``/``foreign``); the structural kinds
    ``not-a-regular-file`` and ``not-readable`` are shared verbatim with
    ``detect_install`` because the two detectors genuinely report the same
    structural defect there, and a kind-keyed caller (the manual-fix predicate,
    :func:`is_manual_fix`) then covers both classes with one entry.  The
    ``symlinked-install`` note (a symlinked install ROOT) is shared verbatim
    too, for the same reason.

    KNOWN LIMITATION (tracked by #3713, not this detector's fix): only the one
    artifact file is inspected, so an ACTIVE legacy ``tortoise-capture/``
    directory beside it — the double-producer collision ``_install_pi``
    disables on install — is not reported here.  A shell seam has no such
    directory-shaped duplicate, so ``detect_install`` has no peer check.

    Read-only, like its shell sibling.  Returns ``[]`` for a harness with no
    registered artifact (the normal answer for a harness this module does not
    cover), and ``[]`` for a present artifact when the SHIPPED copy is
    defective — a repo defect pinned by tests, never the install's problem.
    """
    contract = ARTIFACT_CONTRACTS.get(harness)
    if contract is None:
        return []
    root_path = Path(root)
    installed = root_path / contract.install_name
    findings: list[Finding] = []
    # (#2119) The OPTIONAL sibling (Pi's per-turn read extension) is graded
    # ONLY when it is present.  Absent is not drift: a user who ran `install
    # pi` for capture alone never opted into per-turn injection, and a
    # "missing" finding for a seam they never asked for would be a false block
    # on a healthy install.  PRESENT-but-stale is the real defect — a read seam
    # that injects nothing (or injects per an older contract) is
    # indistinguishable from an empty graph at the agent turn, which is exactly
    # the install-inert class #4314 exists for.
    if contract.volunteer_source is not None:
        findings.extend(_grade_optional_artifact(
            root_path / contract.volunteer_source.name,
            contract.volunteer_source, harness))
    # The install HOME is the ancestor `root_relpath` names, so the symlink
    # check covers EVERY component the installer walks — `.pi`, `agent`,
    # `extensions` and the artifact leaf itself.  `install_capture` refuses a
    # symlinked install root and writes nothing through it (verified for both
    # an in-home and an out-of-home target), so without this note `doctor`
    # would recommend `tortoise install <harness>` for a command that refuses.
    # This is the artifact peer of `detect_install`'s `symlinked-install`.
    # A caller handing us a root unrelated to the contract (a test's tmp_path)
    # falls back to that root, where the check still covers the artifact.
    # The derivation is the shared one (:func:`artifact_home`), never a second
    # copy — the CLI maps `--dir` back to a home with the same call (#5351).
    home = artifact_home(harness, root_path)
    if home is None:
        home = root_path
    # ⛔ NOT a bare anchor: `_symlink_in_path("/", root)` walks every component from the
    # filesystem root, so a `$HOME` reached through a symlink alias is reported as a
    # `symlinked-install` on a HEALTHY install, and the remedy text then tells the user
    # to replace a directory they cannot replace (#14904 review round 9).
    home = artifact_install_scope(harness, home)
    root_link = _symlink_in_path(home, root_path)
    if root_link is not None:
        findings.append(Finding(
            "symlinked-install",
            f"{root_link} is a symlink — the installer refuses a symlinked "
            "install root and writes nothing through it; replace it with a "
            f"real directory, then re-run `tortoise install {harness}`",
            blocking=False,
        ))
    if installed.is_symlink() and not installed.exists():
        # A BROKEN symlink: `.exists()` follows the link, so it would fall
        # through to `missing-artifact` and imply the seam is absent when it
        # is really a broken pointer.  (`_symlink_in_path` above did not fire:
        # it excludes the caller's root and this leaf IS `root`'s child, so the
        # leaf is still checked here.)
        findings.append(Finding(
            "symlinked-artifact",
            f"{installed} is a broken symlink — remove or re-point it",
            script=contract.install_name,
        ))
        return findings
    if not installed.exists():
        findings.append(Finding(
            "missing-artifact",
            f"{installed} is not installed",
            script=contract.install_name,
        ))
        return findings
    if not installed.is_file():
        # A directory / FIFO / socket at the artifact path is drift, and
        # reading it (FIFO) could block — report without reading.
        findings.append(Finding(
            "not-a-regular-file",
            f"{installed} exists and is not a regular file",
            script=contract.install_name,
        ))
        return findings
    expected = read_hook_version(contract.source)
    if expected is None:
        # Repo defect (pinned by tests) — not this install's problem.
        return findings
    if installed.is_symlink():
        # A symlink install tracks whatever it points at, so it may STILL be
        # stale (a checkout from an older generation is stale) — unlike
        # `upgrade_install`, which refuses symlinks, the detector reports on
        # the RESOLVED bytes, so this is a note, never a reason to skip the
        # version checks below.
        findings.append(Finding(
            "symlinked-artifact",
            f"{installed} is a symlink — it tracks its target, so a stale "
            "target is reported below; re-point or copy it to upgrade",
            script=contract.install_name, blocking=False,
        ))
    if not os.access(installed, os.R_OK):
        findings.append(Finding(
            "not-readable",
            f"{installed} is not readable — chmod it so the seam can load",
            script=contract.install_name,
        ))
    found = read_hook_version(installed)
    if found is None:
        if not os.access(installed, os.R_OK):
            pass  # already reported as `not-readable` above
        elif _looks_like_our_script(installed):
            # The pre-contract population (#4680): a present, functioning
            # Tortoise seam that carries no marker, so nothing could tell it
            # was weeks old.  Ownership is sniffed exactly as the shell half
            # does it (`_looks_like_our_script`).  Getting this wrong is
            # ASYMMETRIC, and the sniff is fail-open toward "ours": a foreign
            # file that merely mentions Tortoise would be classified as a
            # pre-contract copy and REPLACED by the installer — preserving a
            # `.bak` of the foreign bytes, never deleting them.  The opposite
            # error (reporting our own unmarkered seam as foreign) is the
            # loud one: its instruction tells the user to move a working
            # Tortoise seam aside.
            findings.append(Finding(
                "unversioned-artifact",
                f"{installed} carries no {HOOK_VERSION_TOKEN} marker "
                f"(expected {expected}) — it was installed before the version "
                f"contract, so it captures with older logic; reinstall with "
                f"`tortoise install {harness}`",
                script=contract.install_name,
            ))
        else:
            findings.append(Finding(
                "foreign-artifact",
                f"{installed} is not a Tortoise seam — move it aside, then "
                f"re-run `tortoise install {harness}` to install ours",
                script=contract.install_name,
            ))
    elif found < expected:
        findings.append(Finding(
            "stale-artifact",
            f"{installed} is {HOOK_VERSION_TOKEN} {found}, "
            f"current is {expected} — it captures with older logic; "
            f"reinstall with `tortoise install {harness}`",
            script=contract.install_name,
        ))
    elif found > expected:
        findings.append(Finding(
            "ahead-artifact",
            f"{installed} is {HOOK_VERSION_TOKEN} {found}, newer than "
            f"this CLI's {expected} — it captures with NEWER logic; "
            f"`tortoise install {harness}` would replace it with {expected}",
            script=contract.install_name, blocking=False,
        ))
    elif installed.read_bytes() != contract.source.read_bytes():
        findings.append(Finding(
            "modified-artifact",
            f"{installed} marker matches ({found}) but its bytes differ "
            "from the shipped seam (local edit)",
            script=contract.install_name,
        ))
    return findings


def is_installed(root: str | os.PathLike[str], harness: str = "claude") -> bool:
    """True when ``root`` looks like a capture-hook install of ``harness``."""
    layout = get_layout(harness)
    hooks_root = layout.hooks_root(Path(root))
    # Our own script file is the install signal. A bare `.claude/hooks/` dir is
    # NOT (another product's hooks live there too), and neither is a file that
    # merely SHARES our generic basename — ownership is sniffed from the marker
    # or the ``tortoise`` body so `tortoise doctor` neither false-fails on a
    # foreign install nor nudges the user to install hooks they never asked
    # for. The un-markered pre-#3795 population still matches on body content.
    if any(_looks_like_our_script(hooks_root / spec.name)
           for spec in layout.scripts):
        return True
    settings_path = layout.settings_path(Path(root))
    if settings_path is not None and settings_path.exists():
        data, error = _load_settings(settings_path,
                                       layout.hook_container)
        if error is None and data:
            hooks = data.get(layout.hook_container) or {}
            for spec in layout.scripts:
                entries = hooks.get(spec.event)
                if isinstance(entries, list) and any(
                    _entry_is_ours(e, spec.name, layout.hooks_dir, root,
                                   flat=layout.flat_entry)
                    for e in entries
                ):
                    return True
    return False


# ── upgrade ─────────────────────────────────────────────────────────────


@dataclass
class UpgradeResult:
    """Outcome of :func:`upgrade_install`."""

    harness: str
    refused: str | None = None
    actions: list[str] = field(default_factory=list)
    findings_before: list[Finding] = field(default_factory=list)
    findings_after: list[Finding] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.actions) or bool(self.refused)

    @property
    def ok(self) -> bool:
        return self.refused is None


def _merge_settings(layout: HarnessLayout, data: dict, actions: list[str],
                    root: str | os.PathLike[str] | None = None,
                    *,
                    skip_missing_specs: frozenset[str] = frozenset(),
                    ) -> bool:
    """Ensure each script's settings entry exists with the required timeout.

    Merges in place: only the specific entry's ``timeout`` is written (and,
    for an ``absolute_command`` harness, a relative/stale command is repaired
    to the absolute path); every other key, event, and entry is preserved
    byte-for-byte after the JSON round-trip.  Returns True when the document
    changed.
    """
    changed = False
    if layout.flat_entry_cursor_contract:
        # Cursor's `hooks.json` REQUIRES a positive-integer `version`; without
        # it Cursor rejects the WHOLE file and loads no hooks.  Set it when
        # absent/invalid, never overwrite a user's valid value.  (A valid
        # `1.0` counts — JS `Number.isInteger(1.0)` is true.)
        version = data.get("version")
        if not _is_positive_int_value(version):
            data["version"] = 1
            actions.append(
                f"settings: set \"version\" to 1 in {layout.harness} "
                f"hooks.json (was {version!r}; Cursor rejects the whole file "
                "without a positive integer version)")
            changed = True
    hooks = data.get(layout.hook_container)
    if not isinstance(hooks, dict):
        hooks = {}
        data[layout.hook_container] = hooks
    #: ⛔ OWNERSHIP, NOT JUST SHAPE. `enabled` is a property of the hook NAME on
    #: Antigravity, so a hand-written hook the user called `tortoise` shares the
    #: container ours lives in — and switching it on starts their script. Both
    #: repair paths must ask the same question, because they are the same
    #: decision: `capture_install`'s install/`record on` already gates on this,
    #: and a divergent verdict here meant the tool's own "run `hooks upgrade` to
    #: repair" hint switched on a script Tortoise never wrote.
    rearm_ok = (layout.hook_container == "hooks"
                or _named_container_is_all_ours(layout, hooks, root))
    if _named_hook_disabled(layout, data) and rearm_ok:
        # ⛔ THE RE-ARM IS GATED ON THE NAMED-HOOK SHAPE (and, above, on the
        # container being OURS). The event-keyed documents (Claude/Codex/Cursor)
        # have no per-hook `enabled` sibling — their `hooks` value IS the event
        # map — so an ungated rewrite would invent a field the harness never
        # writes and report re-enabling a hook that was never switched off.
        hooks[_HOOK_ENABLED_KEY] = True
        # ⛔ `changed` IS NOT IMPLIED BY APPENDING AN ACTION. `upgrade_install`
        # writes the document only when this returns True, so the first cut
        # reported the re-enable and left the flag off — the repair path
        # announcing a fix it did not make, over the very file it graded.
        changed = True
        actions.append(
            f"settings: re-enabled the {layout.hook_container!r} hook in "
            f"{layout.harness} hooks.json (it carried \"enabled\": false)")
    elif (layout.hook_container != "hooks" and isinstance(hooks, dict)
          and hooks.get(_HOOK_ENABLED_KEY) is False and not rearm_ok):
        # The decline is REPORTED, never swallowed: our registration is merged
        # beside theirs, the definition stays off, and the run says which one it
        # achieved instead of claiming a repair it declined to make.
        # ⛔ MODE-NEUTRAL PHRASING: `upgrade_install` prefixes every action with
        # `[dry-run] ` and writes nothing, so a past-tense action would claim a
        # write that did not happen — the defect fixed on the install path.
        actions.append(
            f"⚠️ the {layout.hook_container!r} hook stays switched off in "
            f"{layout.harness} hooks.json — the same container holds a handler "
            "Tortoise did not write, so switching it on would start that "
            "script too. Re-enable it yourself if you want both to run")
    for spec in layout.scripts:
        if spec.name in skip_missing_specs:
            # #15816: absent optional inject-only spec — skip BEFORE touching
            # `hooks[spec.event]` so we never insert an empty event list.
            continue
        entries = hooks.get(spec.event)
        if not isinstance(entries, list):
            entries = []
            hooks[spec.event] = entries
        ours = [e for e in entries
                if _entry_is_ours(e, spec.name, layout.hooks_dir, root,
                                  flat=layout.flat_entry)]
        expected_windows = _spec_windows_command(layout, spec, root)
        if not ours:
            command = _spec_command(layout, spec, root)
            if layout.flat_entry:
                # Cursor's shape: the entry IS the command dict.  Nesting it
                # would fail Cursor's validator and disable EVERY hook in the
                # file — the silent no-capture this seam exists to prevent.
                fresh = {"command": command}
                if spec.timeout is not None:
                    fresh["timeout"] = spec.timeout
                entries.append(fresh)
            else:
                inner = {"type": "command", "command": command}
                if expected_windows is not None:
                    inner["commandWindows"] = expected_windows
                if spec.timeout is not None:
                    inner["timeout"] = spec.timeout
                fresh: dict = {"hooks": [inner]}
                if layout.matcher:
                    fresh["matcher"] = ""
                entries.append(fresh)
            if spec.timeout is None:
                actions.append(
                    f"settings: added {spec.event} entry for {spec.name}")
            else:
                actions.append(
                    f"settings: added {spec.event} entry for {spec.name} "
                    f"(timeout {spec.timeout})")
            changed = True
            continue
        expected_command = _spec_command(layout, spec, root)
        for entry in ours:
            for inner in _entry_command_dicts(entry, spec.name,
                                              layout.hooks_dir, root,
                                              flat=layout.flat_entry):
                if (layout.absolute_command
                        and inner.get("command") != expected_command):
                    actions.append(
                        f"settings: repaired {spec.event} command for "
                        f"{spec.name} ({inner.get('command')!r} -> "
                        f"{expected_command!r})")
                    inner["command"] = expected_command
                    changed = True
                elif not layout.absolute_command:
                    repaired = _repair_command_args(inner.get("command", ""), spec)
                    if repaired is not None:
                        actions.append(
                            f"settings: repaired {spec.event} command for "
                            f"{spec.name} ({inner.get('command')!r} -> "
                            f"{repaired!r})")
                        inner["command"] = repaired
                        changed = True
                if (expected_windows is not None
                        and inner.get("commandWindows") != expected_windows):
                    actions.append(
                        f"settings: repaired {spec.event} commandWindows "
                        f"for {spec.name} "
                        f"({inner.get('commandWindows')!r} -> "
                        f"{expected_windows!r})")
                    inner["commandWindows"] = expected_windows
                    changed = True
                if spec.timeout is None:
                    continue
                timeout = inner.get("timeout")
                if (not _is_timeout_budget(timeout)
                        or timeout < spec.timeout):
                    inner["timeout"] = spec.timeout
                    actions.append(
                        f"settings: set {spec.event} timeout={spec.timeout} "
                        f"on {spec.name} (was {timeout!r})"
                    )
                    changed = True
    return changed


def upgrade_install(root: str | os.PathLike[str], harness: str = "claude",
                    dry_run: bool = False,
                    home: Path | None = None) -> UpgradeResult:
    """Install or upgrade the capture hooks at ``root``, in place.

    * scripts — re-copied from the shipped repo copy when missing or stale;
      a copy whose bytes differ from the shipped hook is preserved as
      ``<name>.bak`` (or ``<name>.bak.N`` when one already exists) before the
      shipped copy is restored;
    * settings — the ``timeout`` half is **merged** into the existing entry
      (or a missing entry is added), preserving all other content.

    Refuses (writes nothing) when a target path contains a symlink below
    ``root`` (a live symlink install must not be turned into a stale copy), at
    a non-regular file, at a file that does not look like a Tortoise hook
    (never silently deactivate another product), or when the settings file is
    unparseable.  Each write target's directory is probed for writability
    before the first write, so the common unwritable-directory case aborts
    with nothing changed; a target that becomes unreplaceable only at write
    time (e.g. an immutable file) is reported as a partial upgrade rather than
    a traceback.  A byte-identical copy with a lost exec bit is repaired with
    ``chmod``.  A hard-linked target is not refused — the atomic replace
    breaks the link instead of writing through it.
    """
    layout = get_layout(harness)
    root = Path(root)
    result = UpgradeResult(harness=harness)
    try:
        companion_root = _companion_root(layout, root, home)
    except ValueError as e:
        result.refused = f"Refusing: {e}"
        return result
    tx_home: Path | None = None
    tx_state_dir: Path | None = None
    tx_target_lock: Path | None = None
    if layout.companion is not None and companion_root is not None:
        tx_home = (
            home if home is not None else _real_home_for_companion_root(layout, root)
        )
        if (
            tx_home is None
            and layout.root_home_default
            and root.name == layout.root_home_default
            and root.parent.is_absolute()
        ):
            tx_home = root.parent
        overlap = _companion_overlap_refusal(
            layout, root, companion_root, home=tx_home,
        )
        if overlap:
            result.refused = f"Refusing: {overlap}"
            return result
        recorded_overlap = _recorded_companion_overlap_refusal(
            layout, root, companion_root, tx_home,
        )
        if recorded_overlap:
            result.refused = f"Refusing: {recorded_overlap}"
            return result
        if tx_home is not None:
            tx_state_dir, lock_err = _preflight_companion_tx_lock(tx_home)
            if lock_err is not None:
                result.refused = f"Refusing: {lock_err} — nothing was changed"
                return result
        tx_target_lock, target_lock_err = _resolve_companion_target_lock_path(
            companion_root, create=True,
        )
        if target_lock_err is not None:
            result.refused = f"Refusing: {target_lock_err} — nothing was changed"
            return result
    if not dry_run:
        pre_result = _upgrade_install_locked(
            layout, root, harness, UpgradeResult(harness=harness),
            dry_run=True, home=home, companion_root=companion_root, tx_home=tx_home,
        )
        if pre_result.refused is not None:
            result.refused = pre_result.refused
            result.findings_before = pre_result.findings_before
            return result

    lock_specs: list[tuple[Path, bool]] = []
    if not dry_run:
        if tx_state_dir is not None:
            lock_specs.append((tx_state_dir / COMPANION_ROOTS_LOCK_RELPATH.name, True))
        if tx_target_lock is not None:
            lock_specs.append((tx_target_lock, True))
    with contextlib.ExitStack() as tx_stack:
        if lock_specs:
            try:
                tx_stack.enter_context(_companion_tx_locks(lock_specs))
            except OSError as e:
                result.refused = (
                    f"Refusing: cannot lock companion root in {companion_root or tx_state_dir} "
                    f"({e.__class__.__name__}: {e}) — nothing was changed"
                )
                return result

        return _upgrade_install_locked(
            layout, root, harness, result,
            dry_run=dry_run, home=home,
            companion_root=companion_root, tx_home=tx_home,
        )


def _upgrade_install_locked(
    layout: HarnessLayout,
    root: Path,
    harness: str,
    result: UpgradeResult,
    *,
    dry_run: bool,
    home: Path | None,
    companion_root: Path | None,
    tx_home: Path | None,
) -> UpgradeResult:
    """Body of :func:`upgrade_install`, executed under the companion ledger lock."""
    result.findings_before = detect_install(root, harness, home=home)

    # ── symlink guard: check every target before any write ──────────────
    artifacts = list(_layout_script_artifacts(layout))
    targets = [layout.hooks_root(root) / name for _s, name, _src, _p in artifacts]
    settings_path = layout.settings_path(root)
    if settings_path is not None:
        targets.append(settings_path)
    for target in targets:
        link = _symlink_in_path(root, target)
        if link is not None:
            result.refused = (
                f"Refusing: {link} is a symlink — a symlinked harness install "
                "is left untouched (unlink it first, or point --dir at the "
                "real install)"
            )
            return result

    data, error = _load_settings(settings_path, layout.hook_container)
    if error is not None:
        result.refused = f"Refusing: {error}"
        return result
    comp_path = (
        layout.companion.registration_path(companion_root)
        if layout.companion is not None and companion_root is not None
        else None
    )
    comp_data: dict | None = None
    comp_hardlinked = False
    comp_wrong_case_name: str | None = None
    if companion_root is not None and comp_path is not None:
        comp_state, comp_detail = _companion_path_state(companion_root, comp_path)
        if comp_state == "symlink":
            result.refused = (
                f"Refusing: {comp_detail} is a symlink — Grok Build rejects "
                "symlinked hook paths (unlink it first, or point $GROK_HOME "
                "at the real directory)"
            )
            return result
        if comp_state == "non_dir_ancestor":
            result.refused = (
                f"Refusing: cannot write {comp_path.parent}: {comp_detail} "
                "is not a directory"
            )
            return result
        if comp_state == "error":
            result.refused = f"Refusing: {comp_detail}"
            return result
        disc_state, disc_detail = _companion_dir_discoverability(
            comp_path, file_present=(comp_state == "present"),
        )
        if disc_state == "unreadable":
            result.refused = f"Refusing: {disc_detail}"
            return result
        if disc_state == "duplicate":
            result.refused = f"Refusing: {_companion_duplicate_message(comp_path, disc_detail)}"
            return result
        if disc_state == "wrong_case":
            comp_wrong_case_name = disc_detail
        comp_load_path = (
            comp_path.parent / comp_wrong_case_name
            if comp_wrong_case_name is not None
            else comp_path
        )
        if comp_state == "present" and (
            comp_path.exists() and not comp_path.is_file()
        ):
            result.refused = (
                f"Refusing: {comp_path} exists and is not a regular file — "
                "remove it manually, then re-run"
            )
            return result
        if comp_wrong_case_name is not None:
            leaf = _companion_leaf_refusal(comp_load_path)
            if leaf is not None:
                result.refused = f"Refusing: {leaf[1]}"
                return result
        if comp_state == "present" or comp_wrong_case_name is not None:
            try:
                comp_st = os.lstat(comp_load_path)
            except OSError as e:
                result.refused = (
                    f"Refusing: cannot inspect {comp_load_path} "
                    f"({e.__class__.__name__}: {e})"
                )
                return result
            if stat.S_ISREG(comp_st.st_mode) and comp_st.st_nlink > 1:
                extra_dirs, extra_files, unreadable_sources = _known_companion_hooks_sources(
                    layout, root, tx_home,
                )
                sib_aliases = _companion_discoverable_hardlink_aliases(
                    comp_load_path,
                    comp_st,
                    extra_dirs=extra_dirs,
                    extra_files=extra_files,
                    unreadable_sources=unreadable_sources,
                )
                if sib_aliases:
                    result.refused = (
                        f"Refusing: {comp_load_path} shares a hard-link inode with "
                        f"discoverable Grok hook file(s) {', '.join(sib_aliases)} — "
                        f"rewriting {comp_load_path.name} would leave those alias(es) "
                        "active; unlink or remove them manually, then re-run"
                    )
                    return result
                comp_hardlinked = True
        comp_data, comp_error, _comp_err_kind = _load_grok_settings(comp_load_path)
        if comp_error is not None:
            result.refused = f"Refusing: {comp_error}"
            return result
        grok_refusal = _grok_matcher_group_refusal(comp_data or {})
        if grok_refusal is not None:
            result.refused = (
                f"Refusing: {comp_path} {grok_refusal} — fix it manually, "
                "then re-run"
            )
            return result
        if (
            comp_wrong_case_name is not None
            and not _is_grok_discoverable_json_name(comp_wrong_case_name)
            and _companion_has_foreign_handlers(
                layout, comp_data or {}, root, comp_path,
            )
        ):
            result.refused = (
                f"Refusing: {comp_path.parent / comp_wrong_case_name} uses "
                "non-canonical filename casing and holds handlers Tortoise did "
                f"not write — renaming it to {comp_path.name!r} would make "
                "them discoverable by Grok Build. Move the foreign entries to "
                "a separate file, then re-run"
            )
            return result
    # A malformed event value (e.g. SessionEnd holding an object instead of a
    # list), or — for a flat (Cursor) layout — an entry the harness's own
    # validator would reject, must be refused, never silently replaced by an
    # empty list or merged alongside.  Appending a valid flat entry next to a
    # nested one still leaves a file Cursor rejects, so the repair path must
    # refuse it (the manual fix is to remove the bad entry) (#3819).
    bad_settings = [
        f for f in result.findings_before
        if f.kind in ("unreadable-settings", "settings-unreadable-entry")
    ]
    if bad_settings:
        primary_bad = [f for f in bad_settings if f.source == "primary"]
        if primary_bad:
            result.refused = (
                "Refusing: the settings file has a malformed hooks entry — fix "
                "it manually, then re-run"
            )
        else:
            result.refused = f"Refusing: {bad_settings[0].detail}"
        return result
    # Secondary-root refusal states must refuse upgrade too (not only detect,
    # install, and removal).
    if layout.companion is not None and companion_root is not None:
        try:
            _sec_findings = _secondary_companion_findings(
                layout, root, companion_root, home=home,
            )
        except (OSError, ValueError) as e:
            result.refused = f"Refusing: cannot inspect companion roots ({e})"
            return result
        if _sec_findings:
            result.refused = f"Refusing: {_sec_findings[0].detail}"
            return result
    # A directory (or other non-regular file) at a script path must be refused
    # BEFORE the loop writes anything, so a crash cannot leave the install
    # half-repaired (the settings-path sibling is refused above).  An
    # UNREADABLE regular file is refused here too: `read_bytes()` in the guards
    # below would otherwise raise `PermissionError` out of a public entry point
    # whose contract is "refuse, never raise".
    for _spec, name, _source, _primary in artifacts:
        installed = layout.hooks_root(root) / name
        if installed.exists() and not installed.is_file():
            result.refused = (
                f"Refusing: {installed} exists and is not a regular file — "
                "remove it manually, then re-run"
            )
            return result
        if installed.exists() and not os.access(installed, os.R_OK):
            result.refused = (
                f"Refusing: {installed} is not readable — chmod it and re-run"
            )
            return result

    # Ownership guard: an existing file at OUR path that does not look like a
    # Tortoise hook is another product's — never silently deactivate it. (The
    # un-markered pre-#3795 hooks DO look like ours via their body signatures.)
    for _spec, name, source, _primary in artifacts:
        installed = layout.hooks_root(root) / name
        if installed.exists() and not _looks_like_our_script(installed):
            theirs = _read_bytes(installed)
            if theirs is None:
                result.refused = (
                    f"Refusing: {installed} is not readable — chmod it and "
                    "re-run"
                )
                return result
            if theirs != source.read_bytes():
                result.refused = (
                    f"Refusing: {installed} exists but does not look like a "
                    "Tortoise hook — move it aside and re-run, so a foreign "
                    "hook is not silently replaced"
                )
                return result

    before = {name: read_hook_version(layout.hooks_root(root) / name)
              for _s, name, _src, _p in artifacts}

    # ── plan the script writes (no writes yet) ──────────────────────────
    plan: list[tuple[Path, Path, int, bool]] = []
    skip_missing_specs: set[str] = set()
    for spec, name, source, primary in artifacts:
        if not primary and spec.name in skip_missing_specs:
            continue
        expected = read_hook_version(source)
        if expected is None:
            result.refused = (
                f"Refusing: shipped {source} carries no "
                f"{HOOK_VERSION_TOKEN} marker — the repo copy is broken"
            )
            return result
        installed = layout.hooks_root(root) / name
        if primary and spec.optional_on_upgrade and not installed.exists():
            # #15816: never re-introduce an uninstalled optional read hook
            # during `hooks upgrade` — only refresh one that is present.
            skip_missing_specs.add(spec.name)
            continue
        found = before[name]
        content_differs = (
            installed.exists()
            and _read_bytes(installed) != source.read_bytes()
        )
        missing_exec = (
            installed.exists()
            and _artifact_requires_exec_bit(name)
            and not _has_owner_exec_bit(installed.stat().st_mode)
        )
        if found is not None and found > expected:
            result.actions.append(
                f"skipped {name} ({HOOK_VERSION_TOKEN} {found} is ahead "
                f"of this CLI's {expected})"
            )
            if missing_exec:
                # Never downgrade the version — but a lost exec bit still
                # means the hook files nothing, and `status` advertises an
                # `upgrade` that must converge.  Mode-only repair.
                plan.append((source, installed, expected, False))
            continue
        if (installed.exists() and found == expected and not content_differs
                and not missing_exec):
            continue  # already current — byte-identical, no write, no action
        plan.append((source, installed, expected, content_differs))

    # ── settings plan (the #3801 half; mutates `data` + actions) ────────
    assert data is not None
    if settings_path is not None:
        settings_changed = _merge_settings(
            layout, data, result.actions, root,
            skip_missing_specs=frozenset(skip_missing_specs),
        )
    else:
        settings_changed = False  # scripts-only harness
    comp_changed = False
    if comp_path is not None and comp_data is not None:
        try:
            comp_changed = _merge_companion_settings(
                layout, comp_data, result.actions, root, comp_path,
                skip_missing_specs=frozenset(skip_missing_specs),
            )
        except ValueError as e:
            result.refused = f"Refusing: {e}"
            return result
        if comp_hardlinked and not comp_changed:
            result.actions.append(
                f"settings: rewrote {comp_path} atomically to break hard-link alias"
            )
        comp_changed = comp_changed or comp_hardlinked or comp_wrong_case_name is not None

    probe_targets = [item[1] for item in plan]
    if settings_changed and settings_path is not None:
        probe_targets.append(settings_path)
    if comp_changed and comp_path is not None:
        probe_targets.append(comp_path)
    for target in probe_targets:
        dir_err = _preflight_dir_probe(target)
        if dir_err is not None:
            result.refused = f"Refusing: {dir_err} — nothing was changed"
            return result

    record_home: Path | None = None
    record_default_root: Path | None = None
    ledger_needs_record = False
    should_record_companion = (
        layout.companion is not None
        and companion_root is not None
        and comp_path is not None
        and comp_data is not None
        and (comp_changed or comp_path.is_file())
    )
    if should_record_companion and layout.companion is not None and companion_root is not None:
        record_home = tx_home
        if record_home is not None:
            try:
                default_home = Path(record_home).expanduser()
            except (RuntimeError, OSError, UnicodeEncodeError, ValueError) as e:
                result.refused = (
                    f"Refusing: cannot resolve home {record_home!r} ({e}) "
                    "— nothing was changed"
                )
                return result
            with contextlib.suppress(OSError, RuntimeError):
                default_home = default_home.resolve(strict=True)
            record_default_root = default_home / layout.companion.root_home_default
            ledger_needs_record, record_err = _preflight_record_companion_root(
                record_home,
                companion_root,
                record_default_root,
            )
            if record_err is not None:
                result.refused = (
                    f"Refusing: {record_err} — nothing was changed"
                )
                return result

    if dry_run:
        for _source, installed, expected, content_differs in plan:
            if content_differs or not installed.exists():
                result.actions.append(
                    f"would write {installed} ({HOOK_VERSION_TOKEN} {expected})"
                )
            else:
                result.actions.append(f"would make {installed} executable")
        if settings_changed and settings_path is not None:
            result.actions.append(f"would merge settings into {settings_path}")
        if comp_changed and comp_path is not None:
            if comp_wrong_case_name is not None:
                result.actions.append(
                    f"would rename {comp_path.parent / comp_wrong_case_name} → "
                    f"{comp_path} (Grok Build discovery requires lowercase '.json')"
                )
            result.actions.append(f"would merge Grok Build hooks into {comp_path}")
        if ledger_needs_record and record_home is not None and companion_root is not None:
            result.actions.append(
                f"would record companion root {companion_root} in "
                f"{record_home / COMPANION_ROOTS_RELPATH}"
            )
        result.actions = [f"[dry-run] {a}" for a in result.actions]
        return result

    # ── writability pre-flight: abort ATOMICALLY before any real write ──
    for target in probe_targets:
        try:
            _probe_writable(target)
        except OSError as e:
            result.refused = (
                f"Refusing: cannot write {target.parent} "
                f"({e.__class__.__name__}: {e}) — nothing was changed"
            )
            return result

    # Record a custom companion root BEFORE writing it: a companion file whose
    # root could not be recorded would survive a later `record off` with
    # $GROK_HOME unset as a registration pointing at deleted scripts.
    if should_record_companion and record_home is not None and companion_root is not None:
        ledger_wrote, record_err = _record_companion_root(
            record_home,
            companion_root,
            record_default_root,
        )
        if record_err is not None:
            result.refused = (
                f"Refusing: {record_err} — nothing was changed"
            )
            return result
        if ledger_wrote:
            result.actions.append(
                f"recorded companion root {companion_root} in "
                f"{record_home / COMPANION_ROOTS_RELPATH}"
            )

    # ── perform the writes ──────────────────────────────────────────────
    try:
        for source, installed, expected, content_differs in plan:
            if not content_differs and installed.exists():
                # Mode-only repair: the bytes are current but the exec bit was
                # lost (e.g. a mode-stripping copy) — add the exec bits to the
                # existing mode, do not rewrite and do not broaden the mode.
                os.chmod(installed,
                         (installed.stat().st_mode & 0o777) | 0o111)
                result.actions.append(f"made {installed} executable")
                continue
            installed.parent.mkdir(parents=True, exist_ok=True)
            # Back up the copy we are about to replace whenever its bytes
            # differ — a pristine older copy acquiring a harmless `.bak` is
            # fine; a locally edited copy (any generation, un-markered
            # included) is never destroyed silently. Written atomically, so a
            # symlink planted at the deterministic `.bak` path is not followed.
            if content_differs:
                backup = installed.with_suffix(installed.suffix + ".bak")
                n = 1
                while backup.exists():
                    backup = installed.with_suffix(
                        installed.suffix + f".bak.{n}")
                    n += 1
                _atomic_copy(installed, backup, 0o600)
                result.actions.append(f"backed up {installed} → {backup}")
            _atomic_copy(source, installed, _target_mode(installed))
            result.actions.append(
                f"wrote {installed} ({HOOK_VERSION_TOKEN} {expected})"
            )
        if settings_changed and settings_path is not None:
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(settings_path, json.dumps(data, indent=2) + "\n")
            result.actions.append(f"wrote {settings_path}")
        if comp_changed and comp_path is not None and comp_data is not None:
            comp_path.parent.mkdir(parents=True, exist_ok=True)
            # Rename BEFORE writing the merge: the reverse order lets the
            # rename overwrite the merged bytes on a case-sensitive FS.
            if comp_wrong_case_name is not None:
                os.rename(comp_path.parent / comp_wrong_case_name, comp_path)
                result.actions.append(
                    f"settings: renamed {comp_path.parent / comp_wrong_case_name} → "
                    f"{comp_path} (Grok Build discovery requires lowercase '.json')"
                )
            _atomic_write_text(
                comp_path,
                json.dumps(comp_data, indent=2, allow_nan=False) + "\n",
                mode=0o644 if not comp_path.exists() else None,
            )
            result.actions.append(f"wrote {comp_path}")
    except OSError as e:
        result.refused = (
            f"Refusing: upgrade failed mid-write ({e.__class__.__name__}: "
            f"{e}) — the install may be partially upgraded; re-run `tortoise "
            "hooks upgrade` after fixing the filesystem"
        )
        return result

    # ── record where this install came FROM (best-effort) ───────────────
    # The installed hooks resolve their module dir from $TORTOISE_SRC_DIR, then
    # this record, then `../..` — and `../..` from an installed hook is $HOME.
    # Written last (only after every real write landed) so a refused or
    # dry-run upgrade leaves no misleading breadcrumb.  The ONE need-based rule
    # (``record_hook_src_dir_for_install``) writes it for every harness whose
    # installed hook cannot resolve `../..`, and writes NOTHING when `../..` is
    # a checkout (#4110, #4314).
    if result.ok and not dry_run:
        record_hook_src_dir_for_install(harness, root=root, home=home)

    result.findings_after = detect_install(root, harness, home=home)
    return result
