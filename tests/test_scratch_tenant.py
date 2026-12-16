"""`#15492` — a box's default environment must not be able to write a production tenant's memory.

The incident (`#15446`) was an ad-hoc capture probe, run outside pytest, that used the box's AMBIENT
credential and appended synthetic claims to the live tenant's graph. The fix is that the credential
is not ambient, so there is nothing to police.

The server-side half — a credential carrying only `graphs:read` gets `403 INSUFFICIENT_SCOPE` on the
write handlers — is ALREADY pinned against a real minted key by
`tests/test_tenancy_spine.py::test_read_only_key_write_denied_everywhere` (points, sessions, dream,
ingest). It is not re-proved here: one behaviour, one test.

What this file proves is the destination half, in four behaviours:

1. **A production credential is not a disposable target.** `run` refuses when the store it would put
   in force carries the same KEY as an ambient credential, when it carries the same TEAM as one, and
   when this tool did not plant it. An env-sourced ambient key carries no team at all, so the key
   comparison is what catches the shape every fleet box actually has (`~/keys.env`).
2. **`run` puts the disposable credential AND its endpoint in force, even for a child that `cd`s.**
   The ambient names are removed; the store's key + both endpoint names replace them (the CLI/SDK read
   `TORTOISE_API_URL`, `mcp_client` reads `TORTOISE_MCP_URL` — they are not interchangeable). The
   assertion is made from a child that changes directory, where the cwd-relative `./.tortoise` stops
   resolving and the global store would otherwise answer.
3. **The credential is not the only door, so `run` scrubs every backend WRITE DESTINATION.** A child
   can reach a real graph, a real record store, the audit log, the Supabase control plane (which
   mints and revokes API keys on an org) and an off-box bucket (`prune_record_backups` DELETES whole
   backup artifacts) with names that are not credential names at all. The scrub set is asserted both
   by name and by a source-level pin against the product's own tuple, so a rename in the product
   reds here rather than leaving a destination inherited.
4. **A failure BEFORE the mint is a `Refused`, never a traceback.** `mkdtemp` ran outside the mint's
   `try:` while `main()` catches only `Refused`, so an unwritable or full `TMPDIR` escaped as a raw
   traceback — breaking the contract every other arm of this module states. (The "leaves nothing
   behind" half is NOT asserted here and cannot be: `mkdtemp` is what raises, so nothing was ever
   created — asserting absence at that seam would pass vacuously and prove nothing. The stranded-mint
   arm below is where keeping-vs-discarding is actually observable.)
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import pathlib
import shlex
import subprocess
import sys

import pytest

from tools import scratch_tenant


def _store(path, *, org_id, api_key="tt_scratch_key", minted=True):
    payload = {"api_key": api_key, "api_url": "https://scratch.example.test",
               "org_id": org_id, "org_name": f"agent-{org_id}"}
    if minted:
        payload["minted_by"] = scratch_tenant.MINT_MARKER
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


def _pin_scratch_env(monkeypatch, root):
    """Pin EVERY input the tool resolves, so a test can never reach the box's real store.

    ⛔ ONE definition, used by the fixture and by every `monkeypatch.undo()` site. `undo()` drops all
    of the fixture's patches, so each re-establishment has to name every input — and the copy that
    forgot `SCRATCH_TENANT_STORE` let `down` resolve and DELETE the box's real shared store, while a
    box that had followed `AGENTS.md`'s `export` also got a live `tortoise signup` spent from pytest
    (measured). A list repeated four times is a list that drifts; this one cannot.
    """
    for name in (*scratch_tenant.AMBIENT_NAMES,):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(scratch_tenant.STORE_ENV, raising=False)
    monkeypatch.setattr(scratch_tenant, "_repo_root", lambda: root)
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.chdir(root)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """A checkout with no store and no ambient credential — each test sets only what it needs.

    `_repo_root` is pinned to `tmp_path` so the test never touches the real checkout's `./.tortoise`
    (a CI basetemp inside the tree would otherwise resolve to the worktree root and clobber a live
    lane's scratch store).
    """
    (tmp_path / "home" / ".tortoise").mkdir(parents=True)
    _pin_scratch_env(monkeypatch, tmp_path)
    return tmp_path


def test_run_refuses_a_store_that_is_not_a_disposable_target(clean_env, monkeypatch, capsys):
    """Three triggers, one behaviour: the credential in `./.tortoise` is not a throwaway.

    (a) the same KEY as an env-sourced ambient credential — the shape `~/keys.env` produces, where no
        team is attached to the env value at all;
    (b) the same TEAM as the ambient store — a different key, but the production tenant;
    (c) no `minted_by` marker — a store nobody's tool planted.
    """
    scratch = clean_env / ".tortoise"
    home_store = clean_env / "home" / ".tortoise" / "credentials.json"

    # (a) same KEY, ambient from the environment.
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_production_key")
    _store(scratch, org_id="org-throwaway", api_key="tt_production_key")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "SAME key as the ambient credential" in captured.err, captured.err
    monkeypatch.delenv("TORTOISE_API_KEY")

    # (b) same TEAM, ambient from the global store — a DIFFERENT key, so only the team check fires.
    _store(home_store, org_id="org-production", api_key="tt_production_key")
    _store(scratch, org_id="org-production", api_key="tt_a_different_key")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "SAME team as the ambient credential" in captured.err, captured.err

    # (c) not planted by this tool.
    _store(scratch, org_id="org-throwaway", minted=False)
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "not a disposable target" in captured.err, captured.err


def test_run_puts_the_disposable_credential_in_force(clean_env, monkeypatch):
    """A child that leaves the checkout still resolves the disposable key AND the disposable endpoint."""
    _store(clean_env / ".tortoise", org_id="org-throwaway")
    probe = clean_env / "probe.json"
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_ambient_must_not_reach_the_child")
    monkeypatch.setenv("TORTOISE_MCP_API_KEY", "tt_ambient_must_not_reach_the_child")
    monkeypatch.setenv("TORTOISE_MCP_URL", "https://ambient.example.test/mcp/")
    child = (
        "import json, os, tempfile\n"
        "from tortoise import mcp_client\n"
        "os.chdir(tempfile.mkdtemp())\n"  # a child that leaves the checkout must not fall through
        "conn = mcp_client.resolve_connection()\n"
        f"open({str(probe)!r}, 'w').write(json.dumps({{\n"
        "    'key': conn.key, 'url': conn.url, 'declared': conn.declared,\n"
        "    'mcp_key': os.environ.get('TORTOISE_MCP_API_KEY'),\n"
        "    'mcp_url': os.environ.get('TORTOISE_MCP_URL')}))\n"
    )
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", child]) == 0

    payload = json.loads(probe.read_text())
    assert payload["key"] == "tt_scratch_key", payload
    assert payload["url"] == "https://scratch.example.test/mcp/", payload
    assert payload["declared"] is True, payload
    assert payload["mcp_key"] == "tt_scratch_key", payload
    assert payload["mcp_url"] == "https://scratch.example.test/mcp/", payload



def test_run_does_not_inherit_an_ambient_graph_destination(clean_env, monkeypatch):
    """The credential names are not the only door to a REAL graph (`#15429`'s review).

    `TORTOISE_DB_URI` / `TORTOISE_DB_PATH` / `TORTOISE_RECORD_SCRATCH_DSN` name where an SDK
    constructor points, so a child that builds one directly would write the AMBIENT graph while the
    `run` banner said "ambient credential names removed" — the same
    production-write-credential-ambient failure one door over. Both halves are asserted, because the
    scrub must not be so wide that a lane cannot deliberately address the local graph.
    """
    sentinel = "ambient-must-not-reach-the-child"
    _store(clean_env / ".tortoise", org_id="org-throwaway")
    for name in scratch_tenant.AMBIENT_NAMES:
        monkeypatch.setenv(name, sentinel)
    probe = clean_env / "probe.json"
    # ⛔ DERIVED FROM THE TUPLE, not re-listed: a probe that hard-lists the names can only catch a
    # REMOVAL from the tuple, never an omission FROM it — which is the defect this test's own review
    # found one level up (the scratch DSN was scrubbed, the primary was inherited, and every test
    # stayed green). The membership assertion below is the other half.
    names = list(scratch_tenant.AMBIENT_NAMES)
    child = (
        "import json, os\n"
        f"open({str(probe)!r}, 'w').write(json.dumps({{\n"
        f"    n: os.environ.get(n) for n in {names!r}}}))\n"
    )
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", child]) == 0
    # ⛔ NOT `== {None}`: four of these names are deliberately RE-POPULATED with the DISPOSABLE value
    # (the key pair and the URL pair), so the invariant is "no AMBIENT value survived", which is what
    # the guarantee actually says — a stronger and more honest assertion than "the name is absent".
    survived = {k: v for k, v in json.loads(probe.read_text()).items() if v == sentinel}
    assert not survived, survived

    # …and the tuple itself must name every surface that can point a writer at a real graph, record
    # store, CONTROL PLANE or OFF-BOX OBJECT STORE. ⛔ A FLOOR, not a proof (the same shape
    # `tests/test_9121_onboarding_residual_pins.py` carries on `main` from #15516): it reds when a
    # name the product declares LEAVES the tuple, and the record / service-key / mirror names are
    # IMPORTED so a product rename cannot be missed — except `TORTOISE_RECORD_SCRATCH_DSN` and
    # `TORTOISE_AUDIT_DSN`, which the product does not export as constants and which this floor
    # therefore holds instead. ⚠️ Its residual is stated rather than implied:
    # "which env names name a store" has no single product-side register to derive from, so a
    # destination nobody has listed yet is invisible here — that is how the Supabase control plane,
    # then the R2 object store, then the legacy `FALKORDB_*` graph trio each stayed unnamed until a
    # review enumerated them.
    assert {
        "TORTOISE_DB_URI", "TORTOISE_DB_PATH", "TORTOISE_RECORD_SCRATCH_DSN",
        "TORTOISE_AUDIT_DSN", "SUPABASE_URL", "R2_MIRROR_ENDPOINT",
        # `tortoise/__main__.py`'s legacy graph address, honoured when `TORTOISE_DB_URI` is unset —
        # and `run` removes that URI, so inheriting the trio would hand the child a real graph.
        "FALKORDB_HOST", "FALKORDB_PORT", "FALKORDB_PASSWORD",
        scratch_tenant.RECORD_DSN_ENV,
        scratch_tenant.RECORD_BACKUP_DSN_ENV,
        *scratch_tenant._SERVICE_KEY_ENV,
        *scratch_tenant._MIRROR_REQUIRED,
    } <= set(scratch_tenant.AMBIENT_NAMES), scratch_tenant.AMBIENT_NAMES
    # …and the public half is a stated DECISION, not an omission.
    assert "SUPABASE_ANON_KEY" not in scratch_tenant.AMBIENT_NAMES

    # …and a lane that WANTS the local graph states it, which is the point of the scrub.
    explicit = clean_env / "explicit.json"
    child = (
        "import json, os\n"
        f"open({str(explicit)!r}, 'w').write(json.dumps(os.environ.get('TORTOISE_DB_URI')))\n"
    )
    assert scratch_tenant.main(
        ["run", "--", "env", "TORTOISE_DB_URI=bolt://:pw@localhost:6379/local",
         sys.executable, "-c", child]) == 0
    assert json.loads(explicit.read_text()) == "bolt://:pw@localhost:6379/local"


def test_the_off_box_targets_are_derived_from_the_product_and_scrubbed():
    """The primary R2 set is copied, so it is checked against the product's OWN tuple at source.

    ⛔ `tools/scratch_tenant.py` must not IMPORT it. The reason is conditional, and the condition
    holds on the very box this tool runs on: importing `tortoise/selfhost.py` boots the app and
    `tortoise/auth` runs at import, RAISING when a hosted key is set with no
    `TORTOISE_SECRET_PEPPER` — plus the app's boot warnings. So a credential helper does not take
    that dependency. Drift is closed the other way: read `_OFF_BOX_TARGET_ENVS` out of the product
    file by AST and require every name in it to be scrubbed. A rename or an addition there reds here
    instead of leaving a bucket reachable — this tuple is destructive in the wrong hands
    (`prune_record_backups` deletes artifacts in whatever bucket the ambient creds open).

    ⛔ The path comes from THIS file, not from `_repo_root()`: the fixture pins that to `tmp_path`
    so no test can touch the real checkout, so asking it here would read a directory that has no
    `tortoise/` in it and this pin would silently assert nothing.

    ⛔ The reader accepts BOTH `x = (...)` and `x: tuple[str, ...] = (...)`, and refuses any element
    that is not a literal. A pin that reads only `ast.Assign` reds on a legitimate type annotation
    (the style this PR itself uses); one that skips non-literal elements passes on a PARTIAL set,
    so a `(*_SOME_BASE, "R2_BUCKET")` target would drop its head and still be "fully" scrubbed.
    """
    product_file = pathlib.Path(__file__).resolve().parent.parent / "tortoise" / "selfhost.py"
    product: list[str] = []
    for node in ast.parse(product_file.read_text(encoding="utf-8")).body:
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        if not (isinstance(target, ast.Name) and target.id == "_OFF_BOX_TARGET_ENVS"):
            continue
        elements = list(node.value.elts)
        non_literal = [e for e in elements if not isinstance(e, ast.Constant)]
        assert not non_literal, (
            "`_OFF_BOX_TARGET_ENVS` carries elements this pin cannot read "
            f"({[type(e).__name__ for e in non_literal]}), so reading it here would assert on a "
            "PARTIAL set of off-box targets — resolve the name at source, or teach this reader it")
        product = [e.value for e in elements]
    assert product, (
        "could not read `_OFF_BOX_TARGET_ENVS` from the product — this pin would assert nothing")
    missing = sorted(set(product) - set(scratch_tenant.AMBIENT_NAMES))
    assert not missing, f"the product's off-box targets are not scrubbed by `run`: {missing}"


def test_an_unwritable_temp_directory_is_a_refusal_not_a_traceback(clean_env, monkeypatch, capsys):
    """`mkdtemp` sits BEFORE the mint's `try:`, and `main()` catches only `Refused`.

    A full or unwritable `TMPDIR` therefore escaped as a raw traceback — the class this file closes
    for `read_store` (`RecursionError`), `_unlink_store` (`OSError`) and a NUL-bearing key
    (`ValueError`). Nothing has been minted when this fails, so there is nothing for the refusal to
    keep — and the assertions below therefore stop at the ERROR SURFACE, since an absence check at
    this seam would pass vacuously (`mkdtemp` is what raises). Where keeping-vs-discarding is
    observable is the stranded-mint arm below.
    """
    def explode(*_args, **_kwargs):
        raise PermissionError("TMPDIR is not writable or full (ENOSPC)")

    monkeypatch.setattr(scratch_tenant.tempfile, "mkdtemp", explode)
    assert scratch_tenant.main(["init"]) == 1, "an OSError from mkdtemp escaped main()"
    captured = capsys.readouterr()
    assert "TMPDIR" in captured.err and "ENOSPC" in captured.err, captured.err
    assert "Traceback" not in captured.err, captured.err


def test_a_stranded_mint_keeps_its_token_and_a_refusal_does_not(clean_env, monkeypatch, capsys):
    """The one failure that may discard a minted tenant's token is the deliberate refusal.

    A stranded mint (the credential could not be written) holds the ONLY copy of the recovery token
    and costs one of the 2 teams/IP/24h, so its isolated HOME is KEPT and named. A same-team refusal
    is a decision about a credential that already exists — keeping that one would leave a plaintext
    production key in `/tmp`, and advising the operator to "move that file" would point a production
    credential at the one slot this tool exists to keep free of it.
    """
    homes: dict = {}

    def fake_signup(cmd, cwd, env, check):
        homes["home"] = pathlib.Path(env["HOME"])
        # ⛔ THE SCRUB IS THE CLAIM, so it is asserted where the producer actually receives it. The
        # tool, `AGENTS.md` and the decision record all rest on "`signup` validates a stored key
        # before minting, so an inherited production key could make it reuse the tenant": a
        # regression that stopped scrubbing would leave every other arm green. The scrub REMOVES all
        # four ambient names and then re-sets `TORTOISE_API_URL` to the DEFAULT (not the ambient
        # one), so the assertion is absent-keys/absent-mcp-url plus that URL's VALUE — the URL is the
        # load-bearing half today, because `_cmd_signup` skips the stored-key validation entirely
        # under `--force`.
        assert not {"TORTOISE_API_KEY", "TORTOISE_MCP_API_KEY"} & env.keys(), (
            "the producer's environment still carries an ambient API key name")
        assert "TORTOISE_MCP_URL" not in env, "the producer's environment still carries an MCP url"
        assert env.get("TORTOISE_API_URL") == scratch_tenant.DEFAULT_API_URL, env.get(
            "TORTOISE_API_URL")
        store = homes["home"] / ".tortoise" / "credentials.json"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"api_key": "tt_new", "org_id": "org-throwaway",
                                     "signup_token": "st_only_copy"}))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scratch_tenant.subprocess, "run", fake_signup)

    def refuse(exc):
        def _raise(_minted, **_kwargs):
            raise exc
        return _raise

    # (a) the credential could not be WRITTEN → kept, and named.
    monkeypatch.setattr(scratch_tenant, "_plant", refuse(scratch_tenant.PlantFailed("disk full")))
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert (homes["home"] / ".tortoise" / "credentials.json").exists()
    assert "do not re-mint" in capsys.readouterr().err

    # (b) a same-team DECISION → the temp dir is gone and no recovery advice is printed.
    #     ⛔ `SameTeamRefused`, not a bare `Refused`: ONLY that verdict may discard the mint, because
    #     every other refusal after the producer ran leaves the isolated HOME as the only copy of the
    #     credential. A plain `Refused` here is arm (b2), and it must KEEP it.
    monkeypatch.setattr(scratch_tenant, "_plant",
                        refuse(scratch_tenant.SameTeamRefused("SAME team")))
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert not homes["home"].exists()
    assert "do not re-mint" not in capsys.readouterr().err

    # (b2) any OTHER refusal from the plant is not a production verdict → the mint is KEPT and named.
    monkeypatch.setattr(scratch_tenant, "_plant", refuse(scratch_tenant.Refused("target unreadable")))
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert (homes["home"] / ".tortoise" / "credentials.json").exists(), (
        "a non-same-team refusal DELETED the only copy of a fresh mint")
    assert "do not re-mint" in capsys.readouterr().err

    # (c) the WARNING itself cannot be delivered (a stderr that cannot encode the message, a closed
    #     stream) — the decision was the keep, so the token survives the diagnostic's failure.
    class _Undeliverable:
        def write(self, _text):
            raise UnicodeEncodeError("ascii", "⚠️", 0, 1, "ordinal not in range(128)")

        def flush(self):
            pass

    monkeypatch.setattr(scratch_tenant, "_plant", refuse(scratch_tenant.PlantFailed("disk full")))
    monkeypatch.setattr(scratch_tenant.sys, "stderr", _Undeliverable())
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert (homes["home"] / ".tortoise" / "credentials.json").exists()

    # (d) the producer SAVED the credential and then exited non-zero (its own stdout died) — the
    #     store is the only copy and must not be discarded with a "nothing was written" message.
    def broken_signup(cmd, cwd, env, check):
        fake_signup(cmd, cwd, env, check)
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.undo()
    # Undo drops EVERY fixture patch, so this must re-pin all of them — `_pin_scratch_env` is the one
    # list, because the copy that forgot `SCRATCH_TENANT_STORE` let `down` resolve and DELETE the
    # box's real shared store (measured).
    _pin_scratch_env(monkeypatch, clean_env)
    monkeypatch.setattr(scratch_tenant.subprocess, "run", broken_signup)
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert (homes["home"] / ".tortoise" / "credentials.json").exists()

    # (e) an INTERRUPT lands after the producer saved the credential (that write is its last step) —
    #     the token is still the only copy, so the dir survives the interrupt.
    def interrupted(cmd, cwd, env, check):
        fake_signup(cmd, cwd, env, check)
        raise KeyboardInterrupt

    monkeypatch.setattr(scratch_tenant.subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        scratch_tenant.main(["init", "--force"])
    assert (homes["home"] / ".tortoise" / "credentials.json").exists()

    # (f) the kill lands INSIDE the producer's pre-rename window: `signup` writes
    #     `credentials.json.tmp-<uuid>` (0600, key AND recovery token) and only then `os.replace`s
    #     it, so the only copy is under the temp name. It must not be read as "nothing was saved".
    def killed_before_rename(cmd, cwd, env, check):
        homes["home"] = pathlib.Path(env["HOME"])
        store = homes["home"] / ".tortoise"
        store.mkdir(parents=True, exist_ok=True)
        (store / "credentials.json.tmp-deadbeef").write_text(
            json.dumps({"api_key": "tt_tmp_only", "signup_token": "tok"}))
        raise KeyboardInterrupt

    monkeypatch.setattr(scratch_tenant.subprocess, "run", killed_before_rename)
    with pytest.raises(KeyboardInterrupt):
        scratch_tenant.main(["init", "--force"])
    assert list((homes["home"] / ".tortoise").glob("credentials.json*"))

    # (g) the interrupt lands in the decision region AFTER the producer returned — the store is read
    #     back there, which is real file I/O, so "keep" must already be the default by then.
    monkeypatch.setattr(scratch_tenant.subprocess, "run", fake_signup)
    real_read_store = scratch_tenant.read_store

    def interrupted_read(path):
        if "tortoise-scratch-" in str(path):
            raise KeyboardInterrupt
        return real_read_store(path)

    monkeypatch.setattr(scratch_tenant, "read_store", interrupted_read)
    with pytest.raises(KeyboardInterrupt):
        scratch_tenant.main(["init", "--force"])
    assert (homes["home"] / ".tortoise" / "credentials.json").exists()

    # (h) the store cannot be LOOKED AT (a failed scan is not an empty one) — the dir is kept.
    monkeypatch.setattr(scratch_tenant, "read_store", real_read_store)

    #     The scan itself FAILS (an EMFILE on a loaded box, a transient FS fault) — not a stub that
    #     returns the sentinel, which would pass even if the code folded that failure into "empty".
    real_glob = pathlib.Path.glob

    def exploding_glob(self, pattern):
        if "tortoise-scratch-" in str(self):
            raise OSError(24, "Too many open files")
        return real_glob(self, pattern)

    monkeypatch.setattr(pathlib.Path, "glob", exploding_glob)
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert (homes["home"] / ".tortoise" / "credentials.json").exists()

    # (i) a same-team mint is refused, and a cleanup that FAILS is reported as leaving a PRODUCTION
    #     credential behind — never with the "move that file, do not re-mint" advice.
    monkeypatch.undo()
    # Undo drops EVERY fixture patch, so this must re-pin all of them — `_pin_scratch_env` is the one
    # list, because the copy that forgot `SCRATCH_TENANT_STORE` let `down` resolve and DELETE the
    # box's real shared store (measured).
    _pin_scratch_env(monkeypatch, clean_env)

    def same_team_signup(cmd, cwd, env, check):
        home = pathlib.Path(env["HOME"])
        (home / ".tortoise").mkdir(parents=True, exist_ok=True)
        (home / ".tortoise" / "credentials.json").write_text(json.dumps(
            {"api_key": "tt_same", "signup_token": "tok", "org_id": "same"}))
        homes["home"] = home
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scratch_tenant.subprocess, "run", same_team_signup)
    monkeypatch.setattr(scratch_tenant, "ambient_identity", lambda: {"org_id": "same"})
    monkeypatch.setattr(scratch_tenant.shutil, "rmtree", lambda *_a, **_k: None)
    capsys.readouterr()  # the earlier arms' warnings are not this arm's evidence
    assert scratch_tenant.main(["init", "--force"]) == 1
    err = capsys.readouterr().err
    assert "PRODUCTION credential" in err and "do not re-mint" not in err

    # (j) a SECOND interrupt lands INSIDE the handler's scan — `_stranded_material` does real
    #     `glob`/`stat` I/O, so the keep DECISION has to have been taken before it. Taken after, a
    #     second Ctrl-C reaches the `finally` with `keep = False` and deletes the only copy of the
    #     mint. The disclosed residual is a SIGKILL (or a second SIGINT) during the same-team
    #     CLEANUP; this is a different arm — a throwaway mint whose loss IS preventable.
    monkeypatch.undo()
    # Undo drops EVERY fixture patch, so this must re-pin all of them — `_pin_scratch_env` is the one
    # list, because the copy that forgot `SCRATCH_TENANT_STORE` let `down` resolve and DELETE the
    # box's real shared store (measured).
    _pin_scratch_env(monkeypatch, clean_env)

    def interrupted_after_save(cmd, cwd, env, check):
        fake_signup(cmd, cwd, env, check)
        raise KeyboardInterrupt

    def exploding_scan(_tmp):
        raise KeyboardInterrupt("a second signal, inside the post-interrupt scan")

    monkeypatch.setattr(scratch_tenant.subprocess, "run", interrupted_after_save)
    monkeypatch.setattr(scratch_tenant, "_stranded_material", exploding_scan)
    with pytest.raises(KeyboardInterrupt):
        scratch_tenant.main(["init", "--force"])
    assert (homes["home"] / ".tortoise" / "credentials.json").exists(), (
        "a signal inside the post-interrupt scan deleted the only copy of the mint")


def test_init_agrees_with_run_about_what_is_disposable(clean_env, monkeypatch, capsys):
    """One decision, three readers: a ✔ from `init` must mean `run` would accept the store.

    `init` is what `AGENTS.md` tells a lane to run first, so a ✔ on the tenant's OWN credential is
    worse than no check: the lane is told the target is ready and then uses the CLI (which resolves
    `cwd/.tortoise` with no environment), writing to production. Both arms assert the SAME verdict
    `_ambient_conflict` gives, so the diagnostic cannot drift from the guard again.
    """
    path = clean_env / ".tortoise"

    # (a) a PRODUCTION store at the scratch path — refused, and NOT advertised as reusable.
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_production_key")
    _store(path, org_id="org-production", api_key="tt_production_key")
    assert scratch_tenant.main(["init"]) == 1
    captured = capsys.readouterr()
    assert "reuse it" not in captured.out, captured.out
    assert "NOT a disposable target" in captured.err, captured.err
    assert "init --force" in captured.err, captured.err

    # (b) an isolated store — the reuse path still works, and costs no mint.
    _store(path, org_id="org-throwaway", api_key="tt_a_different_key")
    assert scratch_tenant.main(["init"]) == 0
    assert "reuse it" in capsys.readouterr().out


def test_status_never_prints_key_material(clean_env, monkeypatch, capsys):
    """The credential's CHARACTERS never reach a stream — not even a PREFIX.

    This is the behaviour `_presence` exists for, and it already went red once on this branch: a
    7-character prefix tripped CodeQL's clear-text-logging rule. The assertion is therefore made at
    the grain the claim is made — a whole-key check alone stays GREEN on a `present (tt_ambi…)`
    leak, because a prefix is not the whole key (measured: that defect passes a whole-key assertion).
    """
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_ambient_secret_value")
    _store(clean_env / ".tortoise", org_id="org-throwaway", api_key="tt_scratch_secret_value")

    assert scratch_tenant.main(["status"]) == 0
    captured = capsys.readouterr()
    both = captured.out + captured.err
    for secret in ("tt_ambient_secret_value", "tt_scratch_secret_value"):
        assert secret not in both, both
        # ⛔ Material ANYWHERE, at the grain the leak occurs, not only in the verdict word. A
        # value-only assertion passes a render that appends the key to the segment after it —
        # `key    present  via tt_ambi… (TORTOISE_API_KEY)` still reads `present` (measured).
        assert secret[:7] not in both, f"a 7-character prefix of the key leaked: {both}"
        assert secret[-4:] not in both, f"a suffix of the key leaked: {both}"
    # ⛔ AND the verdict word itself, because the slices above are exact-grain: an unrelated
    # unparenthesised partial render (`present tt_a…`) or a length hint passes them. The two arms
    # cover different leaks and neither subsumes the other — measured both ways.
    # ⛔ The verdict must ANSWER the question. Asserted at the grain the claim is made at — the
    # word is present — and not as a line layout: the exact-grain slice checks above already cover
    # material, and parsing `key … via …` would red a legitimate rewrite (`via`→`from`, a moved
    # verdict, one more diagnostic line) with no leak present. That is the shape-pin class the
    # owner's test ruling retires rather than repairs.
    assert "present" in captured.out, captured.out


def test_the_planted_store_is_private_and_never_modified_in_place(clean_env):
    """The store that lands is `0600`, and the plant REPLACES it — it never edits it in place.

    ⛔ WHAT THIS DOES *NOT* PIN, deliberately. An earlier version patched `os.replace` by name to
    fail and asserted the previous store survived. That was a SHAPE PIN: a behaviourally identical
    `mkstemp` + `os.rename` plant false-red it, and the `write_text` + `chmod` variant it aimed at
    red at the `pytest.raises` line rather than at the truncation assertion the docstring claimed.
    The `#1708` umask WINDOW is likewise unobservable from post-state — only by naming the call that
    closes it — so it is left unpinned rather than pinned to one implementation.

    The DATA-LOSS half IS observable, and is pinned here without naming any call: a plant that
    cannot create a file in the destination directory must FAIL and leave the existing store
    byte-identical. An implementation that truncates the store in place instead needs no new file,
    so it proceeds and the old credential is destroyed — which is the defect, and it reds here.
    Any atomic plant (`os.replace` or `os.rename`, `mkstemp` in the target directory) passes.
    """
    import os as _os

    target = clean_env / ".tortoise"
    before = {p.name for p in clean_env.iterdir()}
    assert scratch_tenant._plant(
        {"api_key": "tt_first", "org_id": "org-throwaway", "org_name": "agent-throwaway",
         "signup_token": "st_recovery_only_copy"},
        ambient={}, target=target) == 0

    assert target.is_file()
    assert (target.stat().st_mode & 0o777) == 0o600, oct(target.stat().st_mode)
    # ⛔ THE RECOVERY TOKEN MUST LAND. This is the invariant that makes deleting the isolated HOME
    # safe on the success path: that directory holds the ONLY other copy of the minted tenant's
    # `signup_token`, and it is destroyed once the plant succeeds. A plant that wrote the key alone
    # would strand every minted tenant past the recovery window with the whole suite green, because
    # every assertion above is about the file rather than about what it contains.
    assert json.loads(target.read_text())["signup_token"] == "st_recovery_only_copy", (
        "the planted store dropped the recovery token, so deleting the isolated HOME strands the "
        "tenant")
    # ⛔ The DIRECTORY, name-agnostically. A glob on `.tortoise.*` matches only THIS implementation's
    # `mkstemp(prefix=".tortoise.")` family, so a plaintext copy left under any other name — a
    # credential leak at a committable path, which is the class this PR exists for — passed it
    # (measured: a `tt-leak.tmp` copy beside the store left all ten arms green).
    assert {p.name for p in clean_env.iterdir()} - before == {".tortoise"}, (
        "the plant left something else beside the store — a second copy of the key at a "
        "committable path")

    if _os.geteuid() == 0:
        pytest.skip("root ignores the directory mode, so the failure cannot be injected")

    # No NEW file can be created here; the existing store stays writable, so a truncating plant
    # would happily proceed and destroy it.
    before_bytes = target.read_bytes()
    clean_env.chmod(0o500)
    try:
        # A failure is the EXPECTED outcome here (the directory cannot accept a replacement);
        # what is under test is the post-state, not whether it raised.
        with contextlib.suppress(scratch_tenant.PlantFailed):
            scratch_tenant._plant(
                {"api_key": "tt_second", "org_id": "org-other", "org_name": "agent-other"},
                ambient={}, target=target)
        after = target.read_bytes()
    finally:
        clean_env.chmod(0o700)

    assert after == before_bytes, (
        "a plant that could not create its replacement DESTROYED the working store — it modified "
        "the existing credential in place instead of replacing it")
    assert {p.name for p in clean_env.iterdir()} - before == {".tortoise"}, (
        "the failed plant left a copy of its payload beside the store")


def test_an_unreadable_store_is_never_reported_as_absent(clean_env, capsys):
    """`status` and `run` must not call a store they cannot parse "absent".

    `read_store` folds "missing" and "corrupt" into `None`, and the difference is the one that
    matters: reporting a PRESENT store as absent tells the operator the local store is empty while
    key material sits on disk, and the advice it prints (`run init`) is a command that then refuses.
    """
    target = clean_env / ".tortoise"
    target.write_text('{"api_key": "tt_trunc')  # the truncate-in-place shape, mid-write

    assert scratch_tenant.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "absent — run `init`" not in out, out  # the advice a corrupt store must not get
    assert "PRESENT but unreadable" in out, out

    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN'"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "could not be read as a credential store" in captured.err, captured.err


def test_the_cwd_gap_is_named_from_a_subdirectory(clean_env, capsys):
    """A store at the checkout root is invisible to a client whose cwd is a subdirectory.

    The product resolves `Path.cwd()/.tortoise`, so a bare CLI/SDK call from a subdirectory falls
    through to the global (production) store — the `#15446` path. The tool must say so.
    """
    sub = clean_env / "sub"
    sub.mkdir()

    # At the root: no note.
    assert scratch_tenant.main(["status"]) == 0
    assert "resolves against the CURRENT DIRECTORY" not in capsys.readouterr().err

    # From a subdirectory: named, on the ABSENT branch too — "run `init`" printed from here is
    # advice to mint a store this cwd cannot resolve.
    sub.chmod(0o700)
    os.chdir(sub)
    try:
        assert scratch_tenant.main(["status"]) == 0
        err = capsys.readouterr().err
        assert "resolves against the CURRENT DIRECTORY" in err, err
    finally:
        os.chdir(clean_env)



def test_down_removes_the_credential_or_refuses_without_a_traceback(clean_env, monkeypatch, capsys):
    """The one DESTRUCTIVE verb: it removes the store, and a removal it cannot do is a refusal.

    `main` catches only `Refused`, whose contract is "a refusal the operator can act on — never a
    traceback". An unwrapped `unlink` on a read-only checkout or an immutable file produced a raw
    `PermissionError` stack frame while the credential stayed on disk — the opposite of both halves.
    """
    target = clean_env / ".tortoise"
    _store(target, org_id="org-throwaway")

    assert scratch_tenant.main(["down"]) == 0
    assert not target.exists()
    assert scratch_tenant.main(["down"]) == 0  # already gone: a no-op, not an error

    # (b) a removal that cannot happen is a Refused, never a traceback.
    _store(target, org_id="org-throwaway")

    def refuse(_self, *_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pathlib.Path, "unlink", refuse)
    assert scratch_tenant.main(["down"]) == 1
    captured = capsys.readouterr()
    assert "could not remove" in captured.err, captured.err
    assert "Traceback" not in captured.err, captured.err

    # (c) a store that EXISTS but cannot be parsed is not "no credential": the operator must not be
    #     told the local store is empty while key material sits on disk. `down` cannot tell whose a
    #     store it cannot read is, so it REFUSES even under `--force` and the file is left alone —
    #     the operator removes it deliberately. (The `--force` override exists for a store that is
    #     readable and merely unmarked: there the marker answers whose it is.)
    monkeypatch.undo()
    # Undo drops EVERY fixture patch, so this must re-pin all of them — `_pin_scratch_env` is the one
    # list, because the copy that forgot `SCRATCH_TENANT_STORE` let `down` resolve and DELETE the
    # box's real shared store (measured).
    _pin_scratch_env(monkeypatch, clean_env)
    target.write_text('{"api_key": "tt_trunc')  # the truncate-in-place shape, mid-write
    assert scratch_tenant.main(["down"]) == 1
    captured = capsys.readouterr()
    assert "no credential" not in captured.out, captured.out
    assert "could not be read" in captured.err, captured.err
    assert target.exists(), "an unparseable store must not be reported as already gone"

    assert scratch_tenant.main(["down", "--force"]) == 1
    assert target.exists(), "`--force` must not delete a store whose owner cannot be established"


def test_a_tool_only_diff_selects_this_pin():
    """`tools/` is dropped by `_keep_changed`, so a tool-only diff must select this suite.

    `config/ci-surfaces.yml` registers the SUITE; it does not make the suite run on a diff to the
    FILE. Measured before the `CORE_ALSO` entry: `select(["tools/scratch_tenant.py"], "pull_request",
    manifest)` -> `surfaces: []`, and this file was NOT selected — so a PR touching the tool alone
    would merge with every arm here unrun (a false PASS on the diff that changes the guarded
    behaviour). This pins the entry that closes it, in the file it protects.
    """
    from tools import ci_selection

    selection = ci_selection.select(
        ["tools/scratch_tenant.py"], "pull_request", ci_selection.load_manifest())
    assert "core" in (selection.get("surfaces") or []), selection.get("surfaces")
    files = selection.get("test_files")
    if files == "ALL":
        return
    assert "test_scratch_tenant.py" in files, (
        "a diff to tools/scratch_tenant.py no longer selects its own pin — the `CORE_ALSO` entry "
        "was dropped or the prefix behaviour changed")




def test_down_removes_only_a_store_this_tool_planted(clean_env, capsys):
    """`./.tortoise` is ALSO where `tortoise init --api-key` writes the operator's own key, and that
    store carries no `signup_token` — deleting it is unrecoverable, so `down` must not be the verb
    that does it without a deliberate override."""
    target = clean_env / ".tortoise"

    # A store this tool did not plant survives the plain verb, and says why.
    _store(target, org_id="org-operator", api_key="tt_operator_key", minted=False)
    assert scratch_tenant.main(["down"]) == 1
    assert target.exists(), "a store this tool did not plant must survive `down`"
    assert "NOT planted by this tool" in capsys.readouterr().err

    # --force is the deliberate override.
    assert scratch_tenant.main(["down", "--force"]) == 0
    assert not target.exists()

    # A store it DID plant is removed by the plain verb.
    _store(target, org_id="org-throwaway")
    assert scratch_tenant.main(["down"]) == 0
    assert not target.exists()
    assert "throwaway tenant" in capsys.readouterr().out

    # An UNREADABLE store is not reported as absent — the verb's contract is removal, so a store it
    # cannot read must not be silently left behind under "nothing to remove".
    target.write_text("not json")
    assert scratch_tenant.main(["down", "--force"]) == 1
    assert target.exists(), "an unreadable store was reported as absent and left in place"
    assert "could not be read" in capsys.readouterr().err


def test_init_never_overwrites_a_store_it_did_not_plant(clean_env, monkeypatch, capsys):
    """`init --force` is named as the remedy elsewhere, so it is the command a lane will run at a
    `./.tortoise` holding the OPERATOR's own key (what `tortoise init --api-key` writes, with no
    recovery token). Overwriting it would be unrecoverable, so it must refuse — before the mint."""
    target = clean_env / ".tortoise"

    def must_not_mint(_argv):
        raise AssertionError("`init --force` minted over a store this tool did not plant")

    monkeypatch.setattr(scratch_tenant, "_mint", must_not_mint)

    # (a) a readable store with no `minted_by` marker: refused, unchanged, and no mint attempted.
    _store(target, org_id="org-operator", api_key="tt_operator_key", minted=False)
    before = target.read_text()
    assert scratch_tenant.main(["init", "--force"]) == 1
    assert target.read_text() == before
    assert "NOT planted by this tool" in capsys.readouterr().err

    # (b) a store that cannot be READ is not "no store" — overwriting it would be destroying data
    #     the tool cannot even identify.
    target.write_text("not json")
    assert scratch_tenant.main(["init"]) == 1
    assert target.exists()
    assert "could not be read" in capsys.readouterr().err


def test_a_present_store_is_never_reported_absent_by_any_verb(clean_env, capsys):
    """A `./.tortoise` that PARSES but carries no `api_key` is the `#1756` recoverable state.

    It may hold the only copy of a recovery token, so calling it "no credential" is the worst answer
    of the three. `down --force` is the override; a bare `down` refuses, and `status`/`run`/`init`
    all name it as PRESENT.
    """
    target = clean_env / ".tortoise"
    target.write_text(json.dumps({"api_url": "https://api.premiselabs.co",
                                  "signup_token": "st_only_copy"}))

    assert scratch_tenant.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "absent — run `init`" not in out, out
    assert "carries no `api_key`" in out, out

    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN')"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert "carries no `api_key`" in captured.err, captured.err

    assert scratch_tenant.main(["init", "--force"]) == 1
    assert "recovery token" in capsys.readouterr().err
    assert target.exists()

    # A bare `down` refuses; `--force` is the deliberate override and says what it removed.
    assert scratch_tenant.main(["down"]) == 1
    assert "carries no `api_key`" in capsys.readouterr().err
    assert target.exists()

    assert scratch_tenant.main(["down", "--force"]) == 0
    assert not target.exists()
    assert "carried no `api_key`" in capsys.readouterr().out


def test_a_mint_without_an_org_id_is_not_planted(clean_env, monkeypatch, capsys):
    """A ✔ must mean `run` accepts the store — and `run` refuses a store with no `org_id`.

    The producer's contract admits such a mint (it requires only a `key`), so planting it would
    print ✔ for a target the guard then rejects, after spending one of the 2 mints/IP/24h. The
    isolated HOME must survive so the tenant and its `signup_token` stay recoverable.
    """
    homes: dict = {}

    def orgless_signup(cmd, cwd, env, check):
        homes["home"] = pathlib.Path(env["HOME"])
        store = homes["home"] / ".tortoise" / "credentials.json"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"api_key": "tt_new", "signup_token": "st_only_copy"}))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scratch_tenant.subprocess, "run", orgless_signup)
    assert scratch_tenant.main(["init", "--force"]) == 1

    captured = capsys.readouterr()
    assert "planted" not in captured.out, captured.out
    assert "no org_id" in captured.err, captured.err
    assert not (clean_env / ".tortoise").exists(), "an unusable store must not be planted"
    assert (homes["home"] / ".tortoise" / "credentials.json").exists(), (
        "the tenant's only copy must be kept so it stays recoverable")


def test_a_pathologically_nested_store_is_unreadable_not_a_traceback(clean_env):
    """A deeply nested store raises `RecursionError` — a RuntimeError, NOT a ValueError.

    `read_store`'s contract is "never raises: an unreadable store is absent, not a crash", and a
    handler that caught only `ValueError` would make that false: `waiting` on a store whose file was
    truncated mid-write into a nested array is realistic, and every verb would traceback out of
    `main()` (which catches only `Refused`) instead of refusing with a message. Both product readers
    guard this exact exception for the same reason (`tortoise/mcp_client.py`,
    `tortoise/__main__.py::_read_config_state`), so the tool must too.
    """
    (clean_env / ".tortoise").write_text("[" * 200_000 + "]" * 200_000)

    # Returning rather than RAISING is the assertion: `main()` catches only `Refused`, so a
    # `RecursionError` escaping `json.loads` would propagate out of this loop as a test ERROR.
    #
    # `status` is a REPORTING verb: it answers about the store it cannot read and exits 0. The three
    # DECIDING verbs must refuse, because each of them would act on a store it cannot see.
    assert scratch_tenant.main(["status"]) == 0, "status raised instead of reporting the store"
    for argv in (["init"], ["down"], ["run", "--", sys.executable, "-c", "pass"]):
        assert scratch_tenant.main(argv) == 1, f"{argv} did not refuse the nested store"


def test_an_explicit_store_serves_every_checkout_on_the_box(clean_env, monkeypatch, tmp_path):
    """`SCRATCH_TENANT_STORE` lets ONE mint serve a whole box.

    The default store is per-CHECKOUT (`_repo_root` is `git rev-parse --show-toplevel`, which in a
    linked worktree is that worktree) and the signup budget is 2 per IP per 24 h, so a fleet box with
    more than two fresh worktrees in a day exhausts the budget and the sanctioned destination becomes
    unavailable — the state that sends a lane back to the ambient credential, i.e. `#15446`.

    Asserted from an UNRELATED cwd, which is the property that matters: a lane runs `run` from its
    own checkout while the shared store lives somewhere else entirely.
    """
    shared = tmp_path / "shared-scratch-store"
    _store(shared, org_id="org-throwaway", api_key="tt_shared_secret")
    monkeypatch.setenv(scratch_tenant.STORE_ENV, str(shared))

    elsewhere = tmp_path / "some" / "other" / "checkout"
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(elsewhere)

    child = (
        "import os,sys;"
        "ok = (os.environ.get('TORTOISE_API_KEY') == 'tt_shared_secret'"
        " and os.environ.get('TORTOISE_MCP_API_KEY') == 'tt_shared_secret'"
        " and os.environ.get('TORTOISE_API_URL') == 'https://scratch.example.test');"
        "sys.exit(0 if ok else 3)"
    )
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", child]) == 0, (
        "the explicit store was not the credential in force for the child")

    # ⛔ ALL FOUR VERBS must agree on the target — pinning only `run` lets any other call site be
    # reverted to `_repo_root() / SCRATCH_STORE` with the suite green, which is exactly the split the
    # single `_store_target()` removed. `status` reports it, and a bare `down` REMOVES it: if `down`
    # had its own idea of the target, the shared store would survive and some other file would go.
    scratch_tenant.main(["status"])
    assert scratch_tenant.main(["down"]) == 0, "down did not resolve the shared store"
    assert not shared.exists(), (
        "down resolved a DIFFERENT path than status/run — the four verbs disagree on the target")


def test_a_box_shared_store_is_named_and_reused_instead_of_minted_again(
        clean_env, monkeypatch, capsys):
    """`SCRATCH_TENANT_STORE` is a PER-SHELL setting and every bash tool call is a fresh shell.

    Measured 2026-12-15 on the `cmux` box (#15492): `~/keys.env` exports no such name and no profile
    sets one, so a lane that minted ONCE into `$HOME/.tortoise-scratch` and then runs `status`/`run`
    in its next tool call resolves the project-local `./.tortoise`, is told "absent — run `init`",
    and spends a SECOND of the 2-teams-per-IP-per-24h signups (or hits 429) — the state that sends
    it back to the ambient production credential (`#15446`). The tool must name the planted box
    store and the exact command that uses it, and `init` must not spend a mint without `--force`.
    """
    shared = clean_env / "home" / scratch_tenant.BOX_STORE
    _store(shared, org_id="org-throwaway", api_key="tt_box_shared")

    # status: names the planted box store instead of only "absent — run `init`".
    assert scratch_tenant.main(["status"]) == 0
    err = capsys.readouterr().err
    assert str(shared) in err, err
    assert f"{scratch_tenant.STORE_ENV}={shared}" in err, err

    # run: the default target IS absent, so it still refuses — naming the store to reuse.
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "print('MUST NOT RUN'"]) == 1
    captured = capsys.readouterr()
    assert "MUST NOT RUN" not in captured.out, captured
    assert str(shared) in captured.err, captured.err

    # init: refuses BEFORE minting when the box store exists and --force was not given.
    monkeypatch.setattr(scratch_tenant, "_mint",
                        lambda *a, **k: pytest.fail("init spent a mint while a box store existed"))
    assert scratch_tenant.main(["init"]) == 1
    err = capsys.readouterr().err
    assert str(shared) in err, err
    assert not (clean_env / ".tortoise").exists()

    # the command the notice names is one `run` accepts (fresh shell, override on the command).
    monkeypatch.setenv(scratch_tenant.STORE_ENV, str(shared))
    child = ("import os,sys;sys.exit(0 if os.environ.get('TORTOISE_API_KEY') == 'tt_box_shared' "
             "else 3)")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", child]) == 0


def test_a_store_path_with_a_space_is_quoted_in_every_printed_command(
        clean_env, monkeypatch, capsys):
    """A printed next command that claims to work as printed must survive a path with a space.

    `_plant`'s success line and `_box_shared_store_notice` both interpolate a store path into a
    shell line. Unquoted, `SCRATCH_TENANT_STORE=/tmp/.../box store uv run …` splits into two shell
    words — the assignment gets the wrong value and the shell tries to run the rest — so both spots
    use `shlex.quote`, and the printed line parses back to ONE `NAME=PATH` token naming the path.
    """
    home = clean_env / "home with space"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    shared = home / scratch_tenant.BOX_STORE
    _store(shared, org_id="org-throwaway", api_key="tt_box_shared")

    # the box-shared notice's named command
    assert scratch_tenant.main(["status"]) == 0
    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if "scratch_tenant.py run" in ln)
    assert shlex.split(line)[0] == f"{scratch_tenant.STORE_ENV}={shared}", line

    # …and `_plant`'s own success line, for an explicit store path with a space.
    target = clean_env / "explicit store"
    monkeypatch.setenv(scratch_tenant.STORE_ENV, str(target))
    assert scratch_tenant._plant(
        {"api_key": "tt_x", "api_url": "https://scratch.example.test", "org_id": "org-x"},
        ambient={}, target=target) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "scratch_tenant.py run" in ln)
    assert shlex.split(line)[0] == f"{scratch_tenant.STORE_ENV}={target}", line


def test_an_override_must_be_absolute_and_not_committable(clean_env, monkeypatch, tmp_path, capsys):
    """The override is a capability, so its two ways of quietly losing the guarantee are refused.

    A RELATIVE override stays cwd-relative: `status`/`run` from a subdirectory would resolve another
    file, silently turning one mint per box into one mint per cwd. And an override inside the work
    tree that git does not ignore puts a plaintext key and recovery token at a COMMITTABLE path —
    the default `./.tortoise` is covered by `.gitignore`, an override is not.
    """
    monkeypatch.setenv(scratch_tenant.STORE_ENV, "rel-store")
    assert scratch_tenant.main(["status"]) == 1, "a relative override was accepted"
    assert "ABSOLUTE" in capsys.readouterr().err

    # A real work tree that does NOT ignore the name the override points at.
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".gitignore").write_text(".tortoise\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=False, capture_output=True)
    store = repo / ".tortoise-scratch"
    monkeypatch.setenv(scratch_tenant.STORE_ENV, str(store))
    assert scratch_tenant.main(["status"]) == 1, "a committable store path was accepted"
    assert "COMMITTABLE" in capsys.readouterr().err

    # ⛔ THE TEMP SIBLING COUNTS TOO. `_plant` writes `<name>.<rand>.tmp` beside the store and only
    # then `os.replace`s it, so ignoring the store alone still leaves a plaintext key + recovery
    # token at a committable path whenever a plant dies in that window. Ignoring only the store is
    # therefore REFUSED — the default family passes only because `.gitignore` also carries the
    # `.<name>.*.tmp` rule.
    (repo / ".gitignore").write_text(".tortoise\n.tortoise-scratch\n")
    assert scratch_tenant.main(["status"]) == 1, (
        "an override whose TEMP SIBLING is committable was accepted")
    err = capsys.readouterr().err
    assert "sibling" in err
    # ⛔ THE MESSAGE NAMES THE RULE THE OPERATOR PASTES INTO `.gitignore`, so it must be the REAL
    # sibling pattern. It read `..tortoise-scratch.*.tmp` — a dot prefixed to a name that already
    # carries one — so the rule an operator copied from it did not match the temp file `_plant`
    # actually creates, the guard kept refusing, and the message was the only thing saying why.
    assert f"its `{store.name}.*.tmp`" in err, err
    assert f".{store.name}.*.tmp" not in err, err

    # …and the same path is fine once the whole family is ignored, so the guard is about
    # committability alone.
    (repo / ".gitignore").write_text(".tortoise\n.tortoise-scratch\n.tortoise-scratch.*.tmp\n")
    assert scratch_tenant.main(["status"]) == 0, "a fully-ignored override was refused"


def test_init_refuses_a_store_whose_directory_does_not_exist_before_minting(
        clean_env, monkeypatch, capsys):
    """`_plant` writes its temp file BESIDE the store, so a nested override is discoverable only
    AFTER a mint unless the directory is checked first.

    The mint is the scarce resource this tool exists to conserve (2 teams/IP/24h, and exhausting it
    is what sends a lane back to the ambient credential). A nested `SCRATCH_TENANT_STORE` —
    `$HOME/.config/tortoise/scratch` with no `.config/tortoise` yet — is exactly the shape the
    docs' own `export` advice invites. Measured before the fix: the tenant WAS minted, `_plant`
    then failed on `mkstemp(dir=<missing>)`, and the operator had to hand-move `credentials.json`
    out of the isolated HOME with one mint gone.
    """
    target = clean_env / "nested" / "deeper" / "store"
    monkeypatch.setenv(scratch_tenant.STORE_ENV, str(target))

    def must_not_mint(*_args, **_kwargs):
        raise AssertionError("`init` minted before checking its directory existed")

    monkeypatch.setattr(scratch_tenant, "_mint", must_not_mint)

    assert scratch_tenant.main(["init"]) == 1
    captured = capsys.readouterr()
    assert "does not exist" in captured.err, captured.err
    assert not target.exists()


def test_a_producer_that_returns_before_renaming_keeps_the_mint(clean_env, monkeypatch):
    """`signup` writes `credentials.json.tmp-<uuid>` and only THEN `os.replace`s it into place.

    A producer that RETURNS 0 having written only the temp name has still minted: that file is the
    tenant's only copy of its key and recovery token, and one of the 2 per-IP mints is spent. Reading
    it as "nothing was written" deletes it. Distinct from the interrupt arm, which raises rather than
    returning — the clean return is the shape a producer whose stdout died takes.
    """
    homes: dict = {}

    def returned_before_rename(cmd, cwd, env, check):
        homes["home"] = pathlib.Path(env["HOME"])
        store = homes["home"] / ".tortoise"
        store.mkdir(parents=True, exist_ok=True)
        (store / "credentials.json.tmp-clean-return").write_text(
            json.dumps({"api_key": "tt_tmp_only", "signup_token": "st_only_copy"}))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scratch_tenant.subprocess, "run", returned_before_rename)
    assert scratch_tenant.main(["init", "--force"]) == 1

    assert list((homes["home"] / ".tortoise").glob("credentials.json*")), (
        "the isolated HOME was deleted, taking the only copy of the minted credential and its "
        "recovery token with it")
    assert not (clean_env / ".tortoise").exists(), "a rename that never happened must not be planted"


def test_a_planted_mint_is_one_run_accepts(clean_env, monkeypatch):
    """The composition the docstrings claim: a ✔ from `init` means `run` works against that store.

    Every other arm either calls `_plant` with an injected dict or hand-writes the store through
    `_store` — so a divergence between what `_plant` writes the marker/`org_id`/`api_url` AS and what
    `_ambient_conflict`/`cmd_run` REQUIRE would leave the suite green while `init` blessed a store
    `run` then refused. Driven end to end here: a fake producer, a REAL `_plant`, then `run`.
    """
    real_run = subprocess.run

    def fake_signup(cmd, cwd=None, env=None, check=False, **kwargs):
        if "signup" not in cmd:
            # `run` executes the child through the same `subprocess.run`; let it through.
            return real_run(cmd, cwd=cwd, env=env, check=check, **kwargs)
        store = pathlib.Path(env["HOME"]) / ".tortoise" / "credentials.json"
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({
            "api_key": "tt_minted_key", "api_url": "https://scratch.example.test",
            "org_id": "org-minted", "org_name": "agent-minted", "signup_token": "st_minted"}))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scratch_tenant.subprocess, "run", fake_signup)
    assert scratch_tenant.main(["init", "--force"]) == 0, "init did not report a usable store"

    child = (
        "import os,sys;"
        "sys.exit(0 if os.environ.get('TORTOISE_API_KEY') == 'tt_minted_key'"
        " and os.environ.get('TORTOISE_API_URL') == 'https://scratch.example.test' else 3)"
    )
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", child]) == 0, (
        "`init` reported a usable store that `run` then refused — the two disagree")


def test_a_blank_key_is_not_a_credential_by_the_products_rule(clean_env, monkeypatch):
    """A whitespace-only `api_key` is ABSENT to the product, so every verb must treat it that way.

    `mcp_client` treats a blank/whitespace value as absent — "never as an empty credential" — and
    `tortoise signup`'s resolver strips the env key for the same reason. With a truthiness test here,
    `run` exported `TORTOISE_API_KEY="  "`, the child's resolver read it as unset and fell through
    `./.tortoise` to the global store — the PRODUCTION key — while the banner announced the
    disposable tenant. That is the one property this tool exists for, defeated silently, so the child
    must never launch and `init` must not bless the store.
    """
    _store(clean_env / ".tortoise", org_id="org-throwaway", api_key="   ")
    sentinel = clean_env / "child-ran"

    assert scratch_tenant.main(
        ["run", "--", sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"]) == 1, (
        "`run` accepted a store whose key is blank — the child would resolve the ambient key")
    assert not sentinel.exists(), "the child LAUNCHED against a store whose key is blank"
    assert scratch_tenant.main(["init"]) == 1, "`init` blessed a store whose key is blank"


def test_the_committability_guard_fails_closed_when_git_cannot_answer(clean_env, monkeypatch, tmp_path):
    """A `git` fault must REFUSE, not read as "outside every repo".

    `rev-parse` exits non-zero both for "not in a repository" (safe: allow) and for a real git fault
    (unknown: refuse). Reading the exit code alone is a fail-OPEN — a corrupt index or a
    dubious-ownership refusal licensed a committable store and `init` planted there and exited 0.
    The filesystem decides which case it is, so a fault inside a work tree is refused.
    """
    repo = tmp_path / "repo-with-git"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv(scratch_tenant.STORE_ENV, str(repo / "store"))
    monkeypatch.setattr(scratch_tenant, "_git", lambda *_a, **_k: None)

    assert scratch_tenant.main(["status"]) == 1, (
        "a git fault inside a work tree was read as 'not a repository' (fail-OPEN)")


def test_git_reads_do_not_inherit_an_ambient_git_dir(clean_env, monkeypatch):
    """An inherited `GIT_DIR` must not change what the guard asks about.

    `_repo_root` scrubs the same names: a `GIT_DIR` / `GIT_WORK_TREE` in the environment makes git
    answer about a DIFFERENT checkout, which produced a false BLOCK on a safe store path — and a
    false block on the sanctioned destination is what sends a lane back to the ambient credential.
    """
    monkeypatch.setenv("GIT_DIR", "/nonexistent/other-gitdir")
    monkeypatch.setenv("GIT_WORK_TREE", "/nonexistent/other-tree")

    here = pathlib.Path(__file__).resolve().parent
    answered = scratch_tenant._git(["rev-parse", "--is-inside-work-tree"], here)
    assert answered is not None and answered.returncode == 0, (
        "the git read inherited GIT_DIR and answered about a different checkout")


def test_a_nul_in_the_store_is_a_refusal_not_a_traceback(clean_env, capsys):
    """A NUL makes `subprocess.run` raise `ValueError`, which `main()` does not catch.

    `main()` catches only `Refused`, so an unguarded exec turns this into a raw traceback — the
    class already closed for `read_store` (`RecursionError`) and `_unlink_store` (`OSError`).
    """
    _store(clean_env / ".tortoise", org_id="org-throwaway", api_key="tt_a\x00b")
    assert scratch_tenant.main(["run", "--", sys.executable, "-c", "pass"]) == 1, (
        "a NUL-bearing key raised out of main() instead of refusing")
    # ⛔ Name the VALUE, not merely "it refused": both the pre-check and the widened handler produce
    # a refusal, so asserting only the exit code pins neither half. The pre-check is what tells the
    # operator WHICH value is bad.
    captured = capsys.readouterr()
    assert "NUL" in captured.err and "TORTOISE_API_KEY" in captured.err, captured.err


def test_a_padded_copy_of_the_ambient_key_is_refused(clean_env, monkeypatch):
    """A hand-copied ambient key with surrounding whitespace is the SAME credential.

    `mcp_client.resolve_connection` returns `value.strip()`, so `"tt_live "` and `"tt_live"` are one
    key to the client this tool aims. Comparing raw spellings let a store holding the production key
    plus a trailing space read as a DIFFERENT tenant — so `run` announced the disposable tenant while
    the child resolved the PRODUCTION key. `~/keys.env` is exactly how a padded value arrives
    (`$(cat key)`, a pasted line), which is the shape the key comparison exists for.
    """
    _store(clean_env / ".tortoise", org_id="org-whoever", api_key="tt_production_key ")
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_production_key")  # no org_id: the keys.env shape
    sentinel = clean_env / "child-ran"

    assert scratch_tenant.main(
        ["run", "--", sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"]) == 1, (
        "a store carrying the ambient production key plus whitespace was accepted as disposable")
    assert not sentinel.exists(), "the child LAUNCHED and would resolve the production key"
    assert scratch_tenant.main(["status"]) == 0  # a reporting verb still answers


def test_a_non_string_key_is_corrupt_not_usable(clean_env, monkeypatch):
    """The product's rule has a second half: a non-`str` `api_key` is CORRUPT, not a credential.

    `tortoise/__main__.py::_resolve_config_path` raises `_ConfigError` for it and `mcp_client` skips
    the candidate as "no config here", so calling such a store usable is the same
    two-stories-about-one-file class — a ✔ for a store the CLI refuses with `Invalid config`.
    """
    (clean_env / ".tortoise").write_text(json.dumps({
        "minted_by": "tools/scratch_tenant.py", "api_key": 12345, "org_id": "org-x",
        "org_name": "agent-x"}))
    sentinel = clean_env / "child-ran"

    assert scratch_tenant.main(
        ["run", "--", sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"]) == 1, (
        "a non-string api_key was treated as a usable credential")
    assert not sentinel.exists(), "the child LAUNCHED with a non-string key"
