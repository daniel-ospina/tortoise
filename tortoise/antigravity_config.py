"""The Antigravity ``mcp_config.json`` MCP entry — one owner for where it lives,
how ours merges, and how it is proved ours (#15607 stage 1).

WHY THIS MODULE EXISTS
----------------------
Antigravity reaches external tools through an ``mcpServers`` map in
``mcp_config.json``, read from two places (docs ``antigravity.google/docs/mcp``,
read 2026-12-08):

* **global** — ``~/.gemini/config/mcp_config.json``
* **workspace** — ``<workspace>/.agents/mcp_config.json``

⚠️ **The two sources do NOT agree on what a disagreement means, so this module
makes sure there is none.** ``antigravity.google/docs/mcp`` states no precedence
between the two files for ``mcpServers``; for the same-name case
``antigravity.google/docs/settings`` says only "the server that is already
running keeps it" — a runtime rule, not a file ranking. Antigravity's built-in
``agy-customizations`` docs give the customization order ``workspace .agents/ →
declared configs → global ~/.gemini/config/ → built-in`` (#16022, read live
2026-12-12). Neither settles a DIFFERING ``mcpServers`` entry, so this module
writes the SAME entry into both by default — the question cannot change the
answer — and it REFUSES to put a token in the workspace file, the one shape
where the two files would differ (see below).

Without an entry the ``tortoise_*`` tools do not exist for an Antigravity user
at all, so the installer has to write one — the same gap
``tortoise/hermes_config.py`` closed for Hermes in #15545, and the reason this
module is shaped like it.

ONE MODULE, TWO CALLERS. The entry is written by ``tortoise install antigravity``
(``tortoise/__main__.py``) and reported by the same command's ``--uninstall``
half. Two implementations of "is this entry ours?" is the drift class
#3866/#3808 already paid for once, so both paths delegate here.

THE DOCUMENTED SHAPE
--------------------
A remote server is ``serverUrl`` (Streamable HTTP) with optional ``headers``::

    {
      "mcpServers": {
        "tortoise": {"serverUrl": "https://api.premiselabs.co/mcp"}
      }
    }

Antigravity handles OAuth 2.0 with PKCE itself for a remote server that supports
CIMD or DCR, so the OAuth form carries **no credential at all** — that is the
default, and it is the only form a member (who holds no ``tt_``/``tk_`` key of
their own) can use. For a static token the documented shape is a ``headers``
block::

    {"serverUrl": "https://api.premiselabs.co/mcp",
     "headers": {"Authorization": "Bearer tt_…"}}

⛔ THE BEARER FORM NEVER GOES INTO A WORKSPACE FILE. ``.agents/mcp_config.json``
sits inside a project and can be committed, and Antigravity documents **no**
``${VAR}`` indirection for ``headers`` (unlike Hermes' ``${MCP_…_API_KEY}``), so
the only place a literal token could go is a committable file — which the repo's
standing rule forbids. The workspace target therefore always carries the OAuth
form; ``--api-key`` affects the GLOBAL file only, which lives under ``$HOME`` and
is not in any project tree.

MERGE, NEVER OVERWRITE — AND PROVE OWNERSHIP FIRST
--------------------------------------------------
The merge is a JSON parse/mutate/re-serialise. JSON has no comments to lose, so
the reason ``hermes_config`` edits YAML lines instead of round-tripping does not
apply here; what DOES apply is that nothing but our own entry may change. The
merge is therefore verified before it is reported: the document is re-parsed and
compared against the original with ONLY our entry added (``_sans_our_entry``),
the same semantic check the Hermes removal path uses, so a key order or value
that moved for an unrelated reason refuses rather than writes.

An entry is OURS only if it can be shown to point at Tortoise — our hosted MCP
url under ``serverUrl`` (Antigravity also accepts ``url``), or a
``command``/``args`` naming ``tortoise``. Anything else at that key is FOREIGN:
the merge refuses, touches nothing, and says what it found. That is the same
ownership rule ``capture_install``/``hook_install`` apply to a hook registration
and ``hermes_config`` applies to a ``mcp_servers`` entry.
"""
from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "CONFIG_NAME",
    "GLOBAL_CONFIG_DIR",
    "MCP_SERVER_NAME",
    "MCP_URL",
    "SCOPES",
    "WORKSPACE_CONFIG_DIR",
    "MergeResult",
    "entry_present",
    "global_config_path",
    "install_mcp_entry",
    "merge_config_text",
    "remove_config_text",
    "remove_mcp_entry",
    "workspace_config_path",
]

