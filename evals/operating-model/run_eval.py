"""Runner for the operating-model eval (#15521).

Tier 0 (deterministic, 0 LLM calls, PR-CI safe):
    uv run python evals/operating-model/run_eval.py --tier 0 --json

Tier 2 (live, NEVER auto-run in PR CI — gated behind the eval-keys wrapper):
    tools/run-with-eval-keys.sh uv run python evals/operating-model/run_eval.py \
        --tier 2 --mode extractor --k 3 --json

    tools/run-with-eval-keys.sh uv run python evals/operating-model/run_eval.py \
        --tier 2 --mode mcp-agent --k 3 --json
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import json
import math
import os
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import grader  # noqa: E402

_DASHBOARD_URL_DEFAULT = "https://app.premiselabs.co"
_MANAGED_KEYS = (
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "VENICE_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
)
# The extractor only routes to these three providers (resolve_extractor_provider).
_EXTRACTOR_KEYS = ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "VENICE_API_KEY")
# Every ambient Tortoise/backend credential or address that could route the
# eval (or a spawned mcp_server, whose `_load_dotenv()` fills only ABSENT keys)
# at a real graph, control plane, or object store. Mirrors
# `tools/scratch_tenant.py::AMBIENT_NAMES` (kept explicit so this eval module
# has no dependency on the scratch-tenant helper). Blank (never pop) so the
# repo `.env` cannot refill them.
_AMBIENT_TORTOISE_VARS = (
    "TORTOISE_API_KEY",
    "TORTOISE_MCP_API_KEY",
    "TORTOISE_API_URL",
    "TORTOISE_MCP_URL",
    "TORTOISE_DB_URI",
    "TORTOISE_DB_PATH",
    "TORTOISE_RECORD_SCRATCH_DSN",
    "TORTOISE_RECORD_DSN",
    "TORTOISE_RECORD_BACKUP_DSN",
    "TORTOISE_AUDIT_DSN",
    "FALKORDB_HOST",
    "FALKORDB_PORT",
    "FALKORDB_PASSWORD",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_SERVICE_KEY",
    "SUPABASE_URL",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "TORTOISE_BACKUP_KEY",
    "R2_MIRROR_ACCOUNT_ID",
    "R2_MIRROR_ACCESS_KEY_ID",
    "R2_MIRROR_SECRET_ACCESS_KEY",
    "R2_MIRROR_BUCKET",
    "R2_MIRROR_ENDPOINT",
)
# Non-secret environment variables the child agent legitimately needs.
_CHILD_ENV_ALLOWLIST = (
    "PATH",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "SHELL",
    "USER",
    "LOGNAME",
    "VIRTUAL_ENV",
)
# LLM provider key env names: the eval-key wrapper supplies the managed set,
# the rest are the env-refs configured in the box's pi models.json.
_PROVIDER_KEY_VARS = (
    *_MANAGED_KEYS,
    "ZAI_API_KEY",
    "MOONSHOT_API_KEY",
    "QWEN_TOKEN_PLAN_API_KEY",
)


def make_sdk_factory():
    """Return a factory creating an isolated EMBEDDED TortoiseSDK per call.

    Each call opens a fresh temp DB file through an explicit ``db_path`` (which
    wins over an ambient ``TORTOISE_DB_URI`` by SDK precedence), so a Tier-0 run
    never leaks into — or reads from — a shared lane graph. The temp dir is
    removed at interpreter exit.
    """
    from tortoise.sdk import TortoiseSDK

    tmpdir = tempfile.mkdtemp(prefix="operating-model-eval-")
    atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)

    def factory() -> Any:
        return TortoiseSDK(
            os.path.join(tmpdir, f"operating-model-{uuid.uuid4().hex}.db"),
            namespace=f"operating_model_{os.urandom(4).hex()}",
        )

    return factory


def seed_scripted(sdk: Any, script: dict[str, Any]) -> dict[str, str]:
    """Write a scripted fixture through the REAL SDK and return key -> node id."""
    ids: dict[str, str] = {}
    for node in script["nodes"]:
        etype = node["type"]
        name = node["name"]
        kind = node.get("kind")
        if etype == "object":
            res = sdk.create_entity("object", name, objectKind=kind)
        elif etype == "subject":
            res = sdk.create_entity("subject", name, subjectKind=kind)
        elif etype == "event":
            res = sdk.create_entity("event", name, eventKind=kind)
        elif etype == "point":
            res = sdk.create_entity("point", name, pointKind=kind or "statement")
        else:
            raise ValueError(f"unknown scripted node type: {etype!r}")
        ids[node["key"]] = res["node"]["id"]
    for edge in script.get("edges", []):
        kwargs: dict[str, Any] = {}
        if edge.get("direction"):
            kwargs["direction"] = edge["direction"]
        result = sdk.link_entities(
            edge["predicate"], ids[edge["from"]], ids[edge["to"]], **kwargs
        )
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(f"scripted edge failed: {edge}: {result}")

    # Preserve any scripted nodes not in expected entities as noise.
    return ids


def collect_mcp_observations(
    sdk: Any,
    spec: dict[str, Any],
    matched: dict[str, dict[str, Any] | None],
) -> list[dict[str, Any]]:
    """Call the real MCP enrichment path for the configured fixture entities.

    The local stdio path must run in dev mode: an ambient hosted credential
    makes `tortoise.auth.is_dev_mode()` false and every stdio call is refused
    (or `tortoise.auth` refuses at import). Blank (not pop) those variables for
    the call: `tortoise.mcp_server` loads the repo `.env` at import, whose
    fill-absent rule would re-populate a removed key but never overrides an
    explicitly empty one. Restore the previous values in `finally`.
    """
    saved_environ = dict(os.environ)
    saved_sdk = saved_cached = saved_telemetry = None
    tokens: list[tuple[Any, Any]] = []
    mcp_server = None
    for name in _AMBIENT_TORTOISE_VARS:
        os.environ[name] = ""
    try:
        from tortoise import mcp_auth
        from tortoise import mcp_server as _mcp_server

        mcp_server = _mcp_server
        saved_sdk = getattr(mcp_server, "sdk", None)
        saved_cached = getattr(mcp_server, "_sdk", None)
        # Tier 0 must emit no analytics/network: neutralize the dispatch telemetry
        # seam for the duration of the observation calls.
        saved_telemetry = getattr(mcp_server, "_emit_mcp_tool_call_telemetry", None)
        if saved_telemetry is not None:
            mcp_server._emit_mcp_tool_call_telemetry = lambda *a, **k: None
        tokens.append((mcp_auth._transport_mode, mcp_auth._transport_mode.set("stdio")))
        tokens.append((mcp_auth._current_org_id, mcp_auth._current_org_id.set(None)))
        tokens.append((mcp_auth._current_graph_id, mcp_auth._current_graph_id.set(None)))
        tokens.append((
            mcp_auth._current_graph_namespace,
            mcp_auth._current_graph_namespace.set(None),
        ))
        mcp_server.sdk = sdk
        mcp_server._sdk = sdk
        os.environ["TORTOISE_DASHBOARD_URL"] = _DASHBOARD_URL_DEFAULT
        observations: list[dict[str, Any]] = []

        async def _call(tool: str, arguments: dict[str, Any]) -> Any:
            return await mcp_server._wrapped_call_tool(tool, arguments)

        for call in spec.get("mcp_calls", []):
            node = matched.get(call["entity"])
            if node is None:
                observations.append({
                    "tool": call["tool"],
                    "expected_entity": call["entity"],
                    "expected_route": call["route"],
                    "expected_entity_id": None,
                    "workspace_url": None,
                })
                continue
            res = asyncio.run(_call(call["tool"], {"id": node["id"], "type": "entity"}))
            payload = getattr(res, "structured_content", None)
            if not isinstance(payload, dict):
                content = getattr(res, "content", None) or []
                if content and getattr(content[0], "type", None) == "text":
                    try:
                        parsed = json.loads(content[0].text)
                        if isinstance(parsed, dict):
                            payload = parsed
                    except Exception:
                        payload = None
            workspace_url = payload.get("workspace_url") if isinstance(payload, dict) else None
            observations.append({
                "tool": call["tool"],
                "expected_entity": call["entity"],
                "expected_route": call["route"],
                "expected_entity_id": node["id"],
                "workspace_url": workspace_url,
            })
        return observations
    finally:
        for var, token in reversed(tokens):
            with contextlib.suppress(Exception):
                var.reset(token)
        if mcp_server is not None:
            mcp_server.sdk = saved_sdk
            mcp_server._sdk = saved_cached
            if saved_telemetry is not None:
                mcp_server._emit_mcp_tool_call_telemetry = saved_telemetry
        # Restore the FULL environment: importing tortoise.mcp_server runs
        # `_load_dotenv()` in a CLI process, which fills every ABSENT key from
        # the repo `.env`; a per-name restore would leave those keys behind.
        os.environ.clear()
        os.environ.update(saved_environ)


def _evaluate_positive(sdk: Any, spec: dict[str, Any]) -> dict[str, Any]:
    matched = grader.match_entities(grader.read_graph(sdk)["nodes"], spec)
    observations = collect_mcp_observations(sdk, spec, matched)
    return grader.grade_positive(sdk, spec, mcp_observations=observations)


def run_tier0(
    spec: dict[str, Any] | None = None,
    *,
    sdk_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Deterministic scripted Tier-0 run against real SDK + MCP + projections."""
    spec = spec or grader.load_spec()
    factory = sdk_factory or make_sdk_factory()
    positive_script = json.loads((FIXTURES / "scripted_positive.json").read_text())
    negative_script = json.loads((FIXTURES / "scripted_negative.json").read_text())

    sdk = factory()
    try:
        seed_scripted(sdk, positive_script)
        positive = _evaluate_positive(sdk, spec)
    finally:
        sdk.close()

    sdk = factory()
    try:
        seed_scripted(sdk, negative_script)
        negative = grader.grade_negative(sdk, spec)
    finally:
        sdk.close()

    return {
        "tier": 0,
        "llm_calls": 0,
        "positive": positive,
        "negative_control": negative,
        "passed": bool(positive["passed"] and negative["passed"]),
    }


