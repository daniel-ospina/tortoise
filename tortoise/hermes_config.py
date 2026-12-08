"""The Hermes ``config.yaml`` MCP entry — one owner for where it lives and how
ours merges (#15545 stage 1).

WHY THIS MODULE EXISTS
----------------------
``tortoise install hermes`` used to install the ``pre_llm_call`` plugin and
nothing else, so the ``tortoise_*`` tools did not exist for a Hermes user: the
harness had a recall seam that could inject context and no tool surface at all.
Hermes reaches external tools through ``mcp_servers.<name>`` in
``~/.hermes/config.yaml`` (docs ``user-guide/features/mcp``), so the installer
has to write that entry.

ONE MODULE, TWO CALLERS. The entry is written by the read-hook branch of
``tortoise install hermes`` (``tortoise/__main__.py``) and by the capture
installer's plugin layout (``tortoise/capture_install.py::_install_hermes``),
which is what ``tortoise record on --harness hermes`` runs (#15545 stage 2).
Both paths delegate here rather than re-implement, because two implementations
of "is this entry ours?" is the drift class #3866/#3808 already paid for once.

THE DOCUMENTED SHAPE, AND WHY BOTH FORMS EXIST
----------------------------------------------
Hermes documents two entry shapes for a remote HTTP server::

    mcp_servers:
      tortoise:
        url: "https://api.premiselabs.co/mcp"
        auth: oauth              # browser OAuth, no credential in the file

and, for a static token, a header — with the token itself in
``~/.hermes/.env`` and only a ``${VAR}`` reference in ``config.yaml``::

    mcp_servers:
      tortoise:
        url: "https://api.premiselabs.co/mcp"
        headers:
          Authorization: "Bearer ${MCP_TORTOISE_API_KEY}"

``${VAR}`` substitution is documented for ``url``, ``headers``, ``command`` and
``args`` and resolves from the environment, "which include[s] everything in
``~/.hermes/.env``". The OAuth form is the DEFAULT because it needs no
credential at all — which is also the only form a member (no ``tt_``/``tk_`` key
of their own) can use. The bearer form is written ONLY when the caller supplies a
Tortoise key (``--api-key``; ``tt_`` personal or ``tk_`` graph/scoped —
``_API_KEY_PREFIXES``), and it is written in Hermes' own documented
env-indirection form (``MCP_<NAME>_API_KEY`` in ``.env``), never as a literal
token in ``config.yaml`` — the repo's standing rule that a key never lands in a
committable config file.

MERGE, NEVER OVERWRITE — AND PROVE OWNERSHIP FIRST
--------------------------------------------------
The merge is a LINE edit over the user's own text, never a ``yaml.dump``
round-trip: a re-dump would drop every comment and reorder every key in a file
the user maintains by hand. PyYAML is used to READ (what is at
``mcp_servers.tortoise``?) and never to write.

An entry is OURS only if it can be shown to point at Tortoise — our hosted MCP
URL, or a ``command``/``args`` naming ``tortoise``. Anything else at that key is
FOREIGN: the merge refuses, touches nothing, and says what it found. (The marker
comment this module writes inside its own entry is NOT a third proof: see
``MARKER``. An entry whose URL the user later changed is refused even with the
marker present — the conservative direction, stated here because the opposite
was claimed before review.) That is the same ownership
rule ``capture_install``/``hook_install`` apply to a hook registration, applied
to a config entry.
"""
from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "BEARER_ENV_VAR",
    "CONFIG_NAME",
    "ENV_NAME",
    "HERMES_HOME_ENV",
    "MARKER",
    "MCP_SERVER_NAME",
    "MCP_URL",
    "PLUGIN_DIRNAME",
    "MergeResult",
    "config_path",
    "entry_present",
    "env_path",
    "hermes_home",
    "install_mcp_entry",
    "merge_config_text",
    "plugin_root",
    "remove_config_text",
    "remove_mcp_entry",
]

#: Hermes' own environment override for its state directory. Unset, Hermes uses
#: ``~/.hermes`` — and the plugin loader, the config and the ``.env`` all hang
#: off the same directory, so an install that ignored this variable would write
#: where Hermes never looks and report success (#2120's ``OPENCLAW_STATE_DIR``
#: lesson).
HERMES_HOME_ENV = "HERMES_HOME"

CONFIG_NAME = "config.yaml"
ENV_NAME = ".env"

#: The plugin directory name — ``<hermes home>/plugins/tortoise-volunteer``. It is
#: also the manifest ``name`` in ``tortoise/hermes-plugin/plugin.yaml``, which is
#: what ``hermes plugins enable <name>`` takes.
PLUGIN_DIRNAME = "tortoise-volunteer"

#: The ``mcp_servers`` key. Hermes lists the server's tools at startup and
#: registers them alongside its built-ins, so this key is the whole tool surface
#: for a Hermes user.
MCP_SERVER_NAME = "tortoise"

#: The canonical (no-trailing-slash) hosted MCP URL — the same value the
#: dashboard's connector constant carries, and the exact string that matches the
#: OAuth resource indicator (``tortoise/oauth.py::mcp_resource_url``). The
#: comparison below strips a trailing slash, so a slashed entry from an earlier
#: hand-install still reads as ours.
MCP_URL = "https://api.premiselabs.co/mcp"

#: The ``.env`` variable the bearer form references. Hermes documents the
#: convention ``MCP_<NAME>_API_KEY`` for a server that needs a static token, and
#: resolves ``${VAR}`` placeholders in ``headers`` from the environment (which
#: includes ``~/.hermes/.env``). Naming it the documented way is what keeps the
#: token out of ``config.yaml``.
BEARER_ENV_VAR = "MCP_TORTOISE_API_KEY"

#: The key families a Tortoise mint produces and the MCP boundary accepts
#: (``tortoise/mcp_auth.py``: ``Authorization: Bearer tt_<key>/tk_<key>``).
#: ``tt_`` is a personal key; ``tk_`` is what a mint emits whenever a graph or a
#: scope list is given (``tortoise/hosted_api.py``: ``prefix = "tk_" if
#: (final_scopes or graph_id) else "tt_"``) — exactly the body the dashboard's
#: per-graph mint posts, so a key copied out of the product is usually ``tk_``.
#: Refusing that family aborted the install before the MCP entry was written, so
#: a valid key left the user with a plugin and no ``tortoise_*`` tools.
#: ⛔ Deliberate duplicate of ``tortoise/auth.py::API_KEY_PREFIXES`` (and of
#: ``tortoise/__main__.py::_HOSTED_KEY_PREFIXES``), NOT an import:
#: ``tortoise/auth.py`` raises at import time when ``TORTOISE_API_KEY`` is set
#: without ``TORTOISE_SECRET_PEPPER`` — the self-host box this installer serves.
_API_KEY_PREFIXES = ("tt_", "tk_")