#: The ``mcpServers`` key. Antigravity lists a server's tools at startup and
#: registers them alongside its built-ins, so this key IS the tool surface.
MCP_SERVER_NAME = "tortoise"

#: ⛔ Deliberate duplicate of ``tortoise/auth.py::API_KEY_PREFIXES`` (and of
#: ``tortoise/hermes_config.py::_API_KEY_PREFIXES``), NOT an import:
#: ``tortoise/auth.py`` raises AT IMPORT TIME when ``TORTOISE_API_KEY`` is set
#: without ``TORTOISE_SECRET_PEPPER`` — the self-host box this installer serves.
#: A lazy in-function import does not help, it only defers the same raise to
#: CALL time, where it escapes a function whose contract is a ``MergeResult``
#: (measured: `tortoise install antigravity --api-key tt_… --dry-run` died with
#: that pepper traceback on exactly such a box, for a VALID key). Accepts the
#: MCP boundary's other family too — ``oat_`` OAuth access tokens,
#: ``tortoise/mcp_auth.py``: ``token.startswith(API_KEY_PREFIXES) or
#: token.startswith("oat_")``.
_API_KEY_PREFIXES = ("tt_", "tk_")

#: The canonical (no-trailing-slash) hosted MCP url — the same value the
#: dashboard's connector constant carries, and the exact string that matches the
#: OAuth resource indicator (``tortoise/oauth.py::mcp_resource_url``). The
#: comparison strips a trailing slash, so a slashed entry written by hand still
#: reads as ours.
MCP_URL = "https://api.premiselabs.co/mcp"

CONFIG_NAME = "mcp_config.json"

#: The global customization directory, relative to ``$HOME``. Antigravity's
#: docs name ``~/.gemini/config/mcp_config.json`` as the global ``mcpServers``
#: file for the App, the CLI and the standalone IDE alike.
GLOBAL_CONFIG_DIR = ".gemini/config"

#: The workspace customization directory, relative to the workspace root.
WORKSPACE_CONFIG_DIR = ".agents"

#: The two places an entry can live, and the value ``tortoise install
#: antigravity --scope`` takes beyond them. ``both`` is the default because the
#: SAME entry in both makes the question moot — no source settles which of two
#: DIFFERING ``mcpServers`` entries wins, so there is no ranking to get wrong
#: (see the module docstring).
SCOPES = ("global", "workspace", "both")

#: ⛔ NO MARKER KEY IS WRITTEN INSIDE THE ENTRY. An earlier cut added a
#: ``_tortoise`` field carrying a human-readable note, justified as "a field
#: Antigravity ignores" — which is not something this repo can establish: the
#: docs enumerate the accepted properties (``command``, ``serverUrl``,
#: ``headers``, ``tools``, …) and say nothing about unknown keys being
#: tolerated, and the sibling lesson is the OPPOSITE failure mode (Cursor
#: invalidates an entire ``hooks.json`` on one entry it cannot parse, #3819).
#: If Antigravity is strict, an invented key costs the user their tool surface
#: with no local signal — so the entry is the documented shape and nothing else.
#: Ownership is proven from the url / command/args (:func:`_entry_is_ours`),
#: which is what a marker could never establish anyway.


@dataclass(frozen=True)
class MergeResult:
    """What a merge/removal did — or why it refused.

    ⛔ ``refusal`` IS NOT ALWAYS "NOTHING WAS TOUCHED", for the reason
    ``hermes_config.MergeResult`` states at length: :func:`install_mcp_entry`
    writes TWO files (global, then workspace), so a refusal raised by the second
    write MAY follow a first that landed — and ``actions`` names every write, on
    every arm. A caller must print ``actions`` whatever ``refusal`` says.
    """

    changed: bool = False
    actions: tuple[str, ...] = ()
    refusal: str | None = None

    @property
    def ok(self) -> bool:
        return self.refusal is None


# ── where the file lives ──────────────────────────────────────────────────


def _home_base(home: str | os.PathLike[str] | None) -> Path:
    return Path(home).expanduser() if home is not None else Path.home()