def _provider_key_present(keys: tuple[str, ...] = _MANAGED_KEYS) -> bool:
    return any(os.environ.get(key, "").strip() for key in keys)


def _refuse_unkeyed_tier2(keys: tuple[str, ...]) -> None:
    if _provider_key_present(keys):
        return
    print(
        "Tier-2 live eval refused: no provider key in the environment. "
        "Run it through the eval-key wrapper so the key source is declared, e.g.\n"
        "  tools/run-with-eval-keys.sh uv run python evals/operating-model/run_eval.py "
        "--tier 2 --mode extractor --k 3",
        file=sys.stderr,
    )
    raise SystemExit(2)


def _pass_at_k(n: int, c: int, k: int) -> float:
    if k <= 0:
        return 0.0
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def _summarise_runs(runs: list[dict[str, Any]], k: int) -> dict[str, Any]:
    scores = [float(r.get("positive", {}).get("overall", 0.0)) for r in runs]
    passed = [
        1 if (r.get("passed") and (r.get("negative_control") or {}).get("passed", True)) else 0
        for r in runs
    ]
    n, c = len(runs), sum(passed)
    return {
        "n": n,
        "k": k,
        "passes": c,
        "pass_rate": round(c / n, 4) if n else 0.0,
        "pass_at_k": round(_pass_at_k(n, c, min(k, n)) if n else 0.0, 4),
        "mean_score": round(statistics.fmean(scores), 4) if scores else 0.0,
        "variance": round(statistics.pvariance(scores), 6) if len(scores) > 1 else 0.0,
        "stdev": round(statistics.pstdev(scores), 4) if len(scores) > 1 else 0.0,
        "scores": scores,
        "runs": runs,
    }


