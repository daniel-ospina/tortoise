"""Unit tests for tools/check_pages_bindings.py — the #3616 deploy gate.

Everything here is offline: `evaluate()` is a pure function over the Pages API's
`deployment_configs` shape. The point of these tests is that the GATE CAN FAIL —
a checker that always returns [] would have let #3616 ship again.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

import check_pages_bindings as cpb  # noqa: E402
import check_pages_upload_root as cpur  # noqa: E402

MANIFEST_PATH = REPO / "config" / "required-bindings.yml"
UPLOAD_CLASSIFICATION_PATH = REPO / "config" / "pages-upload-classification.txt"


def _manifest() -> dict:
    return cpb.load_manifest(MANIFEST_PATH)


def _project(name: str) -> dict:
    """One project's manifest entry (`{"project": ..., "bindings": [...]}`)."""
    return next(p for p in _manifest()["projects"] if p["project"] == name)


def _complete_configs(project: dict | str | None = None) -> dict:
    """Build a Pages `deployment_configs` where EVERY declared binding exists.

    Derived from the manifest rather than hand-written, so adding a binding to
    the manifest cannot silently leave these fixtures incomplete (which is
    exactly what happened when SUPABASE_SERVICE_ROLE_KEY and
    OPENROUTER_API_KEY were added: three tests went red for the right reason).

    Multiple projects share binding names (both need SESSIONS and SUPABASE_URL),
    so this is now per-project: `_complete_configs("tortoise-dashboard")` returns
    exactly what THAT project's manifest entry requires.
    """
    if project is None:
        project = _project("premise-labs")
    elif isinstance(project, str):
        project = _project(project)
    configs: dict = {}
    for envname in ("production", "preview"):
        buckets: dict = {}
        for spec in project["bindings"]:
            if envname not in spec.get("envs", ["production"]):
                continue
            buckets.setdefault(spec["type"], {})[spec["name"]] = {"id": "x"}
        configs[envname] = buckets
    return configs


#: Directories under `website/` that are build output, dependency trees or caches —
#: never a place a deployment's source reads a binding from.
_WEBSITE_SKIP_DIRS = frozenset({
    "node_modules", "dist", "build", ".wrangler", ".cache", "coverage",
    ".git", "__pycache__", ".turbo", ".next",
})

_WEBSITE_CORPUS: str | None = None


def _website_corpus() -> str:
    """Every text file under `website/` concatenated, for name-presence checks.

    Whole-tree on purpose: both Pages projects are deployed from `website/`
    (`premise-labs` from `website/functions/`, `tortoise-dashboard` from
    `website/apps/dashboard/`), and a per-project root map would itself be an
    unverified claim. ~300 files / ~6 MB measured, so this reads once per test
    process.
    """
    global _WEBSITE_CORPUS
    if _WEBSITE_CORPUS is None:
        chunks: list[str] = []
        for root, dirs, files in os.walk(REPO / "website"):
            dirs[:] = [d for d in dirs if d not in _WEBSITE_SKIP_DIRS]
            for fname in files:
                path = Path(root) / fname
                try:
                    if path.stat().st_size > 2_000_000:
                        continue
                    chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
                except OSError:  # pragma: no cover - unreadable file
                    continue
        _WEBSITE_CORPUS = "\n".join(chunks)
    return _WEBSITE_CORPUS


def _without(configs: dict, env: str, btype: str, name: str) -> dict:
    """A copy of `configs` with one binding removed."""
    import copy

    out = copy.deepcopy(configs)
    (out.get(env, {}).get(btype) or {}).pop(name, None)
    return out


def test_the_repo_manifest_parses_and_declares_sessions() -> None:
    """`SESSIONS` is the binding whose absence caused the #3616 outage — for
    BOTH projects, because the BFF moved onto `tortoise-dashboard` (#4054) and
    the D1 store has to follow it."""
    for project in _manifest()["projects"]:
        names = {b["name"] for b in project["bindings"]}
        assert "SESSIONS" in names, f"{project['project']} declares no SESSIONS"
        sessions = next(b for b in project["bindings"] if b["name"] == "SESSIONS")
        assert sessions["kind"] == "required", (
            f"{project['project']}: SESSIONS must be `required` — without it "
            "/auth/* answers 503"
        )
        assert sessions["type"] == "d1_databases"
        assert "production" in sessions["envs"]


def test_a_complete_configuration_passes() -> None:
    for project in _manifest()["projects"]:
        missing_required, _ = cpb.evaluate(project, _complete_configs(project))
        assert missing_required == [], project["project"]


def test_absent_sessions_is_reported_as_missing_required() -> None:
    """The exact production state at the #3616 outage: env vars present, no D1.

    This is the assertion that would have blocked the deploy — and it must hold
    for `tortoise-dashboard` too, whose 0 bindings at the #4054 move would have
    503'd every /auth/* request on a green deploy.
    """
    for project in _manifest()["projects"]:
        configs = _complete_configs(project)
        # Reproduce the real outage shape: everything else present, no D1 at all.
        for envname in ("production", "preview"):
            configs[envname].pop("d1_databases", None)

        missing_required, _ = cpb.evaluate(project, configs)
        pname = project["project"]
        assert f"{pname}:production:d1_databases:SESSIONS" in missing_required
        assert f"{pname}:preview:d1_databases:SESSIONS" in missing_required


def test_required_env_var_absence_is_reported() -> None:
    project = _project("premise-labs")
    configs = _without(
        _complete_configs(project), "production", "env_vars", "SUPABASE_URL"
    )
    missing_required, _ = cpb.evaluate(project, configs)
    assert "premise-labs:production:env_vars:SUPABASE_URL" in missing_required


def test_every_required_binding_is_individually_load_bearing() -> None:
    """Each required binding, in EACH project, must red the gate ON ITS OWN.

    A blanket "the required list is non-empty" check passes even if one entry is
    dead weight. This parameterizes over both projects so a newly added required
    binding (or a new project) is proven to be enforced rather than assumed to be.
    """
    cases = 0
    for project in _manifest()["projects"]:
        complete = _complete_configs(project)
        for spec in project["bindings"]:
            if spec.get("kind", "required") != "required":
                continue
            for env in spec.get("envs", ["production"]):
                cases += 1
                broken = _without(complete, env, spec["type"], spec["name"])
                missing, _ = cpb.evaluate(project, broken)
                label = f"{project['project']}:{env}:{spec['type']}:{spec['name']}"
                assert label in missing, (
                    f"removing {spec['name']} from {env} in {project['project']} "
                    "did not red the gate — it is declared `required` but is not "
                    "enforced"
                )
    assert cases, "no required bindings — the gate asserts nothing"


def test_recommended_absence_warns_but_does_not_block() -> None:
    """Recommended bindings have correct code defaults, so absence must warn.

    A gate that failed the deploy over these would be a gate people disable.
    """
    for project in _manifest()["projects"]:
        configs = _complete_configs(project)
        recommended = [
            spec
            for spec in project["bindings"]
            if spec.get("kind", "required") == "recommended"
        ]
        assert recommended, (
            f"{project['project']}: no recommended bindings — this test would be "
            "vacuous"
        )
        for spec in recommended:
            for env in spec.get("envs", ["production"]):
                configs = _without(configs, env, spec["type"], spec["name"])

        missing_required, missing_recommended = cpb.evaluate(project, configs)
        assert missing_required == [], "recommended absence must not block the deploy"
        pname = project["project"]
        for spec in recommended:
            for env in spec.get("envs", ["production"]):
                assert f"{pname}:{env}:{spec['type']}:{spec['name']}" in missing_recommended


def test_a_binding_of_the_wrong_TYPE_does_not_count() -> None:
    """A KV namespace named SESSIONS is not the D1 database the code expects.

    Presence-by-name alone would pass this — which is why the check is keyed on
    (project, env, type, name), not name alone.
    """
    project = _project("premise-labs")
    configs = _complete_configs(project)
    for envname in ("production", "preview"):
        configs[envname]["kv_namespaces"] = {"SESSIONS": {"id": "x"}}
        configs[envname].pop("d1_databases", None)
    missing_required, _ = cpb.evaluate(project, configs)
    assert "premise-labs:production:d1_databases:SESSIONS" in missing_required


# ---------------------------------------------------------------------------
# Vacuous-gate defences. Each case below was an actual hole found by review:
# the manifest validated "successfully" and the gate silently stopped asserting.
# ---------------------------------------------------------------------------


def _manifest_yaml(sessions_block: str) -> str:
    """A minimal manifest whose SESSIONS entry is spliced in verbatim."""
    return (
        "project: p\nbindings:\n"
        f"{sessions_block}"
        "  - name: OTHER\n    kind: required\n    type: env_vars\n"
        "    envs: [production]\n"
    )