def global_config_path(home: str | os.PathLike[str] | None = None) -> Path:
    """``<home>/.gemini/config/mcp_config.json`` — the GLOBAL customization file.

    ``home`` is injectable so a test (or a ``--dir``-scoped install) never writes
    the real user's config. Antigravity documents no environment override for
    this directory (unlike Codex's ``$CODEX_HOME``), so there is no env var to
    honour here — and inventing one would write where Antigravity never looks.
    """
    return _home_base(home) / GLOBAL_CONFIG_DIR / CONFIG_NAME


def workspace_config_path(root: str | os.PathLike[str]) -> Path:
    """``<root>/.agents/mcp_config.json`` — the WORKSPACE customization file."""
    return Path(root).expanduser() / WORKSPACE_CONFIG_DIR / CONFIG_NAME


# ── the entry, read from the parsed document ──────────────────────────────


def _same_mcp_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().rstrip("/") == MCP_URL


def _entry_is_ours(entry: object) -> bool:
    """Whether an existing ``mcpServers.tortoise`` is provably Tortoise's.

    Two independent proofs, any one sufficient: ``serverUrl`` (or Antigravity's
    accepted alias ``url``) is our hosted MCP endpoint; the ``command``/``args``
    name ``tortoise`` (the credential-free stdio bridge, or a self-hosted
    ``tortoise mcp``). A marker key written inside the entry is deliberately
    NOT a third proof — see the module-level note above: no such key is
    written, and ownership must never rest on one.

    A non-mapping entry — a bare string, a list — is never ours; the caller
    refuses rather than replacing a shape it cannot read.
    """
    if not isinstance(entry, dict):
        return False
    if _same_mcp_url(entry.get("serverUrl")) or _same_mcp_url(entry.get("url")):
        return True
    parts: list[str] = []
    command = entry.get("command")
    if isinstance(command, str):
        parts.append(command)
    args = entry.get("args")
    if isinstance(args, list):
        parts.extend(a for a in args if isinstance(a, str))
    elif isinstance(args, str):
        parts.append(args)
    return "tortoise" in " ".join(parts).lower()


def _describe_entry(entry: object) -> str:
    """One line naming what is at the key, so a refusal says what it FOUND."""
    if not isinstance(entry, dict):
        return _describe_shape(entry)
    bits: list[str] = []
    for key in ("serverUrl", "url", "command"):
        if isinstance(entry.get(key), str):
            bits.append(f"{key} {entry[key]!r}")
    if "headers" in entry:
        bits.append("a headers block")
    if entry.get("disabled") is True:
        bits.append("disabled: true")
    return ", ".join(bits) if bits else "an entry with no serverUrl/command"


def _describe_shape(value: object) -> str:
    """A shape a refusal can say out loud: ``an int (5)``, ``a list of 1 item``."""
    name = type(value).__name__
    if isinstance(value, (list, set)):
        count = len(value)
        return (f"{_article(name)} {name} of {count} "
                f"item{'' if count == 1 else 's'}")
    return f"{_article(name)} {name} ({value!r})"


def _article(word: str) -> str:
    """``a``/``an`` by the word's first letter — ``an int``, ``a list``."""
    return "an" if word[:1].lower() in "aeiou" else "a"


# ── text helpers ──────────────────────────────────────────────────────────


def _load(text: str):
    """Parse ``text``, or return an empty document for empty input.

    Raises ``ValueError`` for anything the merge cannot reason about — the
    caller turns that into a refusal, never into a rewrite.
    """
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        # ⛔ ONE LINE, NO PARENTHESES, OWNED HERE: every caller wraps this text in
        # its own `(…)`, and ``json``'s message is already a sentence. A
        # multi-line splice would strand the caller's closing parenthesis.
        raise ValueError(
            f"it is not valid JSON — {exc.__class__.__name__}: "
            f"{str(exc).splitlines()[0].strip()}") from exc
    if not isinstance(data, dict):
        raise ValueError(
            f"its top level is {_describe_shape(data)}, not a JSON object")
    return data


def _without_our_entry(document: dict) -> dict:
    """``document`` with OUR entry removed, for a semantic comparison.

    Used to verify a merge or a removal: anything else that moves makes the two
    sides differ and the caller refuses rather than writing the file. A missing
    or empty ``mcpServers`` normalises to ``None`` so "ours was the only child
    and the key went with it" compares equal to "there was no key".
    """
    rest = dict(document)
    servers = document.get("mcpServers")
    if isinstance(servers, dict):
        others = {k: v for k, v in servers.items() if k != MCP_SERVER_NAME}
        rest["mcpServers"] = others or None
    else:
        rest["mcpServers"] = None
    return rest