def _host_agent_dir() -> Path:
    """Resolve the host pi agent dir (env override, cell home, then ~/.pi/agent)."""
    env_dir = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    cell_home = os.environ.get("CELL_HOME", "").strip()
    if cell_home:
        candidate = Path(cell_home).expanduser() / ".pi" / "agent"
        if candidate.is_dir():
            return candidate
    return Path.home() / ".pi" / "agent"


def _run_extractor_once(sdk: Any, narrative: str, label: str) -> Any:
    now = datetime.now(UTC).isoformat()
    extracted, meta = sdk._extract_session_v2(
        [{"role": "user", "content": narrative}],
        f"operating-model-{label}-{uuid.uuid4().hex[:8]}",
        now,
        extract_mode="document",
    )
    return {"extracted": extracted, "meta": meta}


def run_tier2_extractor(
    spec: dict[str, Any],
    *,
    k: int = 3,
    sdk_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    _refuse_unkeyed_tier2(_EXTRACTOR_KEYS)
    factory = sdk_factory or make_sdk_factory()
    positive_narrative = (FIXTURES / "positive_narrative.txt").read_text()
    negative_narrative = (FIXTURES / "negative_control.txt").read_text()
    runs: list[dict[str, Any]] = []
    for idx in range(k):
        sdk = factory()
        try:
            meta = _run_extractor_once(sdk, positive_narrative, f"pos-{idx}")
            positive = _evaluate_positive(sdk, spec)
        finally:
            sdk.close()
        sdk = factory()
        try:
            _run_extractor_once(sdk, negative_narrative, f"neg-{idx}")
            negative = grader.grade_negative(sdk, spec)
        finally:
            sdk.close()
        runs.append({
            "run": idx,
            "positive": positive,
            "negative_control": negative,
            "passed": bool(positive["passed"] and negative["passed"]),
            "extractor_meta": {
                "errors": (meta.get("meta") or {}).get("errors", []),
                "warnings": (meta.get("meta") or {}).get("warnings", []),
            },
        })
    return {
        "tier": 2,
        "mode": "extractor",
        "summary": _summarise_runs(runs, k),
    }


def run_tier2_mcp_agent(
    spec: dict[str, Any],
    *,
    k: int = 3,
    agent_cmd: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Live MCP-only agent mode.

    Spawns an agent command with the narrative and a bare instruction to use
    only the Tortoise MCP tools, then grades the graph it populated. Every
    ``(rep, label)`` run gets its OWN fresh embedded DB file: the child is given
    that exact path via ``TORTOISE_DB_PATH`` (with any ambient
    ``TORTOISE_DB_URI`` stripped so it cannot route the child elsewhere) and the
    parent opens the same path for grading. ``--db`` is used as a per-run stem
    (a unique suffix is appended) so runs never contaminate each other.
    The live agent is pointed at its own local stdio tortoise MCP server (a
    per-run ``mcp.json`` in an isolated pi agent dir) bound to that same DB
    path. The child also gets an isolated ``HOME`` with only the pi config files
    it needs (provider ``settings.json``/``models.json`` and the provider
    ``auth.json``; no fleet extensions, state, credentials or sessions), its
    environment is built from a small allowlist plus only the provider keys,
    and every ambient Tortoise/backend credential or address is blanked.

    This isolates the child from ambient Tortoise config/credentials and hosted
    tenants; it is NOT a filesystem sandbox — the child still runs as the
    runner's OS user and can read files that user can read.
    """
    _refuse_unkeyed_tier2(_MANAGED_KEYS)
    cmd = agent_cmd or os.environ.get("OPERATING_MODEL_MCP_AGENT_CMD") or "pi -p --no-session"
    positive_narrative = (FIXTURES / "positive_narrative.txt").read_text()
    negative_narrative = (FIXTURES / "negative_control.txt").read_text()
    runs: list[dict[str, Any]] = []
    tmpdir = tempfile.mkdtemp(prefix="operating-model-agent-")
    atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)

    from tortoise.sdk import TortoiseSDK

    # Each repeat runs both positive and negative narratives on isolated graphs.
    for rep in range(k):
        run_rows = {}
        for label, narrative in (("pos", positive_narrative), ("neg", negative_narrative)):
            if db_path:
                base = Path(db_path).expanduser().resolve()
                stem = base.stem if base.suffix else base.name
                target_path = str(
                    base.with_name(f"{stem}-{label}-{rep}-{uuid.uuid4().hex[:8]}.db")
                )
                atexit.register(_unlink_quiet, target_path)
            else:
                target_path = os.path.join(
                    tmpdir, f"{label}-{rep}-{uuid.uuid4().hex}.db"
                )
            prompt = (
                "You are graded on the GRAPH you leave behind. Use ONLY the Tortoise MCP "
                "tools (tortoise_*); do not use any skill or external notes. Record only "
                "what the narrative below actually states, as typed Objects/Events connected "
                "with declared relations; if it describes no business operating model (for "
                "example only engineering standup/PR/CI chatter), leave the graph empty.\n\n"
                + narrative
            )
            rundir = os.path.join(
                tmpdir, f"run-{label}-{rep}-{uuid.uuid4().hex[:8]}"
            )
            os.makedirs(rundir, exist_ok=True)
            # Isolate the child's HOME and pi agent dir for this run: a fresh
            # HOME (so ~/keys.env, ~/.tortoise/*, ~/.pi/agent/state, gh-cred,
            # sessions are not reachable at their usual paths), containing only
            # the pi config files the agent needs to reach the model provider
            # plus a LOCAL stdio tortoise MCP server bound to this run's DB.
            # Fleet extensions are NOT loaded (in particular the mcp-client
            # extension, which reads an ambient ~/.pi/agent/.mcp.json anchored to
            # homedir() and would race the built-in MCP loader on the same
            # server name); only the custom provider extensions resolve the
            # configured provider endpoints.
            run_home = Path(rundir) / "home"
            agent_dir = run_home / ".pi" / "agent"
            agent_dir.mkdir(parents=True, exist_ok=True)
            home_agent = _host_agent_dir()
            for name in ("settings.json", "models.json", "auth.json"):
                src = home_agent / name
                if src.is_file():
                    shutil.copy2(src, agent_dir / name)
            for name in ("custom-provider-openrouter", "custom-provider-qwen"):
                src = home_agent / "extensions" / name
                if src.exists():
                    ext_dir = agent_dir / "extensions"
                    ext_dir.mkdir(exist_ok=True)
                    os.symlink(src, ext_dir / name)
            mcp_config = json.dumps(
                {
                    "mcpServers": {
                        "tortoise": {
                            "type": "stdio",
                            "command": sys.executable,
                            "args": ["-m", "tortoise.mcp_server"],
                            "env": {
                                **{name: "" for name in _AMBIENT_TORTOISE_VARS},
                                "TORTOISE_DB_PATH": target_path,
                            },
                        }
                    }
                }
            )
            (agent_dir / "mcp.json").write_text(mcp_config)
            # Build the child environment from an allowlist so ambient backend
            # credentials (Supabase/R2/DSNs/GH_TOKEN/...) are not inherited.
            allowed_env = set(_CHILD_ENV_ALLOWLIST) | set(_PROVIDER_KEY_VARS)
            env = {k: v for k, v in os.environ.items() if k in allowed_env}
            for name in _AMBIENT_TORTOISE_VARS:
                env[name] = ""
            env["TORTOISE_DB_PATH"] = target_path
            env["HOME"] = str(run_home)
            env["PI_CODING_AGENT_DIR"] = str(agent_dir)
            env["PI_CODING_AGENT_SESSION_DIR"] = str(agent_dir / "sessions")
            try:
                proc = subprocess.Popen(
                    [*shlex.split(cmd), prompt],
                    cwd=rundir,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
            except OSError as exc:
                run_rows[label] = {
                    "mode": "positive" if label == "pos" else "negative_control",
                    "overall": 0.0,
                    "abstention": 0.0 if label == "neg" else None,
                    "passed": False,
                    "error": f"agent launch failed: {type(exc).__name__}: {exc}",
                }
                continue
            try:
                _stdout, stderr = proc.communicate(timeout=1800)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.communicate(timeout=30)
                run_rows[label] = {
                    "mode": "positive" if label == "pos" else "negative_control",
                    "overall": 0.0,
                    "abstention": 0.0 if label == "neg" else None,
                    "passed": False,
                    "error": "agent timed out after 1800s",
                }
                continue
            except Exception as exc:
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    with contextlib.suppress(Exception):
                        proc.communicate(timeout=30)
                run_rows[label] = {
                    "mode": "positive" if label == "pos" else "negative_control",
                    "overall": 0.0,
                    "abstention": 0.0 if label == "neg" else None,
                    "passed": False,
                    "error": f"agent run failed: {type(exc).__name__}: {exc}",
                }
                continue
            sdk = TortoiseSDK(target_path)
            try:
                if returncode != 0:
                    result = {
                        "mode": "positive" if label == "pos" else "negative_control",
                        "overall": 0.0,
                        "passed": False,
                        "error": f"agent exit {returncode}: {stderr[-400:]}",
                    }
                elif label == "pos":
                    result = _evaluate_positive(sdk, spec)
                else:
                    result = grader.grade_negative(sdk, spec)
            finally:
                sdk.close()
            run_rows[label] = result
        runs.append({
            "run": rep,
            "positive": run_rows["pos"],
            "negative_control": run_rows["neg"],
            "passed": bool(run_rows["pos"].get("passed") and run_rows["neg"].get("passed")),
        })
    return {
        "tier": 2,
        "mode": "mcp-agent",
        "summary": _summarise_runs(runs, k),
    }


def _unlink_quiet(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _render_human(report: dict[str, Any]) -> str:
    lines: list[str] = []
    if report.get("tier") == 0:
        pos = report["positive"]
        neg = report["negative_control"]
        lines.append(f"operating-model Tier-0  passed={report['passed']}  (0 LLM calls)")
        lines.append(f"  positive overall={pos['overall']}  scores={json.dumps(pos['scores'])}")
        lines.append(
            f"  bridges passed={sum(1 for b in pos['details']['bridges'] if b['passed'])}"
            f"/{len(pos['details']['bridges'])}  query_found={pos['details']['query']['answer']['found']}"
        )
        lines.append(
            f"  negative abstention={neg['abstention']}  spine_entities={neg['spine_entity_count']}"
        )
    else:
        summary = report["summary"]
        lines.append(
            f"operating-model Tier-2 mode={report['mode']} k={summary['k']} "
            f"pass@{summary['k']}={summary['pass_at_k']} mean={summary['mean_score']} "
            f"stdev={summary['stdev']} passes={summary['passes']}/{summary['n']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tier", type=int, choices=(0, 2), default=0)
    parser.add_argument("--mode", choices=("scripted", "extractor", "mcp-agent"))
    parser.add_argument("--k", type=int, default=None)
    parser.add_argument("--spec", type=Path, default=None)
    parser.add_argument("--db", default=None, help="embedded DB path (tier-2 mcp-agent target)")
    parser.add_argument("--agent-cmd", default=None, help="agent command (tier-2 mcp-agent)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    spec = grader.load_spec(args.spec)
    if args.tier == 0:
        report = run_tier0(spec)
    else:
        mode = args.mode or "extractor"
        if mode == "scripted":
            parser.error("--tier 2 needs --mode extractor or --mode mcp-agent")
        k = args.k if args.k is not None else 3
        if k < 1:
            parser.error("--k must be >= 1")
        if mode == "extractor":
            report = run_tier2_extractor(spec, k=k)
        else:
            report = run_tier2_mcp_agent(
                spec, k=k, agent_cmd=args.agent_cmd, db_path=args.db
            )
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(_render_human(report))
    if args.tier == 0:
        return 0 if report["passed"] else 1
    summary = report["summary"]
    return 0 if summary["passes"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