@pytest.mark.parametrize("kind", ["Required", "REQUIRED", "rquired", "optional", "true", ""])
def test_an_invalid_kind_is_rejected_not_downgraded(tmp_path, kind: str) -> None:
    """A misspelled `kind` must be a HARD ERROR, not a silent downgrade.

    Before this check, `kind: Required` validated fine and `evaluate()` compared
    `== "required"`, so a one-character typo turned SESSIONS into a `::warning::`
    and the deploy went green — the exact #3616 failure mode this gate exists to
    prevent. A fail-open gate is worse than no gate, because it is trusted.
    """
    p = tmp_path / "m.yml"
    p.write_text(
        _manifest_yaml(
            "  - name: SESSIONS\n"
            f"    kind: {kind!r}\n"
            "    type: d1_databases\n"
            "    envs: [production]\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid kind"):
        cpb.load_manifest(p)


@pytest.mark.parametrize("envs", ["[]", "null", '\"production\"', "{a: b}"])
def test_empty_or_non_list_envs_is_rejected(tmp_path, envs: str) -> None:
    """`envs: []` used to make a binding INVISIBLE to the gate.

    `spec.get("envs", ["production"])` does not apply its default when the key
    is present-but-empty, so the inner loop never ran: the binding was neither
    required nor recommended, and `evaluate()` reported nothing for it. A
    binding that cannot be reported missing cannot be checked.
    """
    p = tmp_path / "m.yml"
    p.write_text(
        _manifest_yaml(
            "  - name: SESSIONS\n"
            "    kind: required\n"
            "    type: d1_databases\n"
            f"    envs: {envs}\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="envs"):
        cpb.load_manifest(p)


def test_envs_is_optional_and_defaults_to_production(tmp_path) -> None:
    """Non-vacuity guard for the check above: omitting `envs` is LEGAL.

    Without this, the `envs` validation could be over-tightened into rejecting
    the documented default and every test would still pass.
    """
    p = tmp_path / "m.yml"
    p.write_text(
        _manifest_yaml(
            "  - name: SESSIONS\n    kind: required\n    type: d1_databases\n"
        ),
        encoding="utf-8",
    )
    m = cpb.load_manifest(p)
    missing, _ = cpb.evaluate(m["projects"][0], {})
    assert "p:production:d1_databases:SESSIONS" in missing


def test_a_null_valued_binding_does_not_count_as_present() -> None:
    """`{"SESSIONS": None}` is not a usable binding.

    Key-membership alone counted it as present; truthiness is the correct test.
    """
    project = _project("premise-labs")
    configs = _complete_configs(project)
    for envname in ("production", "preview"):
        configs[envname]["d1_databases"] = {"SESSIONS": None}
    missing_required, _ = cpb.evaluate(project, configs)
    assert "premise-labs:production:d1_databases:SESSIONS" in missing_required


# ---------------------------------------------------------------------------
# The gate's own wiring (review P3-2). Nothing asserted that the workflow
# actually contains the preflight and the probe, or that the preflight precedes
# the deploy — the "requirement that cannot fail" pattern of #3616, one level
# up. These pin the wiring to the workflow file itself.
#
# IMPORTANT: every source-level assertion below runs against the run block with
# BASH COMMENTS STRIPPED. A comment is not code — cycle 3 proved that raw
# substring checks were satisfied by the prose explaining the very bug they were
# meant to catch (`assert "|| curl_rc=$?" in run` passed on a workflow where the
# guard existed only in a comment).
# ---------------------------------------------------------------------------

WF_PATH = REPO / ".github" / "workflows" / "deploy-pages.yml"

#: #3616 — the gate's preflight in the `deploy` job (scoped to premise-labs).
PREFLIGHT = "Preflight — required Pages bindings exist"
#: #4054 — the dashboard job's counterpart. The BFF moved onto
#: `tortoise-dashboard`, so the same gate is wired with a different project.
DASHBOARD_PREFLIGHT = "Preflight — required Pages bindings exist (tortoise-dashboard)"
DASHBOARD_DEPLOY = "Deploy to Cloudflare Pages (tortoise-dashboard project)"
#: #2691 — the onboarding skills-mirror parity check. It guards the DASHBOARD's
#: mirror, so it belongs to `deploy-dashboard`; in the `deploy` job it blocked
#: the unrelated marketing deploy instead.
ONBOARDING_PARITY = "Onboarding instructions are staged for the dashboard deploy"
PROBE = "Post-deploy — sign-in is actually reachable"
DEPLOY = "Deploy to Cloudflare Pages (premise-labs project)"

#: The commit the deploy step is driven for (#14965: it writes this into the
#: staged product document as the poll's commit-scoped signal).
#: ⛔ GENERATED PER RUN, NOT A LITERAL (round 8, measured): a fixed value is a
#: constant the graded step could condition on — `if [ "$GITHUB_SHA" =
#: "0123…56" ]; then` beside the retry tail would make the GRADER's loop
#: instantaneous while every pin still saw `sleep 30`, which is exactly the class
#: the harness's own "the graded body cannot see the harness" scan exists for.
#: Unknowable at authoring time, so no committed step can branch on it, while
#: nothing needs it to be stable: every assertion compares against this name.
DEPLOY_SHA = os.urandom(20).hex()
#: #3620 — the pre-upload gate that every tracked top-level entry under
#: `website/` is classified before anything is staged/uploaded.
UPLOAD_PREFLIGHT = "Preflight — every website/ top-level entry is classified (#3620)"
#: #3620 — the post-deploy assertion that the staged upload root excluded the
#: internal paths that `wrangler pages deploy .` used to serve. #4050 extended it
#: to read the ORIGIN (cache-bypassing) and the EDGE (plain) separately.
LEAK_PROBE = "Post-deploy — internal paths are not publicly served (#3620/#4050)"
#: #4050 — the post-deploy edge purge that runs BEFORE the probe. A Pages deploy
#: updates the origin only; the pre-#3652 copies stay in the edge cache for
#: `s-maxage` (7 days) unless they are explicitly purged.
PURGE = "Post-deploy — purge the internal paths from the edge cache (#4050)"

#: Strip `#`-comments from a shell run block. Quote-aware: a `#` inside single
#: or double quotes, inside a `${VAR#...}` expansion, or escaped with `\#` is NOT
#: a comment. A naive `(^|\s)#[^\n]*` regex corrupts quoted text — cycle 4 showed
#: it reduced `echo 'see issue #3616.'` to `echo 'see issue `, which would turn
#: any assertion about a quoted token into a false alarm. (Removal-only, so it
#: could never cause a false PASS, but a fragile guard is still a bad guard.)

def _strip_bash_comments(script: str) -> str:
    out: list[str] = []
    for line in script.splitlines(keepends=True):
        in_s = in_d = False
        i = 0
        cut = len(line)
        while i < len(line):
            ch = line[i]
            if in_s:
                if ch == "'":
                    in_s = False
            elif in_d:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_d = False
            elif ch == "\\":
                i += 2
                continue
            elif ch == "'":
                in_s = True
            elif ch == '"':
                in_d = True
            # `#` starts a comment only at a word boundary: start of the line,
            # or preceded by whitespace. That preserves `a#b`, `${VAR#p}`, and
            # `http://x/#frag`.
            elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
                cut = i
                break
            i += 1
        out.append(line[:cut].rstrip() + ("\n" if line.endswith("\n") else ""))
    return "".join(out)


def _deploy_steps() -> list[dict]:
    wf = cpb.yaml.safe_load(WF_PATH.read_text(encoding="utf-8"))
    return wf["jobs"]["deploy"]["steps"]


def _dashboard_steps() -> list[dict]:
    wf = cpb.yaml.safe_load(WF_PATH.read_text(encoding="utf-8"))
    return wf["jobs"]["deploy-dashboard"]["steps"]


def _step_code(name: str) -> str:
    """The step's run block with comments removed — the only thing assertions
    about behaviour may read."""
    step = next(s for s in _deploy_steps() if s.get("name") == name)
    return _strip_bash_comments(step["run"])


def test_the_workflow_has_a_preflight_and_a_probe() -> None:
    names = [s.get("name", "") for s in _deploy_steps()]
    assert PREFLIGHT in names, "the binding preflight step is gone"
    assert PROBE in names, "the post-deploy sign-in probe is gone"


def test_the_preflight_runs_before_the_deploy_and_the_probe_after() -> None:
    """Ordering is the whole point: checking after the upload already reached
    users, and probing before it tests the previous deployment."""
    steps = _deploy_steps()
    names = [s.get("name", "") for s in steps]
    i_pre, i_dep, i_probe = (
        names.index(PREFLIGHT),
        names.index(DEPLOY),
        names.index(PROBE),
    )
    assert i_pre < i_dep, "the binding check must run BEFORE the deploy"
    assert i_probe > i_dep, "the sign-in probe must run AFTER the deploy"


def test_the_preflight_checks_the_manifest_in_this_repo() -> None:
    """The step must gate on the checked-in manifest, not a copy of the list."""
    code = _step_code(PREFLIGHT)
    assert "tools/check_pages_bindings.py" in code
    assert "config/required-bindings.yml" in code
    assert MANIFEST_PATH.exists()


def test_the_preflight_retries_a_transient_api_failure() -> None:
    """A Cloudflare API blip must not red the deploy.

    The probe retries 10x; the preflight had no retry at all, so a single 5xx or
    rate-limit cost a manual re-run — the "required check failing for unrelated
    reasons" pattern that teaches people to ignore it.
    """
    code = _step_code(PREFLIGHT)
    assert "for " in code and "seq 1" in code, "no retry loop in the preflight"


def test_the_preflight_receives_both_cloudflare_credentials() -> None:
    """Without credentials the checker exits 2 (fail closed), which would look
    like a gate failure on every deploy — so they must be wired."""
    step = next(s for s in _deploy_steps() if s.get("name") == PREFLIGHT)
    env = step.get("env") or {}
    assert "CLOUDFLARE_API_TOKEN" in env
    assert env.get("CLOUDFLARE_ACCOUNT_ID")


def test_the_probe_asserts_the_right_behaviours_in_CODE_not_comments() -> None:
    """Every assertion here reads the comment-stripped block.

    Cycle 3 mutation-tested the previous version: deleting the guard from the
    CODE while leaving the comment that mentions it kept every test green.
    """
    code = _step_code(PROBE)
    assert "code_challenge_method=s256" in code, "the PKCE assertion is gone"
    assert "|| curl_rc=$?" in code, (
        "the `|| curl_rc=$?` guard is gone from the CODE — under `bash -e` a "
        "failed curl aborts the step and makes the retry loop unreachable"
    )
    assert "session_store_unavailable" in code, "no #3616 diagnostic in the probe"
    assert "/auth/start" in code, "not probing the endpoint that checks SESSIONS first"
    assert "302" in code
    # Hop 1 must pin THIS PROJECT's routing contract. Without these, the probe
    # only ever asked "is the app origin healthy" and a revert to a 301 — or to
    # the 404 a stale bookmark used to get — reds nothing (#4346).
    assert "tortoise.premiselabs.co/auth/start" in code, "hop 1 lost the marketing host"
    assert "app.premiselabs.co/auth/start" in code, "hop 1 lost the app-origin target"
    assert 'if [ "$loc" != "$app" ]' in code, (
        "hop 1 no longer pins WHERE it redirects — a 302 to the wrong place would pass"
    )
    assert "start2.hdr" in code, (
        "the PKCE grep must read the APP origin's header. The marketing-hop 302 is a "
        "redirect TO the app origin and can never carry a PKCE challenge, so grepping "
        "hop 1's header is either vacuous or fatal."
    )
    # The comments must NOT be what satisfies the checks above. Assert the
    # stripper behaves, rather than merely "changed something" — cycle 4 showed
    # the length comparison could pass while stripping nothing useful.
    raw = next(s for s in _deploy_steps() if s.get("name") == PROBE)["run"]
    assert _strip_bash_comments("# whole line\necho ok\n") == "\necho ok\n"
    assert _strip_bash_comments("echo ok  # trailing\n") == "echo ok\n"
    assert _strip_bash_comments("echo 'a # b'\n") == "echo 'a # b'\n"
    assert _strip_bash_comments('echo "a # b"\n') == 'echo "a # b"\n'
    assert _strip_bash_comments("x=${V#p}\n") == "x=${V#p}\n"
    assert _strip_bash_comments("echo http://x/#frag\n") == "echo http://x/#frag\n"
    assert len(_strip_bash_comments(raw)) < len(raw), (
        "the real probe block has no comments — the stripper is not being exercised"
    )


def test_the_comment_stripper_is_quote_aware() -> None:
    r"""A naive `(^|\s)#[^\n]*` regex eats quoted text. It removed the `#3616`
    from `echo 'see issue #3616.'`, which is a REAL line in the probe's 503
    diagnostic — so any assertion about a quoted token would false-alarm."""
    assert _strip_bash_comments("echo 'see issue #3616.'\n") == "echo 'see issue #3616.'\n"
    assert _strip_bash_comments('echo "see #42"\n') == 'echo "see #42"\n'
    # A real trailing comment is still removed.
    assert _strip_bash_comments("echo x # note\n") == "echo x\n"


def test_the_probe_requires_a_302_and_a_pkce_challenge() -> None:
    """Legacy alias retained: the substantive checks live in the test above."""
    test_the_probe_asserts_the_right_behaviours_in_CODE_not_comments()


def test_the_gate_files_select_a_surface_so_their_test_runs() -> None:
    """The gate's own files must select a surface, or a PR editing the gate's
    logic (or downgrading a binding) runs NO gate test — the #3616 pattern one
    level up. Verified against the real selector."""
    sys.path.insert(0, str(REPO / "tools"))
    import ci_selection as cs

    manifest = cs.load_manifest()
    for path in (
        "tools/check_pages_bindings.py",
        "config/required-bindings.yml",
        "tools/check_pages_upload_root.py",
        "config/pages-upload-classification.txt",
    ):
        result = cs.select([path], "pull_request", manifest)
        assert result.get("surfaces"), (
            f"{path} selects no surface — its guard test would never run"
        )
        assert "test_pages_bindings.py" in (result.get("test_files") or []), (
            f"{path} does not select test_pages_bindings.py"
        )


def test_evaluate_is_not_vacuous_over_the_real_manifest() -> None:
    """Non-vacuity: EVERY project must declare at least one required binding with
    at least one env, so an empty config cannot silently pass."""
    for project in _manifest()["projects"]:
        required = [
            b for b in project["bindings"] if b.get("kind", "required") == "required"
        ]
        assert required, (
            f"{project['project']}: no required bindings — the gate asserts nothing"
        )
        assert all(b.get("envs") for b in required), "a required binding has no envs"
        missing, _ = cpb.evaluate(project, {})
        assert missing, "an EMPTY config must report missing required bindings"


def test_cli_fails_closed_when_the_api_is_unreachable(monkeypatch) -> None:
    """Not knowing is not the same as knowing it is fine."""
    def boom(*_a, **_k):
        raise RuntimeError("simulated network failure")

    monkeypatch.setattr(cpb, "fetch_configs", boom)
    rc = cpb.main(["--manifest", str(MANIFEST_PATH), "--account-id", "a", "--api-token", "t"])
    assert rc == 2, "an unreachable API must fail CLOSED (exit 2), not pass"


def test_cli_returns_1_when_required_binding_is_missing(monkeypatch) -> None:
    monkeypatch.setattr(cpb, "fetch_configs", lambda *a, **k: {"production": {}, "preview": {}})
    rc = cpb.main(["--manifest", str(MANIFEST_PATH), "--account-id", "a", "--api-token", "t"])
    assert rc == 1


def test_cli_returns_1_when_only_the_SECOND_project_is_missing_bindings(monkeypatch) -> None:
    """`main` must not stop at the first project nor report the first project's
    result as the whole verdict.

    A loop that fetched only `premise-labs`, or that returned as soon as the
    first project was clean, would deploy a broken `tortoise-dashboard` on a
    green gate — the multi-project #3616 shape.
    """

    def fake(_account, project, _token):
        if project == "tortoise-dashboard":
            return {}
        return _complete_configs("premise-labs")

    monkeypatch.setattr(cpb, "fetch_configs", fake)
    rc = cpb.main(["--manifest", str(MANIFEST_PATH), "--account-id", "a", "--api-token", "t"])
    assert rc == 1


def test_cli_returns_0_when_everything_is_present(monkeypatch) -> None:
    monkeypatch.setattr(
        cpb, "fetch_configs", lambda _account, project, _token: _complete_configs(project)
    )
    rc = cpb.main(["--manifest", str(MANIFEST_PATH), "--account-id", "a", "--api-token", "t"])
    assert rc == 0


def test_cli_rejects_an_unknown_project_instead_of_passing_vacuously(monkeypatch) -> None:
    """`--project typo` must exit 2, not 0.

    With no matching project the loop body would not run and the gate would
    report success having checked NOTHING — the #3616 vacuous gate, one flag
    away.
    """
    monkeypatch.setattr(cpb, "fetch_configs", lambda *a, **k: {})
    rc = cpb.main(
        [
            "--manifest",
            str(MANIFEST_PATH),
            "--project",
            "tortoise-dashbord",
            "--account-id",
            "a",
            "--api-token",
            "t",
        ]
    )
    assert rc == 2


def test_cli_scopes_to_a_single_project_when_asked(monkeypatch) -> None:
    """`--project premise-labs` must NOT be blocked by a broken dashboard.

    The two deploy jobs are independent surfaces: the marketing deploy passes
    `--project premise-labs` precisely so the not-yet-configured dashboard
    cannot block it (#4054).
    """

    def fake(_account, project, _token):
        if project == "tortoise-dashboard":
            return {}
        return _complete_configs("premise-labs")

    monkeypatch.setattr(cpb, "fetch_configs", fake)
    rc = cpb.main(
        [
            "--manifest",
            str(MANIFEST_PATH),
            "--project",
            "premise-labs",
            "--account-id",
            "a",
            "--api-token",
            "t",
        ]
    )
    assert rc == 0


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ("bindings: []\n", "non-empty list"),
        ("project: x\n", "non-empty list"),
        ("", "expected a mapping"),
        ("- a\n- b\n", "expected a mapping"),
    ],
)
def test_malformed_manifest_is_rejected(tmp_path, bad: str, message: str) -> None:
    """Each shape fails for its OWN reason, not merely "something raised".

    Accepting any (ValueError, AttributeError, TypeError) would let an unrelated
    crash pass as validation.
    """
    p = tmp_path / "m.yml"
    p.write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        cpb.load_manifest(p)


def test_a_manifest_with_no_required_binding_is_rejected(tmp_path) -> None:
    """An all-`recommended` manifest would make the gate a no-op that always
    exits 0 — a gate that cannot fail."""
    p = tmp_path / "m.yml"
    p.write_text(
        "project: p\nbindings:\n"
        "  - name: A\n    kind: recommended\n    type: env_vars\n"
        "    envs: [production]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no binding is marked"):
        cpb.load_manifest(p)


# ---------------------------------------------------------------------------
# The probe is EXECUTED, not string-matched.
#
# Cycle-2 review found two bugs in this shell that a string assertion cannot see,
# both confirmed by running bash:
#   1. Under GitHub's `bash -e`, a bare `code=$(curl ...)` whose substitution
#      fails ABORTS the step, so the retry loop and every diagnostic below it
#      were unreachable on a transport blip — a transient DNS failure would red
#      the deploy on the first attempt with an EMPTY log.
#   2. `echo "... `session_store_unavailable` ..."` is command substitution:
#      bash tried to RUN that token, stripped it from the message, and printed
#      "command not found".
# Both shipped green. The block is now extracted verbatim and run against a stub
# `curl` with controlled exit codes.
# ---------------------------------------------------------------------------

STUB_CURL = r"""#!/bin/bash
# Stub for curl. Honours STUB_MODE.
out=; hdr=; fmt=; url=
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift 2;;
    -D) hdr=$2; shift 2;;
    -w) fmt=$2; shift 2;;
    -m) shift 2;;
    -sS|-s|-S) shift;;
    *) url=$1; shift;;
  esac
done
count_file="$STUB_DIR/calls"
n=$(cat "$count_file" 2>/dev/null || echo 0)
n=$((n+1))
echo "$n" > "$count_file"
# Which hop is this? A healthy deploy costs TWO calls per attempt: the marketing
# host first, then the app origin. The stub must answer them DIFFERENTLY or it
# cannot model the seam at all — a single-response stub makes the hop-1 Location
# assertion unsatisfiable and the tests would have to be weakened to pass.
case "$url" in
  https://tortoise.premiselabs.co/*) hop=marketing;;
  *) hop=app;;
esac
case "$STUB_MODE" in
  rc7|rc7once)
    if [ "$STUB_MODE" = rc7 ] || [ "$n" -lt 3 ]; then
      echo "curl: (7) Failed to connect to host" >&2
      [ -n "$out" ] && : > "$out"
      [ -n "$hdr" ] && : > "$hdr"
      printf '000'
      exit 7
    fi
    ;;
esac
SUPABASE_LOC="https://x.supabase.co/auth/v1/authorize?provider=email&code_challenge=abc&code_challenge_method=s256"
APP_LOC="https://app.premiselabs.co/auth/start"
case "$STUB_MODE" in
  ok|rc7once)
    if [ "$hop" = marketing ]; then code=302; loc="$APP_LOC"; body=''
    else code=302; loc="$SUPABASE_LOC"; body=''; fi
    ;;
  hop1-301)
    if [ "$hop" = marketing ]; then code=301; loc="$APP_LOC"; body=''
    else code=302; loc="$SUPABASE_LOC"; body=''; fi
    ;;
  hop1-404)
    if [ "$hop" = marketing ]; then code=404; loc=''; body='<html>404</html>'
    else code=302; loc="$SUPABASE_LOC"; body=''; fi
    ;;
  hop1-wrongdest)
    if [ "$hop" = marketing ]; then
      code=302; loc="https://tortoise.premiselabs.co/auth"; body=''
    else code=302; loc="$SUPABASE_LOC"; body=''; fi
    ;;
  503)
    if [ "$hop" = marketing ]; then code=302; loc="$APP_LOC"; body=''
    else code=503; loc=''; body='{"error":"session_store_unavailable"}'; fi
    ;;
  nochallenge)
    if [ "$hop" = marketing ]; then code=302; loc="$APP_LOC"; body=''
    else code=302; loc="https://x.supabase.co/auth/v1/authorize?provider=email"; body=''; fi
    ;;
  200)
    code=200
    loc=''
    body='<html>landing page</html>'
    ;;
  *)
    code=500
    loc=''
    body=''
    ;;
esac
if [ -n "$hdr" ]; then
  printf 'HTTP/1.1 %s\n' "$code" > "$hdr"
  [ -n "$loc" ] && printf 'Location: %s\n' "$loc" >> "$hdr"
fi
[ -n "$out" ] && printf '%s' "$body" > "$out"
case "$fmt" in *http_code*) printf '%s' "$code";; esac
exit 0
"""


def _probe_script(tmp_path: Path) -> Path:
    """Extract the real Post-deploy shell with ONLY these benign rewrites:
      - /tmp/start.* -> a per-test tempdir (so tests cannot collide)
      - 10 attempts -> 3, sleep 15 -> sleep 0 (so failing cases are fast)
    The control flow under test — the `|| curl_rc=$?` guard, the 302 break, the
    status branching and the PKCE grep — is untouched. The guard is asserted to
    be present, so this test cannot pass against a version without it.
    """
    step = next(s for s in _deploy_steps() if s.get("name") == PROBE)
    run = step["run"]
    assert "|| curl_rc=$?" in _strip_bash_comments(run), (
        "the `|| curl_rc=$?` guard is gone — under `bash -e` a failed curl "
        "aborts the step and makes the retry loop unreachable"
    )
    # Quote the temp directory: an unquoted path breaks the generated shell when
    # TMPDIR contains a space (cycle-3 review: `TMPDIR='/tmp/x y' pytest` produced
    # 3 spurious failures). `"$PROBE_TMP"/start.body` quotes the variable while
    # leaving the literal suffix safe.
    rewritten = (
        run.replace("/tmp/start", '"$PROBE_TMP"/start')
        .replace("$(seq 1 10)", "$(seq 1 3)")
        # The sleep guard's BOUND must be rewritten too, or it stays `-lt 10` and
        # is unreachable with 3 attempts — so the guard would only ever be pinned
        # by a source string, not exercised. (Final-cycle review, P3.)
        .replace('-lt 10 ] && sleep 15', '-lt 3 ] && sleep 0')
        .replace("sleep 15", "sleep 0")
    )
    p = tmp_path / "probe.sh"
    p.write_text(rewritten, encoding="utf-8")
    return p


def _run_probe(tmp_path: Path, mode: str) -> tuple[int, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "curl"
    stub.write_text(STUB_CURL, encoding="utf-8")
    stub.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_MODE": mode,
        "STUB_DIR": str(tmp_path),
        "PROBE_TMP": str(tmp_path),
    }
    # `bash -e` is the SHELL FLOOR these probes are written to survive, not the
    # shell CI runs them in: GitHub Actions adds `-o pipefail`. Kept at `-e` here
    # deliberately (#9680), because switching this shared helper would also submit
    # every inherited step it drives to a pipefail audit nobody has done — the
    # IndexNow steps, which this PR introduces, run under `-eo pipefail` in their
    # own runners.
    r = subprocess.run(
        ["bash", "-e", str(_probe_script(tmp_path))],
        capture_output=True,
        text=True,
        env=env,
    )
    return r.returncode, r.stdout + r.stderr


@pytest.mark.parametrize(
    ("mode", "want_rc"),
    [
        ("ok", 0),           # healthy production shape
        ("503", 1),          # the #3616 outage shape
        ("nochallenge", 1),  # silent write-drop
        ("200", 1),          # a landing page is not a sign-in endpoint
        ("rc7", 1),          # transport failure on every attempt
        ("rc7once", 0),      # transient blip, then healthy -> retry must save it
        ("hop1-301", 1),     # #4346: the browser-persistent regression
        ("hop1-404", 1),     # #4346: what a stale bookmark used to get
        ("hop1-wrongdest", 1),  # a 302 to somewhere that is not the app origin
    ],
)
def test_the_probe_shell_behaves_correctly(tmp_path, mode: str, want_rc: int) -> None:
    rc, out = _run_probe(tmp_path, mode)
    assert rc == want_rc, f"mode={mode} rc={rc} want={want_rc}\n{out}"
    assert "command not found" not in out, (
        f"mode={mode}: the shell tried to EXECUTE a backticked token: {out}"
    )


def test_the_probe_reports_the_503_error_code_verbatim(tmp_path) -> None:
    """The DIAGNOSTIC MESSAGE must survive bash, not merely exist in the YAML.

    Two separate bugs lived here and a source-level check saw neither:
      - backticks around `session_store_unavailable` were command substitution:
        bash ran the token, stripped it from the message, and printed 'command
        not found'.
      - cycle 3 deleted the message text and every test stayed green, because
        the assertion was satisfied by `cat /tmp/start.body` echoing the stub's
        JSON body.
    """
    _rc, out = _run_probe(tmp_path, "503")
    assert "command not found" not in out
    # The operator-facing line itself — what a human reads when sign-in is down.
    # Cycle 3 gutted this sentence and all 47 tests stayed green, because the
    # assertion was satisfied by `cat /tmp/start.body` echoing the stub's JSON.
    # The diagnostic must be asserted in the LOG, not inferred from a file.
    assert "the session store is unavailable" in out
    assert "SESSIONS D1 binding" in out
    assert "#3616" in out


def test_the_probe_retries_a_transient_transport_failure(tmp_path) -> None:
    """Proves the retry loop is REACHABLE under `bash -e` (the floor, not CI's shell).

    Before the `|| curl_rc=$?` guard, the first failed substitution aborted the
    step: `rc7once` (two failures then a healthy 302) exited non-zero and the
    deploy went red on a blip, with an empty log. The stub counts its calls.
    """
    rc, out = _run_probe(tmp_path, "rc7once")
    assert rc == 0, f"a transient failure must be retried, not fatal\n{out}"
    calls = int((tmp_path / "calls").read_text())
    # 4, not 3: a healthy deploy now costs TWO calls (marketing host, then app
    # origin), so 2 transport failures + one success per hop = 4. Pinning the
    # count is what proves the retry guard wraps BOTH loops — a guard on only
    # the first would leave hop 2 aborting under `bash -e`.
    assert calls == 4, f"expected 4 attempts (2 failures + 1 success per hop), saw {calls}"


@pytest.mark.parametrize("mode", ["hop1-301", "hop1-404", "hop1-wrongdest"])
def test_the_probe_rejects_a_broken_marketing_host_hop(tmp_path, mode: str) -> None:
    """#4346: the marketing host must answer /auth/start with a 302 to the app
    origin, and the probe must say so.

    The probe this replaces asked for `302 + PKCE` from the marketing host in a
    single request. Verified by execution against a stub modelling the correct
    two-hop architecture, that version FAILS — hop 1 redirects to the app origin
    and carries no PKCE — so it was unsatisfiable, red on `main`, and named the
    wrong remedy ("expected a 302 to Supabase" from the marketing host). These
    modes pin the shape it should have asked for. A 301 is worth pinning
    explicitly because it is worse than the 404 in one respect: it is
    browser-persistent and cannot be reclaimed by a later deploy, which is why
    `SCOPE.md` §12/F12 makes a NEW branch 302 only (OVERRIDES marker on
    #3501/#3521)."""
    rc, out = _run_probe(tmp_path, mode)
    assert rc == 1, f"mode={mode} must fail — the probe is not pinning hop 1\n{out}"
    assert "expected a 302" in out or "redirected to" in out, (
        f"mode={mode} failed without naming the hop-1 contract: {out}"
    )


def test_the_probe_does_not_treat_a_landing_page_as_sign_in(tmp_path) -> None:
    """A 200 is not success."""
    rc, out = _run_probe(tmp_path, "200")
    assert rc == 1
    assert "expected a 302" in out


# ---------------------------------------------------------------------------
# Manifest classification pins.
#
# Fixtures derive from the manifest (so they cannot drift), which also means a
# change to a binding's `kind` silently re-derives every expectation. These pin
# the specific decisions, each reasoned about, so none can change by accident.
# ---------------------------------------------------------------------------

EXPECTED_CLASSIFICATION = {
    # project: {name: (kind, envs)}
    "premise-labs": {
        "SESSIONS": ("required", ["production", "preview"]),
        "SUPABASE_URL": ("required", ["production"]),
        "SUPABASE_ANON_KEY": ("required", ["production"]),
        "SUPABASE_SERVICE_ROLE_KEY": ("required", ["production"]),
        "OPENROUTER_API_KEY": ("required", ["production"]),
        # recommended: correct in-source default
        "APP_ORIGIN": ("recommended", ["production"]),
        "AUTH_CALLBACK_URL": ("recommended", ["production"]),
        # required: SET in production, and website/apps/dashboard/functions/api/v1/[[path]].ts
        # answers `503 proxy_not_configured` without it (verified live: after it was
        # set, /api/v1/teams returns 401 not_signed_in instead). The old
        # `recommended` note said "the moment a client calls it" — that is now.
        "API_ORIGIN": ("required", ["production"]),
        # recommended: cloudflare-purge.ts is best-effort and fail-open by design
        "CF_API_TOKEN": ("recommended", ["production"]),
        "CF_ZONE_ID": ("recommended", ["production"]),
        # #2409: the public contact form's intake seam. `recommended` NOT
        # `required`, deliberately — `required` reds the deploy, which would
        # block the very deploy that ships the form. Absence is a visible 503
        # from functions/contact/submit.ts with the mailto fallback, not an
        # outage of the rest of the site. Promote once the endpoint is bound.
        "CONTACT_INTAKE_URL": ("recommended", ["production"]),
        # An INBOUND credential only: it can submit an item and nothing else
        # (no send, no read) — distinct from any send-capable provider key.
        "CONTACT_INTAKE_SECRET": ("recommended", ["production"]),
    },
    # #4054: the BFF appended a second project. SESSIONS points at the SAME
    # account-level tortoise-sessions database; the env vars are what the moved
    # Functions read (verified with `rg -n 'env\.[A-Z_]+'`).
    "tortoise-dashboard": {
        "SESSIONS": ("required", ["production", "preview"]),
        "SUPABASE_URL": ("required", ["production"]),
        "SUPABASE_ANON_KEY": ("required", ["production"]),
        # Deliberately ABSENT: SUPABASE_SERVICE_ROLE_KEY. No Function under
        # website/apps/dashboard/functions/ reads it, and the one flow needing a
        # privileged admin call (#801 email signup) does not make it in the BFF —
        # /auth/signup proxies POST {API_ORIGIN}/v1/signup/email, so the key stays
        # on the API. Declaring it would put a privileged secret on the public app
        # origin. Pinned by this table so re-adding it fails loudly.
        # recommended: correct in-source default, same as premise-labs
        "APP_ORIGIN": ("recommended", ["production"]),
        "AUTH_CALLBACK_URL": ("recommended", ["production"]),
        # #4171: the /blog/api/* Token Handler proxy. ``recommended`` because the
        # proxy falls back to https://tortoise.premiselabs.co in code.
        "BLOG_ORIGIN": ("recommended", ["production"]),
        # required: api/v1/[[path]].ts answers `503 proxy_not_configured` without it
        "API_ORIGIN": ("required", ["production"]),
        # #3524 §9 step 1/3 — the consent bridge's HMAC key. `required` rather than
        # `recommended`, and deliberately UNLIKE CONTACT_INTAKE_URL above — on AVAILABILITY
        # grounds: without it every mint answers a typed 503, so the whole consent arm is dead.
        # ⛔ It is NOT the anti-forgery control, and reading it as one is how the real control
        # gets loosened: a token signed with a key the AS does not hold is refused on every
        # redemption (`401 invalid_token`) — an outage, not an oracle; it cannot assert a `sub`
        # the AS accepts. The forgery control is `consent_token_secret_problem()` in
        # `tortoise/consent_token.py`, which refuses a blank, padded, too-short or REUSED value
        # (the anon key is public by construct — Supabase designs it for browser exposure and
        # bounds it only by Row Level Security — and the API reads it from its OWN env to REFUSE
        # a collision with it; no page of this app embeds it: #4054/#4178, and §9 step 4 deleted
        # the last one that did). §2.3 requires the
        # deploy preflight to fail closed until the key exists. The ORDERING cost is real and
        # accepted: the operator provisions it in the Pages project before/with the deploy that
        # ships functions/api/consent/token.ts, or that deploy fails this gate (#3616's
        # direction of failure).
        "CONSENT_TOKEN_SECRET": ("required", ["production"]),
        # #3524 §9 step 3: the two knobs the mint/bounce routes read. Both have correct
        # in-code defaults, so `recommended` — the same classification (and reasoning) as
        # APP_ORIGIN/AUTH_CALLBACK_URL above. Declared because a knob whose stated purpose is
        # to DIFFER per deployment is the one an undeclared surface lets drift with no gate.
        "CONSENT_AS_ORIGIN": ("recommended", ["production"]),
        "CONSENT_TOKEN_ISSUER": ("recommended", ["production"]),
        # #10794: the `kid`-keyed set. `recommended` because absence IS the single-secret mode and
        # stays fully supported — the classification records "a deployment without it still works",
        # which is exactly true here (one key, kid `consent-1`). Declared so the preflight can SEE
        # them and so an operator setting a set on one half only is a readable surface rather than a
        # silent split (the fingerprint publishes the CURRENT kid's key).
        "CONSENT_TOKEN_KEYS": ("recommended", ["production"]),
        "CONSENT_TOKEN_CURRENT_KID": ("recommended", ["production"]),
    },
}


def test_the_manifest_classification_matches_the_reviewed_table() -> None:
    """Flipping OPENROUTER_API_KEY to `recommended`, or dropping `preview` from
    SESSIONS, previously left the whole suite green — the fixtures derive from
    whatever the manifest currently says. Now the table is pinned PER PROJECT,
    so a kind change on the new project cannot hide behind the old one."""
    actual = {
        project["project"]: {
            spec["name"]: (
                spec.get("kind", "required"),
                spec.get("envs", ["production"]),
            )
            for spec in project["bindings"]
        }
        for project in _manifest()["projects"]
    }
    assert actual == EXPECTED_CLASSIFICATION


def test_the_classification_table_covers_every_binding() -> None:
    """Non-vacuity: the table above must not silently miss a new binding OR a
    new project — the whole point of the multi-project extension (#4054)."""
    manifest = _manifest()
    for project in manifest["projects"]:
        names = {spec["name"] for spec in project["bindings"]}
        expected = EXPECTED_CLASSIFICATION.get(project["project"])
        assert expected is not None, (
            f"project {project['project']!r} is not in EXPECTED_CLASSIFICATION — a "
            "new project was added without reviewing its bindings"
        )
        assert names == set(expected), (
            "a binding was added or removed without updating "
            f"EXPECTED_CLASSIFICATION[{project['project']!r}]"
        )
    assert {p["project"] for p in manifest["projects"]} == set(EXPECTED_CLASSIFICATION), (
        "a project was added or removed without updating EXPECTED_CLASSIFICATION"
    )


def test_every_Pages_env_var_is_read_by_Pages_code() -> None:
    """An `env_vars` binding is a knob the DEPLOYMENT'S OWN CODE reads.

    Declaring one for a Pages project whose code never mentions the name is not
    a knob (#10472 review): a `recommended` absence then warns on every deploy of
    that project FOREVER — "code has a default", when there is no such code
    there — and an operator who follows the warning sets the value at the wrong
    deployment, where nothing reads it. That is the exact inverse of the reason
    the entry was added ("an undeclared knob is a capability the deployment
    cannot exercise"): a MIS-declared knob is a capability an operator cannot
    exercise, one layer up.

    TORTOISE_OAUTH_ATTESTED_CLIENTS (#8218) was that entry. Its only reader is
    `tortoise/client_identity.py`, which runs in the Fly-hosted authorization
    server; `website/` never named it. Its home is `fly.toml [env]`, declared
    `fly-toml-env` in `.github/scripts/fly-managed-secrets.txt` (pinned by
    `tests/test_fly_secret_drift.py`).

    Scoped to `env_vars`: D1/KV/R2 bindings are wired through `wrangler`/the
    Pages API and some are consumed by the platform rather than by name.
    """
    corpus = _website_corpus()
    # Non-vacuity: an empty/renamed `website/` tree must not pass by measuring
    # nothing. The manifest's names are human-authored strings, so a corpus this
    # small cannot contain them by accident either.
    assert len(corpus) > 100_000, (
        "the website/ source corpus came back nearly empty — the walker broke, "
        "so this guard would pass vacuously")

    checked = 0
    unread: list[str] = []
    for project in _manifest()["projects"]:
        for spec in project["bindings"]:
            if spec["type"] != "env_vars":
                continue
            checked += 1
            if spec["name"] not in corpus:
                unread.append(f"{project['project']}:{spec['name']}")
    assert checked >= 10, f"only {checked} env_vars binding(s) examined — guard is not measuring"
    assert not unread, (
        "these env_vars bindings are declared for a Cloudflare Pages project whose "
        "code never reads them — declare the knob on the deployment that runs the "
        "reading code (fly.toml [env] + fly-managed-secrets.txt for the Fly-hosted "
        "AS), or drop it: " + ", ".join(unread))


def test_a_non_string_kind_is_a_ValueError_not_a_TypeError(tmp_path) -> None:
    """`kind: [required]` must hit the documented ValueError contract.

    An unhashable kind raised TypeError from the set-membership test, escaping
    the documented contract (main() still failed closed, but on the wrong path).
    """
    p = tmp_path / "m.yml"
    p.write_text(
        _manifest_yaml(
            "  - name: SESSIONS\n    kind: [required]\n    type: d1_databases\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid kind"):
        cpb.load_manifest(p)


def test_json_output_is_a_single_parseable_document(monkeypatch, capsys) -> None:
    """`--json` must print exactly one JSON document on stdout.

    Cycle 4 found the `::warning::` lines and the success line followed the JSON
    on stdout, so `json.loads(stdout)` failed with "Extra data: line 12 column
    1" — i.e. the flag was not machine-readable. Diagnostics go to stderr.
    """
    monkeypatch.setattr(
        cpb, "fetch_configs", lambda _account, project, _token: _complete_configs(project)
    )
    rc = cpb.main(
        ["--manifest", str(MANIFEST_PATH), "--account-id", "a",
         "--api-token", "t", "--json"]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)  # must not raise
    assert payload["missing_required"] == []
    # BOTH projects are reported per-project, not collapsed to one.
    assert [p["project"] for p in payload["projects"]] == [
        "premise-labs",
        "tortoise-dashboard",
    ]
    assert rc == 0


def test_json_output_still_reports_missing_required_and_exits_1(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cpb, "fetch_configs", lambda *a, **k: {})
    rc = cpb.main(
        ["--manifest", str(MANIFEST_PATH), "--account-id", "a",
         "--api-token", "t", "--json"]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["missing_required"], "a missing binding must appear in the JSON"
    # The failure names BOTH projects: neither can hide behind the other.
    assert {label.split(":", 1)[0] for label in payload["missing_required"]} == {
        "premise-labs",
        "tortoise-dashboard",
    }
    assert rc == 1


def test_json_output_on_the_exit_2_path_is_still_a_parseable_document(tmp_path, capsys) -> None:
    """`--json` must emit ONE document for every exit code, including 2.

    Without this, the exit-2 paths printed nothing, so an unconditional
    `json.loads(stdout)` crashed with JSONDecodeError instead of reading an
    error document. (Final-cycle review, P3.)
    """
    rc = cpb.main(
        ["--manifest", str(tmp_path / "nope.yml"), "--account-id", "a",
         "--api-token", "t", "--json"]
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)  # must not raise
    assert payload["error"], "the error path must carry a reason"
    assert payload["project"] is None
    assert rc == 2


def test_the_probe_harness_exercises_the_sleep_GUARD_not_just_the_string() -> None:
    """The harness must rewrite the guard's BOUND too.

    `_probe_script` reduces 10 attempts to 3; if it did not also reduce `-lt 10`
    to `-lt 3`, the guard would be unreachable and pinned only by a source
    string — the same weakness this PR has already been caught on twice.
    """
    # Read the COMMENT-STRIPPED block, not the raw `run`: this test exists to
    # prove the guard is in the CODE, and a comment-only guard would otherwise
    # satisfy it (the defect class already fixed at the LEAK_PROBE bound test).
    run = _step_code(PROBE)
    assert "[ \"$attempt\" -lt 10 ] && sleep 15" in run, (
        "the shipped guard changed shape — update _probe_script and this test"
    )
    import inspect

    src = inspect.getsource(_probe_script)
    assert "-lt 10 ] && sleep 15" in src and "-lt 3 ] && sleep 0" in src, (
        "_probe_script does not rewrite the sleep guard's bound, so the guard "
        "is never exercised by the harness"
    )


def test_a_malformed_success_payload_exits_2_not_1(monkeypatch) -> None:
    """`success: true` with no `result` is could-not-determine (2), not
    binding-missing (1).

    A KeyError escaping to exit 1 would misreport the reason and send an
    operator hunting for a binding that is not the problem.
    """

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"success": true}'

    monkeypatch.setattr(cpb.urllib.request, "urlopen", lambda *a, **k: _Resp())
    with pytest.raises(RuntimeError, match="malformed payload"):
        cpb.fetch_configs("acct", "proj", "token")


# ---------------------------------------------------------------------------
# The PREFLIGHT is executed too.
#
# Cycle 4 showed the preflight could be turned into a no-op with all 49 tests
# green — e.g. `exit $rc` -> `exit 0`, or replacing the checker invocation with
# an `echo`. The preflight's ONLY job is to fail the deploy, so a suite that
# cannot tell it from `echo` is not testing the gate at all. This is the #3616
# pattern one level up, again.
# ---------------------------------------------------------------------------

STUB_CHECKER = r"""#!/bin/bash
# Stub standing in for tools/check_pages_bindings.py. Records each invocation so
# the harness can prove the checker was ACTUALLY RUN (an `echo` replacement
# would leave the log empty), then exits with the code from STUB_EXITS.
dir=$STUB_DIR
n=$(cat "$dir/checker_calls" 2>/dev/null || echo 0)
n=$((n+1))
echo "$n" > "$dir/checker_calls"
echo "STUB_CHECKER_INVOKED:$n"
exits="$STUB_EXITS"
i=1
code=""
for e in $exits; do
  if [ "$i" -eq "$n" ]; then code=$e; break; fi
  i=$((i+1))
done
[ -z "$code" ] && code=$(echo "$exits" | awk '{print $NF}')
exit "$code"
"""


def _preflight_script(tmp_path: Path) -> Path:
    """Extract the real Preflight run block with only these rewrites:
      - the checker path -> the stub on PATH
      - 3 attempts -> 3, sleep 10 -> sleep 0 (so failures are fast)
    The `rc=$?` capture, the `&& rc=0 && break` idiom, the no-sleep-on-last
    -attempt guard and `exit $rc` are all left exactly as shipped.
    """
    step = next(s for s in _deploy_steps() if s.get("name") == PREFLIGHT)
    run = step["run"]
    rewritten = (
        run.replace("python3 tools/check_pages_bindings.py", "check_stub")
        .replace("python3 -m pip install --quiet 'pyyaml==6.0.3'", ":")
        .replace("sleep 10", "sleep 0")
    )
    assert "exit $rc" in rewritten, "the preflight no longer propagates its exit code"
    assert "check_stub" in rewritten, "the checker invocation was not substituted"
    p = tmp_path / "preflight.sh"
    p.write_text(rewritten, encoding="utf-8")
    return p


def _run_checker_script(
    tmp_path: Path, script_path: Path, exits: str
) -> tuple[int, str, int]:
    """Run a shipped preflight block under `bash -e` with `check_stub` on PATH.

    Shared by the premise-labs preflight and the #4054 tortoise-dashboard
    preflight, so both are proven to invoke the checker and to propagate its
    exit code.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stem = tmp_path / "check_stub_impl"
    stem.write_text(STUB_CHECKER, encoding="utf-8")
    stem.chmod(0o755)
    (bin_dir / "check_stub").write_text(
        f'#!/bin/bash\nexec "{stem}"\n', encoding="utf-8"
    )
    (bin_dir / "check_stub").chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_EXITS": exits,
    }
    r = subprocess.run(
        ["bash", "-e", str(script_path)],
        capture_output=True,
        text=True,
        env=env,
    )
    calls_file = tmp_path / "checker_calls"
    calls = int(calls_file.read_text()) if calls_file.exists() else 0
    return r.returncode, r.stdout + r.stderr, calls


def _run_preflight(tmp_path: Path, exits: str) -> tuple[int, str, int]:
    return _run_checker_script(tmp_path, _preflight_script(tmp_path), exits)


@pytest.mark.parametrize(
    ("exits", "want_rc", "want_calls"),
    [
        ("0 0 0", 0, 1),      # healthy: one call, done
        ("1 1 1", 1, 3),      # a REQUIRED binding is absent -> still fails
        ("2 2 0", 0, 3),      # transient API failure -> retry saves the deploy
        ("2 2 2", 2, 3),      # API down -> fail closed with the right code
    ],
)
def test_the_preflight_shell_behaves_correctly(
    tmp_path, exits: str, want_rc: int, want_calls: int
) -> None:
    rc, out, calls = _run_preflight(tmp_path, exits)
    assert rc == want_rc, f"exits={exits!r} rc={rc} want={want_rc}\n{out}"
    assert calls == want_calls, f"exits={exits!r} checker calls={calls} want={want_calls}"


def test_the_preflight_actually_invokes_the_checker(tmp_path) -> None:
    """The anti-neutering assertion.

    Replacing the checker invocation with an `echo` (or `exit 0`) leaves every
    source-level string in place; only counting invocations catches it.
    """
    _rc, _out, calls = _run_preflight(tmp_path, "0 0 0")
    assert calls >= 1, (
        "the preflight never invoked the checker — it can be turned into a no-op "
        "that passes every other test"
    )
    assert "STUB_CHECKER_INVOKED:1" in _out


def test_the_preflight_does_not_sleep_after_its_last_attempt(tmp_path) -> None:
    """A genuinely-missing binding must not cost 3 x sleep before failing."""
    step = next(s for s in _deploy_steps() if s.get("name") == PREFLIGHT)
    code = _strip_bash_comments(step["run"])
    assert "sleep" in code, "no retry delay at all"
    assert "[ \"$attempt\" -lt 3 ] && sleep" in code, (
        "the retry sleeps unconditionally, including after the final attempt"
    )


def test_the_probe_does_not_sleep_after_its_last_attempt() -> None:
    code = _step_code(PROBE)
    assert '[ "$attempt" -lt 10 ] && sleep' in code, (
        "the probe sleeps after its final attempt"
    )


def test_the_manifest_is_not_inside_the_pages_upload_root() -> None:
    """The manifest must not live under `website/`.

    `.wranglerignore` is NOT honoured by `wrangler pages deploy` (verified four
    ways in cycle 4, including a live 200 on
    https://tortoise.premiselabs.co/.wranglerignore) — which is why #3620
    replaced `pages deploy .` with a staged upload root. That staging is a
    DENYLIST: a NEW top-level file added under `website/` IS uploaded unless it
    is explicitly excluded. Keeping the binding inventory class of file in
    `config/` is what makes it immune to that residual risk.
    """
    assert MANIFEST_PATH.exists(), f"manifest missing: {MANIFEST_PATH}"
    assert MANIFEST_PATH.parent.name == "config", (
        f"the manifest is at {MANIFEST_PATH} — a file under website/ is staged for "
        "public upload unless the deploy step explicitly excludes it"
    )
    assert "required-bindings" not in [
        p.name for p in (REPO / "website").glob("required-bindings*")
    ]


# ---------------------------------------------------------------------------
# #3620: the Pages upload root is STAGED, not `website/` wholesale.
#
# `wrangler pages deploy .` published EVERY file under `website/`, and
# `website/.wranglerignore` had no effect at all (the Pages upload path uses a
# hardcoded IGNORE_LIST and reads no ignore file; `wranglerignore` appears in 0
# files across every installed bundle). Verified live: `/.wranglerignore`,
# `/README.md`, `/website_architecture.md`, `/migrations/0001_auth_sessions.sql`
# and `/apps/dashboard/src/main.jsx` all answered 200.
#
# The deploy step now stages an explicit upload set and the new leak probe
# asserts each of those paths 404s.
#
# Every test below EXECUTES the shipped shell against a synthetic `website/`
# tree with stubbed `npx`/`curl`. A string assertion cannot distinguish a
# staging step from a comment describing one — cycle 3 of #3616 proved that on
# this exact file, and #3620 is the second-order consequence.
# ---------------------------------------------------------------------------

#: The entries under `website/` at the time of #3620 — the public surface, the
#: internal paths that were leaking, and a `node_modules` tree. (#3768: that
#: tree is no longer tracked; the fixture below pins the EXCLUSION RULE, so it
#: stays as-is regardless of what the live repo tracks.)
#:
#: #4171: the generated `admin/` tree is GONE from this project — the console
#: moved to the app origin and is staged by the `deploy-dashboard` job into
#: `website/apps/dashboard/dist/admin/`.
_WEBSITE_FIXTURE = (
    "_redirects",
    "_headers",
    "index.html",
    "404.html",
    "product.html",
    "privacy.html",
    "tos.html",
    # #4054: `welcome.html` (plus `signup.html` / `invite-accept.html`) moved to
    # the `tortoise-dashboard` project (`website/apps/dashboard/public/`) and is
    # no longer staged by the `premise-labs` upload — the classification table
    # below reflects that. It is deliberately NOT in this fixture: a fixture that
    # still emits it would stage a file the reviewed table says is excluded.
    "robots.txt",
    "logo.png",
    "consent.js",
    "assets/app.css",
    "blog/blog.js",
    "functions/_middleware.ts",
    "functions/auth/start.ts",
    "functions/api/session.ts",
    "apps/dashboard/src/main.jsx",
    "apps/dashboard/deploy.sh",
    "apps/dashboard/package.json",
    "apps/dashboard/node_modules/react/index.js",
    "apps/blog-admin/src/App.tsx",
    "apps/blog-admin/package.json",
    # A top-level `website/node_modules` (a local `npm install` in website/).
    # `/apps/` already prunes the dashboard's copy; this entry is what makes the
    # separate `--exclude='node_modules/'` load-bearing rather than decorative.
    "node_modules/some-pkg/index.js",
    "migrations/0001_auth_sessions.sql",
    ".wranglerignore",
    "README.md",
    "website_architecture.md",
    "2479-re-auth-implementation-plan.md",
)

def _expected_public(rels) -> set[str]:
    """The public set the REVIEWED classification implies for `rels`.

    `rels` are paths RELATIVE to `website/` — the synthetic `_WEBSITE_FIXTURE`
    tuple and `git ls-files website` differ only by that prefix. A path is public
    iff its top-level entry is classified `public` and it is not caught by a
    non-top-level rule the deploy step applies (`*.md` and `node_modules/` at any
    depth).

    This is derived from the tree + the reviewed table, NOT a hand-written sample
    of "load-bearing" entries. The previous 14-of-26 sample (`_STAGED_MUST_EXIST`)
    is exactly why `--exclude='consent.js'` (M22) and `--exclude='*.xml'` (M23)
    could drop a public file with the whole suite green.
    """
    expected: set[str] = set()
    for rel in rels:
        if _WEBSITE_TOP_LEVEL_STAGED.get(rel.split("/", 1)[0]) is not True:
            continue
        # Top-level Markdown files explicitly classified `public` (e.g. `setup.md`,
        # #15902) are allowlisted ahead of `--exclude='*.md'`; all other `.md`
        # files at any depth stay excluded.
        if (rel.endswith(".md") and _WEBSITE_TOP_LEVEL_STAGED.get(rel) is not True) or "node_modules" in rel.split("/"):
            continue
        expected.add(rel)
    return expected


def _assert_stage_matches(actual: set[str], expected: set[str], out: str) -> None:
    """Assert the stage is EXACTLY the classified public set, both directions.

    #4171: the generated `admin/` tree (once a special case here) is gone — it
    is staged into the app-origin project's `dist/` now, not into this upload.
    """
    missing = sorted(expected - actual)
    added = sorted(actual - expected)
    assert not missing, (
        "PUBLIC files were dropped by the denylist staging — the leak probe "
        f"asserts 404s only, so it can never notice this (#3620): {missing}\n{out}"
    )
    assert not added, (
        f"internal files were staged for public upload (#3620): {added}\n{out}"
    )

#: Entries that MUST NOT be staged — the live-verified #3620 leak.
_STAGED_MUST_NOT_EXIST = (
    ".wranglerignore",
    "README.md",
    "website_architecture.md",
    "2479-re-auth-implementation-plan.md",
    "migrations/0001_auth_sessions.sql",
    "apps/dashboard/src/main.jsx",
    "apps/dashboard/deploy.sh",
    "apps/dashboard/package.json",
    "apps/dashboard/node_modules/react/index.js",
    "apps/blog-admin/src/App.tsx",
    "apps/blog-admin/package.json",
    "node_modules/some-pkg/index.js",
)

#: The paths the leak probe asserts on. Deliberately the SAME set issue #3620
#: enumerated from production, because a probe that drifts from the evidence
#: stops being evidence.
LEAK_PATHS = (
    "/.wranglerignore",
    "/README.md",
    "/website_architecture.md",
    "/2479-re-auth-implementation-plan.md",
    "/migrations/0001_auth_sessions.sql",
    "/apps/dashboard/src/main.jsx",
    "/apps/blog-admin/src/App.tsx",
    "/apps/dashboard/package.json",
    "/apps/blog-admin/package.json",
)

#: The hosts the shared Pages project serves these assets on. `website/functions/
#: _middleware.ts`: "The shared Pages project serves every static asset on BOTH
#: hosts", and the Cloudflare cache key includes the host — so each host's edge
#: cache is a separate copy and both must be purged and probed (#4050/F5).
LEAK_HOSTS = (
    "https://tortoise.premiselabs.co",
    "https://premiselabs.co",
)

#: Stub `npx`. Records its argv AND its working directory, so the harness can
#: prove what the shipped command was pointed at — and that wrangler's cwd (which
#: is where it resolves `functions/`) IS the upload root — plus that it never ran
#: when a survival guard failed.
#:
#: #8816: a `--version` probe must be ANSWERED, or the deploy step's assertion
#: cannot pass. The default is the declared value, which is what a correctly
#: pinned spec resolves to; `STUB_NPX_VERSION` overrides it to model a float or a
#: repointed tag, which the assertion must REFUSE.
STUB_NPX = r"""#!/bin/bash
printf '%s\n' "$@" > "$STUB_DIR/npx_args"
pwd -P > "$STUB_DIR/npx_pwd"
for arg in "$@"; do
  if [ "$arg" = "--version" ]; then
    # Absolute path: the deploy step `cd`s into the stage before calling wrangler,
    # so a relative read here would resolve against the upload root.
    printf '%s\n' "${STUB_NPX_VERSION:-$(cat "$STUB_DIR/config/wrangler-version")}"
    break
  fi
done
exit 0
"""

#: Stub `curl` for the leak probe. The probe issues TWO legs per path (#4050):
#: the ORIGIN leg carries a `?cb=<nonce>` query (cache-bypassing), the EDGE leg is
#: the bare path. This stub models each surface independently:
#:   * STUB_SERVED      — path answers 200 on BOTH legs (the deployment still has it)
#:   * STUB_ORIGIN      — 200 only on the query (origin) leg; the edge leg stays 404
#:                        (a stale cached 404 masking a live origin leak — the
#:                        false-green the shipped probe produced)
#:   * STUB_EDGE        — 200 only on the bare (edge) leg; origin stays 404 (the
#:                        #4050 stale-edge case)
#:   * STUB_CACHED_404  — forces 404 on the bare leg (a negative cache entry)
#:   * STUB_ORIGIN_CACHE / STUB_EDGE_CACHE — the `cf-cache-status` header the edge
#:                        would report on the ORIGIN (query) / EDGE (bare) leg. Only
#:                        emitted when the caller asked for headers (`-D -`), which
#:                        is the ORIGIN leg. `HIT` makes the probe's cache-bypass
#:                        verification reachable (#4050/F2); `DYNAMIC` pins that the
#:                        predicate is "not HIT", not "is MISS".
#:   * STUB_ERROR       — path answers 500 on both legs
#:   * STUB_REDIRECT    — path answers 302 on both legs (the 3xx arm)
#:   * STUB_TRANSPORT_FAIL — the connection fails
#:   * STUB_SERVED_CALLS   — limit serving to the first N probes (the "Pages is
#:                        still serving the previous, leaking deployment" shape)
#: Every requested path is recorded RAW (with query) into `probed_raw`, full URL
#: (host included) into `probed_full`, `<code> <raw>` into `probed_codes`, and
#: query-stripped into `probed`, so the harness can prove both legs ran on both
#: hosts, on the right number of attempts, the exact code each leg returned, that
#: the origin leg was genuinely cache-bypassing, and that the block is reachable
#: under `bash -e`.
STUB_LEAK_CURL = r"""#!/bin/bash
out=; fmt=; url=; dump=0
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift 2;;
    -w) fmt=$2; shift 2;;
    -D) dump=1; shift 2;;
    -m) shift 2;;
    -s|-S|-sS|-f|--fail) shift;;
    *) url=$1; shift;;
  esac