def _entry_for(api_key: str | None) -> dict:
    """Ours, in the documented shape — ``serverUrl`` plus, when a key was given,
    the documented ``headers`` bearer form (GLOBAL-only; module docstring)."""
    entry: dict = {"serverUrl": MCP_URL}
    if api_key is not None:
        entry["headers"] = {"Authorization": f"Bearer {api_key}"}
    return entry


def merge_config_text(text: str, *, api_key: str | None = None,
                      ) -> tuple[str, MergeResult]:
    """Merge ``mcpServers.tortoise`` into ``text``.

    Returns ``(new_text, result)``. On a refusal ``new_text`` is ``text``
    unchanged, so a caller that forgot to check ``result.ok`` cannot silently
    apply a refused document.

    Idempotent: an already-present entry of ours is reported and left alone (a
    re-run writes nothing), and ``api_key`` on a machine that already has the
    OAuth entry does NOT rewrite it — switching a working entry to a static
    token is the user's call, not an upgrade's.

    ``api_key`` is written into the entry's ``headers`` only on this call's
    FIRST creation, and ⛔ **its FAMILY is checked HERE** — this function is the
    one place the secret enters a document, so checking it here covers the
    write path, the dry-run path and any future caller. The accepted families
    are the MCP boundary's own: :data:`_API_KEY_PREFIXES` (``tt_``/``tk_``)
    plus ``oat_`` OAuth access tokens, exactly the set
    ``tortoise/mcp_auth.py`` accepts. (An earlier revision of this paragraph
    claimed the CLI did this check. No caller did, so ``--api-key ghp_…`` was
    silently written into the user's global config and reported as a
    successful install, surfacing later only as an opaque MCP auth refusal.)
    """
    if api_key is not None and not (
            api_key.startswith(_API_KEY_PREFIXES)
            or api_key.startswith("oat_")):
        return text, MergeResult(refusal=(
            "the value given for --api-key is not a Tortoise key or an "
            "OAuth access token (expected a `tt_…` personal key, a "
            "`tk_…` graph/scoped key, or an `oat_…` token) — refusing "
            "rather than writing it into the config, where it could only "
            "fail later as an opaque MCP auth error"))
    try:
        data = _load(text)
    except ValueError as exc:
        return text, MergeResult(refusal=(
            f"the Antigravity config could not be merged: {exc}. Fix the file "
            "and re-run."))

    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        return text, MergeResult(refusal=(
            'the Antigravity config has an "mcpServers" key that is not a JSON '
            f"object ({_describe_entry(servers)}) — refusing to touch it. Merge "
            f"the {MCP_SERVER_NAME!r} entry by hand."))

    existing = (servers or {}).get(MCP_SERVER_NAME)
    if existing is not None:
        if _entry_is_ours(existing):
            return text, MergeResult(actions=(
                f"the Antigravity config already points "
                f"mcpServers.{MCP_SERVER_NAME} at Tortoise "
                f"({_describe_entry(existing)}) — left unchanged",))
        return text, MergeResult(refusal=(
            f'the Antigravity config already has an mcpServers.'
            f"{MCP_SERVER_NAME} entry this installer cannot prove it wrote "
            f"({_describe_entry(existing)}) — refusing to overwrite it. Rename "
            "or remove it, then re-run."))

    entry = _entry_for(api_key)
    new_data = dict(data)
    new_servers = dict(servers or {})
    new_servers[MCP_SERVER_NAME] = entry
    new_data["mcpServers"] = new_servers
    new_text = json.dumps(new_data, indent=2, ensure_ascii=False) + "\n"

    # Verify before reporting success: the document must parse, must carry our
    # entry, and must differ from the original in NOTHING ELSE. A merge that
    # reordered or dropped a key would otherwise be written over the user's file
    # and reported as a clean add.
    try:
        check = _load(new_text)
    except ValueError as exc:
        return text, MergeResult(refusal=(
            f"the merged Antigravity config would not be valid JSON ({exc}) — "
            "nothing was written; add the entry by hand."))
    applied = (check.get("mcpServers") or {}).get(MCP_SERVER_NAME)
    if not isinstance(applied, dict) or not _entry_is_ours(applied):
        return text, MergeResult(refusal=(
            "the merged Antigravity config does not read back as the tortoise "
            "entry — nothing was written; add it by hand."))
    if _without_our_entry(check) != _without_our_entry(data):
        return text, MergeResult(refusal=(
            "merging the tortoise entry would change other keys in the "
            "Antigravity config — nothing was written; add it by hand."))

    how = ("a bearer header" if api_key is not None
           else "browser OAuth (serverUrl only, no credential in the file)")
    return new_text, MergeResult(changed=True, actions=(
        f"added mcpServers.{MCP_SERVER_NAME} ({how})",))