#: The ownership marker this module writes as the FIRST LINE INSIDE an entry it
#: created (``tortoise:`` then ``  # tortoise-managed: …``). ⛔ Not above it:
#: a marker at the key's own indent is a SIBLING comment, which the removal scan
#: keeps and which therefore survives the very uninstall the marker promises. It is a
#: HUMAN-READABLE note in the user's file, and the only thing it currently
#: proves is what the parsed value proves on its own: ``_entry_is_ours`` checks
#: the url and the command/args, and does NOT consult this line. So an entry
#: whose url the user later changed is REFUSED by both merge and remove, even
#: with the marker present — the conservative direction, and the one this
#: docstring must therefore state rather than its opposite. Making the marker a
#: third proof remains open on #15545 (it widens what ``--uninstall`` deletes,
#: so it needs its own tests).
MARKER = ("# tortoise-managed: written by `tortoise install hermes` — "
          "`tortoise install hermes --uninstall` removes this entry")

_TOP_KEY = re.compile(r"^(mcp_servers)[ \t]*:(?P<rest>.*)$")


@dataclass(frozen=True)
class MergeResult:
    """What a merge/removal did — or why it refused.

    ⛔ ``refusal`` IS NOT ALWAYS "NOTHING WAS TOUCHED" — there are TWO arms, and a
    caller must print ``actions`` on BOTH (``capture_install.InstallResult.error``
    states the same rule for the same reason, #10241: *"``actions`` MAY be
    non-empty WHEN ``error`` IS SET … never describe a result with actions as
    'nothing happened'"*):

    * a refusal raised by the TEXT merges (:func:`merge_config_text`,
      :func:`remove_config_text`) touches nothing — the file is returned
      unchanged and untouched;
    * a refusal raised by a WRITE (:func:`install_mcp_entry`,
      :func:`remove_mcp_entry`) MAY be a PARTIAL result: the credential lives in a
      SECOND file that is written first (the entry's ``${VAR}`` header reads it),
      so a later config failure leaves it behind with no rollback — that arm puts
      what already landed in ``actions``. It is partial ONLY when the earlier
      write landed: a failing FIRST write (the credential itself, or the config in
      :func:`remove_mcp_entry`) lands nothing and carries ``actions=()``. So do not
      infer either state from ``refusal`` — print ``actions`` on every arm. ⛔ Nor
      is an EMPTY ``actions`` proof that nothing was written: the no-op arms
      ("already points at Tortoise — left unchanged", "no entry — nothing to
      remove") carry a note with no write behind it. Each arm knows; the caller
      prints.

    ``actions`` names every write for the caller's report, so an install never
    prints a success over an edit it did not make — nor a refusal over one it did.
    """

    changed: bool = False
    actions: tuple[str, ...] = ()
    refusal: str | None = None

    @property
    def ok(self) -> bool:
        return self.refusal is None


def hermes_home(home: str | os.PathLike[str] | None = None) -> Path:
    """Hermes' state directory: ``$HERMES_HOME``, else ``<home>/.hermes``.

    The variable is tilde-expanded and a RELATIVE value is anchored at ``home``,
    so the resolved path is absolute — a relative env value must never produce a
    cwd-relative target that the installer and the plugin resolve differently
    (the ``CODEX_HOME=relcodex`` defect, #3818).
    """
    base = Path(home) if home is not None else Path.home()
    value = os.environ.get(HERMES_HOME_ENV, "").strip()
    if not value:
        return base / ".hermes"
    resolved = Path(value).expanduser()
    if not resolved.is_absolute():
        resolved = base.expanduser() / resolved
    return resolved


def config_path(home: str | os.PathLike[str] | None = None) -> Path:
    """``<hermes home>/config.yaml`` — the file ``hermes mcp add`` writes."""
    return hermes_home(home) / CONFIG_NAME


def env_path(home: str | os.PathLike[str] | None = None) -> Path:
    """``<hermes home>/.env`` — where Hermes reads ``${VAR}`` placeholders from."""
    return hermes_home(home) / ENV_NAME


def plugin_root(home: str | os.PathLike[str] | None = None) -> Path:
    """``<hermes home>/plugins/tortoise-volunteer`` — the GLOBAL plugin target.

    Hermes discovers plugins from ``~/.hermes/plugins/``, project-local
    ``.hermes/plugins/``, and pip entry points. The global directory is the one
    that loads with no further opt-in: a project-local directory needs
    ``HERMES_ENABLE_PROJECT_PLUGINS=1`` as well as ``hermes plugins enable``.
    """
    return hermes_home(home) / "plugins" / PLUGIN_DIRNAME


# ── the entry, read from the parsed document ──────────────────────────────


def _same_mcp_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().rstrip("/") == MCP_URL


def _entry_is_ours(entry: object) -> bool:
    """Whether an existing ``mcp_servers.tortoise`` is provably Tortoise's.

    Two independent proofs, any one sufficient: the URL is our hosted MCP
    endpoint; the ``command``/``args`` name ``tortoise`` (the credential-free
    bridge, or a self-hosted ``tortoise mcp``/``tortoise serve``).

    The marker comment this module writes is NOT a third proof — see ``MARKER``:
    it exists for the human reading the file, and this function deliberately does
    not consult it, so an entry whose URL the user changed is refused.

    A non-mapping entry — a bare string, a list — is never ours; the caller
    refuses rather than replacing a shape it cannot read.
    """
    if not isinstance(entry, dict):
        return False
    if _same_mcp_url(entry.get("url")):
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
    if isinstance(entry.get("url"), str):
        bits.append(f"url {entry['url']!r}")
    if isinstance(entry.get("command"), str):
        bits.append(f"command {entry['command']!r}")
    if isinstance(entry.get("auth"), str):
        bits.append(f"auth {entry['auth']!r}")
    if "headers" in entry:
        bits.append("a headers block")
    return ", ".join(bits) if bits else "an entry with no url/command"


# ── text helpers ──────────────────────────────────────────────────────────


def _describe_shape(value: object) -> str:
    """A shape a refusal can say out loud: ``an int (5)``, ``a list of 1 item``.

    ⛔ The template used to be ``a {type} ({value!r})``, which rendered
    ``a int (5)`` — the refusal was right and its grammar was not. The article
    follows the type name's FIRST LETTER (see :func:`_article`), and a container
    names its CARDINALITY instead of dumping its whole repr into a sentence (a
    200-item list printed in full buries the refusal it is part of).
    """
    name = type(value).__name__
    # A YAML sequence or a ``!!set`` are the only containers that reach here:
    # ``_describe_entry`` returns before this for a mapping (it formats the entry
    # itself), and YAML yields no tuples. Naming only the reachable shapes keeps
    # the branch honest instead of listing Python types the caller cannot pass.
    if isinstance(value, (list, set)):
        count = len(value)
        return (f"{_article(name)} {name} of {count} "
                f"item{'' if count == 1 else 's'}")
    return f"{_article(name)} {name} ({value!r})"


def _article(word: str) -> str:
    """``a``/``an`` by the word's first letter — ``an int``, ``a list``."""
    return "an" if word[:1].lower() in "aeiou" else "a"