done
raw="/${url#*//*/}"
echo "$raw" >> "$STUB_DIR/probed_raw"
echo "$url" >> "$STUB_DIR/probed_full"
path="${raw%%\?*}"
echo "$path" >> "$STUB_DIR/probed"
if [ "$STUB_TRANSPORT_FAIL" = "1" ]; then
  echo "curl: (7) Failed to connect to host" >&2
  printf '000'
  exit 7
fi
code=404
n=$(wc -l < "$STUB_DIR/probed")
if [ -z "$STUB_SERVED_CALLS" ] || [ "$n" -le "$STUB_SERVED_CALLS" ]; then
  for s in $STUB_SERVED; do [ "$s" = "$path" ] && code=200; done
  # Leg-aware overrides: `raw` carries `?…` for the ORIGIN leg only.
  if [ "$raw" != "${raw%%\?*}" ]; then
    for s in $STUB_ORIGIN; do [ "$s" = "$path" ] && code=200; done
  else
    for s in $STUB_EDGE; do [ "$s" = "$path" ] && code=200; done
    for s in $STUB_CACHED_404; do [ "$s" = "$path" ] && code=404; done
  fi
  for s in $STUB_ERROR; do [ "$s" = "$path" ] && code=500; done
  for s in $STUB_REDIRECT; do [ "$s" = "$path" ] && code=302; done
fi
printf '%s %s\n' "$code" "$raw" >> "$STUB_DIR/probed_codes"
[ -n "$out" ] && : > "$out"
if [ "$dump" = "1" ]; then
  # Model the edge's `cf-cache-status` so the probe's cache-bypass verification
  # is REACHABLE: the ORIGIN (query) leg reports STUB_ORIGIN_CACHE, the plain
  # EDGE leg reports STUB_EDGE_CACHE. Unset ⇒ the header is absent.
  if [ "$raw" != "${raw%%\?*}" ]; then
    ccs=$STUB_ORIGIN_CACHE
  else
    ccs=$STUB_EDGE_CACHE
  fi
  printf 'HTTP/2 %s\r\n' "$code"
  [ -n "$ccs" ] && printf 'cf-cache-status: %s\r\n' "$ccs"
  printf '\r\n'
fi
case "$fmt" in *http_code*) printf '%s' "$code";; esac
exit 0
"""

#: Stub `curl` for the #4050 edge-purge step. Records the request URL and the
#: `-d` payload of every call so the harness can prove (a) the step actually
#: invoked the purge API, (b) with the enumerated `files`, and (c) that a failure
#: response fails the job. STUB_PURGE_SUCCESS_FALSE / STUB_PURGE_NOTJSON /
#: STUB_PURGE_TRANSPORT_FAIL model the three ways a purge silently no-ops.
STUB_PURGE_CURL = r"""#!/bin/bash
data=; url=
while [ $# -gt 0 ]; do
  case "$1" in
    -d) data=$2; shift 2;;
    -H|-X|-m) shift 2;;
    -s|-S|-sS|-f|--fail) shift;;
    *) url=$1; shift;;
  esac
done
printf '%s\n' "$url" >> "$STUB_DIR/purge_urls"
printf '%s\n' "$data" >> "$STUB_DIR/purge_payloads"
printf '%s\n' '===END===' >> "$STUB_DIR/purge_payloads"
if [ "$STUB_PURGE_TRANSPORT_FAIL" = "1" ]; then
  echo "curl: (7) Failed to connect to host" >&2
  exit 7
fi
if [ "$STUB_PURGE_NOTJSON" = "1" ]; then
  printf '%s' '<html>502 Bad Gateway</html>'
  exit 0
fi
if [ "$STUB_PURGE_SUCCESS_FALSE" = "1" ]; then
  printf '%s' '{"success":false,"errors":[{"message":"nope"}]}'
  exit 0