def remove_config_text(text: str) -> tuple[str, MergeResult]:
    """Remove OUR ``mcpServers.tortoise`` entry — and nothing else.

    The inverse of :func:`merge_config_text`. Every other server and the key
    order stay exactly where they were. ⛔ An emptied ``mcpServers`` key is LEFT
    IN PLACE (``"mcpServers": {}``): unlike YAML, an empty JSON object is a
    valid mapping, so dropping the key would be a change to the user's document
    that nothing requires.
    """
    try:
        document = _load(text)
    except ValueError as exc:
        return text, MergeResult(refusal=(
            f"the Antigravity config could not be read ({exc}) — fix it and "
            f"re-run; if an mcpServers.{MCP_SERVER_NAME} entry is still there, "
            "remove it by hand."))

    servers = document.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        return text, MergeResult(refusal=(
            'the Antigravity config has an "mcpServers" key that is not a JSON '
            f"object ({_describe_entry(servers)}) — refusing to edit it; make "
            "mcpServers an object, or delete the key, by hand."))
    if not isinstance(servers, dict) or MCP_SERVER_NAME not in servers:
        return text, MergeResult(actions=(
            f"the Antigravity config has no mcpServers.{MCP_SERVER_NAME} "
            "entry — nothing to remove",))
    parsed = servers[MCP_SERVER_NAME]
    if not _entry_is_ours(parsed):
        return text, MergeResult(refusal=(
            f"the Antigravity config's mcpServers.{MCP_SERVER_NAME} entry is "
            f"not provably ours ({_describe_entry(parsed)}) — refusing to "
            "delete it."))

    new_data = dict(document)
    new_data["mcpServers"] = {k: v for k, v in servers.items()
                              if k != MCP_SERVER_NAME}
    new_text = json.dumps(new_data, indent=2, ensure_ascii=False) + "\n"

    try:
        check = _load(new_text)
    except ValueError as exc:
        return text, MergeResult(refusal=(
            f"removing the entry would leave invalid JSON ({exc}) — nothing "
            "was written."))
    if MCP_SERVER_NAME in (check.get("mcpServers") or {}):
        return text, MergeResult(refusal=(
            "the tortoise entry survived the removal — nothing was written; "
            "remove it by hand."))
    if _without_our_entry(check) != _without_our_entry(document):
        return text, MergeResult(refusal=(
            "removing the tortoise entry would change other keys under "
            "mcpServers — nothing was written; remove it by hand."))

    return new_text, MergeResult(changed=True, actions=(
        f"removed mcpServers.{MCP_SERVER_NAME}",))


# ── filesystem entry points (both callers delegate here) ──────────────────


def _read(path: Path) -> tuple[str, str | None]:
    # ``newline=""`` keeps the file's OWN terminators: the default universal-
    # newline mode translates CRLF to LF on read, so one install would rewrite
    # every line of a CRLF file.
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read(), None
    except FileNotFoundError:
        return "", None
    except OSError as exc:
        return "", (f"{path} could not be read ({exc}) — refusing to touch it; "
                    "fix the file and re-run")
    except UnicodeDecodeError as exc:
        # ⛔ NON-UTF-8 IS A READ FAILURE, NOT A TRACEBACK — and fail CLOSED: a
        # refusal, never "no entry", because undecodable bytes prove nothing
        # about what the file holds.
        return "", (f"{path} could not be read (not UTF-8: {exc}) — refusing to "
                    "touch it; re-save the file as UTF-8 and re-run")


