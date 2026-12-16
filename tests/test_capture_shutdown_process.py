"""#14280 — real two-process SIGTERM capture completion and cutoff residual."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

import httpx
import pytest

from tests import _live_utils
from tests._child_imports import (
    _exportable_roots,
    _interpreter_library_env,
    _loader_library_vars,
)
from tortoise.session_confirm import expected_turns, turn_points

if not os.environ.get("TORTOISE_DB_URI") or not _live_utils.docker_reachable():
    pytest.skip(
        "needs a live FalkorDB: set TORTOISE_DB_URI / run under "
        "`uv run python tools/test_lane.py run -- "
        "tests/test_capture_shutdown_process.py`",
        allow_module_level=True,
    )

_WORKTREE = Path(__file__).resolve().parent.parent
_CONV = [
    {"role": "user",
     "content": "The ingest worker must ack before it extracts anything."},
    {"role": "assistant",
     "content": "Agreed — the receipt says accepted and the status says extracting."},
]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _private_home(tmp_path: Path, name: str) -> Path:
    home = tmp_path / f"{name}-home"
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    return home


def _base_env(home: Path) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "TMPDIR": str(home / "tmp"),
        "HF_HOME": os.environ.get(
            "HF_HOME", str(Path.home() / ".cache" / "huggingface")),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
        "RATE_LIMIT_DISABLED": "1",
        "TORTOISE_SESSION_LLM_MOCK": "1",
        "TORTOISE_LOOP_STALL_EXIT_S": "0",
        "TEST_EXPECT_HOME": str(home),
    }
    # The seed and both server launches must import THIS checkout and the
    # dependencies this process can see, without copying raw parent settings
    # or exporting a collection directory that shadows the standard library.
    roots = [str(_WORKTREE), *_exportable_roots()]
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in dict.fromkeys(roots)
        if p and os.path.isabs(p) and os.pathsep not in p
    )
    for key, value in _interpreter_library_env().items():
        env[key] = value
    return env


def test_scrubbed_child_env_keeps_interpreter_library_path_and_version(tmp_path, monkeypatch):
    """A scrubbed child env still resolves the interpreter's own libpython (#16379).

    These tests spawn `sys.executable` children from a filtered environment, so a
    shared-library CPython on a self-hosted runner otherwise binds the system
    libpython while loading its own lib-dynload extensions (3.12.3 vs 3.12.16 ->
    SIGSEGV / ImportError). Caller overrides still win.
    """
    from tests.test_capture_disclosure_template import _child_env

    loader_var = _loader_library_vars()[0]
    custom = str(tmp_path / "custom-libs")
    Path(custom).mkdir()
    monkeypatch.setenv(loader_var, custom)
    preserved = _interpreter_library_env()
    assert custom in preserved[loader_var].split(os.pathsep)
    assert _child_env(**{loader_var: custom})[loader_var] == custom

    home = _private_home(tmp_path, "lib-env")
    child = subprocess.run(
        [sys.executable, "-c", "import sys; print(sys.version)"],
        env=_base_env(home), capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == sys.version


def _seed_database(tmp_path: Path, org: str) -> str:
    script = tmp_path / "seed_14280.py"
    script.write_text(
        "import json, os, pathlib\n"
        "assert str(pathlib.Path.home()) == os.environ['TEST_EXPECT_HOME']\n"
        "import tortoise.hosted_api as ha\n"
        "org = os.environ['TEST_ORG_ID']\n"
        "sdk = ha._make_sdk(namespace='registry')\n"
        "sdk._get_registry()._query(\n"
        "    'CREATE (t:Team {id:$id, tier:$tier, max_graphs:$mg, '\n"
        "    'max_api_keys:$mak, graph_name:$gn, onboarding_state:$st})',\n"
        "    params={'id': org, 'tier': 'pro', 'mg': 20, 'mak': 20,\n"
        "            'gn': f'org_{org}',\n"
        "            'st': json.dumps({'session_recording': True})},\n"
        "    read_only=False)\n"
        "sdk._graph_create(org, 'default', kind='default')\n"
        "key = sdk._apikey_create(org, 'owner-test')\n"
        "with open(os.environ['TEST_KEY_FILE'], 'w') as fh:\n"
        "    json.dump({'api_key': key['api_key']}, fh)\n"
    )
    key_file = tmp_path / "key.json"
    env = {
        **_base_env(_private_home(tmp_path, "seed")),
        "TORTOISE_DB_URI": os.environ["TORTOISE_DB_URI"],
        "TORTOISE_EMBEDDER_WARMUP": "0",
        "TEST_ORG_ID": org,
        "TEST_KEY_FILE": str(key_file),
    }
    res = subprocess.run(
        [sys.executable, str(script)], env=env, cwd=str(_WORKTREE),
        capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, (
        f"seed failed rc={res.returncode}\n{res.stdout[-2000:]}\n"
        f"{res.stderr[-2000:]}")
    return json.loads(key_file.read_text())["api_key"]


def _write_launcher(tmp_path: Path) -> Path:
    script = tmp_path / "launch_14280.py"
    script.write_text(
        "import asyncio, os, pathlib, time\n"
        "assert str(pathlib.Path.home()) == os.environ['TEST_EXPECT_HOME']\n"
        "import tortoise.hosted_api as ha\n"
        "from tortoise.sdk import TortoiseSDK\n"
        "delay = float(os.environ.get('TEST_REPORT_DELAY_S', '0') or 0)\n"
        "trigger = os.environ.get('TEST_REPORT_TRIGGER', '')\n"
        "marker = os.environ.get('TEST_REPORT_MARKER', '')\n"
        "if delay:\n"
        "    orig_fail_open = ha._run_off_loop_fail_open\n"
        "    async def wrapped_fail_open(fn, /, *args, **kwargs):\n"
        "        result = await orig_fail_open(fn, *args, **kwargs)\n"
        "        if (getattr(fn, '__name__', '') == '_session_alive'\n"
        "                and trigger and os.path.exists(trigger)):\n"
        "            try:\n"
        "                os.unlink(trigger)\n"
        "            except FileNotFoundError:\n"
        "                pass\n"
        "            if marker:\n"
        "                with open(marker, 'w') as fh:\n"
        "                    fh.write(str(ha._CAPTURE_IN_FLIGHT))\n"
        "            if delay > 0:\n"
        "                await asyncio.sleep(delay)\n"
        "        return result\n"
        "    ha._run_off_loop_fail_open = wrapped_fail_open\n"
        "park_trigger = os.environ.get('TEST_MODEL_PARK_TRIGGER', '')\n"
        "entered = os.environ.get('TEST_MODEL_ENTERED', '')\n"
        "release = os.environ.get('TEST_MODEL_RELEASE', '')\n"
        "orig_extract = TortoiseSDK._extract_session_v2\n"
        "def parked_extract(self, *args, **kwargs):\n"
        "    if park_trigger and os.path.exists(park_trigger):\n"
        "        if entered:\n"
        "            with open(entered, 'w') as fh:\n"
        "                fh.write('entered')\n"
        "        deadline = time.monotonic() + 30.0\n"
        "        while time.monotonic() < deadline:\n"
        "            if release and os.path.exists(release):\n"
        "                break\n"
        "            time.sleep(0.02)\n"
        "    return orig_extract(self, *args, **kwargs)\n"
        "TortoiseSDK._extract_session_v2 = parked_extract\n"
        "import uvicorn\n"
        "uvicorn.run(ha.app, host='127.0.0.1',\n"
        "            port=int(os.environ['TEST_PORT']), log_level='info',\n"
        "            timeout_graceful_shutdown=20)\n"
    )
    return script


_OPTIONAL_MODEL_FAILURES = frozenset({"not_installed", "load_failed"})


def _settled_embedder_outcome(payload: object) -> str | None:
    """Return the settled model outcome, or None when /health is not ready."""
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return None
    embedder = payload.get("embedder")
    if not isinstance(embedder, dict) or "error" in embedder:
        return None
    if embedder.get("load_in_progress") is not False:
        return None
    if "failure_kind" not in embedder:
        return None
    state = embedder.get("state")
    available = embedder.get("available")
    failure_kind = embedder["failure_kind"]
    if state == "ready":
        return "ready" if available is True and failure_kind is None else None
    if (state == "cooldown" and available is False
            and isinstance(failure_kind, str)
            and failure_kind in _OPTIONAL_MODEL_FAILURES):
        return failure_kind
    return None


def _unsettled_health_reason(payload: object) -> str:
    if not isinstance(payload, dict):
        return "health payload was not an object"
    status = payload.get("status")
    if status != "ok":
        return f"health status={repr(status)[:80]}"
    embedder = payload.get("embedder")
    if not isinstance(embedder, dict):
        return "health embedder block missing"
    if "error" in embedder:
        return f"embedder error={repr(embedder.get('error'))[:80]}"
    if "load_in_progress" not in embedder:
        return "embedder load_in_progress missing"
    if embedder.get("load_in_progress") is not False:
        return ("embedder load_in_progress="
                f"{repr(embedder.get('load_in_progress'))[:80]}")
    if "failure_kind" not in embedder:
        return "embedder failure_kind missing"
    return (f"embedder state={repr(embedder.get('state'))[:80]} "
            f"available={repr(embedder.get('available'))[:80]} "
            f"failure_kind={repr(embedder.get('failure_kind'))[:80]}")


def _reap_failed_start(proc: subprocess.Popen | None, log) -> None:
    try:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=5.0)
    finally:
        if not log.closed:
            log.close()


def _start_server(tmp_path: Path, launcher: Path, *, home: Path,
                  delay_s: float, report_trigger: Path | None,
                  report_marker: Path | None, model_trigger: Path | None,
                  model_entered: Path | None, model_release: Path | None,
                  log_name: str):
    port = _free_port()
    env = {
        **_base_env(home),
        "TORTOISE_DB_URI": os.environ["TORTOISE_DB_URI"],
        "TORTOISE_HEALTHZ_PORT": str(_free_port()),
        "TEST_PORT": str(port),
        "TEST_REPORT_DELAY_S": str(delay_s) if delay_s else "",
        "TEST_REPORT_TRIGGER": str(report_trigger) if report_trigger else "",
        "TEST_REPORT_MARKER": str(report_marker) if report_marker else "",
        "TEST_MODEL_PARK_TRIGGER": str(model_trigger) if model_trigger else "",
        "TEST_MODEL_ENTERED": str(model_entered) if model_entered else "",
        "TEST_MODEL_RELEASE": str(model_release) if model_release else "",
    }
    log_path = tmp_path / log_name
    log = open(log_path, "wb")  # noqa: SIM115 - closed in _stop_server/finally
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, str(launcher)], env=env, cwd=str(_WORKTREE),
            stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 90.0
        base = f"http://127.0.0.1:{port}"
        last_reason = "no health response yet"

        def fail(summary: str):
            tail = log_path.read_text(errors="replace")[-4000:]
            _reap_failed_start(proc, log)
            raise AssertionError(f"{summary}: {last_reason}\n{tail}")

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fail("server never became ready within 90s")
            if proc.poll() is not None:
                fail(f"server exited before startup rc={proc.returncode}")
            try:
                r = httpx.get(f"{base}/health", timeout=min(1.0, remaining))
            except httpx.HTTPError as exc:
                last_reason = f"health request failed: {type(exc).__name__}"
            else:
                if r.status_code != 200:
                    last_reason = f"health HTTP {r.status_code}"
                else:
                    try:
                        payload = r.json()
                    except ValueError as exc:
                        last_reason = (
                            "health response was not JSON: "
                            f"{type(exc).__name__}")
                    else:
                        if _settled_embedder_outcome(payload) is not None:
                            if proc.poll() is not None:
                                fail("server exited before readiness")
                            if time.monotonic() >= deadline:
                                fail("server readiness arrived after 90s")
                            return proc, log, base, log_path
                        last_reason = _unsettled_health_reason(payload)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
    except BaseException:
        _reap_failed_start(proc, log)
        raise


def _stop_server(proc, log, timeout: float = 15.0) -> float:
    t0 = time.monotonic()
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)
        raise AssertionError("server did not exit after SIGTERM") from None
    finally:
        log.close()
    return time.monotonic() - t0


def _wait_file(path: Path, timeout: float = 30.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return path.read_text()
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def _get_session(base: str, sid: str, key: str) -> dict:
    r = httpx.get(f"{base}/v1/sessions/{sid}",
                  headers={"Authorization": f"Bearer {key}"}, timeout=10.0)
    assert r.status_code == 200, r.text[:400]
    return r.json()


def _assert_saved_turns(detail: dict, sid: str) -> None:
    rows = detail.get("turn_points")
    assert isinstance(rows, list), f"missing turn_points for {sid}"
    assert detail.get("turns") == 2, (
        f"declared turn count for {sid} was {detail.get('turns')!r}")
    assert len(rows) == 2, f"actual turn row count for {sid} was {len(rows)}"
    assert [(row.get("role"), row.get("content")) for row in rows] == [
        (turn["role"], turn["content"]) for turn in _CONV
    ], f"saved turn roles/content differ for {sid}"
    expected = expected_turns(sid, _CONV)
    served = turn_points(detail)
    assert served == expected, f"saved turn ids/content differ for {sid}"
    assert [row.get("id") for row in rows] == list(expected), (
        f"saved turn id order differs for {sid}")


def _post_capture(base: str, key: str, sid: str, timeout: float = 15.0):
    return httpx.post(
        f"{base}/v1/sessions",
        headers={"Authorization": f"Bearer {key}"},
        json={"conversation": _CONV, "session_id": sid, "harness": "pi"},
        timeout=timeout)


def _wait_terminal(base: str, sid: str, key: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = _get_session(base, sid, key)
        ex = last.get("extraction") or {}
        if ex.get("outcome_known") is True and not ex.get("phase"):
            return last
        time.sleep(0.1)
    raise AssertionError(f"session never became terminal: {last}")


def _prepare_short_case(tmp_path: Path):
    org = f"team-14280-{uuid.uuid4().hex[:8]}"
    key = _seed_database(tmp_path, org)
    launcher = _write_launcher(tmp_path)
    return key, launcher


def _run_two_process_case(tmp_path: Path, *, delay_s: float, short: bool):
    key, launcher = _prepare_short_case(tmp_path)
    ref_id = "s-14280-proc-ref"
    target_id = "s-14280-proc-target"
    report_trigger = tmp_path / "report.trigger"
    report_marker = tmp_path / "report.marker"
    model_trigger = tmp_path / "model.trigger"
    model_entered = tmp_path / "model.entered"
    model_release = tmp_path / "model.release"
    proc = log = None
    fresh = flog = None
    try:
        proc, log, base, log_path = _start_server(
            tmp_path, launcher, home=_private_home(tmp_path, "server"),
            delay_s=delay_s,
            report_trigger=report_trigger, report_marker=report_marker,
            model_trigger=model_trigger, model_entered=model_entered,
            model_release=model_release, log_name=f"server-{delay_s}.log")
        # One completed reference session.
        r = _post_capture(base, key, ref_id)
        assert r.status_code == 200, r.text[:400]
        ref = _wait_terminal(base, ref_id, key)
        assert ref["extraction"]["status"] == "stored-and-processed", ref
        # Target: park the model, get the early ACK, then let report reach the
        # real delayed read. The report trigger was not present for the ref.
        model_trigger.write_text("park")
        report_trigger.write_text("delay")
        r = _post_capture(base, key, target_id)
        assert r.status_code == 200, r.text[:400]
        assert r.json()["status"] == "accepted", r.json()
        assert _wait_file(model_entered) == "entered"
        model_release.write_text("go")
        marker = _wait_file(report_marker, timeout=30.0)
        assert marker.strip() == "0", (
            f"expected zero active workers at the delayed reporting read, "
            f"got {marker!r}")
        during = _get_session(base, target_id, key)
        assert during["extraction"]["phase"] == "extracting", during
        assert during["extraction"]["outcome_known"] is False, during

        elapsed = _stop_server(proc, log, timeout=15.0)
        proc = log = None
        if short:
            assert elapsed < 10.0, elapsed
        else:
            assert elapsed < 8.0, (
                f"SIGTERM exit exceeded the bounded budget: {elapsed:.2f}s")
        server_log = log_path.read_text(errors="replace")
        if not short:
            warn_lines = [
                line for line in server_log.splitlines()
                if "capture" in line.lower() and "pending" in line.lower()
                and "shutdown" in line.lower()
            ]
            assert warn_lines, (
                f"expected the incomplete-drain warning\n{server_log[-4000:]}")
            assert all(
                (m := re.search(r"(\d+)\s+capture", line, re.I))
                and int(m.group(1)) >= 1 and "incomplete" in line.lower()
                for line in warn_lines), warn_lines
            assert all(target_id not in line and ref_id not in line
                       and "session_" not in line
                       for line in warn_lines), warn_lines

        # Fresh process on the same database.
        fresh, flog, fbase, _ = _start_server(
            tmp_path, launcher, home=_private_home(tmp_path, "fresh"),
            delay_s=0.0,
            report_trigger=None, report_marker=None,
            model_trigger=None, model_entered=None, model_release=None,
            log_name=f"fresh-{short}.log")
        before = _get_session(fbase, target_id, key)
        ref_before = _get_session(fbase, ref_id, key)
        _assert_saved_turns(before, target_id)
        _assert_saved_turns(ref_before, ref_id)
        assert set(turn_points(before)).isdisjoint(turn_points(ref_before))
        assert ref_before["extraction"]["outcome_known"] is True, ref_before
        assert ref_before["extraction"]["status"] == "stored-and-processed"
        if short:
            assert before["extraction"]["outcome_known"] is True, before
            assert before["extraction"]["status"] == "stored-and-processed", before
            assert "phase" not in before["extraction"], before
            replay = _post_capture(fbase, key, target_id)
            assert replay.status_code == 200, replay.text[:400]
            assert replay.json()["extraction_mode"] == "replayed", replay.json()
            after = _get_session(fbase, target_id, key)
            assert after["extraction"]["outcome_known"] is True, after
            assert after["extraction"]["status"] == "stored-and-processed", after
            assert "phase" not in after["extraction"], after
            ref_after = _get_session(fbase, ref_id, key)
            assert ref_after["extraction"]["status"] == "stored-and-processed"
        else:
            # The blocked save has no successful result to serve, and the
            # fresh status is truthful (unknown outcome, live phase) before and
            # after the identical replay.
            assert before["extraction"]["outcome_known"] is False, before
            assert before["extraction"]["status"] == "stored", before
            assert before["extraction"].get("phase") in (
                "queued", "extracting"), before
            replay = _post_capture(fbase, key, target_id)
            assert replay.status_code == 200, replay.text[:400]
            assert replay.json().get("extraction_mode") == "replayed", (
                replay.json())
            after = _get_session(fbase, target_id, key)
            assert after["extraction"]["outcome_known"] is False, after
            assert after["extraction"]["status"] == "stored", after
            assert after["extraction"].get("phase") in (
                "queued", "extracting"), after
            ref_after = _get_session(fbase, ref_id, key)
            assert ref_after["extraction"]["status"] == "stored-and-processed"
        _assert_saved_turns(after, target_id)
        _assert_saved_turns(ref_after, ref_id)
        assert turn_points(before) == turn_points(after)
        assert turn_points(ref_before) == turn_points(ref_after)
        assert set(turn_points(before)).isdisjoint(turn_points(ref_before))
    finally:
        for p, lg in ((proc, log), (fresh, flog)):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5.0)
            if lg is not None and not lg.closed:
                lg.close()


def test_real_sigterm_drains_a_short_reporting_delay(tmp_path):
    _run_two_process_case(tmp_path, delay_s=1.5, short=True)


def test_real_sigterm_cutoff_is_bounded_and_truthful(tmp_path):
    _run_two_process_case(tmp_path, delay_s=12.0, short=False)