fi
printf '%s' '{"success":true,"result":{"id":"purge-abc123"}}'
exit 0
"""


#: The fixture's `product.html`. It is the ONE fixture file whose SHAPE is
#: load-bearing rather than its presence: the deploy step inserts the #14965
#: commit marker before the document's closing `</body>` and fails closed when
#: there is none (a marker outside the document is what a re-serialising
#: transform drops), so a fixture of bare `"x\n"` would be refused by the very
#: guard the test exists to drive. Mirrors the real `website/product.html`
#: envelope (`<!doctype html>` … `</body>` … `</html>`) and nothing else — no
#: test asserts the staged bytes equal the fixture's.
_PRODUCT_FIXTURE_DOCUMENT = (
    '<!doctype html>\n<html lang="en"><body data-page="product">\n'
    "<p>product</p>\n</body>\n</html>\n"
)


def _write_website_fixture(
    root: Path, omit: str | None = None,
    product_document: str | None = None,
) -> Path:
    """Build a synthetic `website/` tree; `omit` drops one entry (or dir).

    `product_document` overrides the one fixture file whose SHAPE the deploy
    step reads (see `_PRODUCT_FIXTURE_DOCUMENT`), so a row can drive the shipped
    step against a document that is not pretty-printed.
    """
    site = root / "website"
    for rel in _WEBSITE_FIXTURE:
        if omit and (rel == omit or rel.startswith(f"{omit}/")):
            continue
        f = site / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        if rel == "product.html":
            f.write_text(
                product_document or _PRODUCT_FIXTURE_DOCUMENT, encoding="utf-8")
            continue
        f.write_text("x\n", encoding="utf-8")
    return site


def _stub_bin(root: Path, name: str, body: str) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / name
    stub.write_text(body, encoding="utf-8")
    stub.chmod(0o755)
    return bin_dir


def _run_deploy(
    tmp_path: Path,
    omit: str | None = None,
    set_runner_temp: bool = True,
    extra_env: dict[str, str] | None = None,
    version_file: str | None = None,
    product_document: str | None = None,
) -> tuple[int, str, Path, Path]:
    """Execute the shipped Deploy step with the shell exactly as CI runs it.

    `bash -e` — the floor, not CI's shell: Actions adds `-o pipefail`, which is why
    the #9680 steps have their own `-eo pipefail` runners. See `_run_probe`. The run
    block is the comment-stripped shipped text — comments are inert, so executing
    without them proves the CODE carries the behaviour, not the prose.
    """
    bin_dir = _stub_bin(tmp_path, "npx", STUB_NPX)
    site = _write_website_fixture(tmp_path, omit, product_document)
    # #8816: the shipped step reads the wrangler version from the workspace, so
    # the harness tree carries the same tracked file CI would.
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "wrangler-version").write_text(
        (REPO / "config" / "wrangler-version").read_text(encoding="utf-8")
        if version_file is None
        else version_file,
        encoding="utf-8",
    )
    script = tmp_path / "deploy.sh"
    script.write_text(_step_code(DEPLOY), encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        # #14965: the deploy step writes this commit's sha into the staged
        # product document (the `verify-legal` poll's commit-scoped signal).
        # Actions always provides it; a local run does not, so it is FIXED here
        # for hermeticity — a test may override it through `extra_env`.
        "GITHUB_SHA": DEPLOY_SHA,
        **(extra_env or {}),
    }
    if set_runner_temp:
        env["RUNNER_TEMP"] = str(tmp_path)
    else:
        env.pop("RUNNER_TEMP", None)

    r = subprocess.run(
        ["bash", "-e", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    return r.returncode, r.stdout + r.stderr, tmp_path / "pages-upload", site


def test_the_deploy_stages_a_controlled_upload_set(tmp_path) -> None:
    """The whole point of #3620: WHAT gets uploaded is decided by the repo."""
    rc, out, stage, site = _run_deploy(tmp_path)
    assert rc == 0, f"the shipped deploy step failed:\n{out}"

    actual = {p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()}
    _assert_stage_matches(actual, _expected_public(_WEBSITE_FIXTURE), out)

    # Non-vacuity: the source tree really did contain each internal path, so the
    # exclusion (not a missing fixture file) is what kept it out of the stage.
    for rel in _STAGED_MUST_NOT_EXIST:
        assert (site / rel).exists(), f"fixture is missing {rel} — assertion vacuous"
    leaked = [rel for rel in _STAGED_MUST_NOT_EXIST if (stage / rel).exists()]
    assert not leaked, f"internal paths were staged for public upload: {leaked}\n{out}"


def test_the_deploy_clears_a_stale_stage_directory(tmp_path) -> None:
    """`rm -rf "$STAGE"` is load-bearing: a stale file in `$RUNNER_TEMP/pages-upload`
    would otherwise survive `mkdir -p` + rsync and be uploaded.

    `$RUNNER_TEMP` is fresh on a hosted runner, but the step must not depend on
    that — a local rerun and a self-hosted runner both reuse it. Before this test
    the `rm -rf` was pinned by nothing.
    """
    stale = tmp_path / "pages-upload" / "stale-internal.txt"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("stale\n", encoding="utf-8")
    rc, out, stage, _site = _run_deploy(tmp_path)
    assert rc == 0, out
    assert not (stage / "stale-internal.txt").exists(), (
        'a stale file survived into the upload root — `rm -rf "$STAGE"` is gone'
    )