def _write(path: Path, text: str, *, mode: int | None = None) -> None:
    """Atomic write, preserving the file's mode and following a symlink.

    ``os.replace`` on the LINK would detach it and leave the dotfiles source
    stale, so a symlinked config is written through its resolved target while
    the link stays a link — the same rule ``hermes_config._write`` applies.

    ``mode`` is the CEILING for the file's mode, and it exists for one caller:
    the bearer form puts a live token in this file. ``mkstemp`` creates 0600 and
    a NEW file would otherwise be chmod-ed 0644, and an EXISTING file keeps its
    own mode — so without this parameter a `tt_`/`tk_` key landed world-readable
    on a 0755-``$HOME`` host, which is the class ``hermes_config`` fixed for
    ``~/.hermes/.env``. Narrowing only: a deliberate 0400 survives, a stale
    0644 is repaired on the next write, and an empty intersection (the owner
    bits are clear — root, or ``CAP_DAC_OVERRIDE``) falls back to ``mode``
    itself rather than to 0644.
    """
    import tempfile

    target = path
    if path.is_symlink():
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise OSError(f"{path} is a symlink that cannot be resolved") from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        file_mode = target.stat().st_mode & 0o777
    except OSError:
        # A new config that carries no credential matches what every other JSON
        # config this installer writes uses; a secret-bearing one is narrowed
        # by `mode` below.
        file_mode = mode if mode is not None else 0o644
    if mode is not None:
        # Intersecting can only narrow: 0644/0660/0755 → 0600, a deliberate
        # 0400 stays 0400. A NUMERIC `min` would NOT do this (min(0o444, 0o600)
        # is 0o444), and an EMPTY intersection must fall back to `mode` rather
        # than to 0644.
        file_mode = (file_mode & mode) or mode
    fd, tmp = tempfile.mkstemp(dir=str(target.parent),
                               prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(tmp, file_mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def entry_present(path: str | os.PathLike[str]) -> bool:
    """Whether OUR entry is in the config at ``path`` (read-only, never raises).

    A read-only predicate over a file we do NOT own, so every shape that cannot
    answer the question is ``False`` rather than an exception: an unreadable
    path, JSON that does not parse, a top level that is not an object, and an
    ``mcpServers`` that is not an object (``{"mcpServers": 5}`` used to raise
    ``AttributeError`` — the same shape both writers refuse, guarded here too).

    No production caller today — ``install_mcp_entry`` reports from its own
    ``MergeResult`` and the CLI reads that. Exported for the read-only question
    (the test surface asks it); wire a caller before this docstring claims one.
    """
    text, error = _read(Path(path))
    if error:
        return False
    try:
        data = _load(text)
    except ValueError:
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    return _entry_is_ours(servers.get(MCP_SERVER_NAME))


def _merge_file(path: Path, *, api_key: str | None) -> MergeResult:
    """Read/merge/write ONE config file. Never raises for a user file."""
    text, read_error = _read(path)
    if read_error:
        return MergeResult(refusal=read_error)
    new_text, result = merge_config_text(text, api_key=api_key)
    if not result.ok or not result.changed:
        return result
    try:
        # A file that will hold a token is written 0600 (see `_write`).
        _write(path, new_text, mode=0o600 if api_key is not None else None)
    except OSError as exc:
        return MergeResult(
            actions=result.actions,
            refusal=(f"the Antigravity entry could not be written to {path} "
                     f"({exc}) — nothing was changed in that file."))
    return MergeResult(changed=True, actions=tuple(
        f"{action} in {path}" for action in result.actions))


def _remove_file(path: Path) -> MergeResult:
    text, read_error = _read(path)
    if read_error:
        return MergeResult(refusal=read_error)
    new_text, result = remove_config_text(text)
    if not result.ok or not result.changed:
        return MergeResult(actions=tuple(
            f"{action} in {path}" for action in result.actions),
            refusal=result.refusal)
    try:
        _write(path, new_text)
    except OSError as exc:
        return MergeResult(
            actions=result.actions,
            refusal=(f"the Antigravity entry could not be removed from {path} "
                     f"({exc}) — that file is unchanged."))
    return MergeResult(changed=True, actions=tuple(
        f"{action} in {path}" for action in result.actions))


def install_mcp_entry(*, home: str | os.PathLike[str] | None = None,
                      workspace: str | os.PathLike[str] | None = None,
                      scope: str = "both",
                      api_key: str | None = None,
                      dry_run: bool = False) -> MergeResult:
    """Write the entry into the global and/or workspace config.

    ``scope`` is one of :data:`SCOPES`; ``both`` writes global first, then
    workspace, and reports every write in ``actions``. A refusal in either half
    stops before the second write and returns what already landed — the caller
    prints ``actions`` on that arm too (see :class:`MergeResult`).

    ⛔ THE WORKSPACE HALF NEVER RECEIVES ``api_key`` (module docstring): the
    token has no env-var indirection to hide behind there, and the file may be
    committed. The global half takes it in the bearer form.
    """
    if scope not in SCOPES:
        return MergeResult(refusal=(
            f"unknown --scope {scope!r} (expected one of {', '.join(SCOPES)})"))
    if api_key is not None and scope != "global":
        # ⛔ A TOKEN AND A WORKSPACE TARGET CANNOT BOTH BE HONOURED. The token
        # cannot go in a project file (it may be committed, and Antigravity
        # documents no `${VAR}` indirection for `headers`), and the two files
        # would then carry DIFFERENT entries while no source states which one
        # wins — so the key the user just pasted could be inert with nothing on
        # screen saying so. Refuse and let them choose, rather than write a pair
        # only one of which can be authoritative.
        return MergeResult(refusal=(
            "--scope "
            f"{scope} cannot carry an API key: the workspace "
            f"({WORKSPACE_CONFIG_DIR}/{CONFIG_NAME}) is a project file that may "
            "be committed and Antigravity documents no environment-variable "
            "indirection for headers, while the two files would then carry "
            "DIFFERENT entries and no source states which one wins (the "
            "public settings page documents only that an already-running "
            "server keeps a name both files define) — so the key just pasted "
            "could be silently inert. Pass --scope global (bearer, global "
            "file only) or drop --api-key (OAuth form in both)."))
    targets: list[tuple[Path, str | None]] = []
    if scope in ("global", "both"):
        targets.append((global_config_path(home), api_key))
    if scope in ("workspace", "both"):
        if workspace is None:
            return MergeResult(refusal=(
                "--scope workspace needs a workspace directory (pass --dir)"))
        targets.append((workspace_config_path(workspace), None))

    actions: list[str] = []
    changed = False
    for path, key in targets:
        if dry_run:
            text, error = _read(path)
            if error:
                return MergeResult(actions=tuple(actions), refusal=error)
            _new, result = merge_config_text(text, api_key=key)
            if not result.ok:
                return MergeResult(actions=tuple(actions),
                                   refusal=result.refusal)
            if result.changed:
                actions.append(f"[dry-run] {result.actions[0]} in {path}")
                changed = True
            else:
                actions.extend(f"[dry-run] {a}" for a in result.actions)
            continue
        result = _merge_file(path, api_key=key)
        actions.extend(result.actions)
        if not result.ok:
            return MergeResult(changed=changed or result.changed,
                               actions=tuple(actions), refusal=result.refusal)
        changed = changed or result.changed
    return MergeResult(changed=changed, actions=tuple(actions))


def remove_mcp_entry(*, home: str | os.PathLike[str] | None = None,
                     workspace: str | os.PathLike[str] | None = None,
                     scope: str = "both",
                     dry_run: bool = False) -> MergeResult:
    """Remove OUR entry from the global and/or workspace config.

    The inverse of :func:`install_mcp_entry`, under the same scope rules. An
    entry we cannot prove we wrote is refused by name (``remove_config_text``),
    never deleted.
    """
    if scope not in SCOPES:
        return MergeResult(refusal=(
            f"unknown --scope {scope!r} (expected one of {', '.join(SCOPES)})"))
    targets: list[Path] = []
    if scope in ("global", "both"):
        targets.append(global_config_path(home))
    if scope in ("workspace", "both"):
        if workspace is None:
            return MergeResult(refusal=(
                "--scope workspace needs a workspace directory (pass --dir)"))
        targets.append(workspace_config_path(workspace))

    actions: list[str] = []
    changed = False
    for path in targets:
        if dry_run:
            text, error = _read(path)
            if error:
                return MergeResult(actions=tuple(actions), refusal=error)
            _new, result = remove_config_text(text)
            if not result.ok:
                return MergeResult(actions=tuple(actions),
                                   refusal=result.refusal)
            if result.changed:
                actions.append(f"[dry-run] {result.actions[0]} from {path}")
                changed = True
            else:
                actions.extend(f"[dry-run] {a}" for a in result.actions)
            continue
        result = _remove_file(path)
        actions.extend(result.actions)
        if not result.ok:
            return MergeResult(changed=changed or result.changed,
                               actions=tuple(actions), refusal=result.refusal)
        changed = changed or result.changed
    return MergeResult(changed=changed, actions=tuple(actions))