def _child_indent(lines: list[str], index: int, *, parent_indent: int) -> int:
    """The indentation of ``mcp_servers``' first child, or a 2-space default.

    A block mapping's keys must all sit at ONE indentation, so the new entry has
    to adopt the file's own — inserting at a different depth is a YAML error, and
    a file the user indented with four spaces is as valid as one with two.
    """
    for line in lines[index + 1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        return indent if indent > parent_indent else parent_indent + 2
    return parent_indent + 2


def _mcp_servers_line(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        m = _TOP_KEY.match(line.rstrip("\n"))
        if m:
            return i
    return None


def _rest_is_empty(rest: str) -> bool:
    """Whether what follows ``mcp_servers:`` is only whitespace/comment.

    A flow-style value (``mcp_servers: {}``, ``mcp_servers: {tortoise: {...}}``)
    cannot be merged by a line edit, and guessing would corrupt the document —
    the caller refuses and says so instead.
    """
    without_comment = re.sub(r"#.*$", "", rest)
    return without_comment.strip() == ""


def _line_terminator(text: str) -> str:
    """The document's dominant line ending, so an edit does not restyle the file."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def _entry_lines(child_indent: int, *, bearer: bool) -> list[str]:
    pad = " " * child_indent
    key_pad = " " * (child_indent + 2)
    lines = [
        f"{pad}{MCP_SERVER_NAME}:",
        f"{key_pad}{MARKER}",
        f'{key_pad}url: "{MCP_URL}"',
    ]
    if bearer:
        lines.append(f"{key_pad}headers:")
        lines.append(f'{key_pad}  Authorization: "Bearer ${{{BEARER_ENV_VAR}}}"')
    else:
        lines.append(f"{key_pad}auth: oauth")
    return [line + "\n" for line in lines]


def _has_children(lines: list[str], index: int) -> bool:
    """Whether the ``mcp_servers`` mapping has any key left beneath it."""
    for line in lines[index + 1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return (len(line) - len(line.lstrip())) > 0
    return False


def _block_extent(lines: list[str], start: int, indent: int) -> int:
    """The index one past the last line belonging to the block at ``start``.

    A block owns every following line that is blank or MORE deeply indented, so
    the marker comment INSIDE the entry and a trailing comment inside it are both
    part of it.

    ⛔ A COMMENT AT THE BLOCK'S OWN INDENTATION IS DECIDED BY WHAT COMES NEXT, not
    by its indent alone, and getting this wrong is silent DATA LOSS in the user's
    file:

    * if the next non-blank, non-comment line is MORE deeply indented, the comment
      sits BETWEEN the key and its children and is part of the block —
      ``tortoise:`` / ``  # the hosted server`` / ``    url: …`` is one entry;
    * if it is at ``<= indent``, the comment heads a SIBLING and is NOT ours —
      the old ``>= indent`` arm swallowed ``  # explains the server below, do not
      delete`` into our block and then deleted it.

    Stopping at the first own-indent line (the arm before this one) was the OTHER
    failure: it ended the block at the comment and left the children behind,
    re-parented under ``mcp_servers`` as if the user had written them there —
    ``changed=True``, no refusal, and ``mcp_servers.url`` in the file afterwards.
    """
    end = start + 1
    for i in range(start + 1, len(lines)):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            end = i + 1
            continue
        line_indent = len(line) - len(line.lstrip())
        if line_indent > indent:
            end = i + 1
            continue
        if stripped.startswith("#") and line_indent == indent:
            nxt = _next_significant_indent(lines, i, indent)
            if nxt is not None and nxt > indent:
                end = i + 1
                continue
        break
    return end


def _sans_our_entry(document) -> dict:
    """The document's servers with OUR entry removed, for a semantic comparison.

    Used to verify a removal: anything else that moves (a re-parented child, a
    dropped sibling) makes the two sides differ, and the caller refuses rather
    than writing the file. Normalises a missing/None ``mcp_servers`` to ``{}`` so
    "our entry was the only child and the key went with it" compares equal.
    """
    if not isinstance(document, dict):
        return {"__top_level__": document}
    servers = document.get("mcp_servers")
    rest = dict(document)
    if isinstance(servers, dict):
        rest["mcp_servers"] = {k: v for k, v in servers.items()
                               if k != MCP_SERVER_NAME}
        if not rest["mcp_servers"]:
            rest["mcp_servers"] = None
    elif servers is None:
        rest["mcp_servers"] = None
    return rest


def _next_significant_indent(lines: list[str], start: int,
                             indent: int) -> int | None:
    """Indent of the next non-blank, non-comment line after ``start``."""
    for i in range(start + 1, len(lines)):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return len(line) - len(line.lstrip())
    return None


def _load(text: str):
    """Parse ``text``, or return ``None`` for an empty document.

    Raises ``ValueError`` for anything the merge cannot reason about — the
    caller turns that into a refusal, never into a rewrite.
    """
    import yaml

    if not text.strip():
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:  # a user file we must never clobber
        # ⛔ ONE LINE, NO PARENTHESES, OWNED HERE. Every caller wraps this text in
        # its own `(…)`, and PyYAML's message is itself multi-line (a caret, a
        # `<unicode string>` location, a blank final line) — spliced verbatim it
        # produced eight lines of stderr whose closing parenthesis landed after
        # the caret, in BOTH the merge and the removal arms.
        #
        # ⛔ AND THE SUMMARY IS THE PROBLEM, NOT THE FIRST LINE OF THE DUMP. For
        # every `MarkedYAMLError` that carries a context, line 1 is the CONTEXT
        # clause — `while scanning for the next token`, `while scanning a quoted
        # scalar` — so a first-line summary named nothing that was wrong. The
        # `problem` attribute is always the defect itself, on one line:
        # `found character '\t' that cannot start any token`,
        # `expected ',' or '}', but got '<stream end>'`.
        problem = getattr(exc, "problem", None)
        first = (problem or (str(exc).splitlines() or [""])[0]).strip()
        raise ValueError(
            f"it is not valid YAML — {exc.__class__.__name__}: {first}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(
            f"its top level is {_describe_shape(data)}, not a mapping")
    return data


def merge_config_text(text: str, *, bearer: bool = False) -> tuple[str, MergeResult]:
    """Merge ``mcp_servers.tortoise`` into ``text``.

    Returns ``(new_text, result)``. On a refusal ``new_text`` is ``text``
    unchanged — the caller is expected to check ``result.ok`` before writing, so
    a caller that forgot cannot silently apply a refused document.

    Idempotent: an already-present entry of ours is reported and left byte-for-
    byte alone (a re-run writes nothing), and ``--api-key`` on a machine that
    already has the OAuth entry does NOT rewrite it — switching a working entry
    to a static token is the user's call, not an upgrade's.
    """
    try:
        data = _load(text)
    except ValueError as exc:
        # The remedy is the fix THIS document needs: a file that does not parse
        # needs its YAML repaired, not an entry added under a key nobody can read.
        return text, MergeResult(refusal=(
            f"the Hermes config could not be merged: {exc}. Fix the file and "
            "re-run."))

    servers = data.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        return text, MergeResult(refusal=(
            'the Hermes config has an "mcp_servers" key that is not a mapping '
            f"({_describe_entry(servers)}) — refusing to touch it. Merge the "
            f"{MCP_SERVER_NAME!r} entry by hand."))

    existing = (servers or {}).get(MCP_SERVER_NAME)
    if existing is not None:
        if _entry_is_ours(existing):
            return text, MergeResult(actions=(
                f"the Hermes config already points mcp_servers.{MCP_SERVER_NAME} "
                f"at Tortoise ({_describe_entry(existing)}) — left unchanged",))
        return text, MergeResult(refusal=(
            f'the Hermes config already has an mcp_servers.{MCP_SERVER_NAME} '
            f"entry this installer cannot prove it wrote ({_describe_entry(existing)}) "
            "— refusing to overwrite it. Rename or remove it, then re-run."))

    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    index = _mcp_servers_line(lines)
    if index is None and servers is not None:
        # ⛔ THE PARSED DOCUMENT ALREADY SAID THE KEY IS THERE, so the LINE scan
        # failing to see it (a quoted `"mcp_servers":`, a BOM on line 1) must be
        # a REFUSAL, never a second key appended at the end: YAML is last-wins, so
        # the duplicate shadows every server the user had and the pre-write
        # read-back still passes (it sees OUR entry). Measured: appending over a
        # quoted key dropped `filesystem` from the effective config.
        return text, MergeResult(refusal=(
            "the Hermes config's mcp_servers key is not written in a form this "
            f"line merge can see (an mcp_servers mapping with keys "
            f"{', '.join(sorted(map(str, servers)))} is present, but the key is "
            "not matched at column 0) — refusing to add a second mcp_servers key; "
            f"add the {MCP_SERVER_NAME!r} entry by hand."))
    if index is not None:
        m = _TOP_KEY.match(lines[index].rstrip("\n"))
        rest = m.group("rest") if m else ""
        if not _rest_is_empty(rest):
            return text, MergeResult(refusal=(
                "the Hermes config writes mcp_servers in flow style "
                f"({lines[index].strip()!r}), which a line merge cannot extend "
                "safely — add the tortoise entry to it by hand."))
    # ⛔ THE DOCUMENT'S OWN LINE ENDING IS PART OF "LEAVE THE REST ALONE".
    # `_read` preserves CRLF, so a block spliced in with bare `\n` would rewrite
    # only our lines while every other line keeps `\r\n` — a mixed-ending file
    # where the user had a consistent one. Our block is emitted in the file's
    # dominant terminator instead.
    terminator = _line_terminator(text)
    if index is not None:
        child = _child_indent(lines, index, parent_indent=0)
        added = [line.replace("\n", terminator)
                 for line in _entry_lines(child, bearer=bearer)]
        new_lines = [*lines[:index + 1], *added, *lines[index + 1:]]
    else:
        if lines and lines[-1].strip():
            lines.append(terminator)
        added = [f"mcp_servers:{terminator}", *(
            line.replace("\n", terminator)
            for line in _entry_lines(2, bearer=bearer))]
        new_lines = lines + added

    new_text = "".join(new_lines)
    # Verify before reporting success: a document that no longer parses (or no
    # longer carries the entry) is a bug in this module, and the caller must
    # never write it over the user's file.
    try:
        check = _load(new_text)
    except ValueError as exc:
        return text, MergeResult(refusal=(
            f"the merged Hermes config would not be valid YAML ({exc}) — "
            "nothing was written; add the entry by hand."))
    applied = (check.get("mcp_servers") or {}).get(MCP_SERVER_NAME)
    if not isinstance(applied, dict) or not _entry_is_ours(applied):
        return text, MergeResult(refusal=(
            "the merged Hermes config does not read back as the tortoise entry "
            "— nothing was written; add it by hand."))

    how = ("a bearer header referencing "
           f"${{{BEARER_ENV_VAR}}} in {ENV_NAME}" if bearer
           else "browser OAuth (auth: oauth, no credential in the file)")
    return new_text, MergeResult(changed=True, actions=(
        f"added mcp_servers.{MCP_SERVER_NAME} to the Hermes config ({how})",))


def remove_config_text(text: str) -> tuple[str, MergeResult]:
    """Remove OUR ``mcp_servers.tortoise`` entry — and nothing else.

    The inverse of :func:`merge_config_text`. It removes the entry's own block
    (its key line, its children, and the marker comment inside it) and leaves
    every other server, every comment and the key order untouched. ⛔ When our
    entry was the ``mcp_servers:`` key's ONLY child, the key line goes too: an
    empty ``mcp_servers:`` is YAML ``null``, not an empty mapping, so a loader
    doing ``config["mcp_servers"].items()`` raises on it — either this installer
    created that line (the marker was in the block, so the two arrived
    together) or it was already null, and dropping it leaves the document
    semantically identical to no key at all. Every OTHER server, comment and
    key stays exactly where it was.
    """
    lines = text.splitlines(keepends=True)
    # \u26d4 PARSE FIRST, AND CHECK THE SHAPE BEFORE ANY `.get`. A parse SUCCEEDS
    # for `mcp_servers: 5`, a list and a string; the shape check is what makes
    # that a refusal instead of an `AttributeError` escaping from this verb after
    # the plugin was already deleted. (The merge arm has always done this; the
    # removal arm did not.)
    try:
        document = _load(text)
        servers_seen = document.get("mcp_servers")
        parse_error = None
    except ValueError as exc:
        # ⛔ THE ERROR IS KEPT, NOT THROWN AWAY. `servers_seen = None` for a
        # document that failed to parse is indistinguishable from a document with
        # no `mcp_servers` key, and the arms below then answered "the config has
        # no mcp_servers key — nothing to remove" (visible key) or "no
        # mcp_servers.tortoise entry — nothing to remove" (invisible key) at rc 0
        # over a file with our entry in it, leaving the whole tool surface
        # connected behind a clean exit.
        document = {}
        servers_seen = None
        parse_error = exc
    if servers_seen is not None and not isinstance(servers_seen, dict):
        return text, MergeResult(refusal=(
            'the Hermes config has an "mcp_servers" key that is not a mapping '
            f"({_describe_entry(servers_seen)}) — refusing to edit it; make "
            "mcp_servers a mapping, or delete the key, by hand."))
    # ⛔ HOISTED ABOVE BOTH SCAN ARMS: an unparseable document is ONE state, and
    # a refusal placed inside `index is None` covered only the key the line scan
    # cannot see. The visible-key form (`mcp_servers: {tortoise: {…` truncated)
    # reached the block scan, missed our entry line, and still answered "no entry
    # — nothing to remove" at rc 0 over a config holding it.
    if parse_error is not None:
        # ⛔ THE REMEDY IS THE FIX THIS DOCUMENT NEEDS, NOT AN ENTRY THAT MAY NOT
        # EXIST: a file that fails to parse for an unrelated reason (`a: [1,`)
        # cannot support "remove the tortoise entry by hand" — that is the same
        # advice-at-a-state-that-does-not-hold defect the quoted-key arm closes.
        # ⛔ AND THE EXCEPTION IS ALREADY ONE LINE (see `_load`): PyYAML's dump is
        # multi-line with a caret and a `<unicode string>` location, and splicing
        # it in produced eight lines of stderr with the refusal's own closing
        # parenthesis stranded after the caret.
        return text, MergeResult(refusal=(
            f"the Hermes config could not be read ({parse_error}) — fix it and "
            "re-run; if an "
            f"mcp_servers.{MCP_SERVER_NAME} entry is still there, remove it by "
            "hand."))
    index = _mcp_servers_line(lines)
    if index is None:
        # \u26d4 THE KEY CAN BE PRESENT AND STILL BE INVISIBLE TO THE LINE SCAN (a
        # quoted `"mcp_servers":`, a BOM on line 1). Answering "there is no key"
        # about a config that plainly has one is the same false verdict this
        # module refuses elsewhere — say the form is one this verb cannot invert.
        if servers_seen is not None and (servers_seen.get(MCP_SERVER_NAME)
                                         is not None):
            # A refusal, like the flow-style arm below: an entry this verb
            # declined to remove is a FAILED uninstall, not a completed one.
            # ⛔ GATED ON OUR ENTRY, NOT ON THE KEY. `servers_seen` is the PARSED
            # document and this arm only runs when it is a mapping, so it already
            # knows whether our key is there: refusing on "the key is present"
            # alone turned an uninstall over a config holding NONE of ours (a
            # quoted key with only foreign servers, a BOM) into rc 1 with advice
            # to remove an entry that does not exist.
            return text, MergeResult(refusal=(
                "the Hermes config's mcp_servers key is not written in a form "
                "this verb can invert (it is present, but not matched at column "
                "0) — the entry was not removed; remove the tortoise entry by "
                "hand."))
        if servers_seen is None:
            return text, MergeResult(actions=(
                "the Hermes config has no mcp_servers key — nothing to remove",))
        # The key IS there (the parse succeeded) and it does not carry our entry:
        # nothing of ours to remove, and no reason to refuse. The sentence names
        # the ENTRY, because "there is no key" about a config that plainly has one
        # is the false verdict this whole arm exists to end.
        return text, MergeResult(actions=(
            f"the Hermes config has no mcp_servers.{MCP_SERVER_NAME} entry — "
            "nothing to remove",))
    child = _child_indent(lines, index, parent_indent=0)
    entry_re = re.compile(rf"^[ \t]{{{child}}}{re.escape(MCP_SERVER_NAME)}[ \t]*:")
    start = None
    for i in range(index + 1, len(lines)):
        line = lines[i]
        if entry_re.match(line.rstrip("\n")):
            start = i
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(line) - len(line.lstrip()) < child:
            # STRICTLY less than the block indent: a SIBLING at `child` is still
            # inside `mcp_servers`, and breaking on it (`<=`) made this scan
            # unable to see an entry that is not the FIRST child — every entry
            # this installer writes is first, but `hermes mcp add` appends, and
            # this module's own remediation text tells the user to add ours by
            # hand. Measured: an entry written after `filesystem:` was never
            # removed, and the uninstall exited 0 over it.
            break  # left mcp_servers' block without meeting our key
    if start is None:
        # ⛔ "NO ENTRY" AND "AN ENTRY IN A FORM WE CANNOT INVERT" ARE DIFFERENT
        # ANSWERS. The flow style this module refuses to rewrite falls straight
        # through the scan above, and the old message told the user the config
        # held no entry while the config plainly held one.
        present = (servers_seen is not None
                   and servers_seen.get(MCP_SERVER_NAME) is not None)
        if present:
            # ⛔ A REFUSAL, NOT A NOTE. The message was honest and the exit code
            # was not: `--uninstall` printed the sentence and exited 0, so a
            # script reading only the status believed Tortoise was disconnected
            # while the tool surface was intact. The merge arm already refuses
            # (→ rc 1) on the identical condition, so the two arms of one verb
            # must not disagree about it.
            return text, MergeResult(refusal=(
                "the tortoise entry in the Hermes config is written in a form "
                "this verb cannot invert (it is not a block mapping under "
                "mcp_servers) — the entry was not removed; remove it by hand."))
        return text, MergeResult(actions=(
            f"the Hermes config has no mcp_servers.{MCP_SERVER_NAME} entry — "
            "nothing to remove",))

    # ⛔ ONE PARSE, NOT TWO. `parse_error` is `None` by the time control reaches
    # here, so `_load` over the same text cannot raise — a second guarded parse
    # left a refusal that was unreachable, carrying the very advice-at-a-
    # nonexistent-state wording this diff removed from the arm above.
    parsed = (document.get("mcp_servers") or {}).get(MCP_SERVER_NAME)
    if not _entry_is_ours(parsed):
        return text, MergeResult(refusal=(
            f'the Hermes config\'s mcp_servers.{MCP_SERVER_NAME} entry is not '
            f"provably ours ({_describe_entry(parsed)}) — refusing to delete "
            "it."))

    end = _block_extent(lines, start, child)
    removed = "".join(lines[start:end])
    has_marker = MARKER in removed
    new_lines = lines[:start] + lines[end:]

    # ⛔ AN EMPTY ``mcp_servers:`` KEY IS NOT AN EMPTY MAPPING — it is YAML
    # ``null``, and a loader that does ``config["mcp_servers"].items()`` raises
    # on it. When our entry was the key's ONLY child the key line is dropped too:
    # either this installer created it (the marker was in the block, so the entry
    # and its parent arrived together) or it was already null, and removing it
    # leaves the document semantically identical to no key at all.
    if not _has_children(new_lines, index):
        new_lines = new_lines[:index] + new_lines[index + 1:]
    new_text = "".join(new_lines)

    try:
        check = _load(new_text)
    except ValueError as exc:
        return text, MergeResult(refusal=(
            f"removing the entry would leave invalid YAML ({exc}) — nothing "
            "was written."))
    if (check.get("mcp_servers") or {}).get(MCP_SERVER_NAME) is not None:
        return text, MergeResult(refusal=(
            "the tortoise entry survived the removal (it is written in a form "
            "this verb cannot invert) — nothing was written; remove it by hand."))
    # ⛔ THE LEXICAL CHECK ABOVE CANNOT SEE A RE-PARENTED CHILD. `_block_extent`
    # cutting mid-entry leaves our key's children under `mcp_servers` itself, and
    # `servers.get(MCP_SERVER_NAME) is None` is then TRUE while the user's document
    # has gained keys they never wrote (`mcp_servers.url`). Compare the DOCUMENT:
    # every other server, and the rest of the mapping, must come out identical.
    before = _sans_our_entry(_load(text))
    if _sans_our_entry(check) != before:
        return text, MergeResult(refusal=(
            "removing the tortoise entry would change other keys under "
            "mcp_servers (the entry's block boundary is not detectable) — "
            "nothing was written; remove it by hand."))

    tail = (" (with its tortoise-managed marker)" if has_marker else "")
    return new_text, MergeResult(changed=True, actions=(
        f"removed mcp_servers.{MCP_SERVER_NAME} from the Hermes config{tail}",))


# ── filesystem entry points (both callers delegate here) ──────────────────


def _read(path: Path) -> tuple[str, str | None]:
    # ``newline=""`` keeps the file's OWN terminators: the default universal-
    # newline mode translates CRLF to LF on read, so one install rewrote every
    # line of a CRLF ``config.yaml`` — the whole file changing, not just our
    # block, against this module's line-edit contract.
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read(), None
    except FileNotFoundError:
        return "", None
    except OSError as exc:
        return "", (f"{path} could not be read ({exc}) — refusing to touch it; "
                     "fix the file and re-run")
    # ⛔ NON-UTF-8 IS A READ FAILURE, NOT A TRACEBACK. `UnicodeDecodeError` is a
    # `ValueError`, so it escaped every `except OSError` here: a non-UTF-8
    # `config.yaml` produced `Install failed: UnicodeDecodeError: …` with no file
    # named, and a non-UTF-8 `.env` removed the plugin, left the entry, and
    # reported the same codec string — a half-uninstall as an interpreter
    # exception, against this module's "never a traceback" contract. Fail CLOSED
    # (a refusal, not "no entry"): undecodable bytes prove nothing about what the
    # file holds. The plugin's own reader guards this since the same review.
    except UnicodeDecodeError as exc:
        return "", (f"{path} could not be read (not UTF-8: {exc}) — refusing to "
                     "touch it; re-save the file as UTF-8 and re-run")


def _write(path: Path, text: str, *, mode: int | None = None) -> None:
    """Atomic write, preserving the file's mode when it already exists.

    ``mode`` is the mode for a NEW file only. ``mkstemp`` creates 0600 and this
    function would otherwise chmod every new file to 0644; a caller writing a
    SECRET must pass ``0o600`` (``~/.hermes/.env`` holds the API key, and a
    0644 file there is readable by every local user on a 0755-``$HOME`` host).
    An EXISTING file keeps its own mode, because the user may have set it
    deliberately — EXCEPT when the caller is writing a secret: a secret is never
    left wider than ``mode``, so a stale 0644 ``.env`` (every one this installer
    created before the 0600 fix) is REPAIRED on the next write instead of being
    preserved at world-readable. Tightening only, never widening: a deliberate
    0400 survives.

    A SYMLINKED config is followed, not replaced: ``os.replace`` detaches the
    link and leaves the dotfiles source stale, so the resolved leaf is the write
    target while the link stays a link (the same rule this command applies when
    it REFUSES a symlinked plugin directory).
    """
    import tempfile

    target = path
    if path.is_symlink():
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            # A dangling link: nothing to follow, and clobbering it is the one
            # thing we must not do.
            raise OSError(
                f"{path} is a symlink that cannot be resolved") from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    file_mode = 0
    try:
        file_mode = target.stat().st_mode & 0o777
    except OSError:
        file_mode = mode if mode is not None else 0o644
    if mode is not None:
        # ⛔ A NUMERIC `min` IS NOT A BIT INTERSECTION. `min(0o444, 0o600)` is `0o444`
        # — so a stale 0444 `.env` kept its group/world READ bits WHILE a live `tt_`
        # key was written into it, at rc 0 with no warning, against this function's
        # own "a secret is never left wider than ``mode``". Intersecting can only
        # narrow: 0644/0660/0755 → 0600, a deliberate 0400 stays 0400, 0444 → 0400.
        # ⛔ AND AN EMPTY INTERSECTION IS NOT "NO MODE": `0o000 & 0o600` is 0, and the
        # `file_mode or 0o644` below then wrote a live `tt_` key WORLD-READABLE — the
        # one outcome this promise forbids. Reachable whenever the READ succeeded on
        # a file whose owner bits are clear (root, or CAP_DAC_OVERRIDE, on a 0o000 or
        # execute-only `.env`) — i.e. exactly when the file is somebody's credential.
        # The empty case falls back to the CALLER's ``mode``: that is the ceiling, and
        # the file's own mode is the floor, so this can still only narrow.
        file_mode = (file_mode & mode) or mode
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(tmp, file_mode or 0o644)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def merge_env_text(text: str, key: str, value: str) -> tuple[str, MergeResult]:
    """Add ``KEY=value`` to ``~/.hermes/.env`` without overwriting anything.

    ``.env`` is a plain ``KEY=value`` file Hermes loads into the environment, so
    the bearer token never appears in ``config.yaml``. An existing line for the
    SAME key is never replaced: a different value is somebody's deliberate
    choice (or another install), and silently rotating a token is not this
    installer's call.
    """
    line_re = re.compile(rf"^[ \t]*(?:export[ \t]+)?{re.escape(key)}[ \t]*=(.*)$")
    for line in text.splitlines():
        m = line_re.match(line)
        if m:
            if m.group(1).strip().strip('"\'') == value:
                return text, MergeResult(actions=(
                    f"{key} is already set in the Hermes .env — left unchanged",))
            return text, MergeResult(refusal=(
                f"{key} is already set in the Hermes .env with a DIFFERENT "
                "value — refusing to overwrite it. Update it by hand."))
    new = text
    if new and not new.endswith("\n"):
        new += "\n"
    new += f"{key}={value}\n"
    return new, MergeResult(changed=True, actions=(
        f"set {key} in the Hermes .env (the token stays out of config.yaml)",))


def remove_env_text(text: str, key: str) -> tuple[str, MergeResult]:
    """Drop the ``KEY=value`` line this module added, and only that line."""
    line_re = re.compile(rf"^[ \t]*(?:export[ \t]+)?{re.escape(key)}[ \t]*=.*\n?", re.M)
    new, count = line_re.subn("", text)
    if not count:
        return text, MergeResult(actions=(
            f"{key} is not set in the Hermes .env — nothing to remove",))
    return new, MergeResult(changed=True, actions=(
        f"removed {key} from the Hermes .env",))


def install_mcp_entry(*, home: str | os.PathLike[str] | None = None,
                      api_key: str | None = None,
                      dry_run: bool = False) -> MergeResult:
    """Merge the entry into the user's Hermes config, and store the credential.

    ⛔ THE TWO HALVES ARE INDEPENDENT CREDENTIALS, and the docstring used to
    describe them as one ("… and ``.env`` for bearer", ``api_key`` "referenced by
    a ``${VAR}`` header"): the `.env` line is the CAPTURE credential, which the
    plugin reads directly, so it is written on the OAuth path too — gating it on
    the config entry's shape left capture silently inactive on the DEFAULT
    install while reporting success. `api_key` is written to ``~/.hermes/.env``
    and never into ``config.yaml``; whether the ENTRY interpolates
    ``${MCP_TORTOISE_API_KEY}`` is decided by the entry in force, and changes
    only the wording. A value that is not a Tortoise key is REFUSED rather than
    written: the accepted families are the ones the MCP boundary accepts
    (``tt_``/``tk_`` — see ``_API_KEY_PREFIXES``), and a stray secret in a config
    file is the leak the env-indirection exists to prevent.
    """
    path = config_path(home)
    text, read_error = _read(path)
    if read_error:
        return MergeResult(refusal=read_error)

    env_result = MergeResult()
    env_file = env_path(home)
    env_text = ""
    if api_key is not None:
        if not api_key.startswith(_API_KEY_PREFIXES):
            return MergeResult(refusal=(
                "the value given for --api-key is not a Tortoise key (a "
                "`tt_…` personal key or a `tk_…` graph/scoped key) — refusing "
                f"to write it to {env_file}."))
        env_text, env_read_error = _read(env_file)
        if env_read_error:
            return MergeResult(refusal=env_read_error)
        new_env, env_result = merge_env_text(env_text, BEARER_ENV_VAR, api_key)
        if not env_result.ok:
            return env_result

    new_text, result = merge_config_text(text, bearer=api_key is not None)
    if not result.ok:
        return result

    actions: list[str] = []
    changed = False
    # The `.env` line is the CAPTURE credential, not a property of the config
    # entry: the plugin resolves it directly
    # (`hermes-plugin/__init__.py::_capture_config` reads TORTOISE_API_KEY or
    # MCP_TORTOISE_API_KEY from this file). So it is written whenever the caller
    # asked for a key — including on the DEFAULT (OAuth) install, where
    # `merge_config_text` leaves the entry alone and no header interpolates the
    # variable. Gating this on the config's shape made `--api-key` over an OAuth
    # entry silently leave capture INACTIVE while reporting success.
    effective = new_text if result.changed else text
    needs_bearer = BEARER_ENV_VAR in effective
    write_env = api_key is not None and env_result.changed

    if result.changed:
        if dry_run:
            actions.append(f"[dry-run] would add mcp_servers.{MCP_SERVER_NAME} "
                           f"to {path}")
        changed = True
    else:
        actions.extend(result.actions)

    if not dry_run and (result.changed or write_env):
        # The SECRET is written FIRST, then the config that references it. A
        # config carrying `Authorization: Bearer ${MCP_TORTOISE_API_KEY}` for a
        # variable that was never written is a 401 the user cannot see, and
        # there is no rollback between these two writes — so the order is the
        # failure contract. Each failure is its own refusal naming the file that
        # actually failed, never a traceback (the plugin half of this same
        # install reports its own write failures the same way).
        if write_env:
            try:
                _write(env_file, new_env, mode=0o600)
            except OSError as exc:
                return MergeResult(refusal=(
                    f"{env_file} could not be written ({exc}) — refusing to "
                    "leave a half-written Hermes install; fix the file and "
                    "re-run"))
        if result.changed:
            try:
                _write(path, new_text)
            except OSError as exc:
                # ⛔ THE CONFIG WRITE COMES SECOND AND THE SECRET WRITE ALREADY
                # HAPPENED — so this is NOT "nothing was half-written", and saying so
                # would leave a live `tt_` credential in `~/.hermes/.env` while the
                # run reports no residue at all. Report the write that DID land, the
                # way the `remove_mcp_entry` arm reports "the entry is gone but the
                # credential is still there".
                if write_env:
                    actions.append(
                        f"set {BEARER_ENV_VAR} in {env_file} (that part did "
                        "land)")
                    return MergeResult(actions=tuple(actions), refusal=(
                        f"{path} could not be written ({exc}) — the credential "
                        f"WAS written to {env_file} but the MCP entry was not, "
                        "so the Hermes install is PARTIAL; re-run after fixing "
                        "the file"))
                # ⛔ NO CREDENTIAL WAS WRITTEN ON THIS PATH (no `--api-key`, or a key
                # already in force), so the sentence above would name a secret that
                # does not exist and point the user at `~/.hermes/.env`. The two
                # arms differ in what they must REPORT, not just in what they did.
                return MergeResult(actions=tuple(actions), refusal=(
                    f"{path} could not be written ({exc}) — nothing was written "
                    f"to {env_file} and the MCP entry is missing; re-run after "
                    "fixing the file"))
            actions.append(f"added mcp_servers.{MCP_SERVER_NAME} to {path}")

    if dry_run and api_key is not None and not write_env:
        # ⛔ THE PREDICTION MUST EQUAL THE REAL RUN — including this repair. The
        # idempotent re-run tightens an over-wide credential file, and a dry run
        # that stayed silent about it was the ONE action it did not report.
        loose = _loose_secret_mode(env_file)
        if loose is not None:
            actions.append(f"[dry-run] would tighten {env_file} from {loose:o} "
                           f"to {loose & 0o600:o} (a credential file must not be "
                           "group/world readable)")
    if not dry_run and api_key is not None and not write_env:
        # ⛔ THE IDEMPOTENT RE-RUN IS THE COMMON PATH, and it was the one path
        # that could still leave a live key world-readable: when the key is
        # already in `.env` with the same value nothing is WRITTEN, so the 0600
        # repair never ran — the population the mode fix exists for (every
        # `.env` this installer created at 0644 before it) stayed 0644 forever.
        # Tightening only: a deliberate 0400 is left alone.
        tightened, tighten_error = _tighten_secret_mode(env_file)
        if tighten_error is not None:
            # ⛔ A REFUSAL, NOT A SILENT SUCCESS: the file still carries the live
            # key at the WIDE mode. `actions` carries whatever else landed (the
            # MergeResult partial-refusal arm), and the sentence names the file,
            # the mode it kept and the one it could not set.
            return MergeResult(changed=changed, actions=tuple(actions), refusal=(
                f"{env_file} holds {BEARER_ENV_VAR} and is still at "
                f"{tightened:o} (could not tighten it to {tightened & 0o600:o}: "
                f"{tighten_error}) — the credential is readable by other local "
                "users; fix that file's mode by hand, or revoke the key"))
        if tightened is not None:
            # ⛔ NAME THE MODE THAT WAS ACTUALLY SET. `mode & 0o600` on a 0444 file
            # lands at 0400, so the old "it is now 600" was a printed lie — and one
            # the dry run above it did not share (0444 → "to 600" there).
            actions.append(
                f"{env_file} held {BEARER_ENV_VAR} at {tightened:o} — it is "
                f"now {tightened & 0o600:o} (a credential file must not be "
                "group/world readable)")

    if write_env:
        if dry_run:
            actions.append(f"[dry-run] would set {BEARER_ENV_VAR} in {env_file}")
        else:
            actions.extend(env_result.actions)
        changed = True
    if api_key is not None and not needs_bearer:
        # The key IS stored (above, for capture), but the config entry keeps the
        # form the user chose. Say which half is in force — on THIS run, the one
        # that creates the split — rather than implying a bearer header was
        # written. Gated on `needs_bearer`, NOT on `write_env`: gating it on the
        # write made the explanation appear only on a re-run, when nothing
        # needed doing.
        actions.append(
            f"mcp_servers.{MCP_SERVER_NAME} keeps its existing form (no "
            f"{BEARER_ENV_VAR} header) — the key is stored for the CAPTURE half "
            "only; run `tortoise install hermes --uninstall` first to switch "
            "the MCP entry to the bearer form")
    return MergeResult(changed=changed, actions=tuple(actions))


def _loose_secret_mode(path: Path) -> int | None:
    """The OLD mode of a credential file that is too wide, or ``None``.

    Read-only half of :func:`_tighten_secret_mode`, so a dry run can REPORT the
    repair without performing it. ``None`` when there is nothing to do: no file,
    already tight, or a file that does not carry the credential.
    """
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return None
    if not mode & 0o077:
        return None
    # ⛔ ``_read`` NEVER RAISES: every failure is a ``("", reason)`` return, so the
    # `except OSError` that used to wrap this call was a branch no input could
    # take. An empty text reads as "no credential here" below, which is the
    # answer an unreadable file must give a READ-ONLY probe.
    text, _reason = _read(path)
    return mode if BEARER_ENV_VAR in text else None


def _tighten_secret_mode(path: Path) -> tuple[int | None, OSError | None]:
    """Drop a secret-bearing file's group/world bits; report what happened.

    Returns ``(old_mode, error)``:

    * ``(None, None)`` — nothing to do (no file, already tight, or no credential
      in it), and the caller says nothing;
    * ``(mode, None)`` — the file moved from ``mode`` to ``mode & 0o600``;
    * ``(mode, exc)`` — the file is STILL at ``mode``: the chmod failed. ⛔ The
      failure is RETURNED, never swallowed: a live key left group/world readable
      while the run reports a clean success is the state this repair exists to
      end, and a single ``None`` made "nothing to do" and "could not do it"
      indistinguishable.

    Tightening only — a deliberate 0400 stays 0400. ⛔ The result is ``mode & 0o600``,
    NOT ``mode & ~0o077``: `~0o077` on a ``0755`` file yields ``0700``, i.e. it
    keeps the owner-execute bit, and the two callers' messages name the mode they
    actually set from this return value rather than a hardcoded ``600``.
    """
    mode = _loose_secret_mode(path)
    if mode is None:
        return None, None
    try:
        os.chmod(path, mode & 0o600)
    except OSError as exc:
        return mode, exc
    return mode, None


def entry_present(*, home: str | os.PathLike[str] | None = None) -> bool:
    """Whether the config may carry an ``mcp_servers.tortoise`` entry of ANY form.

    Read from the PARSED document, never from the line scanner: the flow style
    (``mcp_servers: {tortoise: {…}}``) is a real entry this module refuses to
    EDIT, and a caller asking "is there something to disconnect?" must not
    answer "no" because it cannot rewrite it.

    ⛔ UNREADABLE / INVALID YAML IS **TRUE**, NOT FALSE ("unknown", and this is a
    fail-closed gate). Its only caller is `install hermes --uninstall`'s "is there
    anything to remove?" short-circuit, which runs BEFORE :func:`remove_mcp_entry`
    — so answering False here exited 0 with `No hermes registration … nothing to
    remove` over a config whose line 2 is a `tortoise` entry, and the refusal that
    :func:`remove_config_text` raises for exactly this document was never reached:
    the tool surface stayed connected behind a clean status. True lets the next
    step answer, which is the whole point of the sentence above.
    """
    text, read_error = _read(config_path(home))
    if read_error:
        return True
    try:
        data = _load(text)
    except ValueError:
        return True
    servers = data.get("mcp_servers")
    return isinstance(servers, dict) and servers.get(MCP_SERVER_NAME) is not None


def _credential_left_behind(reason: str, env_file: Path,
                            *, dry_run: bool) -> str:
    """The partial-result sentence for a `.env` this run could not read.

    ⛔ ONE REMEDY, AND THE ONE THAT WORKS. `_read`'s own refusal ends with
    "re-save the file as UTF-8 and re-run" — a DEAD END here, because the config
    entry has already been removed: the re-run short-circuits at "nothing to
    remove" and the credential is never touched. So this arm takes the reason
    from that refusal (everything before the dash) and states the only action
    that finishes the job, in the mood the run is in.
    """
    head = reason.split(" — ")[0]
    delete = f"delete {BEARER_ENV_VAR} from {env_file} by hand"
    if dry_run:
        return (f"{head} — the config entry would be removed but the credential "
                f"could not be cleaned up, because that file cannot be read; "
                f"{delete}")
    return (f"{head} — the config entry was removed but the credential was not; "
            f"{delete} (a re-run will not: the entry is already gone)")


def remove_mcp_entry(*, home: str | os.PathLike[str] | None = None,
                     dry_run: bool = False) -> MergeResult:
    path = config_path(home)
    text, read_error = _read(path)
    if read_error:
        return MergeResult(refusal=read_error)
    new_text, result = remove_config_text(text)
    if not result.ok:
        return result

    env_file = env_path(home)
    env_text, env_read_error = _read(env_file)
    env_changed = False
    env_actions: tuple[str, ...] = ()
    # ⛔ THE CREDENTIAL IS REMOVED ONLY WHEN WE REMOVED THE ENTRY THAT USES IT.
    # `remove_config_text` reports `changed=False` when the entry is absent (and
    # REFUSES, returning above, for a form it cannot invert), and deleting
    # `MCP_TORTOISE_API_KEY` on the absent path leaves a `Bearer ${…}` reference
    # in a config we did not touch: an uninstall that breaks a working file and
    # reports itself as removing nothing.
    if result.changed and not env_read_error:
        new_env, env_result = remove_env_text(env_text, BEARER_ENV_VAR)
        if env_result.ok:
            env_changed = env_result.changed
            env_actions = env_result.actions

    actions: list[str] = []
    # An UNREADABLE `.env` with an entry we are about to remove is a partial
    # result, and the DRY RUN must predict it: this datum is in hand at prediction
    # time, and every sibling arm of this command is held to "the prediction must
    # equal the real run" — including the exit status.
    env_left_behind = env_read_error if (env_read_error and result.changed) else None
    if dry_run:
        # A dry run reports what WOULD happen, so the applied-tense actions the
        # real path returns are replaced rather than prefixed: leaving them in
        # tells the user the entry and the `.env` line were removed, and they
        # were not (nothing below writes anything).
        if result.changed:
            actions.append(
                f"[dry-run] would remove mcp_servers.{MCP_SERVER_NAME} from {path}")
        else:
            actions.extend(result.actions)
        if env_changed:
            actions.append(f"[dry-run] would remove {BEARER_ENV_VAR} from {env_file}")
        return MergeResult(
            changed=result.changed or env_changed, actions=tuple(actions),
            refusal=(_credential_left_behind(env_left_behind, env_file,
                                             dry_run=True)
                     if env_left_behind else None))

    # ⛔ THE CONFIG REFERENCE GOES FIRST, THEN THE SECRET IT POINTS AT — the
    # install half's failure contract, in the same order: a `.env` removed while
    # the config still interpolates `${MCP_TORTOISE_API_KEY}` is a 401 nobody can
    # see. Each write is its own refusal naming the file that failed, never a
    # traceback (a read-only state dir used to escape as `PermissionError` on a
    # temp filename that no longer existed, after the plugin was already gone).
    if result.changed:
        try:
            _write(path, new_text)
        except OSError as exc:
            return MergeResult(refusal=(
                f"{path} could not be written ({exc}) — the config entry was "
                "not removed"))
    # ⛔ THE "NOTHING TO REMOVE" SENTENCE MUST REACH THE REAL RUN TOO. Only the
    # `changed` arm populated `actions`, so the no-entry arm was SILENT over a
    # config the run had just declined to touch — a silent exit 0 is
    # indistinguishable from a failed removal — while the DRY run printed the
    # sentence. One document, two answers: the exact dry-run/real disagreement
    # this command forbids. (The two "cannot invert" arms RETURN EARLIER: they
    # are refusals, because an entry this verb declined to remove is a failed
    # uninstall — the `if not result.ok` above carries them out at rc 1.)
    actions.extend(result.actions)
    # ⛔ AN UNREADABLE CREDENTIAL FILE IS A PARTIAL RESULT, NOT A SILENT ONE. The
    # `.env` read error was dropped on the floor (`and not env_read_error`
    # skipped the removal and said nothing) — which BECAME reachable when
    # `_read` stopped raising on non-UTF-8 bytes: the entry went, the live
    # `MCP_TORTOISE_API_KEY` stayed, and the user was told only that the entry
    # was removed. This is the same partial-result rule the write-failure arm
    # below follows: say what landed and what did not.
    if env_left_behind:
        return MergeResult(
            changed=True, actions=tuple(actions),
            refusal=_credential_left_behind(env_left_behind, env_file,
                                            dry_run=False))
    if env_changed:
        try:
            _write(env_file, new_env)
        except OSError as exc:
            return MergeResult(
                changed=bool(actions), actions=tuple(actions),
                refusal=(f"{env_file} could not be written ({exc}) — the config "
                         "entry is gone but the credential is still there"))
        actions.extend(env_actions)
    return MergeResult(changed=result.changed or env_changed,
                       actions=tuple(actions))
