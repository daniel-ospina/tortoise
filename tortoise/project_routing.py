"""Secret-less project routing config: ``.tortoise.json`` parsing (#17315).

Repo-controlled files may narrow *which* graph a tool call addresses, but they may
never supply credentials, hosts, or executables (#2369 D1.1, #10796). This module
therefore parses ``.tortoise.json`` against a strict allowlist and ignores — with a
one-time warning per ``(path, key)`` — every other key.

Stdlib-only by design: the module ships in the thin ``tortoise-client`` wheel and
must not pull engine dependencies. It is also read-only with respect to the
existing ``./.tortoise`` store semantics (#1708 D5): Wave 3 wires the resulting
headers into the client; Wave 1B only offers parsing and serialization.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

HEADER_ORG = "X-Tortoise-Org"
HEADER_WRITE_GRAPH = "X-Tortoise-Write-Graph"
HEADER_READ_GRAPHS = "X-Tortoise-Read-Graphs"

#: Distinguishes explicit JSON ``null`` (read-only) from an omitted ``write_graph``.
WRITE_GRAPH_NONE = "__none__"
#: Header value for explicit ``"read_graphs": []`` — zero reads, never wildcard.
READ_GRAPHS_NONE = "__none__"

ALLOWED_KEYS = frozenset({"org", "write_graph", "read_graphs"})

#: Tools that must NOT advertise nor receive the per-call ``graph`` routing
#: argument (#9340). Canonical here because this module ships in the thin
#: ``tortoise-client`` wheel (stdlib-only) and the stdio bridge needs the set to
#: decide graph injection; ``tortoise.tool_registry`` re-exports this same
#: object as its ``GRAPH_ARGUMENT_EXCLUDED``.
GRAPH_ARGUMENT_EXCLUDED: frozenset[str] = frozenset({
    "tortoise_list_graphs",
    "tortoise_graph_set_recording",
    "tortoise_manage_sources",
    "tortoise_onboarding_session_recording",
    "tortoise_onboarding_github_index",
})

#: Tools whose registry risk tier requires graphs:write (the served write set,
#: mirroring `tortoise.tool_registry.get_write_tool_names()` — pinned by
#: tests/test_17318_wave3_oauth_cli_bridge.py). The bridge uses this to pick
#: `write_graph` for writes and `read_graphs` for reads when injecting `graph`.
GRAPH_WRITE_TOOL_NAMES: frozenset[str] = frozenset({
    "tortoise_adjust_relationship", "tortoise_annotate_operator",
    "tortoise_approve_merge", "tortoise_assess_source", "tortoise_checkpoint",
    "tortoise_choices", "tortoise_create_document", "tortoise_create_edge",
    "tortoise_create_entity", "tortoise_create_event", "tortoise_create_object",
    "tortoise_create_operator", "tortoise_create_point", "tortoise_create_source",
    "tortoise_create_subject", "tortoise_delete", "tortoise_delete_entity",
    "tortoise_delete_knowledge", "tortoise_delete_point", "tortoise_diary_write",
    "tortoise_dream", "tortoise_file_decision", "tortoise_file_human_approval",
    "tortoise_get_source_reliability", "tortoise_graph_set_recording",
    "tortoise_index_files", "tortoise_index_sessions",
    "tortoise_index_sources_from_directory", "tortoise_ingest_corpus",
    "tortoise_ingest_knowledge", "tortoise_invalidate", "tortoise_link_entities",
    "tortoise_manage_source_trust", "tortoise_manage_sources",
    "tortoise_mine_conversations", "tortoise_mine_knowledge_from_directory",
    "tortoise_mine_knowledge_from_session", "tortoise_mitigate_operator",
    "tortoise_onboarding_github_index", "tortoise_onboarding_session_recording",
    "tortoise_operator_action", "tortoise_promote_point",
    "tortoise_record_decision", "tortoise_refresh_confidence",
    "tortoise_register_source", "tortoise_retract_point",
    "tortoise_session_capture", "tortoise_set_point_baseline",
    "tortoise_set_source_tier", "tortoise_supersede",
    "tortoise_supersede_knowledge", "tortoise_update",
    "tortoise_update_entity", "tortoise_update_knowledge",
    "tortoise_update_point", "tortoise_write_question",
})

_MAX_GIT_FILE_BYTES = 8192
_MAX_ROUTING_FILE_BYTES = 64 * 1024

# Warned once per (path, key) — a repo-controlled file must not spam every request.
_WARNED_PROJECT_ROUTING: set[tuple[str, str]] = set()


def _warn(line: str) -> None:
    """Write one warning to stderr and never raise or fall back to stdout."""
    if sys.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        print(line, file=sys.stderr)


def _warn_once(path: Path, key: str, message: str) -> None:
    marker = (str(path), key)
    if marker in _WARNED_PROJECT_ROUTING:
        return
    _WARNED_PROJECT_ROUTING.add(marker)
    _warn(message)


def _read_git_path(file: Path, prefix: bytes = b"") -> Path | None:
    """Read a single path from a regular Git metadata file (bounded, no symlinks)."""
    try:
        mode = file.lstat().st_mode
    except OSError:
        return None
    if not stat.S_ISREG(mode):
        return None
    try:
        with file.open("rb") as stream:
            raw = stream.read(_MAX_GIT_FILE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_GIT_FILE_BYTES or not raw.startswith(prefix):
        return None
    value = raw[len(prefix):].rstrip(b"\r\n")
    if not value:
        return None
    if any(char < 0x20 or char == 0x7F for char in value):
        return None
    return Path(os.fsdecode(value))


def _base_dir(cwd: Path | str | os.PathLike[str] | None) -> Path | None:
    """Return an absolute base directory, or None when it cannot be resolved."""
    try:
        base = Path(cwd) if cwd is not None else Path.cwd()
        if not base.is_absolute():
            base = Path.cwd() / base
        return base.resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def checkout_roots(cwd: Path | str | os.PathLike[str] | None = None) -> Iterator[Path]:
    """Yield the nearest checkout root and, for a linked worktree, its main root.

    Mirrors ``tortoise.mcp_client._checkout_roots`` without importing it (the
    client module carries fastmcp-adjacent imports; this module stays stdlib-only).
    Never raises: an unreadable or malformed ``.git`` marker simply ends the walk.
    """
    base = _base_dir(cwd)
    if base is None:
        return

    seen: set[Path] = set()
    for root in (base, *base.parents):
        marker = root / ".git"
        try:
            mode = marker.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            return
        if stat.S_ISLNK(mode):
            # A symlinked .git could point outside the tree; refuse to trust it.
            return
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            continue
        if root not in seen:
            seen.add(root)
            yield root
        if stat.S_ISREG(mode):
            git_path = _read_git_path(marker, b"gitdir: ")
            if git_path is not None:
                try:
                    git_dir = (root / git_path).resolve(strict=True)
                except (OSError, RuntimeError):
                    git_dir = None
                if git_dir is not None and git_dir.is_dir():
                    common_path = _read_git_path(git_dir / "commondir")
                    if common_path is not None:
                        try:
                            common_dir = (git_dir / common_path).resolve(strict=True)
                        except (OSError, RuntimeError):
                            common_dir = None
                        if (
                            common_dir is not None
                            and common_dir.is_dir()
                            and common_dir.name == ".git"
                            and git_dir.parent == common_dir / "worktrees"
                        ):
                            backlink = _read_git_path(git_dir / "gitdir")
                            if backlink is not None:
                                try:
                                    matches = (git_dir / backlink).resolve(strict=True) == marker
                                except (OSError, RuntimeError):
                                    matches = False
                                if matches:
                                    main_root = common_dir.parent
                                    if main_root not in seen:
                                        seen.add(main_root)
                                        yield main_root
            return
        return


@dataclass(frozen=True)
class ProjectNarrowingHeaders:
    """Validated narrowing headers the server reads from a request (#17317).

    Only these three headers are honoured; everything else is ignored. Values
    are parsed fail-closed: an unparseable write target disables writes and an
    unparseable read list yields zero extra reads (the credential can only be
    narrowed further, never widened).
    """

    org: str | None = None
    write_graph_present: bool = False
    write_graph: str | None = None
    read_graphs_present: bool = False
    read_graphs: tuple[str, ...] | str = ()


def _header_get(headers: object, name: str) -> str | None:
    """Case-insensitive header read for Starlette Headers and plain dicts."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is not None:
        try:
            value = getter(name)
        except Exception:
            value = None
        if value is not None:
            return value if isinstance(value, str) else str(value)
    try:
        items = headers.items()  # type: ignore[union-attr]
    except Exception:
        return None
    wanted = name.lower()
    for key, value in items:
        if isinstance(key, str) and key.lower() == wanted:
            return value if isinstance(value, str) else str(value)
    return None


def parse_project_narrowing_headers(headers: object) -> ProjectNarrowingHeaders:
    """Parse the three secret-less narrowing headers from a request (#17317)."""
    raw_org = _header_get(headers, HEADER_ORG)
    org = raw_org.strip() if isinstance(raw_org, str) and raw_org.strip() else None

    write_graph_present = False
    write_graph: str | None = None
    raw_write = _header_get(headers, HEADER_WRITE_GRAPH)
    if raw_write is not None:
        write_graph_present = True
        value = raw_write.strip()
        if value == WRITE_GRAPH_NONE:
            write_graph = None
        elif not value or value == "*" or "," in value or not _safe_text(value):
            # Fail closed: an unusable write target disables writes.
            write_graph = None
        else:
            write_graph = value

    read_graphs_present = False
    read_graphs: tuple[str, ...] | str = ()
    raw_reads = _header_get(headers, HEADER_READ_GRAPHS)
    if raw_reads is not None:
        read_graphs_present = True
        value = raw_reads.strip()
        if value == "*":
            read_graphs = ("*",)
        elif value == READ_GRAPHS_NONE or not value:
            read_graphs = ()
        else:
            entries: list[str] = []
            for part in value.split(","):
                entry = part.strip()
                if not entry:
                    continue
                if not _safe_text(entry) or entry in ("*", WRITE_GRAPH_NONE, READ_GRAPHS_NONE):
                    # An invalid member poisons the whole list: fail closed.
                    entries = []
                    break
                if entry not in entries:
                    entries.append(entry)
            read_graphs = tuple(entries)
    return ProjectNarrowingHeaders(
        org=org,
        write_graph_present=write_graph_present,
        write_graph=write_graph,
        read_graphs_present=read_graphs_present,
        read_graphs=read_graphs,
    )


@dataclass(frozen=True)
class ProjectRouting:
    """Validated narrowing metadata from one ``.tortoise.json`` file."""

    path: Path
    org: str | None = None
    write_graph: str | None = None
    write_graph_present: bool = False
    read_only: bool = False
    read_graphs: tuple[str, ...] = ()
    read_graphs_present: bool = False


def _routing_search_dirs(cwd: Path | str | os.PathLike[str] | None) -> list[Path]:
    base = _base_dir(cwd)
    if base is None:
        return []
    dirs: list[Path] = []
    for candidate in (base, *checkout_roots(base)):
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def _safe_text(value: str) -> bool:
    """Printable ASCII only: header values stay one encodable, single safe line."""
    return all(0x20 <= ord(char) <= 0x7E for char in value)


def _reserved_header_value(value: str) -> bool:
    """Reject commas and the sentinel/wildcard values reserved by the headers."""
    return "," in value or value in ("*", WRITE_GRAPH_NONE, READ_GRAPHS_NONE)


def _parse_routing(path: Path, data: dict[str, object]) -> ProjectRouting | None:
    for key in data:
        if key not in ALLOWED_KEYS:
            _warn_once(
                path,
                key,
                (
                    f"⚠️  {path}: ignoring forbidden key {key!r} — .tortoise.json may only "
                    "declare org, write_graph and read_graphs. Credentials, hosts and "
                    "commands must live in user-owned config, not a repository."
                ),
            )

    org: str | None = None
    if "org" in data:
        raw_org = data["org"]
        if (
            not isinstance(raw_org, str)
            or not raw_org.strip()
            or not _safe_text(raw_org)
            or _reserved_header_value(raw_org.strip())
        ):
            _warn_once(
                path, "org",
                f"⚠️  {path}: 'org' must be a non-empty plain-ASCII single-line string "
                "without commas or reserved values — ignoring project routing.",
            )
            return None
        org = raw_org.strip()

    write_graph: str | None = None
    write_graph_present = False
    read_only = False
    if "write_graph" in data:
        write_graph_present = True
        raw_write = data["write_graph"]
        if raw_write is None:
            write_graph = None
            read_only = True
        elif (
            isinstance(raw_write, str)
            and raw_write.strip()
            and raw_write.strip() not in (WRITE_GRAPH_NONE, "*")
            and "," not in raw_write.strip()
            and _safe_text(raw_write)
        ):
            write_graph = raw_write.strip()
        else:
            _warn_once(
                path, "write_graph",
                f"⚠️  {path}: 'write_graph' must be a non-empty plain-ASCII single-line "
                "graph id or null (no commas, wildcard, or reserved sentinel) — "
                "ignoring project routing.",
            )
            return None

    read_graphs: tuple[str, ...] = ()
    read_graphs_present = False
    if "read_graphs" in data:
        read_graphs_present = True
        raw_reads = data["read_graphs"]
        if raw_reads == "*":
            read_graphs = ("*",)
        elif isinstance(raw_reads, list):
            normalized: list[str] = []
            for item in raw_reads:
                if not isinstance(item, str) or not item.strip():
                    _warn_once(
                        path, "read_graphs",
                        f"⚠️  {path}: 'read_graphs' entries must be non-empty strings — "
                        "ignoring project routing.",
                    )
                    return None
                value = item.strip()
                if not _safe_text(item) or _reserved_header_value(value):
                    _warn_once(
                        path, "read_graphs",
                        f"⚠️  {path}: 'read_graphs' entries must be plain graph ids "
                        "(printable ASCII, no commas, or reserved sentinels) — "
                        "ignoring project routing.",
                    )
                    return None
                if value not in normalized:
                    normalized.append(value)
            read_graphs = tuple(normalized)
        else:
            _warn_once(
                path, "read_graphs",
                f"⚠️  {path}: 'read_graphs' must be a list of graph ids or \"*\" — "
                "ignoring project routing.",
            )
            return None

    return ProjectRouting(
        path=path,
        org=org,
        write_graph=write_graph,
        write_graph_present=write_graph_present,
        read_only=read_only,
        read_graphs=read_graphs,
        read_graphs_present=read_graphs_present,
    )


def load_project_routing(cwd: Path | str | os.PathLike[str] | None = None) -> ProjectRouting | None:
    """Load the nearest ``.tortoise.json``, searching cwd → checkout → main checkout.

    A present-but-unsafe or malformed file is REJECTED (``None`` + one warning) rather
    than skipped to a farther candidate: silently falling through would hide the
    broken config and could route based on a parent checkout the user did not mean.
    """
    for directory in _routing_search_dirs(cwd):
        path = directory / ".tortoise.json"
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            _warn_once(
                path, "<unreadable>",
                f"⚠️  {path}: cannot inspect file — ignoring project routing.",
            )
            return None
        if stat.S_ISLNK(st.st_mode):
            _warn_once(
                path, "<symlink>",
                f"⚠️  {path}: symlinked .tortoise.json refused — ignoring project routing.",
            )
            return None
        if not stat.S_ISREG(st.st_mode):
            _warn_once(
                path, "<not-regular>",
                f"⚠️  {path}: not a regular file — ignoring project routing.",
            )
            return None
        if st.st_size > _MAX_ROUTING_FILE_BYTES:
            _warn_once(
                path, "<oversized>",
                f"⚠️  {path}: file exceeds {_MAX_ROUTING_FILE_BYTES} bytes — "
                "ignoring project routing.",
            )
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            _warn_once(
                path, "<unreadable>",
                f"⚠️  {path}: cannot read file — ignoring project routing.",
            )
            return None
        if len(raw) > _MAX_ROUTING_FILE_BYTES:
            _warn_once(
                path, "<oversized>",
                f"⚠️  {path}: file exceeds {_MAX_ROUTING_FILE_BYTES} bytes — "
                "ignoring project routing.",
            )
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            _warn_once(
                path, "<malformed>",
                f"⚠️  {path}: malformed JSON — ignoring project routing.",
            )
            return None
        if not isinstance(data, dict):
            _warn_once(
                path, "<schema>",
                f"⚠️  {path}: top-level JSON must be an object — ignoring project routing.",
            )
            return None
        return _parse_routing(path, data)
    return None


def project_routing_headers(routing: ProjectRouting) -> dict[str, str]:
    """Serialize validated routing into narrowing request headers."""
    headers: dict[str, str] = {}
    if routing.org:
        headers[HEADER_ORG] = routing.org
    if routing.write_graph_present:
        headers[HEADER_WRITE_GRAPH] = (
            WRITE_GRAPH_NONE if routing.write_graph is None else routing.write_graph
        )
    if routing.read_graphs_present:
        if routing.read_graphs == ("*",):
            headers[HEADER_READ_GRAPHS] = "*"
        elif not routing.read_graphs:
            headers[HEADER_READ_GRAPHS] = READ_GRAPHS_NONE
        else:
            headers[HEADER_READ_GRAPHS] = ",".join(dict.fromkeys(routing.read_graphs))
    return headers


def primary_graph_for_tool(routing: ProjectRouting) -> str | None:
    """Single graph the routing points at, or None when it is ambiguous."""
    if routing.write_graph is not None:
        return routing.write_graph
    if (
        routing.read_graphs_present
        and len(routing.read_graphs) == 1
        and routing.read_graphs[0] != "*"
    ):
        return routing.read_graphs[0]
    return None


def graph_for_tool_call(routing: ProjectRouting | None, tool_name: str) -> str | None:
    """The project graph to inject for one tool call, respecting read/write.

    Write tools receive only an explicit ``write_graph``; read/maintenance tools
    receive only a lone ``read_graphs`` entry. Ambiguous/absent fields inject
    nothing, and excluded tools never receive the argument (#9340).
    """
    if routing is None or not isinstance(tool_name, str) or not tool_name:
        return None
    if tool_name in GRAPH_ARGUMENT_EXCLUDED:
        return None
    if tool_name in GRAPH_WRITE_TOOL_NAMES:
        if routing.write_graph_present and routing.write_graph is not None:
            return routing.write_graph
        return None
    if (
        routing.read_graphs_present
        and len(routing.read_graphs) == 1
        and routing.read_graphs[0] != "*"
    ):
        return routing.read_graphs[0]
    return None


def canonical_project_root(cwd: Path | str | os.PathLike[str] | None = None) -> Path | None:
    """Canonical checkout root for trust-store keying (main root for worktrees)."""
    base = _base_dir(cwd)
    if base is None:
        return None
    roots = list(checkout_roots(base))
    if roots:
        return roots[-1]
    return base
