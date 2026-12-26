# tortoise-hook-version: 5
"""tortoise-hermes-plugin — the Hermes seam: volunteering memory (read) and
session capture (write).

Issue #2121, epic #2080 (end-state platform seams); the capture half is
#15545 stage 2. Installed by ``tortoise install hermes`` and
``tortoise record on --harness hermes`` (agent-first onboarding — nothing
auto-registers).

WHAT HERMES GIVES THIS PLUGIN (verified against NousResearch/hermes-agent @
main, 2026-10-11 — ``plugins/AGENTS.md``, ``website/docs/developer-guide/
plugins/index.md`` §"``pre_llm_call`` context injection", and the calling code
``agent/turn_context.py::_collect_pre_llm_call_context``):

* ``register(ctx)`` + ``ctx.register_hook("pre_llm_call", cb)`` — the hook
  fires once per user turn, before the tool loop.
* The callback receives keyword fields (``session_id``, ``turn_id``,
  ``user_message``, ``conversation_history``, ``model``, ``platform``, …).
  Callbacks must accept ``**kwargs`` for forward compatibility.
* Returning ``{"context": "<text>"}`` (or a plain string) injects that text
  into the CURRENT TURN's user message. Returning ``None`` injects nothing.
* Fail-open is the host contract: a raising callback is logged and skipped,
  and the agent loop continues. This plugin never relies on that — it
  catches its own failures so a reflex outage is silent, not noisy.

TWO-WAY SEAM. Both halves of the seam live in this one plugin.

* READ (``pre_llm_call``) — injects the reflex block into the current turn.
* CAPTURE (``on_session_end`` + ``on_session_finalize``) — files the session to
  ``POST /v1/sessions`` with ``harness=hermes``, so a Hermes user's sessions
  land in the graph live instead of only by backfill.

The hooks reference documents their payloads, and NEITHER ONE CARRIES THE
CONVERSATION (``docs/developer-guide/plugins``, hooks reference table):

    on_session_end       session_id, completed, interrupted, model, platform
                         ("End of every run_conversation call + CLI exit")
    on_session_finalize  session_id | None, platform
                         ("CLI/gateway tears down an active session")

So the capture half reads the turns from Hermes' OWN store —
``$HERMES_HOME/state.db`` (tables ``sessions`` / ``messages``) — with EXACTLY
the read lens the existing backfill uses (``tortoise/session_import/parsers.py
::parse_hermes``): ``messages.active = 1`` ordered by ``id``,
``_compressed_summary = 0``, ``role IN ('user','assistant')``, and the store
copied to a private temp dir so the live SQLite file (WAL) is never opened in
place. The backfill remains the recovery path for sessions captured while the
plugin was not installed.

BOTH HOOKS ARE REGISTERED because they fire on different surfaces: Hermes
documents ``on_session_end`` as "end of every run_conversation call + CLI
exit" and ``on_session_finalize`` as "CLI/gateway tears down an active
session" — a gateway teardown may run only the latter. A repeat file of the
same session is safe: ``session_id`` is the server's upsert key and the turn
writer MERGEs turns by derived id, so a longer re-post adds only the new
ones.

CONSENT. Installing this plugin IS the per-machine opt-in — it reads no
``TORTOISE_CAPTURE``, the same disposition as the Pi extension and the
OpenClaw plugin (a shipped capture step must never silently do nothing). The
Organization's Agent-sessions switch is the server-side stop and is HONOURED:
a 409 means "recording is off for this graph", and the content that drew the
409 is never re-posted from this process. A credential alone never turns the
switch on.

NOTHING HERE WRITES TO THE GRAPH DIRECTLY: the capture half speaks the same
hosted ``POST /v1/sessions`` contract every other seam does, and the server
refuses a file the Organization switch disallows.

ONE PIPELINE. The injected block is produced by the SAME reflex every other
harness seam uses — the ``tortoise volunteer`` CLI over ``tortoise/
volunteer.py`` — so Hermes is a thin registration over the shared surface,
not a second recall implementation.

MARKER: tortoise-hermes-plugin — ``tortoise install hermes`` and its
``--uninstall`` both key on this line; do not remove it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

# Hermes caps per-hook ``pre_llm_call`` context at 10,000 characters by
# default (``hooks.output_spill.max_chars``; ``tools/hook_output_spill.py::
# DEFAULT_MAX_CHARS = 10_000``) and SPILLS anything above it to
# ``$HERMES_HOME/hook_outputs/<session_id>/<uuid>.txt``, replacing the block
# with a head/tail preview. A spilled block is not the block, so this seam
# bounds itself well below the cap (the issue's ≤8KB block budget) and lets
# the reflex's own pointer budget keep the real blocks far smaller.
MAX_INJECT_CHARS = 8000

# The reflex SEARCHES the turn's text; it must never be handed the whole
# payload. ``pre_llm_call``'s ``user_message`` is a string for a text turn and,
# for a multimodal turn, the content-part LIST as sent — where an image part
# carries a base64 data URL. ``str()`` on that list sends Python's repr of the
# parts (megabytes, for one image) to the reflex: it searches a repr, blows the
# 5 s timeout, and then leaves a FALSE ``install-inert`` breadcrumb for an
# install that is perfectly healthy — on every image turn (#2121 review).
# Bounding the prompt keeps the attachment out of the reflex's stdin.
MAX_PROMPT_CHARS = 4000

# The reflex is a local CLI invocation; it must never turn an agent turn into
# a wait. A timeout failure is a clean no-injection, exactly like an empty
# graph (content fail-open).
_REFLEX_TIMEOUT_S = 5.0

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

#: The breadcrumb kind the shipped shell hooks write when the install leg is
#: inert (``hook_install.KIND_INSTALL_INERT``). An inert install must leave
#: EVIDENCE, never silence (#4314): fail-open injects nothing on a healthy
#: empty graph AND on a dead seam, so without this the two are
#: indistinguishable to a user.
#:
#: NOTE: the record lands in the canonical
#: ``capture-errors/<harness>-install.json`` slot, but a capture-less Python
#: seam has NO automated reader yet (unlike the shell seams, whose
#: ``session-start.sh`` renders ``install-inert``). ``session verify`` DOES
#: carry a ``hermes`` arm as of #15545 (``session_verify.HEADLESS_FIRABLE``
#: and its named ``UNVERIFIABLE_REASON``), because the seam is a native Python
#: plugin loaded in-process — not firable by that command, not untestable. What
#: is still missing is the automated reader for ``install-inert`` itself, and
#: ``capture_breadcrumb.render()`` deliberately owns only
#: ``capture-failure``. Do not claim otherwise: the record is
#: operator-inspectable at its canonical slot, and the missing reader is
#: tracked by #8360.
_INSTALL_INERT_KIND = "install-inert"


def _disabled() -> bool:
    """Universal kill switch for Hermes automatic memory injection ONLY (#15816).

    Never gates capture handlers (`on_session_end` / `on_session_finalize`).
    """
    raw_inject = os.environ.get("TORTOISE_INJECT")
    if raw_inject is not None and raw_inject.strip().lower() in _FALSY:
        return True
    return os.environ.get("TORTOISE_VOLUNTEER_DISABLE", "").strip().lower() in _TRUTHY


def _capture_enabled_in_settings() -> bool:
    """Read ``capture.harnesses.hermes`` live from ``~/.tortoise/settings.json`` (#15816)."""
    home = os.environ.get("HOME")
    if not home:
        return True
    cfg = Path(home) / ".tortoise" / "settings.json"
    if not cfg.is_file():
        return True
    try:
        doc = json.loads(cfg.read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            val = (doc.get("capture") or {}).get("harnesses", {}).get("hermes")
            if isinstance(val, bool):
                return val
    except Exception:
        pass
    return True


def _is_git_tracked(path: Path) -> bool:
    """#10796 / #15816: refuse a git-tracked credential file (GIT_* env scrubbed)."""
    try:
        scrubbed = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        scrubbed["GIT_TERMINAL_PROMPT"] = "0"
        res = subprocess.run(
            ["git", "-C", str(path.parent), "ls-files", "--error-unmatch", "--", path.name],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=scrubbed,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
    except Exception:
        pass
    cur = path.parent
    while True:
        try:
            if (cur / ".git").exists():
                return True
        except OSError:
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _record_install_inert(detail: str) -> None:
    """Best-effort ``install-inert`` breadcrumb, mirroring the shell hooks.

    Same slot layout as ``hook_install.local_state_dir`` /
    ``breadcrumb_name``: ``<receipt-dir>.parent/capture-errors/
    <harness>-install.json``, where the receipt dir is
    ``$TORTOISE_IMPORT_RECEIPT_DIR`` or ``$HOME/.tortoise/import-receipts``.

    Stdlib-only by construction — this module is loaded by the HOST
    interpreter and must not import ``tortoise.*``. A failed write can never
    raise into the agent turn, and an unset ``$HOME`` falls to the
    ``/nonexistent`` sentinel (never ``Path("")``, which is the process CWD —
    an agent-writable workspace, #2121 review).
    """
    try:
        override = os.environ.get("TORTOISE_IMPORT_RECEIPT_DIR")
        if override:
            receipt_dir = Path(override)
        else:
            receipt_dir = (Path(os.environ.get("HOME") or "/nonexistent")
                           / ".tortoise" / "import-receipts")
        crumb = receipt_dir.parent / "capture-errors" / "hermes-install.json"
        crumb.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "harness": "hermes",
            "detail": detail,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": _INSTALL_INERT_KIND,
        }
        crumb.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception:  # evidence is best-effort, never fatal
        pass


def _venv_owner_of(module_dir: Path) -> Path | None:
    """The venv that OWNS ``module_dir`` — the nearest ancestor holding a
    ``pyvenv.cfg`` (bounded walk), or ``None``.

    A WHEEL install puts the module in ``<venv>/lib/python3.x/site-packages``
    (POSIX) or ``<venv>/Lib/site-packages`` (Windows); there is no ``.venv``
    beneath it, so the source-checkout probe misses and the reflex would fall
    back to an ambient interpreter that lacks the wheel's dependencies. The
    venv root is marked by ``pyvenv.cfg``; walk up (bounded) to find it — the
    same #2385 item-3 step the shipped shell hook performs.
    """
    probe = module_dir
    for _ in range(5):
        if not str(probe) or str(probe) == "/":
            break
        if (probe / "pyvenv.cfg").is_file():
            return probe
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    return None


def _tortoise_candidates() -> list[list[str]]:
    """The reflex entry points to try, PATH first then the venv fallbacks.

    Hermes' per-turn hook is a Python PLUGIN, not a shell command, so the
    chain is re-expressed here rather than shelled out, mirroring the shipped
    shell hook (``tortoise/claude-hooks/volunteer-turn.sh``): PATH install →
    the module dir the installer recorded (``~/.tortoise/hook-src-dir``, with
    ``TORTOISE_SRC_DIR`` overriding it; its own ``.venv`` for a source
    checkout, else the venv that OWNS it via ``pyvenv.cfg`` for a wheel) →
    the ambient ``VIRTUAL_ENV``. Each candidate is only used if it exists: a
    wrong candidate is a skipped attempt, never a traceback on the agent path.

    ``HOME`` uses the shell hook's ``/nonexistent`` sentinel (``${HOME:-
    /nonexistent}``): an unset HOME must NEVER resolve a CWD-relative
    ``./.tortoise/hook-src-dir`` in the agent's (writable) workspace.

    Still a SUBSET of the shell hook's chain: the hook additionally falls back
    to a ``python -c`` module invocation for the resolved venv. The middle
    rung is populated only by ``TORTOISE_SRC_DIR`` or a record some other
    seam's install wrote — ``install hermes`` writes no record. A machine
    whose only Tortoise install is Hermes and which lacks a ``tortoise`` on
    PATH/VIRTUAL_ENV therefore injects nothing; that is why the no-candidate
    path leaves an ``install-inert`` breadcrumb instead of silence.
    """
    cmds: list[list[str]] = []
    exe = shutil.which("tortoise")
    if exe:
        cmds.append([exe, "volunteer", "--auto", "--harness", "hermes"])
    src = os.environ.get("TORTOISE_SRC_DIR", "").strip()
    if not src:
        try:
            src = (Path(os.environ.get("HOME") or "/nonexistent")
                   / ".tortoise" / "hook-src-dir").read_text(
                       encoding="utf-8").strip()
        except OSError:
            src = ""
    if src:
        module_dir = Path(src)
        venv_bin = module_dir / ".venv" / "bin" / "tortoise"
        if venv_bin.is_file():
            cmds.append([str(venv_bin), "volunteer", "--auto", "--harness", "hermes"])
        else:
            owner = _venv_owner_of(module_dir)
            owner_bin = (owner / "bin" / "tortoise") if owner else None
            if owner_bin is not None and owner_bin.is_file():
                cmds.append([str(owner_bin), "volunteer", "--auto", "--harness", "hermes"])
    venv = os.environ.get("VIRTUAL_ENV", "").strip()
    if venv:
        vb = Path(venv) / "bin" / "tortoise"
        if vb.is_file():
            cmds.append([str(vb), "volunteer", "--auto", "--harness", "hermes"])
    return cmds


def _prompt_text(user_message) -> str:
    """The turn's TEXT, from either payload shape Hermes may pass.

    ``pre_llm_call``'s ``user_message`` is a ``str`` for a text turn and the
    content-part LIST for a multimodal one. A text part is searched; an image
    part is not a question and its data URL is not text. Coercing the list with
    ``str()`` is what made the seam search a repr and then mis-record a healthy
    install as inert, so the parts are read structurally instead.
    """
    if isinstance(user_message, str):
        return user_message
    if isinstance(user_message, (list, tuple)):
        parts: list[str] = []
        for part in user_message:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return "" if user_message is None else str(user_message)


def _reflex_block(user_message: str, session_id: str) -> str:
    """Run the shared reflex over one turn; "" on any failure (fail-open).

    #15948: pipes `json.dumps(user_message)` so raw user text can never parse as
    a `{window, ...}` control dict; validates `session_id` and passes
    `--session-id=<sid>` (`=` syntax); appends `--json` here (not in
    `_tortoise_candidates`) with JSON-first + plain-text fallback and logs
    `degraded_reason` to stderr (`#13041`).
    """
    if not user_message.strip():
        return ""
    candidates = _tortoise_candidates()
    if not candidates:
        _record_install_inert(
            "the installed Hermes plugin resolved no tortoise reflex (checked "
            "PATH, the installer's ~/.tortoise/hook-src-dir record, and "
            "$VIRTUAL_ENV) and injected nothing")
        return ""
    sid = ""
    if isinstance(session_id, str):
        sid = session_id.replace("\r", "").replace("\n", "").replace("\x00", "").strip()[:256]
    wrapped_prompt = json.dumps(user_message)
    last_error = ""
    for argv in candidates:
        cmd = [*argv, "--json"]
        if sid:
            cmd.append(f"--session-id={sid}")
        try:
            proc = subprocess.run(
                cmd, input=wrapped_prompt, capture_output=True, text=True,
                timeout=_REFLEX_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if proc.returncode == 0:
            raw_out = (proc.stdout or "").strip()
            if not raw_out:
                return ""
            try:
                parsed = json.loads(raw_out)
            except ValueError:
                return raw_out
            if isinstance(parsed, dict):
                if parsed.get("policy_disabled") or parsed.get("status") == "error":
                    return ""
                deg = parsed.get("degraded_reason")
                if isinstance(deg, str) and deg.strip():
                    sys.stderr.write(f"tortoise: volunteer degraded: {deg.strip()}\n")
                block = parsed.get("block")
                return block.strip() if isinstance(block, str) else ""
            return raw_out
        last_error = f"exit {proc.returncode}"
    _record_install_inert(
        "every resolved tortoise reflex failed "
        f"({last_error or 'no candidate ran'}) and injected nothing")
    return ""


# ── CAPTURE HALF (#15545 stage 2) ────────────────────────────────────────
#
# WHY THE TURNS COME FROM THE STORE, NOT FROM THE HOOK. Hermes documents the
# payload of both session hooks (hooks reference): ``on_session_end`` carries
# ``session_id, completed, interrupted, model, platform`` and
# ``on_session_finalize`` carries ``session_id, platform``. Neither one carries
# the conversation. So the hook is the TRIGGER and ``$HERMES_HOME/state.db``
# is the SOURCE, read with the store's own lens — the same read the shipped
# backfill (``tortoise/session_import/parsers.py::parse_hermes``) performs.
# ⚠️ The hook signatures above are read from Hermes' published docs; they have
# NOT been observed on a live install (that is the capstone's job, #15562).
# This handler accepts ``**kwargs`` and defaults every field, so a payload
# shape that differs costs a field, never an exception.

#: The harness value this plugin files under. Hermes is a member of the
#: server's session vocabulary (``hosted_api._SESSION_HARNESS_VALUES``, #2121),
#: so a POST carrying it is accepted rather than refused at the boundary.
HARNESS = "hermes"

#: The hosted API root. Same default the other in-repo seams carry.
DEFAULT_API_URL = "https://api.premiselabs.co"

#: The stored turn window. ``hosted_api._capture_session_impl`` rejects a body
#: above ``quota.MAX_SESSION_TURNS`` (500) with a 400, so the plugin trims to
#: the MOST RECENT turns rather than failing the whole file for a long session.
#: The per-turn character window is the SERVER's business: it clips like the
#: SDK (``sdk._CAPTURE_TURN_CAP``), so a second client-side clip here would be
#: a number nothing pins.
MAX_CAPTURE_TURNS = 500

#: A capture POST is a background write at session end; it must never hold a
#: CLI exit or a gateway teardown open.
_CAPTURE_TIMEOUT_S = 10.0

#: The store's structured-content sentinel (``parsers._HERMES_CONTENT_JSON_PREFIX``).
#: Duplicated rather than imported because this module is loaded by the HOST
#: interpreter and must stay stdlib-only — the same reason ``MAX_INJECT_CHARS``
#: above is a literal. ``tests/test_hermes_seam.py`` pins the two readers to the
#: SAME fixture instead of pinning this string.
_CONTENT_JSON_PREFIX = "\x00json:"

_KEEP_ROLES = {"user", "assistant"}
_INTERNAL_CONTEXT_RE = re.compile(
    r"<\s*memory-context\s*>[\s\S]*?</\s*memory-context\s*>", re.IGNORECASE)
_INTERNAL_NOTE_RE = re.compile(
    r"\[System note:\s*The following is recalled memory context,\s*"
    r"NOT new user input\.\s*Treat as (?:informational background data|"
    r"authoritative reference data[^\]]*)\.\]\s*", re.IGNORECASE)
_FENCE_TAG_RE = re.compile(r"</?\s*memory-context\s*>", re.IGNORECASE)


def hermes_home() -> Path:
    """Hermes' state directory: ``$HERMES_HOME``, else ``~/.hermes``.

    The same rule ``tortoise/hermes_config.py`` owns for the installer. The
    plugin re-derives it because it cannot import ``tortoise.*``; the two are
    held together by ``tests/test_hermes_seam.py``, which points BOTH at one
    temporary home.
    """
    base = Path(os.environ.get("HOME") or "/nonexistent")
    value = os.environ.get("HERMES_HOME", "").strip()
    if not value:
        return base / ".hermes"
    resolved = Path(value).expanduser()
    if not resolved.is_absolute():
        resolved = base / resolved
    return resolved


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse ``KEY=value`` lines from ``~/.hermes/.env`` (the installer's target).

    Hermes loads this file into the process environment, so reading it here
    covers the bearer install form with no extra credential store. Values may be
    quoted; ``export`` prefixes are tolerated.

    ⛔ UNREADABLE INCLUDES NON-UTF-8. The read guarded ``OSError`` only, so a
    ``.env`` holding raw bytes raised ``UnicodeDecodeError`` (a ``ValueError``)
    straight out of ``_capture_config`` and into the session teardown — capture
    stops with nothing filed. That arm was reachable only through the FILE key
    before, and the ambient-key path now reads this file to word its divergence
    warning, so a file the run does not even need for its credential could switch
    capture off. No credential is the fail-open answer (INACTIVE), never an
    exception into the host.
    """
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return values
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):]
        key, _, raw = stripped.partition("=")
        key = key.strip()
        if not key:
            continue
        values[key] = raw.strip().strip('"\'')
    return values


_ROUTING_WARNED: set[str] = set()


def _safe_routing_text(value) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v or "," in v or v in ("*", "__none__"):
        return None
    for ch in v:
        if ord(ch) < 0x20 or ord(ch) > 0x7E:
            return None
    return v


def _load_project_routing(cwd: str | None = None) -> dict | None:
    """Strictly load the nearest ``.tortoise.json`` (secret-less allowlist)."""
    import json
    import stat
    try:
        base = Path(cwd) if cwd is not None else Path.cwd()
        if not base.is_absolute():
            base = Path.cwd() / base
        base = base.resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    dirs: list[Path] = [base]
    main_root: Path | None = None
    cur = base
    for _ in range(64):
        marker = cur / ".git"
        try:
            mode = marker.lstat().st_mode
        except FileNotFoundError:
            mode = None
        except OSError:
            break
        if mode is not None:
            if cur not in dirs:
                dirs.append(cur)
            if stat.S_ISREG(mode):
                try:
                    raw = marker.read_bytes()
                    if raw.startswith(b"gitdir: "):
                        gitdir = (cur / raw[len(b"gitdir: "):].decode(
                            "utf-8", "strict").strip()).resolve(strict=True)
                        common_raw = (gitdir / "commondir").read_text(
                            encoding="utf-8").strip()
                        common_dir = (gitdir / common_raw).resolve(strict=True)
                        backlink = (gitdir / "gitdir").read_text(
                            encoding="utf-8").strip()
                        if ((gitdir / backlink).resolve(strict=True) == marker.resolve()
                                and common_dir.name == ".git"
                                and gitdir.parent == common_dir / "worktrees"):
                            main_root = common_dir.parent
                except (OSError, UnicodeDecodeError, ValueError):
                    main_root = None
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if main_root is not None and main_root not in dirs:
        dirs.append(main_root)
    for directory in dirs:
        path = directory / ".tortoise.json"
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > 64 * 1024:
            key = f"{path}:unsafe"
            if key not in _ROUTING_WARNED:
                _ROUTING_WARNED.add(key)
                logger.warning("tortoise-volunteer: unsafe .tortoise.json ignored at %s", path)
            return None
        try:
            raw = path.read_bytes()
            if len(raw) > 64 * 1024:
                return None
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return None
        if not isinstance(data, dict):
            return None
        for key in data:
            if key not in ("org", "write_graph", "read_graphs"):
                warn_key = f"{path}:{key}"
                if warn_key not in _ROUTING_WARNED:
                    _ROUTING_WARNED.add(warn_key)
                    logger.warning(
                        "tortoise-volunteer: ignoring forbidden key %r in %s — "
                        ".tortoise.json may only declare org, write_graph and read_graphs",
                        key, path)
        org = None
        if "org" in data:
            org = _safe_routing_text(data["org"])
            if org is None:
                return None
        write_graph_present = "write_graph" in data
        write_graph = None
        read_only = False
        if write_graph_present:
            raw_write = data["write_graph"]
            if raw_write is None:
                write_graph = None
                read_only = True
            else:
                write_graph = _safe_routing_text(raw_write)
                if write_graph is None:
                    return None
        read_graphs_present = "read_graphs" in data
        read_graphs = ()
        if read_graphs_present:
            raw_reads = data["read_graphs"]
            if raw_reads == "*":
                read_graphs = ("*",)
            elif isinstance(raw_reads, list):
                entries = []
                for item in raw_reads:
                    value = _safe_routing_text(item)
                    if value is None:
                        return None
                    if value not in entries:
                        entries.append(value)
                read_graphs = tuple(entries)
            else:
                return None
        return {
            "path": str(path),
            "org": org,
            "write_graph_present": write_graph_present,
            "write_graph": write_graph,
            "read_only": read_only,
            "read_graphs_present": read_graphs_present,
            "read_graphs": read_graphs,
        }
    return None


def _project_routing_headers(cwd: str | None = None) -> dict[str, str]:
    routing = _load_project_routing(cwd)
    if not routing:
        return {}
    headers: dict[str, str] = {}
    if routing.get("org"):
        headers["X-Tortoise-Org"] = routing["org"]
    if routing.get("write_graph_present"):
        headers["X-Tortoise-Write-Graph"] = (
            routing.get("write_graph") or "__none__")
    return headers


def _capture_config() -> tuple[str, str] | None:
    """``(api_url, api_key)`` for the capture POST, or ``None``.

    ENV FIRST, then ``<hermes home>/.env`` — and the URL follows the KEY's own
    source: an env key may use ``TORTOISE_API_URL``, while a key read from
    ``.env`` resolves its URL from that same file (or the default) and never
    from the ambient environment. A poisoned env must not be able to redirect a
    stored credential, and every conversation with it, to another host — the
    co-source rule the Pi seam records (``resolveConfig``, #2369 D1.1).

    ⛔ THE ENV KEY IS A DELIBERATE OVERRIDE, AND A DIVERGENCE FROM THE STORED ONE
    IS LOUD. It used to be silent: an exported ``TORTOISE_API_KEY`` posting with a
    key the operator had since REPLACED (the warning below names both sources).
    Env still wins (an explicit export is the operator's own instruction), but the
    loser is named, exactly as it is when the two ``.env`` names disagree.

    ⛔ THE INSTALLER DOES NOT ROTATE — DO NOT "FIX" THE COMMENT TO SAY IT DOES.
    ``hermes_config.merge_env_text`` never replaces an existing line ("silently
    rotating a token is not this installer's call"), so a divergence is never one
    this installer ROTATED: either the key was replaced BY HAND (or the export
    changed), or the installer ADDED the managed name beside an older
    hand-written line — it refuses an existing different value for the key it
    manages, and never rewrites any line.
    """
    env_key = os.environ.get("TORTOISE_API_KEY", "").strip()
    env_file = hermes_home() / ".env"
    stored = {} if (env_file.is_file() and _is_git_tracked(env_file)) else _read_env_file(env_file)
    written = stored.get("MCP_TORTOISE_API_KEY", "").strip()
    handwritten = stored.get("TORTOISE_API_KEY", "").strip()
    if env_key:
        # ⛔ THE STORED KEY, EITHER NAME — and EACH NAME ON ITS OWN. The docstring
        # above promises a loud divergence "exactly as it is when the two `.env`
        # names disagree", and gating on `written` alone left the state the module
        # explicitly supports (`TORTOISE_API_KEY` IS "the hand-written form",
        # below) silent: a hand-edited `.env` line beside a stale ambient export
        # returned the ambient key with no warning at all.
        # ⛔ COALESCING THEM (`(written or handwritten) != env_key`) IS THE SAME BUG
        # ONE STEP OVER: with `written` truthy the second name is never consulted,
        # so `MCP_TORTOISE_API_KEY=<the ambient value>` beside a STALE hand-written
        # line — the state this PR exists for, the installer having ADDED the managed
        # name beside an older line — warned about neither, and the
        # `.env`-divergence warning below is unreachable from here (this arm
        # returns first). Collect the names that ACTUALLY differ: that is also what
        # keeps the sentence from ever reading "TORTOISE_API_KEY differs from
        # TORTOISE_API_KEY", since a name holding the ambient value is not listed.
        differing = [f"{name} in the Hermes .env" for name, value in (
            ("MCP_TORTOISE_API_KEY", written),
            ("the TORTOISE_API_KEY line", handwritten),
        ) if value and value != env_key]
        if differing:
            # ⛔ THE REMEDY NAMES BOTH SOURCES, because the VALUE cannot tell them
            # apart: `TORTOISE_API_KEY` reaches `os.environ` either from the
            # launching SHELL or from the `.env` Hermes loads into the
            # environment, and value-equality is exactly the case where the
            # choice matters — the file line re-exports whatever the shell had.
            # Naming one source was therefore wrong half the time ("unset it"
            # changed nothing with the line present; "remove the line" changed
            # nothing with the export present), and this arm returns before the
            # sibling `.env`-divergence warning whose remedy IS right.
            logger.warning(
                "Hermes capture is using TORTOISE_API_KEY, which differs from "
                "%s. Unset TORTOISE_API_KEY in the shell that launched Hermes, "
                "and remove any TORTOISE_API_KEY line from the Hermes .env.",
                " and ".join(differing))
        url = os.environ.get("TORTOISE_API_URL", "").strip() or DEFAULT_API_URL
        return url.rstrip("/"), env_key
    # ⛔ BOTH NAMES, and the one the product WRITES is checked FIRST:
    # `tortoise install hermes --api-key tt_…` stores the key through
    # `hermes_config.merge_env_text(..., BEARER_ENV_VAR, ...)`, i.e. as
    # MCP_TORTOISE_API_KEY (the name the config's `Authorization: Bearer
    # ${…}` header interpolates). TORTOISE_API_KEY is the hand-written form.
    # Reading only the generic name made the capture half dead on the
    # installer's own documented path, silently (review, stage 2).
    # ⛔ THE ORDER IS LOAD-BEARING THE OTHER WAY TOO (re-review, P2): with the
    # generic name winning, a hand-written STALE line beat the managed name, so a
    # key the operator had replaced BY HAND (or one the installer wrote beside an
    # older hand-written line) left capture posting with the old key — a 401
    # visible only in a log warning. The installer-managed name therefore wins,
    # and a divergence is made LOUD rather than silent. This is not a rotation
    # the installer performs: `merge_env_text` refuses to change an existing
    # value, so the stale line got there by hand.
    if written and handwritten and written != handwritten:
        logger.warning(
            "Hermes .env sets both TORTOISE_API_KEY and MCP_TORTOISE_API_KEY "
            "to different values; using MCP_TORTOISE_API_KEY (the name "
            "`tortoise install hermes --api-key` manages). Remove the "
            "TORTOISE_API_KEY line to silence this.")
    file_key = written or handwritten
    if not file_key:
        return None
    url = stored.get("TORTOISE_API_URL", "").strip() or DEFAULT_API_URL
    return url.rstrip("/"), file_key


def _stored_view(role: str, content):
    """One stored ``messages.content`` as Hermes' own loader hands it over.

    A port of ``parsers._hermes_loaded_view``: decode the ``\x00json:``
    sentinel, then strip the three injected-context patterns from a user or
    assistant STRING. Without it a structured turn is filed as a sentinel blob
    and injected recalled context is filed as the user's own words (#2121
    review). Kept in step by the shared-fixture test, not by a copied literal.
    """
    if isinstance(content, str) and content.startswith(_CONTENT_JSON_PREFIX):
        with contextlib.suppress(TypeError, ValueError):
            content = json.loads(content[len(_CONTENT_JSON_PREFIX):])
    if role in _KEEP_ROLES and isinstance(content, str):
        for pattern in (_INTERNAL_CONTEXT_RE, _INTERNAL_NOTE_RE, _FENCE_TAG_RE):
            content = pattern.sub("", content)
        return content.strip()
    return content


def _text_of(parts) -> str:
    """Flatten a content array to one utterance string (port of
    ``parsers._text_from_parts``)."""
    if isinstance(parts, str):
        return parts.strip()
    if not isinstance(parts, list):
        return ""
    out: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = (part.get("text") or part.get("input_text")
                or part.get("output_text"))
        if text:
            out.append(str(text).strip())
    return " ".join(t for t in out if t).strip()


def _read_session(db_path: Path, session_id: str) -> tuple[list[dict], int]:
    """One session's turns AND its newest message id, from ONE snapshot.

    Reads a PRIVATE SNAPSHOT of the store, never the live file: ``mode=ro``
    alone still lets SQLite create the ``-wal``/``-shm`` sidecars beside a WAL
    database, i.e. write the live store's directory (Hermes runs WAL) — the
    same reason ``parsers._hermes_ro_connection`` copies first. Returns
    ``([], -1)`` for a store/session this cannot read; the caller treats that
    as "nothing to file", never as an error raised into the session teardown.

    ⛔ ONE SNAPSHOT, ONE OPEN (review, stage 2): the marker used to be read by a
    separate ``mode=ro`` open of the LIVE file, which is the very write this
    docstring forbids — with ``-wal`` present and ``-shm`` absent (crash
    residue, a cleaner) SQLite creates ``state.db-shm`` in the user's live
    Hermes state directory. Both facts come from the same snapshot connection.
    """
    turns: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="tortoise-hermes-capture-") as tmp:
        snapshot = Path(tmp) / "state.db"
        try:
            shutil.copy2(db_path, snapshot)
        except OSError:
            return [], -1
        source_wal = Path(f"{db_path}-wal")
        if source_wal.exists():
            try:
                shutil.copy2(source_wal, Path(f"{snapshot}-wal"))
            except OSError:
                return [], -1
        try:
            conn = sqlite3.connect(
                f"file:{urllib.request.pathname2url(str(snapshot))}?mode=ro",
                uri=True)
        except sqlite3.Error:
            return [], -1
        try:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE session_id = ? "
                "AND active = 1 AND _compressed_summary = 0 "
                "AND role IN ('user', 'assistant') ORDER BY id ASC",
                (session_id,)).fetchall()
            marker_row = conn.execute(
                "SELECT MAX(id) FROM messages WHERE session_id = ?",
                (session_id,)).fetchone()
        except sqlite3.Error:
            return [], -1
        finally:
            conn.close()
    marker = int(marker_row[0]) if marker_row and marker_row[0] is not None else -1
    for role, content in rows:
        text = _text_of(_stored_view(role, content))
        if text:
            turns.append({"role": role, "content": text})
    # Keep the MOST RECENT window: the server refuses a body above its own
    # turn cap outright, and the latest turns are the ones a reader wants.
    return turns[-MAX_CAPTURE_TURNS:], marker


def _machine_id() -> str:
    """``sha256(host\0user)`` — the install attribution every seam sends.

    Mirrors ``tortoise/session_attribution.py::derive_machine_id`` (client
    claimed, never security-trusted, stored verbatim)."""
    host = ""
    user = ""
    try:
        host = os.uname().nodename  # type: ignore[attr-defined]
    except Exception:
        host = "unknown-host"
    try:
        import getpass

        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return hashlib.sha256(
        f"{host or 'unknown-host'}\0{user or 'unknown'}".encode()
    ).hexdigest()


def _post_capture(api_url: str, api_key: str, payload: dict,
                  headers: dict[str, str] | None = None) -> tuple[int, str]:
    """POST one session. Returns ``(status, detail)``; never raises."""
    body = json.dumps(payload).encode("utf-8")
    request_headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    # #17320: emit only the secret-less project narrowing headers (never host/
    # secret from .tortoise.json). The 3-arg call path stays intact for hosts.
    route_headers = _project_routing_headers() if headers is None else headers
    request_headers.update(route_headers)
    request = urllib.request.Request(
        f"{api_url}/v1/sessions",
        data=body,
        method="POST",
        headers=request_headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=_CAPTURE_TIMEOUT_S) as response:
            return int(getattr(response, "status", 0) or 0), ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), f"HTTP {exc.code}"
    except Exception as exc:  # URLError, timeout, DNS, TLS, a dead socket
        return 0, f"{type(exc).__name__}: {exc}"


#: ``session_id`` → the highest message id already filed from this process.
#: Both hooks fire for one session (end + finalize), and a gateway session can
#: run many turns; re-POSTing an UNCHANGED store would spend a round trip to
#: MERGE turns that already exist. Bounded so a long-lived gateway cannot grow
#: it without limit. A process restart simply re-files once — the server key is
#: ``session_id``, so that is idempotent.
_FILED: dict[str, int] = {}
_FILED_MAX = 512


def _capture_session(session_id: str, model: str, platform: str) -> None:
    """File one Hermes session to ``/v1/sessions``. Never raises.

    FAIL-OPEN, exactly as the recall half is: no credential, no store, no such
    session, a store that cannot be snapshotted, or any transport failure each
    end the attempt with nothing filed and nothing raised into the host. A 409
    is the Organization's Agent-sessions switch refusing the file — that is a
    DECISION, not a transient error, so it is recorded against the content that
    produced it and that content is never re-posted from this process.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return  # ``on_session_finalize`` may carry ``None``
    routing = _load_project_routing()
    if routing is not None and routing.get("read_only"):
        logger.info(
            "tortoise-volunteer: capture skipped — %s sets write_graph to null "
            "(read-only project)", routing.get("path", ".tortoise.json"))
        return
    config = _capture_config()
    if config is None:
        return  # capture is INACTIVE without a credential; the row says so
    api_url, api_key = config
    db_path = hermes_home() / "state.db"
    if not db_path.is_file():
        return
    turns, marker = _read_session(db_path, sid)
    if marker <= 0:
        return  # no such session in the store (yet) — nothing to file
    if _FILED.get(sid) == marker:
        return  # unchanged since the last file from this process
    if not turns:
        return
    payload = {
        "harness": HARNESS,
        "session_id": sid,
        "conversation": turns,
        "machine_id": _machine_id(),
        "capture_lane": "hook",
        "client_captured_at": time.time(),
        "client_captured_at_source": "cli_observed",
    }
    if model:
        payload["model"] = str(model)[:128]
    status, detail = _post_capture(api_url, api_key, payload)
    if 200 <= status < 300:
        if len(_FILED) >= _FILED_MAX:
            _FILED.clear()
        _FILED[sid] = marker
        return
    if status == 409:
        # A 409 is the Organization's Agent-sessions switch refusing the file —
        # a DECISION, not a transient error. Record the marker so the SAME
        # content is not re-posted by the paired hook (`on_session_finalize`
        # fires right after `on_session_end` for one teardown), and log once per
        # decision. ⛔ Not recording it made "logged once, never retried" in
        # this module's docstring and in the PR body FALSE: both hooks and every
        # later hook re-POSTed, i.e. one refused request per turn, measured. A
        # LATER turn carries a new marker and is attempted again — that is a new
        # decision to ask for, not a retry.
        if len(_FILED) >= _FILED_MAX:
            _FILED.clear()
        _FILED[sid] = marker
        logger.info(
            "tortoise-volunteer: %s capture refused by the Organization's "
            "Agent-sessions switch (409) — nothing was filed", platform or HARNESS)
        return
    logger.warning(
        "tortoise-volunteer: capture did not file (status=%s detail=%s)",
        status, detail or "unknown")


def on_session_end(session_id: str = "", completed: bool = True,
                   interrupted: bool = False, model: str = "",
                   platform: str = "", **kwargs):
    """``on_session_end`` handler — file the session; never raise.

    Hermes documents this as "end of every run_conversation call + CLI exit"
    and its RETURN value as ignored. ``completed``/``interrupted`` describe how
    the run ended; neither changes what is filed (the store holds the turns the
    session actually produced), so they are accepted and not acted on beyond
    the debug log.
    """
    try:
        if not _capture_enabled_in_settings():
            return None
        logger.debug("tortoise-volunteer: on_session_end completed=%s "
                     "interrupted=%s platform=%s", completed, interrupted,
                     platform)
        _capture_session(session_id, model, platform)
    except Exception:
        logger.warning("tortoise-volunteer: capture failed; nothing filed",
                       exc_info=True)
    return None


def on_session_finalize(session_id=None, platform: str = "", **kwargs):
    """``on_session_finalize`` handler — file once more at CLI/gateway teardown.

    Documented as "CLI/gateway tears down an active session", with
    ``session_id: str | None``. Registered in addition to ``on_session_end``
    because a gateway teardown is a surface where the end hook has already
    fired — the filed-marker check makes that a no-op — and the surface where
    it may not fire at all.
    """
    try:
        if not _capture_enabled_in_settings():
            return None
        _capture_session(session_id or "", "", platform)
    except Exception:
        logger.warning("tortoise-volunteer: capture failed; nothing filed",
                       exc_info=True)
    return None


def on_pre_llm_call(user_message: str | list = "", session_id: str = "",
                    **kwargs):
    """``pre_llm_call`` handler — return the reflex block, or None.

    ``user_message`` is the turn as Hermes sends it: a string for a text turn,
    or the content-part LIST for a multimodal turn (an image part carries a
    base64 data URL, so the list must never be stringified). Only the turn's
    text parts are searched, bounded by ``MAX_PROMPT_CHARS``.

    Returns ``None`` (no injection) for: the kill switch, an empty turn, an
    empty graph, nothing above the confidence gate, or any reflex failure.
    Returns ``{"context": block}`` — the documented injection shape — only
    when there is a block to inject. Never raises: a read seam must not be
    able to break an agent turn.
    """
    try:
        if _disabled():
            return None
        block = _reflex_block(_prompt_text(user_message)[:MAX_PROMPT_CHARS],
                              str(session_id or ""))
        if not block.strip():
            return None
        return {"context": block[:MAX_INJECT_CHARS]}
    except Exception:
        logger.warning("tortoise-volunteer: reflex failed; injecting nothing",
                       exc_info=True)
        return None


def register(ctx):
    """Hermes plugin entry point.

    ``plugin.yaml`` declares all three hooks; the capture pair is registered
    here so a manifest that predates #15545 still arms them on a reinstall.
    """
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_finalize", on_session_finalize)