def _tracked_website_files() -> list[str]:
    """Every tracked path under `website/`, RELATIVE to `website/`."""
    out = subprocess.run(
        ["git", "ls-files", "website"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.split()
    return [p[len("website/") :] for p in out if p.startswith("website/")]


def _copy_tracked_website(root: Path) -> None:
    """Reproduce the CI checkout for the staging step: every TRACKED file under
    `website/` (copying the `git ls-files` list, so untracked local artifacts stay
    out of the comparison).

    #4171: no generated `admin/` tree is added — the console is built and staged
    by the `deploy-dashboard` job into the app-origin project's `dist/`.
    """
    for rel in _tracked_website_files():
        src = REPO / "website" / rel
        # A tracked path can be absent from the WORKING TREE mid-change (the
        # #4054 move deleted several tracked files before committing). CI checks
        # out the committed tree, where `git ls-files` no longer lists them, so
        # skipping a missing path reproduces the checkout instead of crashing.
        if not src.exists():
            continue
        dst = root / "website" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    # #8816: the shipped deploy step reads the wrangler version from the
    # workspace, so the reproduced checkout carries it too — otherwise the read
    # fails and every real-tree assertion dies on the wrong error.
    cfg = root / "config"
    cfg.mkdir(exist_ok=True)
    shutil.copy2(REPO / "config" / "wrangler-version", cfg / "wrangler-version")


def test_the_staged_upload_root_equals_the_classified_public_tree(tmp_path) -> None:
    """COMPLETENESS over the REAL tree, not a sample: run the shipped staging step
    and assert the stage is EXACTLY `tracked(website) − classified_excluded`.

    Both directions must hold:
      * a PUBLIC file missing from the stage is a silent 404 the leak probe can
        never see (it asserts 404s only). A 14-of-26 sampled hand-list let
        `--exclude='consent.js'` (M22) drop the consent banner + PostHog init,
        and `--exclude='*.xml'` (M23) drop both public sitemaps — with the whole
        suite green;
      * an INTERNAL file present in the stage is the #3620 leak itself.

    The expected set is derived from `git ls-files website` and the reviewed
    classification, so it grows and shrinks with the real tree rather than needing
    a hand-list edit.
    """
    _copy_tracked_website(tmp_path)
    bin_dir = _stub_bin(tmp_path, "npx", STUB_NPX)
    script = tmp_path / "deploy.sh"
    script.write_text(_step_code(DEPLOY), encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "GITHUB_SHA": DEPLOY_SHA,
        "RUNNER_TEMP": str(tmp_path),
    }
    r = subprocess.run(
        ["bash", "-e", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    out = r.stdout + r.stderr
    assert r.returncode == 0, f"the shipped deploy step failed on the real tree:\n{out}"

    stage = tmp_path / "pages-upload"
    actual = {p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()}
    _assert_stage_matches(actual, _expected_public(_tracked_website_files()), out)


def test_the_staged_product_document_carries_THIS_commits_sha(tmp_path) -> None:
    """#14965: the upload must NAME the commit it is, or the poll cannot tell.

    The poll's host contract (`/docs` 301, `/privacy` 200) is identical for every
    deployment of this middleware generation, so a slow upload was certifiable as
    the current commit. The marker written into the staged product document is
    what makes the wait commit-scoped — and it is only useful if it is
    (a) PRESENT, (b) exactly ONE occurrence (a stale marker from a reused stage
    would otherwise sit beside it), and (c) this run's sha, not a literal.
    """
    rc, out, stage, _site = _run_deploy(tmp_path)
    assert rc == 0, f"the shipped deploy step failed:\n{out}"
    document = (stage / "product.html").read_text(encoding="utf-8")
    markers = re.findall(r"<!-- deploy-sha: ([0-9a-f]*) -->", document)
    assert markers == [DEPLOY_SHA], (
        "the staged product document does not carry exactly this commit's "
        f"deploy-sha marker (found {markers!r}, expected {[DEPLOY_SHA]!r}). "
        "Without it the `verify-legal` poll can only grade the middleware "
        "GENERATION, so a slow upload is certified as the previous deployment "
        "(#14965).")
    # The served bytes are this file verbatim (measured 2026-12-03), so the marker
    # must sit INSIDE the document — the deploy step INSERTS it immediately before
    # the closing `</body>`, and never appends it after `</html>`.
    # ⛔ ROUND 5 CORRECTED THIS PIN'S DIRECTION (measured): it used to require the
    # marker to be the document's LAST content, i.e. AFTER `</html>`, while its own
    # comment called that placement the dangerous one. Trailing content beyond the
    # document is the first thing a re-serialising or trailing-trimming transform
    # drops, and dropping it reds EVERY deploy — so the pin held the risk it named.
    marker_text = "<!-- deploy-sha: " + DEPLOY_SHA + " -->"
    marker_at = document.find(marker_text)
    body_open_at = document.find("<body")
    body_close_at = document.rfind("</body>")
    html_close_at = document.rfind("</html>")
    assert body_open_at != -1 and body_close_at != -1 and html_close_at != -1, (
        "the staged product document lost its `<body`/`</body>`/`</html>` — the "
        f"deploy step locates `</body>` to place the marker: {document[-200:]!r}")
    # ⛔ `body_open_at <` IS THE ROUND-6 CORRECTION (measured): `0 <= marker_at`
    # accepts the marker at offset 0, which is where a LINE-granular insertion
    # puts it on a single-line document — before `<!doctype html>`, outside the
    # document, the very placement this pin exists to forbid. Anchoring the lower
    # bound at `<body` is what makes "inside the document" mean it.
    assert body_open_at < marker_at < body_close_at < html_close_at, (
        "the deploy-sha marker is not INSIDE the document (marker at "
        f"{marker_at}, `<body` at {body_open_at}, `</body>` at {body_close_at}, "
        f"`</html>` at {html_close_at}). Anything outside the document — a "
        "marker APPENDED after `</html>`, or one emitted at offset 0 by a "
        "line-granular insertion — is the first thing a re-serialising or "
        "trailing-content-trimming transform drops, and losing the marker reds "
        "every deploy instead of passing silently (#14965)")
    # ⛔ AND IT ENDS AT THE **LAST** `</body>` (round 9, measured): the bound above
    # (`marker_at < rfind('</body>')`) is satisfied by a marker inserted at an
    # EARLIER `</body>` — and a real page can hold one, e.g. a literal inside a JS
    # string. The poll's `grep -qF` then certifies a document whose marker sits in
    # script source. Measured round 9: `head -n 1 | tail -n 1` on the offset
    # pipeline kept every text pin GREEN (11 passed, and 508 passed over both
    # files) while the marker landed at the first occurrence.
    # ⛔ THIS FIXTURE CANNOT CATCH THAT MUTANT — it carries exactly ONE `</body>`,
    # so "ends at the LAST" and "ends at the first" are the same offset here
    # (measured: the mutant leaves THIS assertion green, 1 passed). What reds it is
    # the two-`</body>` drive, `test_the_marker_goes_before_the_LAST_body_close_not_
    # an_earlier_one` below, which places a decoy `</body>` inside a `<script>`
    # string first. This assertion still fails on the placements that ARE visible
    # to a single-`</body>` fixture (an append after `</html>`, a line-granular
    # insertion), so it is kept — but its coverage claim is the driven row's, not
    # its own.
    assert marker_at + len(marker_text) == body_close_at, (
        "the deploy-sha marker does not END at the LAST `</body>` (marker at "
        f"{marker_at}..{marker_at + len(marker_text)}, last `</body>` at "
        f"{body_close_at}) — the step claims the LAST occurrence, and a "
        "first-occurrence read puts the marker ahead of the real close, where a "
        "document carrying the literal in prose or a script string is corrupt "
        "while the poll still certifies it (#14965 round 9, measured) ")


def test_the_marker_goes_before_the_LAST_body_close_not_an_earlier_one(tmp_path) -> None:
    """⛔ ROUND 9, DRIVEN: the selector must take the LAST `</body>`, not the first.

    The text pins bind the offset pipeline's SPELLING (`… | tail -n 1 | …`), and a
    spelling pin cannot tell the last occurrence from the first when the fixture
    holds only one. Measured round 9 (reviewer, reproduced): replacing the pipeline
    with `head -n 1 | tail -n 1` — textually still containing `tail -n 1` — left the
    class at 11 passed and the WHOLE two-file suite at 508 passed, while the shipped
    step inserted the marker at the FIRST `</body>` of a document with two: inside
    `<script>var s = "</body>";</script>`, i.e. a corrupted page whose `grep -qF` in
    the poll still succeeds, so the wait certifies it.

    This drives the shipped step against a document that HAS a decoy `</body>`
    before the real one, so the PLACEMENT is graded rather than the text.
    """
    document = (
        "<!doctype html><html><body>"
        '<script>var s = "</body>";</script>'
        "<p>real content</p></body></html>"
    )
    rc, out, stage, _site = _run_deploy(tmp_path, product_document=document)
    assert rc == 0, f"the shipped deploy step failed:\n{out}"
    staged = (stage / "product.html").read_text(encoding="utf-8")
    marker_text = "<!-- deploy-sha: " + DEPLOY_SHA + " -->"
    assert staged.count(marker_text) == 1, (
        "the staged document does not carry exactly one deploy-sha marker "
        f"({staged!r}) — `grep -qF` in the poll would pass on a stale one too")
    assert staged.rfind(marker_text) + len(marker_text) == staged.rfind("</body>"), (
        "the marker was NOT inserted at the LAST `</body>` — it ends at "
        f"{staged.rfind(marker_text) + len(marker_text)}, the last `</body>` is at "
        f"{staged.rfind('</body>')}; the document is {staged!r}. A marker placed "
        "at an EARLIER `</body>` (here one inside a JS string) corrupts the page "
        "while the poll's `grep -qF` still certifies it (#14965 round 9)")
    assert staged.find(marker_text) > staged.find("<p>real content</p>"), (
        "the marker landed before the real content, i.e. at the decoy `</body>` "
        f"inside the script string: {staged!r}")


def test_a_document_with_no_body_close_is_REFUSED_before_the_upload(tmp_path) -> None:
    """⛔ ROUND 9, DRIVEN: the `</body>`-less arm must refuse BEFORE the upload.

    That arm's job, in the step's own comment, is: "a document with no `</body>` at
    all fails HERE instead of uploading something no poll can certify". Nothing
    DRIVES it — `tests/test_website_static.py` pins only the PRESENCE of the
    `[ -z "$BODY_AT" ]` text, and the only other `product.html` arm OMITS the file
    (so it exercises the `test -s` guard instead). Measured round 9 (reviewer,
    reproduced against the review of record's head): neutralising the arm's ACTION
    while keeping its `if` text — `BODY_AT=0` — left the class at 84 passed and all
    209 tests in this file GREEN, and the shipped step then exited 0 and uploaded a
    `</body>`-less document with the marker at byte 0, i.e. BEFORE `<!doctype
    html>`. The poll certifies that, because the served bytes are the uploaded
    bytes. This drives the refusal, so the arm's job is asserted by execution and
    not by the text that survives every edit to its body.
    """
    rc, out, stage, _site = _run_deploy(
        tmp_path,
        product_document="<!doctype html><html><body><p>no close</p></html>",
    )
    assert rc != 0, (
        "the deploy step ACCEPTED a document with no `</body>` — the marker then "
        "lands outside the document (byte 0 on the offset-granular path), which a "
        f"poll reading served bytes certifies (rc={rc}, out={out[-500:]!r})")
    assert "has no readable </body>" in out, (
        "the deploy step refused the `</body>`-less document WITHOUT its authored "
        f"diagnostic, sending an operator to the wrong cause: {out[-500:]!r}")
    staged = stage / "product.html"
    assert not staged.exists() or "<!-- deploy-sha:" not in staged.read_text(
        encoding="utf-8"), (
        "the deploy step wrote a deploy-sha marker into a `</body>`-less document "
        f"even though it refused ({staged!r}) — a refused deploy must not leave "
        "anything certifiable behind")


def test_the_marker_lands_inside_a_SINGLE_LINE_document(tmp_path) -> None:
    """⛔ ROUND 6, DRIVEN: the insertion must not depend on PRETTY-PRINTING.

    The first version of the fix used an `awk` line table and emitted the marker
    at the START of the `</body>` line. Today's `website/product.html` puts
    `</body>` alone on its own line, so that worked — and a single-line document
    put the marker at offset 0, i.e. BEFORE `<!doctype html>` and OUTSIDE the
    document, which is the placement the fix exists to forbid. Every pin stayed
    green because the only lower bound was `0 <= marker_at`.

    So the guarantee rested on the page's formatting. This row drives the
    shipped step against a minified-shaped document and asserts the marker still
    lands between `<body` and `</body>`.
    """
    single_line = (
        '<!doctype html><html lang="en"><body data-page="product">'
        "<p>product</p></body></html>"
    )
    rc, out, stage, _site = _run_deploy(tmp_path, product_document=single_line)
    assert rc == 0, f"the shipped deploy step failed on a single-line document:\n{out}"
    document = (stage / "product.html").read_text(encoding="utf-8")
    marker_text = "<!-- deploy-sha: " + DEPLOY_SHA + " -->"
    assert document.count(marker_text) == 1, (
        f"the marker was written {document.count(marker_text)} times into a "
        f"single-line document: {document!r}")
    marker_at = document.index(marker_text)
    assert document.index("<body") < marker_at < document.index("</body>"), (
        "the marker did not land INSIDE a single-line document — a line-granular "
        "insertion emits it at offset 0, before `<!doctype html>`, so the "
        "placement guarantee would rest on the page's pretty-printing rather "
        f"than on the mechanism (round 6): {document!r}")


def test_the_deploy_refuses_a_marker_anchor_after_the_document_close(
    tmp_path,
) -> None:
    """⛔ ROUND 8, DRIVEN: a prose `</body>` after `</html>` must not be silent.

    The anchor is located by its LAST `</body>`, which is correct for a
    well-formed document. The comment beside it USED to claim that a document
    mentioning the literal in prose after the real close made "every deploy red —
    that direction is loud, not silent". Measured: neither. With one prose
    `</body>` after `</html>` the marker landed past the closing `</html>`, the
    step's own `grep -qF` found it, the poll found it, and the deploy was GREEN —
    with the marker in exactly the position a re-serialising or
    trailing-content-trimming transform drops first, i.e. the silent permanent red
    the round-5 fix exists to prevent.

    The step now asserts that the LAST `</body>` precedes the LAST `</html>` and
    refuses otherwise. This row drives that refusal; deleting the guard puts the
    marker back outside the document and reds here.
    """
    prose_body_after_close = (
        '<!doctype html><html><body data-page="product"><p>x</p></body></html>'
        "\n</body>\n"
    )
    rc, out, stage, _site = _run_deploy(
        tmp_path, product_document=prose_body_after_close)
    assert rc != 0, (
        "the shipped deploy step certified a document whose last `</body>` sits "
        "AFTER `</html>` — the marker then lands outside the document, where a "
        "transform drops it and every deploy reds LATER with no clue why: "
        f"\n{out}")
    assert "OUTSIDE" in out and "after the last </html>" in out, (
        "the refusal did not say the marker would land outside the document, so "
        f"an operator cannot act on it: {out[-600:]!r}")
    document = (stage / "product.html").read_text(encoding="utf-8")
    assert "<!-- deploy-sha:" not in document, (
        "the marker was written into a document the step then refused — the "
        f"staged tree is not the one the guard rejected: {document!r}")


def test_the_deploy_refuses_to_upload_without_a_commit_sha(tmp_path) -> None:
    """A missing `GITHUB_SHA` must fail the DEPLOY, not the poll 10 minutes later.

    The direction matters, and it is the DANGEROUS one: with an empty sha the
    deploy writes `<!-- deploy-sha:  -->` and the poll greps for the identical
    string, so it MATCHES on every deployment — a vacuous PASS with no commit
    identity at all (measured: the grep matches the empty marker). `:?` makes
    that state unreachable, and this pin keeps it that way; the alternative
    (`:-`) would ship a check that certifies whatever is live.
    """
    rc, out, _stage, _site = _run_deploy(tmp_path, extra_env={"GITHUB_SHA": ""})
    assert rc != 0, (
        "the deploy step uploaded with an EMPTY GITHUB_SHA — the marker it writes "
        f"is then unassertable and the poll waits for nothing:\n{out}")
    assert "GITHUB_SHA" in out, (
        f"the failure never names GITHUB_SHA: {out[-400:]!r}")


def test_the_deploy_uploads_the_staged_directory_not_website(tmp_path) -> None:
    """BOTH halves of the upload root must be the staged directory.

    Assets: the directory argument. Functions: `wrangler pages deploy` resolves
    them from the **process cwd** (`path.join(process.cwd(), "functions")` —
    there is no `--functions-directory` flag on `pages deploy`, only the global
    `--cwd`), and its IGNORE_LIST never uploads `functions/` as an asset.

    Running from the repo root therefore deploys a site with NO Functions —
    every /auth/*, /api/*, /blog/* and /admin/* route 404s — while
    `test -d "$STAGE/functions"` still passes, because the ASSET tree has it.
    That is exactly the silent-dead-auth failure this change exists to avoid
    (the old `cd website` + `deploy .` got it right by accident), so the cwd is
    pinned here by execution, not by reading the workflow.
    """
    rc, out, stage, _site = _run_deploy(tmp_path)
    assert rc == 0, out
    args = (tmp_path / "npx_args").read_text(encoding="utf-8").splitlines()
    # #8816: the spec is the declared version, resolved from
    # config/wrangler-version — not the float `wrangler@4` this harness used to
    # pin as correct.
    declared = (REPO / "config" / "wrangler-version").read_text(encoding="utf-8").strip()
    assert args[:4] == ["--yes", f"wrangler@{declared}", "pages", "deploy"], args
    target = args[4]
    assert target == str(stage), (
        f"the deploy was pointed at {target!r}, not the staged upload root {stage}"
    )
    assert target not in (".", "./", "website", "website/"), (
        "the deploy still uploads website/ wholesale — every file under it is served"
    )
    assert args[5:] == ["--project-name=premise-labs", "--branch=main"], args
    # The cwd is where wrangler looks for `functions/`. If it is not the stage,
    # the deploy has no Functions — a green deploy with dead auth.
    ran_in = (tmp_path / "npx_pwd").read_text(encoding="utf-8").strip()
    assert ran_in == os.path.realpath(str(stage)), (
        f"wrangler ran with cwd={ran_in!r}, not the upload root — it would resolve "
        "`<cwd>/functions`, find none, and deploy NO Functions"
    )


def test_the_deploy_refuses_a_wrangler_that_resolved_to_a_different_version(tmp_path) -> None:
    """#8816: the declared version is ASSERTED, not assumed.

    A declared `4` (or a repointed tag) resolves to whatever npm serves; the
    step must red rather than deploy with it. `STUB_NPX_VERSION` models that
    resolution, so this is the executed counterpart of the workflow text.
    """
    rc, out, _stage, _site = _run_deploy(tmp_path, extra_env={"STUB_NPX_VERSION": "4.151.1"})
    assert rc != 0, f"a wrong resolution deployed anyway:\n{out}"
    assert "resolved wrangler 4.151.1" in out, out
    assert "declared" in out, out


def test_the_deploy_refuses_an_empty_wrangler_declaration(tmp_path) -> None:
    """#8816: an empty declaration must fail CLOSED.

    `wrangler@` with an empty spec resolves to latest — the float this change
    exists to kill — so `${WRANGLER_VERSION:?}` has to abort before the upload.
    """
    rc, out, _stage, _site = _run_deploy(tmp_path, version_file="\n")
    assert rc != 0, f"an empty declaration deployed anyway:\n{out}"
    assert "config/wrangler-version is empty" in out, out
    assert not (tmp_path / "npx_args").exists(), "npx was invoked despite the empty declaration"


@pytest.mark.parametrize(
    ("omitted", "needle"),
    [
        # Each needle is unique to ITS OWN guard's diagnostic. `functions/` would
        # also match the `_middleware.ts` guard's message, so deleting the
        # directory guard would still look "caught".
        ("functions", "compiles Functions from the cwd"),
        ("functions/_middleware.ts", "host routing and the /admin"),
        ("_redirects", "the redirect contract is gone"),
        ("_headers", "the security-header contract is gone"),
        # #14965 review round 7 (measured): the marker is INSERTED at the byte
        # offset of this document's last `</body>`, so the pre-round-5 shape (an
        # append that CREATED the file it then grepped) is gone — the insertion's
        # `[ -z "$BODY_AT" ]` arm is now the backstop that refuses to upload a
        # document with no `</body>`. What this entry still pins is the
        # DIAGNOSTIC: without the `test -s` guard the deploy fails with "has no
        # readable </body>" instead of "product.html is missing", which sends an
        # operator to the wrong cause. The needle is the guard's own message.
        ("product.html", "product.html is missing"),
    ],
)
def test_the_deploy_refuses_to_upload_when_a_load_bearing_entry_is_missing(
    tmp_path, omitted: str, needle: str
) -> None:
    """The denylist is only safe because these guards fail LOUD, and BEFORE the
    upload.

    A denylist was chosen over an allowlist precisely because these are easy to
    forget. If a guard is removed — or moved after the `npx` call — the failure
    returns to its silent form: a green deploy with dead auth. #4171 removed the
    `admin/` guard along with the console: the tree is no longer staged here.
    """
    rc, out, _stage, _site = _run_deploy(tmp_path, omit=omitted)
    assert rc != 0, f"staging {omitted} away did not fail the step:\n{out}"
    assert needle in out, f"no diagnostic naming {needle}:\n{out}"
    assert not (tmp_path / "npx_args").exists(), (
        "the deploy ran anyway — a survival guard must abort BEFORE the upload"
    )


def test_the_stage_path_refuses_an_empty_RUNNER_TEMP(tmp_path) -> None:
    """`STAGE="$RUNNER_TEMP/pages-upload"` with RUNNER_TEMP unset is
    `/pages-upload` — and the very next command is `rm -rf "$STAGE"`.

    Runners always set the variable; a local invocation does not, and the failure
    mode is deleting a path derived from an empty value. `${VAR:?}` fails fast.
    """
    rc, out, _stage, _site = _run_deploy(tmp_path, set_runner_temp=False)
    assert rc != 0, f"an unset RUNNER_TEMP must fail the step:\n{out}"
    assert "RUNNER_TEMP" in out, out
    assert not (tmp_path / "npx_args").exists(), out


def test_the_workflow_asserts_the_upload_root_in_the_deploy_job() -> None:
    """Wiring: the leak probe must exist, and run in the SAME job as the deploy.

    A step defined in another job would be here to satisfy a reader, not the
    deploy — `verify-legal` runs only after the `deploy` job (it cannot precede
    the leak probe, and it is not where the probe belongs).
    """
    names = [s.get("name", "") for s in _deploy_steps()]
    assert LEAK_PROBE in names, "the post-deploy leak assertion is gone"
    assert names.index(DEPLOY) < names.index(LEAK_PROBE), (
        "the leak assertion must run AFTER the upload"
    )


def test_the_leak_assertion_cannot_be_masked_by_the_sign_in_probe() -> None:
    """A red sign-in probe must not skip the leak check.

    The two assertions are independent, and a publicly served internal file
    cannot be un-published by retrying the other one — so the leak step carries
    `if: always()`.
    """
    step = next(s for s in _deploy_steps() if s.get("name") == LEAK_PROBE)
    assert step.get("if") == "always()", (
        "the leak assertion is skippable when the sign-in probe fails"
    )


def _leak_script(tmp_path: Path) -> Path:
    """The shipped leak probe with ONLY these benign rewrites:
      - 10 attempts -> 3, sleep 15 -> sleep 0 (so retry cases are fast)
    The control flow under test — the `|| curl_rc=$?` guard, the exact-404 case
    arms, the per-attempt accumulation, the retry bound and the final `exit 1` —
    is untouched. The BOUND is rewritten too, so the retry is genuinely exercised
    rather than pinned by a source string (the weakness this file was caught on
    twice already).
    """
    rewritten = (
        _step_code(LEAK_PROBE)
        .replace("MAX_ATTEMPTS=10", "MAX_ATTEMPTS=3")
        .replace("sleep 15", "sleep 0")
    )
    assert "MAX_ATTEMPTS=3" in rewritten, "the retry bound was not rewritten"
    assert "MAX_ATTEMPTS=10" not in rewritten, "a second bound was left at 10"
    p = tmp_path / "leak.sh"
    p.write_text(rewritten, encoding="utf-8")
    return p


#: One probe ATTEMPT reads every path TWICE per host (#4050): the cache-bypassing
#: ORIGIN leg first, then the plain EDGE leg, for BOTH hosts the project serves.
#: Both legs always run, so the per-attempt path sequence is uniform — which is
#: what makes the count assertions below exact rather than order-fragile. The
#: host is outer, the path inner, the leg innermost.
_PROBES_PER_ATTEMPT = [
    p for _host in LEAK_HOSTS for p in LEAK_PATHS for _ in range(2)
]


def _run_leak_probe(
    tmp_path: Path,
    served: str = "",
    origin: str = "",
    edge: str = "",
    cached_404: str = "",
    error: str = "",
    redirect: str = "",
    origin_cache: str = "",
    edge_cache: str = "",
    transport_fail: bool = False,
    served_calls: int | None = None,
) -> tuple[int, str, list[str], list[str]]:
    """Run the shipped leak probe; return (rc, output, probed_paths, raw_paths).

    `probed` is query-stripped (one entry per leg), `probed_raw` keeps the query so
    a test can prove the ORIGIN leg was genuinely cache-bypassing. `origin_cache`
    and `edge_cache` are the `cf-cache-status` the stub reports on each leg (only
    the ORIGIN leg reads headers, so only `origin_cache` is asserted on).
    """
    bin_dir = _stub_bin(tmp_path, "curl", STUB_LEAK_CURL)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_SERVED": served,
        "STUB_ORIGIN": origin,
        "STUB_EDGE": edge,
        "STUB_CACHED_404": cached_404,
        "STUB_ERROR": error,
        "STUB_REDIRECT": redirect,
        "STUB_ORIGIN_CACHE": origin_cache,
        "STUB_EDGE_CACHE": edge_cache,
        "STUB_TRANSPORT_FAIL": "1" if transport_fail else "0",
        "STUB_SERVED_CALLS": "" if served_calls is None else str(served_calls),
    }
    r = subprocess.run(
        ["bash", "-e", str(_leak_script(tmp_path))],
        capture_output=True,
        text=True,
        env=env,
    )
    probed_file = tmp_path / "probed"
    probed = probed_file.read_text(encoding="utf-8").split() if probed_file.exists() else []
    raw_file = tmp_path / "probed_raw"
    raw = raw_file.read_text(encoding="utf-8").split() if raw_file.exists() else []
    return r.returncode, r.stdout + r.stderr, probed, raw


def test_the_leak_probe_passes_when_every_internal_path_is_404(tmp_path) -> None:
    rc, out, probed, _raw = _run_leak_probe(tmp_path)
    assert rc == 0, out
    # Non-vacuity: the loop must have ACTUALLY probed every declared path, on BOTH
    # legs. A probe that requests nothing passes every other assertion here.
    assert probed == _PROBES_PER_ATTEMPT, probed
    assert "::error::" not in out, out


@pytest.mark.parametrize("path", LEAK_PATHS)
def test_the_leak_probe_fails_for_each_path_that_is_still_served(tmp_path, path: str) -> None:
    """Every path #3620 enumerated must independently red the deploy."""
    rc, out, _probed, _raw = _run_leak_probe(tmp_path, served=path)
    assert rc == 1, f"{path} still served but the probe exited {rc}:\n{out}"
    assert "::error::" in out, out
    assert f"{path}(origin HTTP 200)" in out, out
    assert "publicly served by the DEPLOYMENT" in out, out
    assert "#3620" in out, out


#: A representative pair for the #4050 leg tests: one TOP-LEVEL path and one
#: NESTED path (the nested one is the sensitive SQL migration). Per-PATH independence
#: of the loop is already pinned 9 ways by
#: `test_the_leak_probe_fails_for_each_path_that_is_still_served`; what these two
#: tests add is which LEG a fact came from, which is path-shape-independent — so
#: they do not re-run all nine paths and multiply the file's runtime.
_REPRESENTATIVE_LEAK_PATHS = (LEAK_PATHS[0], LEAK_PATHS[4])


@pytest.mark.parametrize("path", _REPRESENTATIVE_LEAK_PATHS)
def test_the_leak_probe_fails_when_the_edge_serves_a_stale_copy(tmp_path, path: str) -> None:
    """#4050: origin clean, the EDGE still serving the removed copy.

    The shipped probe fetched only the plain URL, so it could not tell this apart
    from a deployment leak and blamed `the Pages upload root is not controlled`.
    The fix reads origin (404), keeps the plain leg, and names the EDGE.
    """
    rc, out, probed, _raw = _run_leak_probe(tmp_path, edge=path)
    assert rc == 1, f"a stale edge copy of {path} must red the deploy:\n{out}"
    assert f"{path}(edge-stale HTTP 200)" in out, out
    assert "stale edge copy" in out, out
    assert "#4050" in out, out
    # The upload-root diagnosis must NOT be the one reported here: origin was 404.
    assert "upload root is not controlled" not in out, out
    assert probed == _PROBES_PER_ATTEMPT * 3, probed


@pytest.mark.parametrize("path", _REPRESENTATIVE_LEAK_PATHS)
def test_the_leak_probe_fails_when_origin_still_serves_even_if_the_edge_says_404(
    tmp_path, path: str
) -> None:
    """The false-GREEN the shipped probe produced, in the opposite direction.

    A stale cached 404 satisfies the plain fetch while the deployment STILL serves
    the file. The shipped probe (plain only) would exit 0 here — a gate that passes
    while an internal file is published. Only the cache-bypassing ORIGIN leg can
    see it.
    """
    rc, out, probed, raw = _run_leak_probe(tmp_path, origin=path)
    assert rc == 1, f"origin still serves {path} but the probe exited {rc}:\n{out}"
    assert f"{path}(origin HTTP 200)" in out, out
    assert "publicly served by the DEPLOYMENT" in out, out
    # Non-vacuity: the origin leg really was the cache-bypassing one (the edge leg
    # below stayed 404, which is why the old predicate would have passed).
    origin_leg = [u for u in raw if u.startswith(f"{path}?")]
    edge_leg = [u for u in raw if u.startswith(path) and "?" not in u]
    assert len(origin_leg) == 3 * len(LEAK_HOSTS), raw
    assert len(edge_leg) == 3 * len(LEAK_HOSTS), raw
    assert probed == _PROBES_PER_ATTEMPT * 3, probed


def test_the_leak_probe_cache_busts_the_origin_leg(tmp_path) -> None:
    """#4050: the ORIGIN truth must come from a request no edge can have cached.

    A unique query is a MISS at every edge; without it the origin leg is just
    another edge read and the probe is back to the defect this issue reports.
    """
    rc, out, _probed, raw = _run_leak_probe(tmp_path)
    assert rc == 0, out
    origin_leg = [u for u in raw if "?" in u]
    edge_leg = [u for u in raw if "?" not in u]
    assert len(origin_leg) == len(LEAK_PATHS) * len(LEAK_HOSTS), raw
    assert len(edge_leg) == len(LEAK_PATHS) * len(LEAK_HOSTS), raw
    # The edge leg is the plain URL exactly as a visitor requests it.
    assert set(edge_leg) == set(LEAK_PATHS), edge_leg
    # The origin leg carries ONE non-empty per-run nonce, on every path.
    queries = {u.split("?", 1)[1] for u in origin_leg}
    assert len(queries) == 1, queries
    (nonce,) = queries
    assert nonce, "the origin leg carried an empty query — not a cache buster"

    # Per-RUN uniqueness: a second run must not reuse the nonce (otherwise a
    # previous run's response could be replayed from an edge cache).
    other = tmp_path / "second-run"
    other.mkdir()
    _rc, _out, _p, raw2 = _run_leak_probe(other)
    nonce2 = next(u.split("?", 1)[1] for u in raw2 if "?" in u)
    assert nonce2 != nonce, "the cache-busting nonce is not unique per run"


def test_the_leak_probe_covers_both_hosts_the_project_serves(tmp_path) -> None:
    """#4050/F5: the shared Pages project serves every static asset on BOTH
    hosts, and the Cloudflare cache key includes the host — so a probe of only
    tortoise.* cannot see a stale apex copy.
    """
    rc, out, probed, _raw = _run_leak_probe(tmp_path)
    assert rc == 0, out
    full = (tmp_path / "probed_full").read_text(encoding="utf-8").split()
    hosts = {u.split("//", 1)[1].split("/", 1)[0] for u in full}
    assert hosts == {h.split("//", 1)[1] for h in LEAK_HOSTS}, hosts
    for host in LEAK_HOSTS:
        host_paths = [u.split("?", 1)[0] for u in full if u.startswith(f"{host}/")]
        assert {p[len(host) :] for p in host_paths} == set(LEAK_PATHS), host_paths
    # Non-vacuity: every host was probed on EVERY attempt (3 rewritten attempts).
    assert probed == _PROBES_PER_ATTEMPT, probed


def test_the_leak_probe_fails_closed_when_the_origin_leg_is_answered_from_cache(
    tmp_path,
) -> None:
    """#4050/F2: the cache-bypassing premise is VERIFIED per request, not assumed.

    A unique query is a MISS at every edge ONLY while the zone's cache key
    includes the query string. Under a "cache everything, ignore query string"
    rule the origin leg is another edge read, so a stale cached 404 re-passes while
    origin still serves the file — the exact #4050 false-green. The stub reports
    `cf-cache-status: HIT` on the nonce leg, so the probe must fail closed.
    """
    rc, out, _probed, raw = _run_leak_probe(tmp_path, origin_cache="HIT")
    assert rc == 1, f"a cached origin read must fail closed:\n{out}"
    assert "answered from cache" in out, out
    assert "cf-cache-status: HIT" in out, out
    assert "origin-cache-hit" in out, out
    # Non-vacuity: the stub reports HIT only on a query-carrying URL, so the read
    # that failed really was the cache-busting ORIGIN leg.
    assert any("?" in u for u in raw), raw


def test_the_leak_probe_accepts_a_dynamic_origin_read(tmp_path) -> None:
    """The predicate is "not HIT", NOT "is MISS".

    Pages assets report `cf-cache-status: DYNAMIC` even when stale, so requiring
    `MISS` would red every real deploy that actually DID reach origin. A DYNAMIC
    origin read must pass.
    """
    rc, out, _probed, _raw = _run_leak_probe(tmp_path, origin_cache="DYNAMIC")
    assert rc == 0, f"a non-HIT origin read must not fail the probe:\n{out}"


def test_the_leak_probe_fails_when_a_negative_cache_entry_masks_origin(tmp_path) -> None:
    """#4050/F7: the exact shape — origin still serves the file while the edge
    answers a cached 404.

    `STUB_CACHED_404` forces the bare leg to 404 and `STUB_SERVED` forces the
    origin leg to 200, so the shape is only catchable by the ORIGIN leg. This is
    the false-green the shipped (plain-only) probe produced.
    """
    path = LEAK_PATHS[4]
    rc, out, _probed, _raw = _run_leak_probe(tmp_path, served=path, cached_404=path)
    assert rc == 1, f"a negative cache entry masking a live origin must fail:\n{out}"
    assert f"{path}(origin HTTP 200)" in out, out
    assert "publicly served by the DEPLOYMENT" in out, out
    # Prove the SHAPE, not just the verdict: origin really was 200 and the bare
    # (edge) leg really was the cached 404.
    rows = [
        line.split(None, 1)
        for line in (tmp_path / "probed_codes").read_text(encoding="utf-8").splitlines()
    ]
    origin_codes = {code for code, u in rows if u.startswith(f"{path}?")}
    edge_codes = {code for code, u in rows if u == path}
    assert origin_codes == {"200"}, rows
    assert edge_codes == {"404"}, rows


def test_the_leak_probe_fails_closed_on_a_redirect(tmp_path) -> None:
    """#4050/F7: the 3xx arm must FAIL, not pass.

    A redirect is not a 404. `curl -sf` (the obvious spelling) treats a 3xx as a
    PASS, which would let a path that is genuinely reachable (to a login or a
    canonical host) satisfy the leak gate. The stub answers 302 on both legs.
    """
    path = LEAK_PATHS[0]
    rc, out, _probed, _raw = _run_leak_probe(tmp_path, redirect=path)
    assert rc == 1, f"a 3xx on {path} must not pass the leak check:\n{out}"
    assert f"{path}(origin HTTP 302)" in out, out
    assert "publicly served by the DEPLOYMENT" in out, out


def test_the_leak_probe_reports_every_leak_in_one_run(tmp_path) -> None:
    """The loop must CONTINUE after a leak, and the failure must name every path.

    Exiting on the first hit would report one path per re-run, so the operator
    never sees the whole exposed set — and the loop must stay reachable under
    `bash -e` to report anything at all.
    """
    rc, out, probed, _raw = _run_leak_probe(tmp_path, served=" ".join(LEAK_PATHS))
    assert rc == 1
    for path in LEAK_PATHS:
        assert f"{path}(origin HTTP 200)" in out, out
    # Every path on every attempt: the loop never short-circuits, BOTH legs run,
    # and the retry really ran to its bound (served on all legs of all attempts).
    assert probed == _PROBES_PER_ATTEMPT * 3, probed


def test_the_leak_probe_retries_because_pages_can_serve_the_previous_deploy(tmp_path) -> None:
    """Why the probe polls rather than probing once.

    Pages can briefly serve the PREVIOUS deployment after upload (the sign-in
    probe above documents the same lag). That cuts both ways: on the deploy that
    INTRODUCES this fix the previous deployment is the leaking one (a single-shot
    probe reds the fix), and on a deploy that re-introduces a leak the previous
    deployment is the clean one (a single-shot probe PASSES the regression —
    fail-open). Here the leak is visible for exactly the first attempt's two legs.
    """
    rc, out, probed, _raw = _run_leak_probe(
        tmp_path, served=LEAK_PATHS[1], served_calls=2 * len(LEAK_PATHS)
    )
    assert rc == 0, f"a leak that clears on the next attempt must not fail:\n{out}"
    assert probed == _PROBES_PER_ATTEMPT * 2, probed
    assert "::warning::" in out, "the transient was not reported at all"


def test_the_leak_probe_refuses_a_non_404_answer(tmp_path) -> None:
    """`curl -sf` — the obvious spelling — treats a 5xx as a PASS.

    A 5xx means the file could not be read back, not that it is absent, so the
    probe asserts 404 EXACTLY. This is the assertion that separates the gate from
    a one-line `curl -sf` check.
    """
    rc, out, _probed, _raw = _run_leak_probe(tmp_path, error=LEAK_PATHS[1])
    assert rc == 1, f"a 500 must not pass the leak check:\n{out}"
    assert "did not return 404 (HTTP 500)" in out, out
    assert f"{LEAK_PATHS[1]}(origin HTTP 500)" in out, out
    assert "publicly served" not in out, out


def test_the_leak_probe_fails_closed_on_a_transport_failure(tmp_path) -> None:
    """Not knowing is not the same as knowing it is fine — the same contract as
    `check_pages_bindings.main()`'s exit 2. Fail-closed on EITHER leg."""
    rc, out, probed, _raw = _run_leak_probe(tmp_path, transport_fail=True)
    assert rc == 1, f"a leak check that could not run must not pass:\n{out}"
    assert "could not verify" in out, out
    assert "origin-unverifiable" in out, out
    assert "edge-unverifiable" in out, out
    # `bash -e` must not abort the substitution: every path, BOTH legs, every attempt.
    assert probed == _PROBES_PER_ATTEMPT * 3, probed


def test_the_leak_probe_harness_exercises_the_retry_bound() -> None:
    """The harness must rewrite the bound, not merely the sleep.

    If it left `MAX_ATTEMPTS=10`, the retry cases below would take 10 rounds and
    the bound would be pinned only by a source string — the failure mode this
    file has already been caught on twice.
    """
    import inspect

    assert "MAX_ATTEMPTS=10" in _step_code(LEAK_PROBE), (
        "the shipped retry bound changed shape — update _leak_script and this test"
    )
    src = inspect.getsource(_leak_script)
    assert "MAX_ATTEMPTS=10" in src and "MAX_ATTEMPTS=3" in src
    assert "sleep 15" in src and "sleep 0" in src


# ---------------------------------------------------------------------------
# #4050: the post-deploy EDGE PURGE — the user-visible half of the fix. The probe
# above can only report that a warm edge disagrees with origin; the purge is what
# removes the stale copy. Its failure modes are the point: a purge that silently
# no-ops is the same class of bug as the probe that passes on a cached copy.
# ---------------------------------------------------------------------------


def _purge_script(tmp_path: Path) -> Path:
    """The shipped purge step, executed as written (comments stripped).

    No rewrites: the step has no retry bound, and its `exit 1` branches are the
    behaviour under test. `bash -e` — the floor; CI adds `-o pipefail`.
    """
    p = tmp_path / "purge.sh"
    p.write_text(_step_code(PURGE), encoding="utf-8")
    return p


def _run_purge(
    tmp_path: Path,
    token: str | None = "tok",
    zone: str | None = "zone-abc",
    success_false: bool = False,
    notjson: bool = False,
    transport_fail: bool = False,
) -> tuple[int, str, list[str], list[str]]:
    bin_dir = _stub_bin(tmp_path, "curl", STUB_PURGE_CURL)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_PURGE_SUCCESS_FALSE": "1" if success_false else "0",
        "STUB_PURGE_NOTJSON": "1" if notjson else "0",
        "STUB_PURGE_TRANSPORT_FAIL": "1" if transport_fail else "0",
    }
    # Explicitly control the credential env, so an ambient value on the dev machine
    # cannot make the "unset secret" case pass by accident.
    env.pop("CF_API_TOKEN", None)
    env.pop("CF_ZONE_ID", None)
    if token is not None:
        env["CF_API_TOKEN"] = token
    if zone is not None:
        env["CF_ZONE_ID"] = zone
    r = subprocess.run(
        ["bash", "-e", str(_purge_script(tmp_path))],
        capture_output=True,
        text=True,
        env=env,
    )
    urls_file = tmp_path / "purge_urls"
    payloads_file = tmp_path / "purge_payloads"
    urls = urls_file.read_text(encoding="utf-8").split() if urls_file.exists() else []
    # The `-d` payload is pretty-printed JSON (multi-line), so each call is
    # terminated by an `===END===` sentinel rather than split on whitespace.
    payloads: list[str] = []
    if payloads_file.exists():
        payloads = [
            chunk.strip()
            for chunk in payloads_file.read_text(encoding="utf-8").split("===END===")
            if chunk.strip()
        ]
    return r.returncode, r.stdout + r.stderr, urls, payloads


def test_the_purge_step_runs_between_the_deploy_and_the_leak_probe() -> None:
    """Wiring: the purge must exist and PRECEDE the probe it protects.

    A purge placed after the probe (or in another job) would leave the probe
    measuring the stale edge — the exact #4050 failure. `verify-legal` runs only
    after the `deploy` job, so another job cannot make the purge precede the probe.
    """
    names = [s.get("name", "") for s in _deploy_steps()]
    assert PURGE in names, "the post-deploy edge purge is gone (#4050)"
    assert names.index(DEPLOY) < names.index(PURGE), "the purge must run AFTER the upload"
    assert names.index(PURGE) < names.index(LEAK_PROBE), (
        "the purge must run BEFORE the leak probe, or the probe measures the stale edge"
    )


def test_the_purge_step_is_fail_closed_without_a_purge_credential(tmp_path) -> None:
    """#4050 AC4: a purge that cannot run must FAIL, not silently skip.

    The issue's premise — that the deploy job already binds CF_API_TOKEN/CF_ZONE_ID
    — is not true of a runner (those are Pages Function env vars). If the credential
    is absent the step must say so and exit non-zero: a `|| true` or a warning here
    re-opens the fail-open class this issue reports.
    """
    rc, out, urls, _payloads = _run_purge(tmp_path, token=None, zone=None)
    assert rc == 1, f"an unbound purge credential must fail the job:\n{out}"
    assert "::error::" in out, out
    assert "CF_API_TOKEN" in out and "CF_ZONE_ID" in out, out
    assert urls == [], "the purge API was called without a credential"


def test_the_purge_step_purges_the_enumerated_paths(tmp_path) -> None:
    """The step must actually POST the enumerated files to the zone's purge API."""
    rc, out, urls, payloads = _run_purge(tmp_path)
    assert rc == 0, f"a successful purge must pass:\n{out}"
    assert len(urls) == 1, urls
    assert "/zones/zone-abc/purge_cache" in urls[0], urls
    assert len(payloads) == 1, payloads
    sent = json.loads(payloads[0])["files"]
    expected = [f"{host}{p}" for host in LEAK_HOSTS for p in LEAK_PATHS]
    assert sent == expected, sent


def test_the_purge_step_cannot_be_skipped_by_an_earlier_step_failure() -> None:
    """#4050/F4: the step that REMOVES the publicly-served files must not be
    skippable.

    The commit's own rationale for `if: always()` on the leak probe applies
    verbatim here: a failing sign-in probe (or ANY earlier step) cannot
    un-publish a served internal file, and the purge reads only its secret plus
    this repo's URL enumeration — not anything the deploy step produced.
    """
    step = next(s for s in _deploy_steps() if s.get("name") == PURGE)
    assert step.get("if") == "always()", (
        "the edge purge is skippable when an earlier step fails — a failing probe "
        "would leave the removed files served from the edge"
    )


def test_the_purge_success_message_does_not_claim_eviction(tmp_path) -> None:
    """#4050/F3: the API's 200 confirms RECEIPT, not eviction.

    Cloudflare: "A successful purge request returns HTTP 200. This indicates that
    Cloudflare received the request — it does not confirm that Cloudflare cached
    the targeted content or evicted any content." The success line must say
    REQUESTED; the probe's EDGE leg is the real eviction check.
    """
    rc, out, _urls, _payloads = _run_purge(tmp_path)
    assert rc == 0, out
    assert "requested a purge" in out, out
    assert "purged " not in out, out


def _job(name: str) -> dict:
    wf = cpb.yaml.safe_load(WF_PATH.read_text(encoding="utf-8"))
    return wf["jobs"][name]


def test_the_legal_and_blog_e2e_run_even_when_the_fail_closed_purge_reds_the_deploy() -> None:
    """#4050/F6: the newly fail-closed purge (whose credential is not provisioned
    yet) must not SILENTLY skip the production legal and blog E2E on the first
    post-merge run.

    The upload step runs BEFORE the purge, so the deployed production site is
    verifiable regardless of the purge outcome — the two verification jobs carry
    `if: always()` for the same independence rationale as the leak probe. A failed
    `deploy` still reds the run.
    """
    for job_name in ("verify-legal", "verify-blog"):
        job = _job(job_name)
        assert job.get("needs") == "deploy", job_name
        assert job.get("if") == "always()", (
            f"{job_name} is skipped when the fail-closed purge reds the deploy — "
            "the production verification would silently not run"
        )


@pytest.mark.parametrize(
    ("kwargs", "label"),
    [
        ({"success_false": True}, "success:false"),
        ({"notjson": True}, "non-JSON"),
        ({"transport_fail": True}, "transport-failure"),
    ],
)
def test_the_purge_step_fails_closed_on_a_no_op(tmp_path, kwargs: dict, label: str) -> None:
    """Every shape of silent purge no-op must red the deploy (#4050 AC4)."""
    rc, out, urls, _payloads = _run_purge(tmp_path, **kwargs)
    assert rc == 1, f"{label} must fail the purge step, rc={rc}:\n{out}"
    assert "::error::" in out, out
    assert "purge FAILED" in out, out
    assert urls, "the purge API was never called"


def test_the_purge_and_the_probe_enumerate_the_same_paths() -> None:
    """One source of truth for the leak surface, on BOTH hosts.

    The purge builds a URL list and the probe builds a path list. If they drift, a
    path can be probed but never purged (the stale copy outlives the gate) or
    purged but never probed (an unverified claim). Both must equal LEAK_PATHS, for
    the same hosts (F5).
    """

    def _paths(step: str) -> list[str]:
        m = re.search(r"for p in \\\n(.*?); do", _step_code(step), re.S)
        assert m, f"{step}: path enumeration changed shape"
        return re.findall(r"/[^\s\\]+", m.group(1))

    def _hosts(step: str) -> list[str]:
        m = re.search(r"for host in \\\n(.*?); do", _step_code(step), re.S)
        assert m, f"{step}: host enumeration changed shape"
        return re.findall(r"https://[^\s\\]+", m.group(1))

    assert _paths(PURGE) == list(LEAK_PATHS), _paths(PURGE)
    assert _paths(LEAK_PROBE) == list(LEAK_PATHS), _paths(LEAK_PROBE)
    assert _hosts(PURGE) == list(LEAK_HOSTS), _hosts(PURGE)
    assert _hosts(LEAK_PROBE) == list(LEAK_HOSTS), _hosts(LEAK_PROBE)


#: Every top-level entry under `website/` and whether the Pages upload STAGES it.
#: Single-sourced from `config/pages-upload-classification.txt` — the SAME table
#: the deploy job's pre-upload preflight reads (`tools/check_pages_upload_root.py`)
#: — so the test's expectations and the deploy gate cannot drift.
#:
#: `admin/` is deliberately absent: it used to be generated into `website/` by
#: the blog-admin build step and was never tracked. #4171 moved the console to
#: the app-origin project, which stages it into `website/apps/dashboard/dist/admin/`
#: — so this upload never sees an `admin/` tree at all now.
_WEBSITE_TOP_LEVEL_STAGED = cpur.load_classification(UPLOAD_CLASSIFICATION_PATH)


def _rsync_filter_rules(code: str) -> list[tuple[str, str]]:
    """Every `--include='…'` / `--exclude='…'` rule in a shipped shell run block, in order."""
    return re.findall(r"--(include|exclude)='([^']*)'", code)


def _rsync_exclude_patterns(code: str) -> list[str]:
    """Every `--exclude='…'` value in a shipped shell run block."""
    return re.findall(r"--exclude='([^']*)'", code)


def _rsync_is_excluded(rules: list[tuple[str, str]], name: str, is_dir: bool) -> bool:
    """First-match rsync include/exclude semantics for a TOP-LEVEL entry."""
    for kind, pattern in rules:
        if _rsync_pattern_matches(pattern, name, is_dir):
            return kind == "exclude"
    return False


def _rsync_pattern_matches(pattern: str, name: str, is_dir: bool) -> bool:
    """rsync exclude semantics for a TOP-LEVEL entry.

    The rules that matter for this step's patterns:
      * a trailing `/` matches directories only;
      * a leading `/` anchors the pattern to the transfer root, so `/apps/` does
        NOT match a nested `x/apps/`;
      * a pattern with NO internal `/` matches the BASENAME at any depth, so
        `*.md` and `node_modules/` match top-level entries too.

    Matching the anchored literal only — the old probe — misses an unanchored
    `--exclude='consent.js'`, which rsync DOES apply and which drops the consent
    banner + PostHog init (M22), and `--exclude='*.xml'`, which drops both public
    sitemaps (M23).
    """
    dir_only = pattern.endswith("/")
    pat = pattern.rstrip("/")
    if dir_only and not is_dir:
        return False
    if pat.startswith("/"):
        # Anchored at the transfer root: only a root-level entry can match, and a
        # remaining `/` would be a sub-path this helper does not model.
        return "/" not in pat[1:] and fnmatch.fnmatchcase(name, pat[1:])
    return fnmatch.fnmatchcase(name, pat)


def test_the_conventional_sitemap_entry_point_stays_public() -> None:
    """#11615: `website/sitemap.xml` must stay `public`, at the upload ROOT.

    `test_every_top_level_entry_under_website_is_classified` only requires the table and
    the deploy step's `--exclude` list to AGREE, and `_expected_public` derives its
    expectation FROM the table — so flipping `public sitemap.xml` to `excluded` and adding
    a matching `--exclude='/sitemap.xml'` is green in every gate while the deploy stops
    staging the file and `https://premiselabs.co/sitemap.xml` 404s again: precisely the
    regression #11615 exists to fix. This pins the VALUE, not the agreement.

    Same residual `tests/test_onboarding_variants.py` (`test_9660_…`) closed for `skills`,
    for the same reason: a table-derived expectation cannot detect the table changing.
    """
    assert _WEBSITE_TOP_LEVEL_STAGED.get("sitemap.xml") is True, (
        "website/sitemap.xml is not classified `public` — every crawler, SEO tool and "
        "Search Console box probes /sitemap.xml first, so an excluded row IS the 404 "
        "that opened #11615")
    patterns = _rsync_exclude_patterns(_step_code(DEPLOY))
    matched = [p for p in patterns if _rsync_pattern_matches(p, "sitemap.xml", False)]
    assert not matched, (
        f"the deploy step excludes the conventional sitemap entry point ({matched}) — "
        "/sitemap.xml would 404 after deploy (#11615)")


def test_every_top_level_entry_under_website_is_classified() -> None:
    """The enumeration acceptance criterion, made executable.

    #3620 required the publicly served set to be *decided*, not inherited. The
    deploy step decides it with a DENYLIST, so a new top-level entry is uploaded
    unless it is excluded. This test makes the decision forced instead of silent:
    adding `website/internal/` fails here until it is classified. The table is
    single-sourced from `config/pages-upload-classification.txt` — the same file
    the deploy preflight reads.
    """
    unclassified, stale = cpur.compare(
        cpur.tracked_top_level(), _WEBSITE_TOP_LEVEL_STAGED
    )
    assert not unclassified, (
        "a top-level entry under website/ is not classified — an unclassified "
        "entry is staged for public upload unless the deploy step excludes it "
        f"(#3620): {unclassified}"
    )
    assert not stale, (
        f"a classification row names a path that no longer exists (#3620): {stale}"
    )

    # Non-vacuity: the table must carry both answers, or it pins nothing.
    assert any(_WEBSITE_TOP_LEVEL_STAGED.values()), "no entry is classified public"
    assert not all(_WEBSITE_TOP_LEVEL_STAGED.values()), "no entry is classified excluded"

    # Every entry classified NOT staged must actually be matched by a shipped
    # `--exclude`, and every public entry must NOT be — otherwise this table is a
    # claim, not a pin. Patterns are evaluated with rsync semantics (basename
    # match when unanchored), not an anchored-substring probe: an unanchored
    # `--exclude='consent.js'` or `--exclude='*.xml'` really does drop the file.
    rules = _rsync_filter_rules(_step_code(DEPLOY))
    for name, staged in _WEBSITE_TOP_LEVEL_STAGED.items():
        is_dir = (REPO / "website" / name).is_dir()
        excluded = _rsync_is_excluded(rules, name, is_dir)
        assert excluded != staged, (
            f"{name} is classified {'public' if staged else 'excluded'} but the "
            f"deploy step {'excludes' if excluded else 'does not exclude'} it "
            f"(rules: {rules})"
        )


def test_the_upload_root_preflight_runs_before_the_deploy() -> None:
    """The deploy job must RUN the classification check before it stages/upload.

    Without this step the ratchet is only a post-merge detector: a push adding an
    unclassified top-level entry would publish it and only red afterwards (#3620).
    """
    steps = _deploy_steps()
    names = [s.get("name", "") for s in steps]
    check = next(
        (s for s in steps if "check_pages_upload_root.py" in (s.get("run") or "")), None
    )
    assert check is not None, (
        "the deploy job does not run tools/check_pages_upload_root.py — an "
        "unclassified top-level entry would be uploaded on a green deploy (#3620)"
    )
    assert names.index(check["name"]) < names.index(DEPLOY), (
        "the classification check must run BEFORE the upload"
    )


def _upload_preflight_script(tmp_path: Path) -> Path:
    """The shipped upload-root preflight run block with ONLY the checker path
    rewritten to a stub on `PATH` — exactly as `_preflight_script` does for the
    sibling binding preflight. The `bash -e` semantics are left as shipped, so
    the checker's exit code is what aborts the step."""
    step = next(s for s in _deploy_steps() if s.get("name") == UPLOAD_PREFLIGHT)
    rewritten = _strip_bash_comments(step["run"]).replace(
        "python3 tools/check_pages_upload_root.py", "check_upload_stub"
    )
    assert "check_upload_stub" in rewritten, (
        "the upload-root checker invocation was not substituted"
    )
    p = tmp_path / "upload_preflight.sh"
    p.write_text(rewritten, encoding="utf-8")
    return p


def _run_upload_preflight(tmp_path: Path, exits: str) -> tuple[int, str, int]:
    """Run the shipped upload-root preflight under `bash -e` with the checker
    replaced by the recording stub (reuses `STUB_CHECKER`)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stem = tmp_path / "check_upload_stub_impl"
    stem.write_text(STUB_CHECKER, encoding="utf-8")
    stem.chmod(0o755)
    stub = bin_dir / "check_upload_stub"
    stub.write_text(f'#!/bin/bash\nexec "{stem}"\n', encoding="utf-8")
    stub.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_EXITS": exits,
    }
    r = subprocess.run(
        ["bash", "-e", str(_upload_preflight_script(tmp_path))],
        capture_output=True,
        text=True,
        env=env,
    )
    calls_file = tmp_path / "checker_calls"
    calls = int(calls_file.read_text()) if calls_file.exists() else 0
    return r.returncode, r.stdout + r.stderr, calls


@pytest.mark.parametrize(("exits", "want_rc"), [("0", 0), ("1", 1), ("2", 2)])
def test_the_upload_root_preflight_actually_invokes_the_checker(
    tmp_path, exits: str, want_rc: int
) -> None:
    """The anti-neutering assertion for the deploy gate.

    `test_the_upload_root_preflight_runs_before_the_deploy` only compares a
    substring + step index; it never EXECUTES the step. So the whole deploy-time
    classification gate could be turned into a no-op with the suite green:

        run: python3 tools/check_pages_upload_root.py || true
        run: echo 'python3 tools/check_pages_upload_root.py'
        run: python3 tools/check_pages_upload_root.py || exit 0

    Each leaves the substring in place. This test runs the shipped block and
    proves (a) the checker was ACTUALLY invoked and (b) its non-zero exits
    (1 = unclassified/stale, 2 = could-not-determine) abort the step. It is the
    execution-based counterpart of `test_the_preflight_actually_invokes_the_checker`,
    for the one gate this PR adds.
    """
    rc, out, calls = _run_upload_preflight(tmp_path, exits)
    assert calls == 1, (
        "the upload-root preflight never invoked the checker — replacing the "
        "invocation with `echo` leaves every source-level string in place (#3620)"
    )
    assert "STUB_CHECKER_INVOKED:1" in out
    assert rc == want_rc, f"checker exit {exits} must propagate, rc={rc} want={want_rc}\n{out}"


def test_the_deploy_gate_and_the_tests_read_the_same_classification() -> None:
    """One source of truth for the reviewed table.

    The deploy step invokes `check_pages_upload_root.py` with NO arguments, so
    the tool's `DEFAULT_CLASSIFICATION` IS the deploy gate's table, while the
    ratchet above validates `UPLOAD_CLASSIFICATION_PATH`. Repointing either
    constant at a rival table (e.g. one with `consent.js` flipped to `excluded`)
    left the whole suite green while the deploy gate checked an UNREVIEWED set —
    so the two must be the same file, and the step must not override it (#3620).
    """
    assert cpur.DEFAULT_CLASSIFICATION == UPLOAD_CLASSIFICATION_PATH, (
        "tools/check_pages_upload_root.py's DEFAULT_CLASSIFICATION and the "
        "ratchet's UPLOAD_CLASSIFICATION_PATH are different files — the deploy "
        "gate would validate a table the tests never reviewed"
    )
    code = _step_code(UPLOAD_PREFLIGHT)
    assert "--classification" not in code, (
        "the deploy step overrides the classification table, so the tool's "
        "DEFAULT_CLASSIFICATION (the file the ratchet pins) would no longer "
        "govern what the deploy gate checks"
    )


def test_the_upload_root_preflight_reports_an_unclassified_entry() -> None:
    """The deploy gate must red on a new entry, and not on a known one."""
    table = cpur.load_classification(UPLOAD_CLASSIFICATION_PATH)
    tracked = cpur.tracked_top_level()
    unclassified, stale = cpur.compare(tracked | {"brand-new-internal"}, table)
    assert unclassified == ["brand-new-internal"]
    assert stale == []
    # A row whose path no longer exists on disk is stale and must fail too.
    _unclassified, stale = cpur.compare(tracked - {"consent.js"}, table)
    assert stale == ["consent.js"]


def test_the_upload_root_preflight_fails_closed_on_a_malformed_table(tmp_path) -> None:
    """A malformed row is a configuration error, not an unclassified path — it
    must raise rather than be silently skipped into a vacuous comparison."""
    bad = tmp_path / "bad.txt"
    bad.write_text("maybe thing\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected"):
        cpur.load_classification(bad)


def test_the_inert_wranglerignore_is_gone() -> None:
    """`website/.wranglerignore` excluded nothing.

    Wrangler's Pages upload path uses a hardcoded IGNORE_LIST and reads no ignore
    file (verified four ways in #3620, including a live 200 on the file itself).
    A config file that appears to enforce a security property but does not is
    worse than no config file — it stops people from checking. The enforced
    mechanism is now the staged upload (deploy step) plus the 404 assertions
    (leak probe), both executed above.
    """
    assert not (REPO / "website" / ".wranglerignore").exists(), (
        "website/.wranglerignore is back — wrangler never reads it, so it claims "
        "a protection that does not exist (#3620)"
    )


# ---------------------------------------------------------------------------
# #4054: the BFF moved onto the `tortoise-dashboard` Pages project, so the
# binding gate now covers TWO projects.
#
# The dashboard had 0 env vars and 0 D1 bindings when the move landed. Without
# these assertions the gate would still report green for `premise-labs` while
# the app's every /auth/* request 503'd — the #3616 outage with a different
# project name in it.
# ---------------------------------------------------------------------------

#: The env vars the dashboard Functions actually READ, recovered from source by
#: `rg -n 'env\.[A-Z_]+' website/apps/dashboard/functions/`.
_BFF_ENV_RE = re.compile(r"\benv\.([A-Z][A-Z0-9_]*)")


def _env_names_read_by_the_bff() -> set[str]:
    root = REPO / "website" / "apps" / "dashboard" / "functions"
    names: set[str] = set()
    for path in sorted(root.rglob("*.ts")):
        names |= set(_BFF_ENV_RE.findall(path.read_text(encoding="utf-8")))
    return names


def test_the_manifest_declares_both_projects() -> None:
    """Well-formedness for BOTH projects (task requirement (c)).

    Each project must carry a name, a non-empty binding list and at least one
    required binding — otherwise `evaluate` would be vacuous for that project
    and the gate would report success without asserting anything.
    """
    projects = _manifest()["projects"]
    assert [p["project"] for p in projects] == ["premise-labs", "tortoise-dashboard"]
    for project in projects:
        assert project["bindings"], project["project"]
        assert any(
            b.get("kind", "required") == "required" for b in project["bindings"]
        ), f"{project['project']} declares no required binding"


def test_tortoise_dashboard_declares_every_env_var_the_moved_bff_reads() -> None:
    """The manifest must be derived from the CODE, not from a guess.

    `website/apps/dashboard/functions/` moved off `premise-labs`; the manifest
    has to name every env var those Functions read, or a 503 ships green. This
    scans the source and fails if the code reads a var the manifest omits.
    """
    project = _project("tortoise-dashboard")
    declared = {b["name"] for b in project["bindings"]}
    read = _env_names_read_by_the_bff()
    # ASSETS is a Pages built-in (the static-asset fetcher); it is never a
    # user-configured binding and must not be demanded in the manifest.
    read -= {"ASSETS"}
    assert read, "no env vars found in the dashboard Functions — the scan is broken"
    assert read <= declared, (
        "the dashboard Functions read env vars the manifest does not declare: "
        f"{sorted(read - declared)}"
    )
    # The moved BFF is useless without the D1 store, and it must be a D1 binding
    # (a same-named KV namespace is not the session store the code opens).
    assert "SESSIONS" in declared
    sessions = next(b for b in project["bindings"] if b["name"] == "SESSIONS")
    assert sessions["type"] == "d1_databases"
    assert sessions["kind"] == "required"


def test_tortoise_dashboard_missing_sessions_is_reported_as_a_failure() -> None:
    """Task requirement (a): a missing required binding on the NEW project fails.

    This is the project's own #3616 shape — it had ZERO D1 bindings when the
    BFF moved onto it.
    """
    project = _project("tortoise-dashboard")
    configs = _complete_configs(project)
    for envname in ("production", "preview"):
        configs[envname].pop("d1_databases", None)
    missing_required, _ = cpb.evaluate(project, configs)
    assert "tortoise-dashboard:production:d1_databases:SESSIONS" in missing_required
    assert "tortoise-dashboard:preview:d1_databases:SESSIONS" in missing_required


def test_tortoise_dashboard_missing_bff_env_var_fails_the_gate() -> None:
    """Every required env var on the new project reds it on its own.

    `API_ORIGIN` is the proxy's configuration; without it /api/v1/* answers
    `503 proxy_not_configured` on a green deploy.
    """
    project = _project("tortoise-dashboard")
    for name in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "API_ORIGIN"):
        configs = _without(_complete_configs(project), "production", "env_vars", name)
        missing_required, _ = cpb.evaluate(project, configs)
        assert f"tortoise-dashboard:production:env_vars:{name}" in missing_required


def test_tortoise_dashboard_present_bindings_pass() -> None:
    """Task requirement (b): a fully-bound NEW project passes."""
    project = _project("tortoise-dashboard")
    missing_required, _ = cpb.evaluate(project, _complete_configs(project))
    assert missing_required == []


def test_the_dashboard_job_has_a_binding_preflight_that_gates_the_deploy() -> None:
    """Wiring: the dashboard job must RUN the check, with the right project, and
    BEFORE the upload.

    A check defined in another job (or after the deploy) is a reader's comfort,
    not a gate. `--project tortoise-dashboard` is asserted so a copy-paste of the
    premise-labs step — which would report green for the wrong project — fails
    here.
    """
    steps = _dashboard_steps()
    names = [s.get("name", "") for s in steps]
    assert DASHBOARD_PREFLIGHT in names, "the dashboard binding preflight is gone"
    assert DASHBOARD_DEPLOY in names
    assert names.index(DASHBOARD_PREFLIGHT) < names.index(DASHBOARD_DEPLOY), (
        "the dashboard binding check must run BEFORE the upload"
    )
    step = next(s for s in steps if s.get("name") == DASHBOARD_PREFLIGHT)
    code = _strip_bash_comments(step["run"])
    assert "tools/check_pages_bindings.py" in code
    assert "config/required-bindings.yml" in code
    assert "--project tortoise-dashboard" in code
    # A gate that cannot fail is worthless: no `|| true`, no continue-on-error.
    assert step.get("continue-on-error") is not True
    assert "|| true" not in code
    env = step.get("env") or {}
    assert "CLOUDFLARE_API_TOKEN" in env
    assert env.get("CLOUDFLARE_ACCOUNT_ID")


def test_the_marketing_preflight_is_scoped_to_premise_labs() -> None:
    """The two surfaces stay independent: the not-yet-configured dashboard must
    not block the marketing deploy (#4054)."""
    code = _step_code(PREFLIGHT)
    assert "--project premise-labs" in code


def test_the_blog_admin_console_is_built_and_staged_by_the_dashboard_job() -> None:
    """#4171: the console ships with the app-origin project, staged into dist/admin/.

    The gate Function reads `/admin/index.html` from ASSETS, and ASSETS for the
    `tortoise-dashboard` project is `website/apps/dashboard/dist/` — so the build
    output must land there, and it must land BEFORE the deploy step.
    """
    steps = _dashboard_steps()
    names = [s.get("name", "") for s in steps]
    build = "Build blog admin SPA (vite) → stage into dist/admin/ (#4171)"
    assert build in names, "the dashboard job no longer builds the blog admin SPA"
    assert names.index(build) < names.index(DASHBOARD_DEPLOY), (
        "the console must be staged BEFORE the dashboard deploy"
    )
    code = _strip_bash_comments(next(s for s in steps if s.get("name") == build)["run"])
    assert "website/apps/blog-admin" in code
    assert "../dashboard/dist/admin" in code, (
        "the console is not staged into the app project's dist/ — the gate's ASSETS read would 404"
    )
    assert "npm run build" in code


def test_the_marketing_job_no_longer_builds_the_blog_admin_console() -> None:
    """#4171: the console left the marketing origin — its build must not linger.

    Two producers staging the same SPA into different projects is how the old
    tortoise.*/admin copy silently came back, and the staging denylist test above
    would still pass (the file simply would not be in this upload).
    """
    names = [s.get("name", "") for s in _deploy_steps()]
    assert not any("blog admin SPA" in n for n in names), (
        "the marketing deploy job still builds the blog admin SPA"
    )


def test_the_onboarding_parity_check_guards_the_dashboard_job_only() -> None:
    """#2691: the check guards the DASHBOARD's skills mirror, so it must fail the
    dashboard job — not the marketing deploy.

    The failure it prevents, named: the check lived in `deploy`, so a parity
    break (the onboarding SKILL.md and its dashboard mirror disagreeing) failed
    the premise-labs marketing deploy instead of the dashboard that consumed the
    mirror. That is the coupling the issue reports, and it is the same class as
    `test_the_marketing_job_no_longer_builds_the_blog_admin_console` above — a
    step guarding one surface must not sit in the other surface's job.
    """
    assert ONBOARDING_PARITY not in [s.get("name", "") for s in _deploy_steps()], (
        "the onboarding parity check is back in the marketing `deploy` job — it "
        "blocks the landing deploy for a dashboard-mirror failure (#2691)"
    )
    dashboard = _dashboard_steps()
    names = [s.get("name", "") for s in dashboard]
    assert ONBOARDING_PARITY in names, "the onboarding parity check disappeared"
    assert names.index(ONBOARDING_PARITY) < names.index(DASHBOARD_DEPLOY), (
        "the mirror must be checked BEFORE the upload that publishes it"
    )
    # The BUILD is what copies `public/` into `dist/`, so a check placed after
    # it would publish the very mirror the step guards. Pin the build, not just
    # the upload.
    assert names.index(ONBOARDING_PARITY) < names.index("Build dashboard (vite)"), (
        "the mirror must be checked BEFORE the build that stages public/ into dist/"
    )
    # The check's substance is its three assertions; a step that kept only its
    # name would still pass the placement checks above.
    code = _strip_bash_comments(
        next(s for s in dashboard if s.get("name") == ONBOARDING_PARITY)["run"]
    )
    assert "test -s website/setup.md" in code
    assert (
        "test ! -e website/apps/dashboard/public/skills/tortoise-onboarding/SKILL.md"
        in code
    ), "the deleted mirror absence assertion is gone"
    assert "! test -e" not in code, (
        "a shell `!` prefix is exempt from bash errexit, so the absence check "
        "would silently pass when the retired mirror exists"
    )
    assert (
        "website/apps/dashboard/public/_redirects" in code
        and "https://premiselabs\\.co/setup\\.md" in code
    ), "the 301 redirect assertion is gone"
    assert "website/apps/dashboard/public/install-tortoise-skills.sh" in code


def test_the_onboarding_staging_step_fails_under_bash_e_when_the_mirror_exists(
    tmp_path: Path,
) -> None:
    """The mirror absence check must actually red the step under the runner's `bash -e`.

    `! test -e …` is exempt from errexit, so a present mirror left the step
    green and published the retired onboarding file. Execute the shipped run
    block so only the command's real exit status can pass it.
    """
    step = next(s for s in _dashboard_steps() if s.get("name") == ONBOARDING_PARITY)
    script = tmp_path / "staging.sh"
    script.write_text(step["run"], encoding="utf-8")

    setup = tmp_path / "website" / "setup.md"
    setup.parent.mkdir(parents=True, exist_ok=True)
    setup.write_text("---\nname: setup\n---\nbody\n", encoding="utf-8")
    public = tmp_path / "website" / "apps" / "dashboard" / "public"
    public.mkdir(parents=True, exist_ok=True)
    (public / "_redirects").write_text(
        "/skills/tortoise-onboarding/SKILL.md  https://premiselabs.co/setup.md  301\n",
        encoding="utf-8",
    )
    (public / "install-tortoise-skills.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    clean = subprocess.run(
        ["bash", "-e", str(script)], cwd=str(tmp_path), capture_output=True, text=True
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr

    mirror = public / "skills" / "tortoise-onboarding" / "SKILL.md"
    mirror.parent.mkdir(parents=True, exist_ok=True)
    mirror.write_text("old mirror\n", encoding="utf-8")
    bad = subprocess.run(
        ["bash", "-e", str(script)], cwd=str(tmp_path), capture_output=True, text=True
    )
    assert bad.returncode != 0, (
        "the retired mirror exists but the staging step still exited 0 \u2014 the "
        "`! test -e` errexit exemption is back"
    )


def _dashboard_preflight_script(tmp_path: Path) -> Path:
    """The shipped dashboard preflight with the same benign rewrites as the
    premise-labs one: checker -> stub, pip -> no-op, sleep -> 0."""
    step = next(s for s in _dashboard_steps() if s.get("name") == DASHBOARD_PREFLIGHT)
    rewritten = (
        step["run"]
        .replace("python3 tools/check_pages_bindings.py", "check_stub")
        .replace("python3 -m pip install --quiet 'pyyaml==6.0.3'", ":")
        .replace("sleep 10", "sleep 0")
    )
    assert "check_stub" in rewritten, "the checker invocation was not substituted"
    assert "exit $rc" in rewritten, "the preflight no longer propagates its exit code"
    p = tmp_path / "dashboard_preflight.sh"
    p.write_text(rewritten, encoding="utf-8")
    return p


@pytest.mark.parametrize(
    ("exits", "want_rc", "want_calls"),
    [
        ("0 0 0", 0, 1),   # configured dashboard: one call, passes
        ("1 1 1", 1, 3),   # a REQUIRED binding is absent -> the deploy is blocked
        ("2 2 0", 0, 3),   # transient API failure -> retry saves the deploy
        ("2 2 2", 2, 3),   # API down -> fail closed with the right code
    ],
)
def test_the_dashboard_preflight_shell_behaves_correctly(
    tmp_path, exits: str, want_rc: int, want_calls: int
) -> None:
    """Anti-neutering, execution-based: the dashboard gate must ACTUALLY invoke
    the checker and propagate its non-zero exit.

    Replacing the invocation with `echo`, or appending `|| true`, leaves every
    source-level string in place. Only executing the shipped block catches it —
    and the step's ONLY job is to fail the deploy.
    """
    rc, out, calls = _run_checker_script(
        tmp_path, _dashboard_preflight_script(tmp_path), exits
    )
    assert calls == want_calls, f"exits={exits!r} calls={calls} want={want_calls}\n{out}"
    assert "STUB_CHECKER_INVOKED:1" in out
    assert rc == want_rc, f"exits={exits!r} rc={rc} want={want_rc}\n{out}"


def test_a_duplicate_project_is_rejected(tmp_path) -> None:
    """Two entries for one project would check the same Cloudflare project twice
    and silently drop the second's bindings."""
    p = tmp_path / "m.yml"
    p.write_text(
        "projects:\n"
        "  - project: a\n    bindings:\n"
        "      - name: X\n        kind: required\n        type: env_vars\n"
        "        envs: [production]\n"
        "  - project: a\n    bindings:\n"
        "      - name: Y\n        kind: required\n        type: env_vars\n"
        "        envs: [production]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate project"):
        cpb.load_manifest(p)


def test_a_project_without_a_name_is_rejected(tmp_path) -> None:
    p = tmp_path / "m.yml"
    p.write_text(
        "projects:\n  - bindings:\n"
        "      - name: X\n        kind: required\n        type: env_vars\n"
        "        envs: [production]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing a `project` name"):
        cpb.load_manifest(p)


def test_an_empty_projects_list_is_rejected(tmp_path) -> None:
    p = tmp_path / "m.yml"
    p.write_text("projects: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty list of projects"):
        cpb.load_manifest(p)


def test_a_second_project_with_no_required_binding_is_rejected(tmp_path) -> None:
    """Per-project validation: a project whose bindings are all `recommended`
    would exit 0 forever — a gate that cannot fail, scoped to one project."""
    p = tmp_path / "m.yml"
    p.write_text(
        "projects:\n"
        "  - project: a\n    bindings:\n"
        "      - name: X\n        kind: required\n        type: env_vars\n"
        "        envs: [production]\n"
        "  - project: b\n    bindings:\n"
        "      - name: Y\n        kind: recommended\n        type: env_vars\n"
        "        envs: [production]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no binding is marked"):
        cpb.load_manifest(p)


# ---------------------------------------------------------------------------
# #3522: the D1 session store's read-after-write precondition.
#
# THE INVARIANT. The session store is correct only while every read reaches the
# PRIMARY. D1 read replication is inert until code calls the Sessions API:
#
#   "To use read replication, you must use the D1 Sessions API, otherwise all
#    queries will continue to be executed only by the primary database."
#   — developers.cloudflare.com/d1/best-practices/read-replication/
#
# A `withSession("first-unconstrained")` read may be served by a replica that has
# not caught up — and the read that must not lag is `createSession` -> the very
# next request (`getSession` / `resolveSession` / `getAccessTokenForSession`).
# A replica miss reads as "no session", which the BFF must answer 401: the
# browser is told it is signed out, the stale branch clears the arriving token,
# and the sign-in revokes itself — the #3485 mechanism (F10).
#
# The CAS *writes* are not at risk (D1 routes writes to the primary regardless),
# so the exposure is entirely on the read leg. See
# `docs/engineering/auth/d1-session-store.md` §3.
#
# WHY A STATIC GATE. The deployment half — read replication stays disabled for
# `tortoise-sessions` — is a platform setting with no repo-visible
# representation. This is the code-visible half, and it is the half a diff can
# break: enabling replication alone changes nothing, while adding a session-API
# read is exactly what would turn a lagging replica into a sign-out.
#
# NON-VACUITY. A gate that scans nothing passes, so the scan must also prove it
# saw real D1 usage (the pattern `test_no_legacy_token_path.py` also follows).
# ---------------------------------------------------------------------------

#: The D1 Sessions API, in both spellings the docs and a diff produce. Matching
#: `withSession` as an identifier plus a call paren catches `db.withSession(`,
#: `db . withSession (`, and `db["withSession"]`-style lookups in a call.
_D1_SESSIONS_API_RE = re.compile(r"withSession")

#: A prepared statement — the D1 API this codebase DOES use.
_D1_PREPARE_RE = re.compile(r"\.prepare\s*\(")

#: Directories that are not source (a vendored bundle or a build output must not
#: decide a source gate's verdict — nor make it slow).
_SCAN_SKIP_DIRS = frozenset({"node_modules", "dist", ".wrangler", "vendor"})


def _website_ts_sources() -> list[Path]:
    """Every `.ts` under `website/` that is source, not a build artifact."""
    out: list[Path] = []
    for path in sorted((REPO / "website").rglob("*.ts")):
        rel = path.relative_to(REPO / "website")
        if _SCAN_SKIP_DIRS & set(rel.parts):
            continue
        out.append(path)
    return out


def test_no_d1_sessions_api_is_used() -> None:
    """#3522 §3: nothing may opt a read into the D1 Sessions API.

    The session store depends on read-after-write (a just-created handle must be
    readable on the next request) and on revocation being observed immediately.
    Both are properties of the PRIMARY. A replica-served read turns either into
    "no session" -> 401 -> the #3485 sign-in loop.
    """
    offenders = [
        path.relative_to(REPO).as_posix()
        for path in _website_ts_sources()
        if _D1_SESSIONS_API_RE.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "the D1 Sessions API is used in source, which routes reads to a read "
        f"replica and breaks read-after-write for the session store: {offenders}. "
        "Reads in this store must reach the primary — drop the session API, or "
        "constrain EVERY session to `first-primary` and update "
        "docs/engineering/auth/d1-session-store.md §3 together with this gate "
        "(#3522)."
    )


def test_the_d1_sessions_api_scan_is_not_vacuous() -> None:
    """A gate that always passes is not a gate.

    Asserts the scan actually covered the BFF: a plausible number of `.ts`
    sources were read AND real D1 usage was seen in more than one of them. If a
    directory move or a broken glob emptied the scan set, this fails loudly
    instead of reporting clean.
    """
    sources = _website_ts_sources()
    assert len(sources) >= 40, (
        f"the D1 scan read only {len(sources)} .ts files under website/ — the "
        "scan set is broken, so its clean verdict means nothing"
    )
    d1_sites = []
    for path in sources:
        text = path.read_text(encoding="utf-8")
        if "SESSIONS" in text and _D1_PREPARE_RE.search(text):
            d1_sites.append(path.relative_to(REPO).as_posix())
    assert len(d1_sites) >= 2, (
        "the D1 scan found the `SESSIONS` binding used with a prepared statement "
        f"in only {len(d1_sites)} files ({d1_sites}) — the session store's own "
        "reads are no longer visible to this scan, so it could not have detected "
        "a Sessions-API read"
    )


# ── #9680: the IndexNow post-deploy gates ─────────────────────────────────
# Each asserts the DEPLOYED half of a capability whose repo half is pinned by
# `tests/test_blog_indexnow.py`. They belong in this file because the failure mode
# is a deploy that stops serving the artifact — and because a gate whose REMOVAL
# is invisible is the #7751 defect one level up (the tracker recorded IndexNow as
# shipped while `/<key>.txt` answered 404 for weeks and nothing failed). So each
# run block is EXECUTED here against a stub `curl`, not string-matched.
INDEXNOW_PROBE = "Post-deploy — the IndexNow key file and notify route are live (#9680)"
#: #9680: the hop the publish console actually crosses. `app.premiselabs.co` is
#: the `tortoise-dashboard` Pages project, so this step belongs to
#: `deploy-dashboard` — `test_the_indexnow_proxy_gate_is_the_dashboard_jobs`
#: pins that, and it is the same rule as
#: `test_the_onboarding_parity_check_guards_the_dashboard_job_only` (#2691): a
#: step guarding one surface must not sit in the other surface's job.
INDEXNOW_PROXY_PROBE = (
    "Post-deploy — the app-origin IndexNow proxy answers its session gate (#9680)"
)

#: The artifacts that quote the steps by name to send a reader to them. A rename
#: must red here rather than leave one of them pointing at a step that no longer
#: exists — the provenance defect `tests/test_blog_indexnow.py`'s docstring was
#: amended for in this same change.
_INDEXNOW_PROBE_QUOTERS = (
    REPO / "docs" / "blog-authoring.md",
    REPO / "tests" / "test_blog_indexnow.py",
)

_INDEXNOW_MODULE_REL = "website/functions/blog/_shared/indexnow.ts"
_INDEXNOW_KEY = "0123456789abcdef0123456789abcdef"
#: ⛔ THE HOST THE GATE MUST PROBE (#11976 review F3): the one the IndexNow ENDPOINT
#: is handed, not merely one that also serves the file. `_shared/indexnow.ts` derives
#: `host`/`keyLocation` from the submitted url (the COMPANY origin since #11765), and
#: the endpoint resolves `keyLocation` against that declared host — so the proof of
#: ownership has to sit on `premiselabs.co`. Every assertion below compares against
#: this constant, and it is deliberately a LITERAL rather than something read back
#: out of the workflow: reading the step's own value would make the pin agree with
#: whatever the step says, which is the self-referential shape these tests exist to
#: refuse.
INDEXNOW_KEY_HOST = "https://premiselabs.co"

#: The module fixture the step resolves the key from. The script runs with `cwd`
#: set to this temp tree, so the step's own relative path reads THIS file — which
#: is what lets the extractor cases be driven without touching the repo.
_INDEXNOW_MODULE_OK = (
    "// header\n"
    f'export const INDEXNOW_KEY = "{_INDEXNOW_KEY}";\n'
    'export const INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow";\n'
)


def _dashboard_step_code(name: str) -> str:
    step = next(s for s in _dashboard_steps() if s.get("name") == name)
    return _strip_bash_comments(step["run"])


def _indexnow_fixture(
    tmp_path: Path, code: str, module_text: str, write_module: bool = True
) -> Path:
    """Write `code` (with only the benign retry rewrites) and the module fixture.

    Rewrites, both benign: 10/5 attempts -> 2 and `sleep 10` -> `sleep 0`, so the
    retry cases run fast. The control flow under test — the `|| curl_rc=$?` /
    `|| proxy=000` guards, the per-attempt predicate, every `exit 1` arm and the
    error text — is untouched; the REAL bounds are pinned separately on the
    shipped text by the two `*_is_blocking` / `*_is_the_dashboard_jobs` tests.
    """
    rewritten = (
        code.replace("seq 1 10", "seq 1 2")
        .replace("seq 1 5", "seq 1 2")
        .replace("sleep 10", "sleep 0")
    )
    assert "seq 1 2" in rewritten, "the retry bounds were not rewritten"
    assert "sleep 10" not in rewritten, "a sleep was left in the executed copy"
    if write_module:
        module = tmp_path / _INDEXNOW_MODULE_REL
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(module_text, encoding="utf-8")
    script = tmp_path / "indexnow.sh"
    script.write_text(rewritten, encoding="utf-8")
    return script


#: A key-file GET on two legs (origin with a per-run `?cb=` nonce, then the
#: canonical URL the endpoint is handed), one POST per hop (the marketing origin's
#: Function, the app origin's BFF proxy), and the edge's own answer for an
#: unmatched path. Every answer is an env var so a test can break exactly one of
#: them — including ONE leg of the key file, which is what makes the two-leg
#: probe falsifiable.
STUB_INDEXNOW_CURL = r"""#!/bin/bash
out= hdr= fmt= url=
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift 2;;
    -D) hdr=$2; shift 2;;
    -w) fmt=$2; shift 2;;
    -m) shift 2;;
    -X) shift 2;;
    -H) shift 2;;
    -d) shift 2;;
    -s|-S|-sS|-f|--fail) shift;;
    *) url=$1; shift;;
  esac
done
printf '%s\n' "$url" >> "$STUB_DIR/calls"
n=$(wc -l < "$STUB_DIR/calls" | tr -d ' ')
if [ "${STUB_FAIL_FIRST:-0}" != "0" ] && [ "$n" -le "${STUB_FAIL_FIRST}" ]; then
  echo 'curl: (7) Failed to connect to host' >&2
  printf '000'
  exit 7
fi
# exit 0 having written `000` (a mid-stream reset): a status of 000 is not only a
# non-zero curl exit, and the step's arm covers both.
if [ "${STUB_ZERO:-0}" != "0" ]; then
  printf '000'
  exit 0
fi
code=200
ctype="${STUB_CTYPE}"
cache="${STUB_CACHE:-DYNAMIC}"
body=""
path="${url%%\?*}"          # the origin leg carries ?cb=<nonce>
query=""
[ "$path" != "$url" ] && query="nonce"
key="${path##*/}"; key="${key%.txt}"
case "$path" in
  *app.premiselabs.co*notify-publish)
    code="${STUB_PROXY_CODE}"; body="${STUB_PROXY_BODY}";;
  *tortoise.premiselabs.co*notify-publish)
    if [ "${STUB_GATE_FAIL:-0}" != "0" ]; then
      echo 'curl: (7) Failed to connect to host' >&2
      printf '000'
      exit 7
    fi
    code="${STUB_GATE_CODE}"; body="${STUB_GATE_BODY}";;
  *.txt)
    if [ "$query" = "nonce" ]; then
      code="${STUB_GET_CODE}"
      case "${STUB_BODY_MODE}" in
        key) body="$key";;
        newline) body="$key
";;
        # SAME LENGTH, WRONG KEY: a rotated key is also 32 lowercase hex, so this
        # is the shape that a length-only comparison certifies.
        other32) body="deadbeefdeadbeefdeadbeefdeadbeef";;
        other) body="not-the-key";;
      esac
      # A transient bad 200 on the FIRST attempt only: an HTML error document at
      # 200. The shipped loop must retry it, not accept it (and not break on it).
      if [ "${STUB_BAD_FIRST}" = "1" ] && [ "$n" = "1" ]; then
        ctype="text/html; charset=utf-8"; body='<!doctype html><title>oops</title>'
      fi
    else
      # A knob for the edge leg ALONE: `STUB_FAIL_FIRST` is call-count based, so
      # the origin leg always fails first and the edge transport arm was
      # unreachable from here (and therefore unverified).
      if [ "${STUB_EDGE_FAIL:-0}" != "0" ]; then
        echo 'curl: (7) Failed to connect to host' >&2
        printf '000'
        exit 7
      fi
      code="${STUB_EDGE_CODE:-${STUB_GET_CODE}}"
      case "${STUB_EDGE_BODY_MODE:-${STUB_BODY_MODE}}" in
        key) body="$key";;
        newline) body="$key
";;
        other32) body="deadbeefdeadbeefdeadbeefdeadbeef";;
        other) body="not-the-key";;
      esac
    fi;;
  *) code=405;;
esac
[ -n "$out" ] && printf '%s' "$body" > "$out"
if [ -n "$hdr" ]; then
  printf 'HTTP/2 %s\r\ncontent-type: %s\r\ncf-cache-status: %s\r\n\r\n' "$code" "$ctype" "$cache" > "$hdr"
fi
case "$fmt" in *http_code*) printf '%s' "$code";; esac
exit 0
"""


def _run_indexnow_gate(
    tmp_path: Path,
    get_code: str = "200",
    ctype: str = "text/plain; charset=utf-8",
    body_mode: str = "key",
    gate_code: str = "401",
    gate_body: str = '{"error":"unauthorized","message":"Session expired or not an admin"}',
    fail_first: int | bool = False,  # a COUNT: 99 fails every attempt
    module_text: str = _INDEXNOW_MODULE_OK,
    cache: str = "DYNAMIC",
    edge_code: str = "",
    edge_body_mode: str = "",
    edge_fail: bool = False,
    gate_fail: bool = False,
    zero: bool = False,
    bad_first: bool = False,
    cwd: Path | None = None,
) -> tuple[int, str, list[str]]:
    """Run the shipped marketing-origin gate; return (rc, output, urls requested).

    `cwd=REPO` runs it against the SHIPPED module instead of the fixture — the one
    mode in which the real `sed` extractor and the real constant are exercised
    together (`test_the_shipped_extractor_reads_the_shipped_constant`).
    """
    bin_dir = _stub_bin(tmp_path, "curl", STUB_INDEXNOW_CURL)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_GET_CODE": get_code,
        "STUB_CTYPE": ctype,
        "STUB_BODY_MODE": body_mode,
        "STUB_GATE_CODE": gate_code,
        "STUB_GATE_BODY": gate_body,
        "STUB_PROXY_CODE": "401",
        "STUB_PROXY_BODY": '{"error":"not_signed_in"}',
        # a COUNT, not a flag: `99` fails EVERY attempt, which is the only arm
        # that leaves the `-D` header file empty and so the only one that can see
        # a header read that dies under `pipefail` (see the dead-origin test).
        "STUB_FAIL_FIRST": "0" if fail_first is False else str(int(fail_first)),
        "STUB_CACHE": cache,
        "STUB_EDGE_CODE": edge_code,
        "STUB_EDGE_BODY_MODE": edge_body_mode,
        "STUB_EDGE_FAIL": "1" if edge_fail else "0",
        "STUB_GATE_FAIL": "1" if gate_fail else "0",
        "STUB_ZERO": "1" if zero else "0",
        "STUB_BAD_FIRST": "1" if bad_first else "0",
    }
    script = _indexnow_fixture(
        tmp_path, _step_code(INDEXNOW_PROBE), module_text, write_module=cwd is None
    )
    r = subprocess.run(
        # `-eo pipefail`, NOT `-e`: GitHub Actions runs a `run:` body under
        # `bash --noprofile --norc -eo pipefail`, and the difference is load-bearing
        # here — a `grep|tail|tr` inside the step exits 1 on "no matching header",
        # which under `-e` alone is harmless and under `pipefail` aborts the step
        # before its retry can run (the review that found this ran both shells:
        # `-e` → retried and passed, `-eo pipefail` → rc=1 after ONE request, no
        # `::error::`). A harness that models the weaker shell cannot see that.
        ["bash", "-eo", "pipefail", str(script)],
        cwd=cwd or tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    calls_file = tmp_path / "calls"
    calls = calls_file.read_text(encoding="utf-8").split() if calls_file.exists() else []
    return r.returncode, r.stdout + r.stderr, calls


def _run_indexnow_proxy(
    tmp_path: Path,
    proxy_code: str = "401",
    proxy_body: str = '{"error":"not_signed_in"}',
    # a COUNT (`99` fails EVERY attempt) — a bool could only ever express "one
    # blip", which the retry absorbs, so the step's transport-failure arm was
    # unreachable from here.
    fail_first: int | bool = False,
) -> tuple[int, str, list[str]]:
    """Run the shipped app-origin proxy gate; return (rc, output, urls requested)."""
    bin_dir = _stub_bin(tmp_path, "curl", STUB_INDEXNOW_CURL)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
        "STUB_GET_CODE": "200",
        "STUB_CTYPE": "text/plain",
        "STUB_BODY_MODE": "key",
        "STUB_GATE_CODE": "401",
        "STUB_GATE_BODY": '{"error":"unauthorized"}',
        "STUB_PROXY_CODE": proxy_code,
        "STUB_PROXY_BODY": proxy_body,
        # a COUNT, not a flag: `99` fails EVERY attempt, which is the only arm
        # that leaves the `-D` header file empty and so the only one that can see
        # a header read that dies under `pipefail` (see the dead-origin test).
        "STUB_FAIL_FIRST": "0" if fail_first is False else str(int(fail_first)),
    }
    script = _indexnow_fixture(
        tmp_path, _dashboard_step_code(INDEXNOW_PROXY_PROBE), _INDEXNOW_MODULE_OK
    )
    r = subprocess.run(
        ["bash", "-eo", "pipefail", str(script)],  # the shell Actions actually uses
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    calls_file = tmp_path / "calls"
    calls = calls_file.read_text(encoding="utf-8").split() if calls_file.exists() else []
    return r.returncode, r.stdout + r.stderr, calls


def test_each_indexnow_step_cleans_up_its_scratch_dir() -> None:
    """A per-run scratch dir that is never removed is a slow leak on a self-hosted
    runner — and `$D` exists precisely to stop concurrent lanes sharing `/tmp`, so
    leaving it behind undoes half of what it was added for."""
    for code, name in (
        (_step_code(INDEXNOW_PROBE), "deploy"),
        (_dashboard_step_code(INDEXNOW_PROXY_PROBE), "deploy-dashboard"),
    ):
        assert 'D="${RUNNER_TEMP:-/tmp}/' in code, f"{name}: no per-run scratch dir"
        assert 'trap \'rm -rf "$D"\' EXIT' in code, f"{name}: the scratch dir is never removed"


def test_the_indexnow_gate_polls_and_is_blocking() -> None:
    """A gate that cannot fail anything is the #7751 defect one level up.

    `deploy` is the job whose failure fails the workflow, and this step carries no
    `continue-on-error` — the property the advisory `verify-blog` job lacks. The
    polling bounds are asserted here, on the SHIPPED text, because the executed
    copies rewrite them to keep the tests fast.
    """
    steps = _deploy_steps()
    names = [s.get("name", "") for s in steps]
    assert INDEXNOW_PROBE in names, "the IndexNow post-deploy gate is gone"
    assert names.index(INDEXNOW_PROBE) > names.index(DEPLOY), (
        "the gate must run AFTER the upload — before it, it would be testing the "
        "previous deployment"
    )
    step = steps[names.index(INDEXNOW_PROBE)]
    assert not step.get("continue-on-error"), (
        "the gate must not be advisory: `continue-on-error` would make a red here a "
        "red job on a green run, which is what #7751's months of silent 404s look like"
    )
    assert step.get("if") == "always()", (
        "`if: always()` is what keeps a failing earlier probe from MASKING this one"
    )
    code = _step_code(INDEXNOW_PROBE)
    assert "seq 1 10" in code, "the key-file retry bound is gone (a single-shot probe reds on propagation)"
    assert "seq 1 5" in code, "the notify-route retry bound is gone"
    assert "sleep 10" in code, "the retry sleeps are gone — the bound would burn through instantly"


def test_the_indexnow_proxy_gate_is_the_dashboard_jobs() -> None:
    """#2691: the app-origin hop guards the DASHBOARD's surface, so it must fail
    the dashboard job — not the marketing deploy.

    The failure it prevents, named: `app.premiselabs.co` is the
    `tortoise-dashboard` Pages project and the two jobs carry no `needs:` between
    them on purpose, so a proxy break asserted from `deploy` would block the
    unrelated marketing deploy while the dashboard's own job stayed green — the
    coupling `test_the_onboarding_parity_check_guards_the_dashboard_job_only`
    was written for.
    """
    assert INDEXNOW_PROXY_PROBE not in [s.get("name", "") for s in _deploy_steps()], (
        "the app-origin probe is back in the marketing `deploy` job — a dashboard "
        "break would block the landing deploy (#2691)"
    )
    steps = _dashboard_steps()
    names = [s.get("name", "") for s in steps]
    assert INDEXNOW_PROXY_PROBE in names, "the app-origin IndexNow probe is gone"
    assert names.index(INDEXNOW_PROXY_PROBE) > names.index(DASHBOARD_DEPLOY), (
        "the probe must run AFTER the dashboard upload — before it, it would test "
        "the previous deployment"
    )
    step = steps[names.index(INDEXNOW_PROXY_PROBE)]
    assert not step.get("continue-on-error"), "the app-origin probe must not be advisory"
    assert step.get("if") == "always()", (
        "`if: always()` is what keeps a failing earlier dashboard step from MASKING "
        "this probe"
    )
    code = _dashboard_step_code(INDEXNOW_PROXY_PROBE)
    assert "seq 1 5" in code, "the app-origin retry bound is gone"
    assert "sleep 10" in code, "the retry sleeps are gone — the bound would burn through instantly"
    assert '"not_signed_in"' in code, (
        "the body assertion is gone — a bare 401 cannot tell the proxy's own gate "
        "from a catch-all/edge refusal, which is the whole point of the probe"
    )


def test_the_indexnow_gates_are_named_by_every_artifact_that_quotes_them() -> None:
    """The doc and the unit suite both send a reader to these steps BY NAME.

    Whitespace is normalised on both sides: a Markdown/docstring line WRAP inside
    a step name is a legitimate reflow, and a pin that red on it would be pushed
    back rather than obeyed. A renamed step still reds.
    """
    for path in _INDEXNOW_PROBE_QUOTERS:
        text = " ".join(path.read_text(encoding="utf-8").split())
        for step in (INDEXNOW_PROBE, INDEXNOW_PROXY_PROBE):
            assert " ".join(step.split()) in text, (
                f"{path.relative_to(REPO)} points a reader at an IndexNow deploy step "
                f"that does not exist ({step!r}) — either it was renamed or the "
                "pointer is stale"
            )


def test_the_indexnow_gate_passes_when_the_surface_is_correct(tmp_path) -> None:
    rc, out, calls = _run_indexnow_gate(tmp_path)
    assert rc == 0, out
    # Non-vacuity: it must have read BOTH key-file legs and the marketing hop.
    origin = [c for c in calls if c.startswith(f"{INDEXNOW_KEY_HOST}/{_INDEXNOW_KEY}.txt?cb=")]
    assert origin, f"the cache-bypassing ORIGIN leg was never requested: {calls}"
    # ⛔ THE HOST IS PART OF THE CLAIM (#11976 review F3). Pointing the gate back at
    # `tortoise.premiselabs.co` leaves both legs green while the apex — the host the
    # endpoint is told to verify — could stop serving the file, and the publish
    # handler fails OPEN, so nothing else would red. This assertion is what reds on
    # that revert.
    assert f"{INDEXNOW_KEY_HOST}/{_INDEXNOW_KEY}.txt" in calls, (
        f"the canonical URL the IndexNow endpoint is handed was never requested: {calls}"
    )
    assert any("tortoise.premiselabs.co" in c and c.endswith("notify-publish") for c in calls), calls
    # #2691, executably: the marketing gate must not touch the dashboard's origin
    # at all — that surface is asserted by `deploy-dashboard`.
    assert not [c for c in calls if "app.premiselabs.co" in c], calls
    assert "::error::" not in out, out


@pytest.mark.parametrize(
    "argv,needle",
    [
        ({"get_code": "404"}, "is not served by the deployment"),
        # A 5xx on the static key file is an outage, not a missing file (#3485).
        # The needle must be a phrase of THIS arm: "NOT evidence the key file is
        # gone" is also in the transport arm's message, so it could not see the
        # outage arm being widened to swallow `5xx`.
        ({"get_code": "520"}, "an origin/edge outage or rate limit"),
        ({"get_code": "429"}, "or rate limit"),
        ({"body_mode": "newline"}, "must contain the key and NOTHING else"),
        ({"body_mode": "other"}, "must contain the key and NOTHING else"),
        # The BODY TEXT is pinned separately from the byte COUNT, on both legs: a
        # rotated key is also 32 lowercase hex, so 'same length, wrong key' is the
        # desync a length-only comparison would certify.
        ({"body_mode": "other32"}, "must contain the key and NOTHING else"),
        ({"ctype": "text/html"}, "is not text/plain"),
        # #4050/#9680: an edge-cached answer certifies the PREVIOUS deployment, so
        # the origin leg must be able to notice it answered from cache.
        ({"cache": "HIT"}, "was answered from CACHE"),
        # Leg 2 is what the endpoint actually fetches: origin-correct is not enough,
        # and BOTH of its halves are pinned (count and text).
        ({"edge_code": "404"}, "not serving the key file"),
        ({"edge_code": "522"}, "an edge outage or rate limit"),
        # `000` on the edge leg alone: STUB_ZERO zeroes both legs, so the origin arm
        # exits first and this alternative was unreachable — deleting `|000` from
        # the edge arm left the suite green.
        ({"edge_code": "000"}, "an edge transport failure"),
        # A rate limit is a provider condition, not a delivery fault.
        ({"edge_code": "429"}, "an edge outage or rate limit"),
        ({"edge_body_mode": "other"}, "at the EDGE"),
        ({"edge_body_mode": "other32"}, "at the EDGE"),
        ({"edge_body_mode": "newline"}, "at the EDGE"),
        ({"gate_code": "405"}, "did not refuse an anonymous caller"),
        ({"gate_body": '{"error":"not_signed_in"}'}, "did not refuse an anonymous caller"),
        # A provider blip is NOT "the route is gone" (#3485) — the message must
        # say so, or the operator hunts a Function that was never deleted.
        (
            # a phrase unique to THIS arm: the `503*` catch-all below would satisfy
            # a bare "could not verify" even if this arm were deleted.
            {"gate_code": "503", "gate_body": '{"error":"unavailable","message":"try later"}'},
            "admin lookup outage",
        ),
        (
            {"gate_code": "503", "gate_body": '{"error":"not_configured"}'},
            "required Pages binding is missing",
        ),
        # An UNRECOGNISED 503 — an edge/platform 503, an empty body, an HTML error
        # page — is the same #3485 class as the two named ones and must not be
        # reported as "did not refuse an anonymous caller": that sends an operator
        # hunting a deleted Function during a provider outage. The status-only
        # fallback used to say exactly that.
        ({"gate_code": "503", "gate_body": ""}, "could not verify"),
        (
            {"gate_code": "503", "gate_body": "<html><body>503</body></html>"},
            "an outage, not a missing route",  # unique to the 503* catch-all
        ),
        # A transport failure never reached the route: it must not be reported as
        # "did not refuse an anonymous caller" (the blip-as-broken-route mistake).
        ({"gate_code": "000"}, "could not verify"),
        # And neither did a 5xx that the two NAMED bodies do not cover — the app
        # origin's step handled the whole class and this one did not.
        ({"gate_code": "502", "gate_body": ""}, "could not verify"),
        ({"gate_code": "504", "gate_body": "<html>gateway timeout</html>"}, "could not verify"),
        ({"gate_code": "521"}, "could not verify"),
        # a Cloudflare rate limit is a provider condition, not a broken route
        ({"gate_code": "429"}, "or rate limit, not a missing route"),
    ],
)
def test_the_indexnow_gate_fails_for_each_broken_surface(tmp_path, argv: dict, needle: str) -> None:
    """Every arm independently reds the deploy, and says which one broke."""
    rc, out, _calls = _run_indexnow_gate(tmp_path, **argv)
    assert rc == 1, f"{argv} should have red the gate, got rc={rc}:\n{out}"
    assert "::error::" in out, out
    assert needle in out, out
    # Non-vacuity made structural rather than incidental: "could not verify" must
    # never arrive with the sentence that blames the surface (a case arm can grow a
    # second echo, and a presence-only assertion would not notice).
    if "could not verify" in needle or needle in {
        "NOT evidence the key file is gone",
        "an edge outage or rate limit",
        "an edge transport failure",
        "an outage, not a missing route",
        "admin lookup outage",
    }:
        # The outage arms must never arrive with the sentence that blames the
        # surface — for the key-file rows too, which cannot reach the POST probe.
        assert "did not refuse an anonymous caller" not in out, out
        assert "is not served by the deployment" not in out, out
        assert "not serving the key file" not in out, out


@pytest.mark.parametrize(
    "argv,needle",
    [
        # With the route deleted the POST is answered 405 with an EMPTY body
        # (measured; a GET on this host is an honest 404, #3523) — so a status-only
        # check would red there. These two are what the body assertion adds: a 401
        # for the WRONG reason, and (hardening) a widened fallback answering 200
        # with the SPA shell.
        ({"proxy_code": "405", "proxy_body": ""}, "did not answer the proxy's session gate"),
        ({"proxy_code": "200", "proxy_body": "<!doctype html>"}, "did not answer the proxy's session gate"),
        # a 401 for the WRONG reason — the handler's own body, not the proxy's
        (
            {"proxy_body": '{"error":"unauthorized","message":"Session expired"}'},
            "did not answer the proxy's session gate",
        ),
        # the proxy's own session-store path (#3485): could not verify, not "gone"
        (
            {"proxy_code": "503", "proxy_body": '{"error":"session_store_unavailable"}'},
            "the proxy's session store",  # unique: the 5xx arm also says "could not verify"
        ),
        # A deterministic 500 is the one 5xx where "re-run" is not the answer.
        ({"proxy_code": "500", "proxy_body": "boom"}, "next suspect"),
        # ANY 5xx is the same class. An exact `503)` arm let 502/504 (origin down)
        # and Cloudflare's 520-522/524 fall through to the arm that blames the route.
        ({"proxy_code": "502", "proxy_body": "<html>bad gateway</html>"}, "could not verify"),
        ({"proxy_code": "504", "proxy_body": ""}, "could not verify"),
        ({"proxy_code": "521", "proxy_body": "<html>origin down</html>"}, "could not verify"),
        ({"proxy_code": "429", "proxy_body": "rate limited"}, "could not verify"),
    ],
)
def test_the_indexnow_proxy_gate_fails_for_each_broken_surface(
    tmp_path, argv: dict, needle: str
) -> None:
    rc, out, calls = _run_indexnow_proxy(tmp_path, **argv)
    assert rc == 1, f"{argv} should have red the proxy gate, got rc={rc}:\n{out}"
    assert "::error::" in out, out
    assert needle in out, out
    if "could not verify" in needle or needle in {
        "the proxy's session store",
        "next suspect",
        "or rate limit",
    }:
        assert "did not answer the proxy's session gate" not in out, out
    assert any("app.premiselabs.co" in c and c.endswith("notify-publish") for c in calls), calls


def test_the_indexnow_proxy_gate_passes_when_the_route_answers(tmp_path) -> None:
    rc, out, calls = _run_indexnow_proxy(tmp_path)
    assert rc == 0, out
    assert [c for c in calls if "app.premiselabs.co" in c and c.endswith("notify-publish")], calls
    # Non-vacuity: it must NOT claim more than it proves. The admin gate is the
    # marketing hop's; this one proves the route is there.
    assert "session gate" in out, out
    assert "::error::" not in out, out


def test_the_indexnow_gate_retries_a_transport_blip_instead_of_failing(tmp_path) -> None:
    """Under `bash -e` a bare `$(curl …)` aborts the step on the first blip.

    The `|| curl_rc=$?` guard is what keeps the retry reachable, and the call
    count is what proves it: a guard that dropped the error would still exit 0
    here with ONE request, i.e. a probe that never retried.
    """
    rc, out, calls = _run_indexnow_gate(tmp_path, fail_first=True)
    assert rc == 0, out
    origin = [
        c for c in calls if f"/{_INDEXNOW_KEY}.txt?cb=" in c
    ]
    assert len(origin) == 2, f"the transport blip did not retry: {calls}"


def test_the_indexnow_gate_retries_a_bad_200_instead_of_accepting_it(tmp_path) -> None:
    """The per-attempt predicate is what makes a transient bad 200 retryable.

    Pins the ONE property the whole-predicate break has that a `code = 200` break
    lacks — and it is the opposite direction from the obvious guess: a stopped
    deploy is defeated by the nonce, not by this predicate (the previous
    deployment answers 200 with a CORRECT body too). What this buys is that a
    200 whose type/body is wrong — an error document served at 200, a cache rule
    pinning an HTML copy — is not accepted on the first attempt. With
    `if [ "$code" = "200" ]; then break; fi` the loop stops on that attempt and
    the ctype arm then reds the deploy for a propagation blip.
    """
    rc, out, calls = _run_indexnow_gate(tmp_path, bad_first=True)
    assert rc == 0, out
    origin = [c for c in calls if f"/{_INDEXNOW_KEY}.txt?cb=" in c]
    assert len(origin) == 2, f"a bad 200 was accepted on the first attempt: {calls}"


def test_the_indexnow_proxy_gate_diagnoses_a_dead_route_instead_of_blaming_it(tmp_path) -> None:
    """Every proxy attempt blips: an outage, not a missing route.

    `deploy-dashboard` is a blocking job and its `000)` arm is the ONLY thing that
    distinguishes "the origin never answered" from "the route is gone" — two
    failures with opposite fixes. It was unreachable from this harness while
    `fail_first` was a bool, so a mutation deleting the arm would have left the
    suite green.
    """
    rc, out, calls = _run_indexnow_proxy(tmp_path, fail_first=99)
    assert rc == 1, out
    assert "::error::" in out, out
    assert "could not verify" in out, f"a transport failure blamed the route: {out!r}"
    assert "did not answer the proxy's session gate" not in out, out
    assert calls, "nothing was requested"


def test_the_shipped_extractor_reads_the_shipped_constant(tmp_path) -> None:
    """The real `sed` must read the real constant — not just a fixture.

    Every other executed case writes `_shared/indexnow.ts` into a temp tree, so
    the extractor is only ever exercised against a shape this suite controls. An
    edit to the SHIPPED file that the regex cannot read (a type annotation, a
    `as const`, a reflow) would then keep the whole local suite green and red
    main's next deploy post-merge with `EXTRACTOR fault`. The independent oracle
    is the key file the deploy uploads (`website/<key>.txt`), which is what the
    served bytes must equal — so a wrong extraction cannot agree with it.
    """
    served = sorted(
        p
        for p in (REPO / "website").glob("*.txt")
        if re.fullmatch(r"[a-f0-9]{32}", p.stem)
    )
    assert len(served) == 1, f"expected exactly one served IndexNow key file, got {served}"
    served_key = served[0].stem
    rc, out, calls = _run_indexnow_gate(tmp_path, cwd=REPO)
    assert rc == 0, out
    assert f"{INDEXNOW_KEY_HOST}/{served_key}.txt" in calls, (
        "the shipped extractor did not resolve the constant the deploy serves — "
        f"expected {served_key}.txt, requested {[c for c in calls if c.endswith('.txt')]}"
    )


def test_the_indexnow_proxy_gate_retries_a_transport_blip_instead_of_failing(tmp_path) -> None:
    """Same guard, same trap, on the dashboard hop (`|| proxy=000`)."""
    rc, out, calls = _run_indexnow_proxy(tmp_path, fail_first=True)
    assert rc == 0, out
    assert len(calls) == 2, f"the transport blip did not retry: {calls}"


def test_the_indexnow_gate_reads_the_constant_not_an_example_above_it(tmp_path) -> None:
    """An example of the constant quoted ABOVE it must not be what is read.

    The fixture is a COMMENTED-OUT previous declaration — the shape a rotation
    actually leaves behind, and the one that discriminates the `^export const`
    anchor: an unanchored pattern still matches `// export const INDEXNOW_KEY =
    "…"`, and a 32-hex example passes the length/hex validation, so the gate would
    then verify `deadbeef….txt` and report the failure as a DEPLOY fault — exactly
    what the `EXTRACTOR fault` arms exist to prevent.

    (A block comment with the declaration at column 0 would defeat the anchor as
    well, because `sed` has no comment awareness; that shape is not claimed, so it
    is not asserted here.)
    """
    module = (
        '// export const INDEXNOW_KEY = "deadbeefdeadbeefdeadbeefdeadbeef";\n'
        f'export const INDEXNOW_KEY = "{_INDEXNOW_KEY}";\n'
    )
    rc, out, calls = _run_indexnow_gate(tmp_path, module_text=module)
    assert rc == 0, out
    requested = [c for c in calls if c.endswith(".txt")]
    assert requested == [f"{INDEXNOW_KEY_HOST}/{_INDEXNOW_KEY}.txt"], requested


def test_the_indexnow_gate_diagnoses_a_dead_origin_instead_of_aborting_silently(tmp_path) -> None:
    """Every attempt blips: the step must SAY so, not die in a pipeline.

    GitHub Actions runs `run:` under `bash -eo pipefail`. A `grep | head | tr` after
    the loop exits 1 when the `-D` header file is empty — which is exactly what a
    transport blip leaves behind — so under `pipefail` the step aborted on the first
    line after the loop: no echo, no `::error::`, an empty log, and the operator
    left with a red deploy and nothing to act on (measured by the review that found
    it: `bash -e` → retried and passed, `bash -eo pipefail` → rc=1 after ONE request).
    The header reads are single-process `awk` for this reason: awk exits 0 on no
    match, so "no header" reaches the `exit 1` arms that name it.
    """
    rc, out, calls = _run_indexnow_gate(tmp_path, fail_first=99)
    assert rc == 1, out
    assert "::error::" in out, f"the step died without a diagnosis: {out!r}"
    assert "could not verify" in out, out
    assert "is not served by the deployment" not in out, (
        f"a transport failure was reported as a deploy fault: {out!r}"
    )
    assert "curl-failed" in out, out
    assert calls, "nothing was requested"


def test_the_indexnow_gate_reports_an_extractor_fault_when_the_checkout_is_empty(tmp_path) -> None:
    """No `website/` tree (a failed checkout under `if: always()`) is OUR fault.

    This is the arm that makes the extractor's `|| true` load-bearing rather than
    decorative: without it, `sed` on an absent file exits 2, `pipefail` propagates
    that through `| head -1`, and `set -e` kills the step before the `EXTRACTOR
    fault` message — the one message written for this case — can print.
    """
    empty = tmp_path / "empty-checkout"
    empty.mkdir()
    rc, out, calls = _run_indexnow_gate(tmp_path, cwd=empty)
    assert rc == 1, out
    assert "EXTRACTOR fault" in out, f"no diagnosis for an absent source file: {out!r}"
    assert calls == [], f"an unreadable constant still made requests: {calls}"


def test_the_indexnow_gate_reports_an_extractor_fault_without_touching_the_site(tmp_path) -> None:
    """A reflowed constant is OUR fault, and must not be reported as a deploy fault.

    The failure message is the operator's only diagnosis, so it names the fault
    and states that nothing about the deployed site was checked — and no request
    is made at all, because the key is what forms the URL.
    """
    module = f'export const INDEXNOW_KEY =\n  "{_INDEXNOW_KEY}";\n'
    rc, out, calls = _run_indexnow_gate(tmp_path, module_text=module)
    assert rc == 1, out
    assert "EXTRACTOR fault" in out, out
    assert "is not served" not in out, f"an extractor fault blamed the deploy: {out}"
    assert calls == [], f"an unreadable constant still made requests: {calls}"


def test_the_indexnow_gate_diagnoses_an_unreachable_edge_instead_of_blaming_delivery(
    tmp_path,
) -> None:
    """Origin 200, edge unreachable: a re-run, not a cache-rule hunt.

    The edge leg is the URL the endpoint actually fetches, so a wrong status there
    IS a delivery fault — but a transport failure is not, and the two need
    different operators. `STUB_EDGE_FAIL` fails the second leg only; before that
    knob existed this arm could not be executed by any test.
    """
    rc, out, calls = _run_indexnow_gate(tmp_path, edge_fail=True)
    assert rc == 1, out
    assert "could not verify" in out, out
    assert "at the EDGE" in out, out
    assert "not serving the key file" not in out, f"an outage blamed delivery: {out!r}"
    assert len(calls) > 1, f"the edge leg was never attempted: {calls}"


def test_the_notify_hop_transport_failure_surfaces_curl_itself(tmp_path) -> None:
    """The key-file arm prints `curl said: …`; the POST hops must not be quieter.

    curl's stderr is the only datum that says WHY nothing completed (DNS, TLS, a
    reset), and both POST legs were sending it to /dev/null.
    """
    rc, out, calls = _run_indexnow_gate(tmp_path, gate_fail=True)
    assert rc == 1, out
    assert "could not verify" in out, out
    assert "curl: (7)" in out, f"curl's own diagnosis was discarded: {out!r}"
    assert "did not refuse an anonymous caller" not in out, out
    assert calls, "nothing was requested"


def test_the_indexnow_gate_diagnoses_a_zero_status_as_an_outage(tmp_path) -> None:
    """`000` with curl exiting 0 must not read as "the file is not served".

    A mid-stream reset can finish with status 000 and exit code 0, so keying the
    outage arm on `curl-failed*` alone leaves that shape blaming the deployment.
    """
    rc, out, calls = _run_indexnow_gate(tmp_path, zero=True)
    assert rc == 1, out
    assert "could not verify" in out, out
    assert "is not served by the deployment" not in out, f"an outage blamed the deploy: {out!r}"
    assert calls, "nothing was requested"


@pytest.mark.parametrize(
    "module,needle",
    [
        # The two constant-VALIDATION arms. Both are load-bearing in the same way:
        # a value that is not 32 lowercase hex is not a key an engine will accept,
        # and — the reason they exist — a request made with it fails at the endpoint
        # and gets reported as a DEPLOY fault, sending the operator to debug a site
        # that is fine.
        (
            'export const INDEXNOW_KEY = "A7C41F0E9B2D63584E1C0AF7D3B925E6";\n',
            "not lowercase hex",
        ),
        (
            'export const INDEXNOW_KEY = "a7c41f0e9b2d63584e1c0af7d3b925e6dead";\n',
            "36 characters",
        ),
        # Uppercase hex would ALSO pass a [0-9a-z] anchor check, so the case is a
        # real shape rather than a hypothetical one.
    ],
)
def test_the_indexnow_gate_validates_the_constant_before_it_requests_anything(
    tmp_path, module: str, needle: str
) -> None:
    """A syntactically readable but INVALID constant is an EXTRACTOR fault too."""
    rc, out, calls = _run_indexnow_gate(tmp_path, module_text=module)
    assert rc == 1, out
    assert "EXTRACTOR fault" in out, out
    assert needle in out, out
    assert "is not served" not in out, f"an extractor fault blamed the deploy: {out}"
    assert calls == [], f"an invalid constant still made requests: {calls}"
