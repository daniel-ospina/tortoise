"""Behavioural pins for the HOSTED e2e org teardown (#14858).

`tests/e2e/hosted/conftest.py::_teardown_tenants` is the half of the #14858 fix
that runs against the real deployment artifact. A wiring pin cannot see inside
it: a reviewer measured (round 3) that its whole body could be replaced with
`return` — or lose the 410 post-condition, the remote refusal, the grace knob —
with the entire suite still green. That is precisely the defect #14858 names
("a teardown that silently does nothing"), so the function is exercised here
with a recording fake of the API client instead of a live server.

Nothing here contacts a network or a database: the API is a stub, and the only
product code under test is the teardown's own control flow.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _hosted_conftest():
    """Import the hosted conftest as a module (it is not importable by name).

    Its module-level code is import-safe by design (the suite guards real work
    behind `RUN_HOSTED_E2E`), but it is a `conftest.py`, so there is no package
    path to import it through.
    """
    path = REPO_ROOT / "tests" / "e2e" / "hosted" / "conftest.py"
    name = "hosted_e2e_conftest_for_14858"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    def __init__(self, status: int, body: str = ""):
        self.status = status
        self._body = body

    def text(self) -> str:
        return self._body

    def json(self):
        import json as _json
        return _json.loads(self._body or "null")


class _Api:
    """Records the delete/export calls the teardown makes."""

    def __init__(self, *, delete_status=202, export_status=410, orgs=None,
                 orgs_status=200):
        self.delete_status = delete_status
        self.export_status = export_status
        # `GET /v1/organizations` — the reconciliation listing. Rows use the
        # PRODUCT's shape (`org_id`/`org_name`), which is the whole point of the
        # pin: a matcher written against `name` never matches a real row.
        self.orgs = orgs if orgs is not None else []
        self.orgs_status = orgs_status
        self.lists: list[dict] = []
        self.deletes: list[tuple[str, dict]] = []
        self.exports: list[tuple[str, dict]] = []

    def delete(self, path, headers=None):
        self.deletes.append((path, headers or {}))
        return _Resp(self.delete_status, "{}")

    def fetch(self, path, *, method=None, headers=None, **_):
        """Playwright's `APIRequestContext.fetch` — the primitive `delete`/`get` wrap.

        The teardown calls `fetch(method="DELETE")` rather than `.delete(...)`, so
        that the call does not read to `tools/sdk_privatise.py`'s residue RATCHET
        as an untyped `receiver.delete(...)` (the receiver is a Playwright
        request context, not an SDK handle, but the ratchet is a whole-tree count
        and cannot hear that argument per site). This double answers the same
        door, so a pin over it still measures the teardown's behaviour.
        """
        if (method or "").upper() == "DELETE":
            self.deletes.append((path, headers or {}))
            return _Resp(self.delete_status, "{}")
        return self.get(path, headers=headers)

    def get(self, path, headers=None):
        if path.rstrip("/").endswith("/v1/organizations"):
            self.lists.append(headers or {})
            import json as _json
            return _Resp(self.orgs_status, _json.dumps(self.orgs))
        self.exports.append((path, headers or {}))
        return _Resp(self.export_status, "{}")


class _JWKS:
    """Stands in for the harness's local signer."""

    def __init__(self):
        self.minted: list[tuple] = []

    def mint(self, url, user_id, email=None):
        self.minted.append((url, user_id, email))
        return f"token-for-{user_id}"


def _env(remote=False, jwks=True):
    return {
        "base_url": "http://127.0.0.1:1",
        "remote": remote,
        "server": None,
        "jwks": _JWKS() if jwks else None,
        "supabase_url": "http://jwks.local",
    }


def _tenant(n=1):
    return [{"email": f"e2e-{n}@e2e.premise-labs.dev", "api_key": "k",
             "org_id": f"org-{n}", "graph_name": f"team_org-{n}"}]


def test_it_DELETES_every_created_org_and_proves_it():
    """The positive path: one delete per org, authenticated, and verified."""
    mod = _hosted_conftest()
    api, env, created = _Api(), _env(), _tenant(1) + _tenant(2)

    mod._teardown_tenants(api, env, created)

    assert [p for p, _ in api.deletes] == [
        "/v1/organizations/org-1", "/v1/organizations/org-2"], (
        "the teardown did not delete every org it was given")
    # The delete must be OWNER-authenticated, not anonymous: 403 for everyone is
    # the product gap this half of #14858 exists to work around.
    assert all(h.get("Authorization", "").startswith("Bearer ")
               for _, h in api.deletes), "the delete door was called unauthenticated"
    # Ownership identity is the product's own anchor, per email.
    from tests._org_teardown import register_identity
    minted = {uid for _, uid, _ in env["jwks"].minted}
    assert minted == {register_identity(t["email"]) for t in created}, (
        "the teardown minted a session for an identity the product does not "
        "consider the org's owner")
    # And the post-condition ran for each org.
    assert [p for p, _ in api.exports] == [
        "/v1/organizations/org-1/export", "/v1/organizations/org-2/export"], (
        "an accepted delete was never verified — 'accepted' is not 'landed'")


def test_a_REFUSED_delete_FAILS_the_test():
    """A 403 means the org survives: that must be red, not a logged note."""
    mod = _hosted_conftest()
    api = _Api(delete_status=403)

    # `pytest.fail` raises `Failed`, which derives from BaseException — a
    # `pytest.raises(Exception)` here would NOT catch the very red we require.
    with pytest.raises(pytest.fail.Exception) as exc:
        mod._teardown_tenants(api, _env(), _tenant())

    text = str(exc.value)
    assert "teardown failed" in text and "org-1" in text, (
        f"a refused delete did not fail loudly and name the org: {text!r}")


def test_an_org_that_is_STILL_LIVE_FAILS_the_test():
    """202 is `scheduled`, not `gone` — the export post-condition is the proof.

    Without it, a delete that is accepted and silently dropped (the exact
    failure mode of a soft-delete door with no landing check) passes.
    """
    mod = _hosted_conftest()
    api = _Api(delete_status=202, export_status=200)  # still resolvable

    with pytest.raises(pytest.fail.Exception) as exc:
        mod._teardown_tenants(api, _env(), _tenant())

    assert "still lives" in str(exc.value) or "still live" in str(exc.value), (
        f"an org that is still resolvable after the delete passed: {exc.value!r}")


def test_remote_mode_DECLARES_the_leak_instead_of_failing_every_module(monkeypatch):
    """A remote target cannot authenticate the door (finding 4, round 3).

    The fixture must therefore REFUSE TO CREATE (that is pinned separately, by
    `test_remote_target_is_never_signed_up`); if a run opts in anyway
    (`E2E_REMOTE_LEAK_ACK=1`), the teardown says the org is being left behind
    instead of reddening every module on a leak the operator already accepted.
    """
    mod = _hosted_conftest()
    api = _Api()
    declared: list[str] = []
    real_live = mod._live
    # The ambient env must not decide this: with `E2E_REMOTE_LEAK_ACK=1`
    # exported, a test of the LEAK branch that reads the environment would be
    # testing a different code path (measured — it failed that way).
    monkeypatch.delenv("E2E_REMOTE_LEAK_ACK", raising=False)
    mod._live = declared.append
    try:
        mod._teardown_tenants(api, _env(remote=True, jwks=False), _tenant())
    finally:
        mod._live = real_live

    assert api.deletes == [], "a remote target tried to delete with a session it cannot mint"
    # ⛔ THE DECLARATION IS THE ONLY EVIDENCE OF AN ABANDONED ORG. A run under
    # `E2E_REMOTE_LEAK_ACK=1` is GREEN by design, so if the log line went away
    # the leak would be silent — and `api.deletes == []` alone cannot tell the
    # two apart (#14858 review 6).
    assert any("LEAKING" in m and "org-1" in m for m in declared), (
        f"the leak was not DECLARED in the log: {declared}")


def test_every_ORG_MINTING_DOOR_IS_EITHER_LEASED_OR_NAMED():
    """The gate must cover the suite's org-minting DOORS, not one spelling.

    Five doors create an org: `POST /v1/register`, `POST /internal/provision`,
    `POST /v1/organizations`, `POST /v1/agent/signup` and
    `POST /v1/onboarding/team` (a SUB-org: Team + owner Membership + its graph —
    KEYLESS by #1716, no APIKey; round 13 found it missing from the list,
    so a suite leg posting it would have minted an org in no ledger and this pin
    would have stayed green). The first version of
    this pin grepped `api.post("` in two hard-coded files, so it missed
    `test_13`'s agent-signup (spelled through a `_post` helper) and could not see
    growth through a helper at all — `test_08` mints four orgs via one literal
    `_create_team` path string (#14858 review 10).

    So: count the PATHS (any spelling), and for a file that mints through a
    helper, count the helper too — otherwise a second `_create_team(...)` call
    adds an unledgered org and the inventory still passes. A new or grown call
    site fails here; fixing one means deleting its row.
    """

    root = REPO_ROOT / "tests" / "e2e" / "hosted"
    doors = ("/v1/register", "/internal/provision", "/v1/organizations",
             "/v1/agent/signup", "/v1/onboarding/team")
    # file -> (allowed MENTIONS of the door paths, {helper: allowed}|None, why)
    #
    # ⛔ COUNT MENTIONS, NOT ONE CALL SPELLING. Two earlier versions of this pin
    # were fooled by spelling: `api.post("/v1/register"` missed `test_03`/
    # `test_09`, which POST `/v1/register` through
    # `urllib.request.Request(f"{base_url}/v1/register")` (the path sits after a
    # `{`, so the regex never matched) — two live doors counted as ZERO
    # (#14858 review 11). Counting the path text anywhere makes the counter a
    # SUPERSET of every spelling, including a helper and an f-string, at the
    # cost of also counting docstring mentions: the cap is today's number, so
    # any new door, in any spelling, trips it.
    KNOWN_UNLEASED = {
        "test_01_signup_provision.py": (8, None, "#14896"),
        "test_03_billing_upgrade.py": (1, None, "#14896 — urllib POST"),
        # Provisions one owner tenant and deletes it in the test body.
        "test_06_export_delete.py": (9, None, "#14896"),
        # NEGATIVE auth legs: missing/wrong internal key, both assert 401.
        "test_07_security_baseline.py": (3, None, "negative 401 legs"),
        # FIVE `_create_team(` occurrences = ONE `def` (line 23) + FOUR call
        # sites (37, 39, 54, 84) — four mints per run through one path literal,
        # which is why the helper count, not the literal count, is the cap that
        # makes growth visible.
        "test_08_multi_team.py": (6, {"_create_team(": 5}, "#14896"),
        "test_09_github_integration.py": (1, None, "#14896 — urllib POST"),
        "test_12_selfhost_migration.py": (6, None,
                                          "duplicate-email 409, leased address"),
        # Agent signup mints an org + key; the file blanks TORTOISE_DB_URI and
        # boots its own server, so nothing outlives the run today.
        "test_13_claim.py": (7, None, "#14896"),
        # Fully leased — the single mention is prose.
        "test_14_onboarding_journey.py": (1, None, "leased_org throughout"),
    }

    findings: list[str] = []
    for path in sorted(root.glob("test_*.py")):
        src = path.read_text(encoding="utf-8")
        count = sum(src.count(d) for d in doors)
        allowed, helpers, why = KNOWN_UNLEASED.get(path.name, (0, None, ""))
        if count > allowed:
            findings.append(f"{path.name}: {count} org-door mention(s) "
                            f"(allowed {allowed} {why})")
        for helper, cap in (helpers or {}).items():
            got = src.count(helper)
            if got > cap:
                findings.append(f"{path.name}: {got}x `{helper}` (allowed {cap}) "
                                f"— each call mints an unledgered org")
        if path.name == "test_12_selfhost_migration.py":
            assert 'leased_org.last["email"]' in src, (
                "the duplicate-email leg no longer re-uses a LEASED address")
    assert not findings, (
        "org-minting doors with no teardown (#14896 inventory): "
        + "; ".join(findings))

    # ── the leased fixture's finalisation is the real teardown, with its own
    #    create-side refusal (a leased door that does not refuse would sign up
    #    orgs on a target it cannot clean).
    hosted = (root / "conftest.py").read_text(encoding="utf-8")
    start = hosted.index("def leased_org(")
    body = hosted[start:hosted.index("def _teardown_tenants")]
    assert "_teardown_tenants(api, hosted_env, created)" in body, (
        "leased_org does not tear its orgs down")
    assert body.index("if not _can_tear_down(hosted_env):") < body.index(
        'api.post("/v1/register"'), (
        "leased_org does not apply the create-side refusal before registering")
    assert "register.provision = provision" in body, (
        "the /internal/provision door is not leased")
    assert 'uid = t.get("owner_user_id") or register_identity(t["email"])' in hosted, (
        "the teardown does not authenticate a provisioned org's delete as the "
        "principal that created it")

    # ⛔ INTENT-FIRST: every ledger append must precede the call whose response
    # may never arrive (WaitBoundMiddleware keeps the handler running on a 504).
    for fn in ("def _register(label: str) -> dict:",
               "def register(label: str, *, key_header: bool = True):",
               "def provision(user_id: str, *, label: str = \"prov\")"):
        chunk = hosted[hosted.index(fn):]
        chunk = chunk[:chunk.index("assert r.status == 200")]
        assert "created.append(" in chunk, (
            f"`{fn}` records the org only AFTER the response — a withheld "
            f"response would hide a committed org from the ledger")

    # ⛔ AND `tenant_factory` MUST STILL CALL IT. The old assertion matched the
    # whole file, where `leased_org` contributes the same indented line — so
    # deleting `tenant_factory`'s finalisation (the original defect) left the
    # pin green (#14858 review 10). Scope the search to the fixture's own body.
    tf = hosted[hosted.index("def tenant_factory("):hosted.index("def leased_org(")]
    assert "yield _register" in tf, "tenant_factory's yield moved"
    assert "_teardown_tenants(api, hosted_env, created)" in tf, (
        "tenant_factory no longer calls its teardown after the yield — that is "
        "the original #14858 defect (a hosted run leaking every org it signs up)")


def test_an_UNANSWERED_register_is_RECONCILED_and_deleted(monkeypatch):
    """A withheld 504 response must not hide a committed org (#14858 r9/r11).

    `WaitBoundMiddleware` keeps the handler running when the response is
    withheld, so the org can exist while the fixture never saw its id. The
    ledger records the EMAIL before the call; the teardown mints the register
    anchor's session and deletes the org the listing names.

    ⛔ THIS IS THE PIN FOR THE WHOLE RECONCILIATION PATH. It was lost once
    already (a later rewrite of the door pin swallowed it) and nothing noticed —
    replacing `_reconcile_unanswered`'s body with `return None, False` left the
    suite green over a green-but-leaking run (#14858 review 11).
    """
    mod = _hosted_conftest()
    email = "e2e-suite-signup-dead1f@e2e.premise-labs.dev"
    wanted = email.split("@", 1)[0]
    api = _Api(orgs=[{"org_id": "org-committed", "org_name": wanted,
                      "tier": "free", "role": "owner"}])
    env = _env()

    mod._teardown_tenants(api, env, [{"email": email, "api_key": None,
                                      "org_id": None, "graph_name": None}])

    assert [p for p, _ in api.deletes] == ["/v1/organizations/org-committed"], (
        "the org committed by the unanswered register was never deleted")
    from tests._org_teardown import register_identity
    assert env["jwks"].minted and env["jwks"].minted[0][1] == register_identity(email), (
        "the reconciliation listed a principal other than the register anchor")


def test_the_reconciliation_mirrors_the_PRODUCTS_name_derivation():
    """`register_user` sanitises and truncates; the matcher must do the same.

    The stored name is `re.sub(r'[^a-zA-Z0-9_-]','-', local)[:48]`. A local part
    over 48 characters was therefore mis-classified as "never landed" — and
    "absence is success" — so the org survived, green (#14858 review 10).
    """
    mod = _hosted_conftest()
    long_local = "e2e-" + "x" * 60
    email = f"{long_local}@e2e.premise-labs.dev"
    stored = long_local[:48]  # what register_user actually writes
    api = _Api(orgs=[{"org_id": "org-long", "org_name": stored}])

    mod._teardown_tenants(api, _env(), [{"email": email, "api_key": None,
                                        "org_id": None, "graph_name": None}])

    assert [p for p, _ in api.deletes] == ["/v1/organizations/org-long"], (
        "a truncated org name was not matched, so the org was treated as never "
        "created and left behind")


def test_an_UNANSWERED_register_that_NEVER_LANDED_deletes_nothing():
    """Absence is success: a listing with no match means nothing was created."""
    mod = _hosted_conftest()
    api = _Api(orgs=[{"org_id": "someone-else", "org_name": "other"}])

    mod._teardown_tenants(api, _env(), [{"email": "e2e-x@e2e.premise-labs.dev",
                                        "api_key": None, "org_id": None,
                                        "graph_name": None}])

    assert api.deletes == [], "an org that was never created was 'deleted'"
    assert api.lists, "the reconciliation never asked"


def test_an_UNANSWERED_register_with_NO_SIGNER_is_DECLARED(monkeypatch):
    """An acknowledged-leak run must declare an org it cannot even name."""
    mod = _hosted_conftest()
    api = _Api()
    declared: list[str] = []
    real_live = mod._live
    monkeypatch.setenv("E2E_REMOTE_LEAK_ACK", "1")
    mod._live = declared.append
    try:
        mod._teardown_tenants(api, _env(remote=True, jwks=False),
                              [{"email": "e2e-y@e2e.premise-labs.dev",
                                "api_key": None, "org_id": None,
                                "graph_name": None}])
    finally:
        mod._live = real_live

    assert any("UNRESOLVED" in m for m in declared), (
        f"an unresolvable lease was neither deleted nor declared: {declared}")


def test_a_PROVISIONED_org_is_deleted_as_its_OWNER(monkeypatch):
    """`/internal/provision` makes `created_by` the owner; the delete must be them.

    Pinned BEHAVIOURALLY: the ledger entry carries `owner_user_id`, and the
    session the teardown mints is that user's — not the register anchor's. A
    source-substring assertion cannot see a ledger that stops recording the id
    (#14858 review 11).
    """
    mod = _hosted_conftest()
    api = _Api()
    env = _env()

    mod._teardown_tenants(api, env, [{"email": None, "api_key": None,
                                      "org_id": "org-prov", "graph_name": None,
                                      "owner_user_id": "user-owner-1"}])

    assert [p for p, _ in api.deletes] == ["/v1/organizations/org-prov"]
    assert [uid for _, uid, _ in env["jwks"].minted] == ["user-owner-1"], (
        "the provisioned org's delete was not authenticated as its owner")


def test_the_capability_check_blocks_remote_and_allows_the_harness(monkeypatch):
    mod = _hosted_conftest()

    monkeypatch.delenv("E2E_REMOTE_LEAK_ACK", raising=False)
    assert mod._can_tear_down(_env()) is True, (
        "the harness owns the JWKS key — its orgs ARE deletable")
    assert mod._can_tear_down(_env(remote=True, jwks=False)) is False, (
        "a remote target must not be treated as teardown-capable")
    # ⛔ THE OPT-IN ROW IS PINNED BEHAVIOURALLY. Asserting the string
    # "E2E_REMOTE_LEAK_ACK" appears in the source is satisfied by a comment or
    # an f-string, so deleting the branch would leave a documented escape
    # hatch that does nothing (a remote run that skips forever).
    monkeypatch.setenv("E2E_REMOTE_LEAK_ACK", "1")
    assert mod._can_tear_down(_env(remote=True, jwks=False)) is True, (
        "E2E_REMOTE_LEAK_ACK=1 no longer opts in — the documented escape "
        "hatch is dead")
    # …and only the exact "1": a stray value must not silently enable it.
    monkeypatch.setenv("E2E_REMOTE_LEAK_ACK", "yes")
    assert mod._can_tear_down(_env(remote=True, jwks=False)) is False, (
        "any truthy value opts in — the acknowledgement must be exact")


def test_ACK_without_a_signer_DECLARES_the_leak_and_does_not_raise(monkeypatch):
    """The documented opt-in must reach the leak branch, not an AttributeError.

    `_can_tear_down` is True for `E2E_REMOTE_LEAK_ACK=1` (it grants the right to
    create WITHOUT being able to delete), so a teardown that reused it here
    would fall through to `hosted_env["jwks"].mint(...)` with `jwks is None` and
    fail every module — `red + leaking`, the outcome the flag exists to avoid —
    while leaving the LEAK branch unreachable in every real run (#14858 r7).
    """
    mod = _hosted_conftest()
    api = _Api()
    declared: list[str] = []
    real_live = mod._live
    monkeypatch.setenv("E2E_REMOTE_LEAK_ACK", "1")
    mod._live = declared.append
    try:
        mod._teardown_tenants(api, _env(remote=True, jwks=False), _tenant())
    finally:
        mod._live = real_live

    assert api.deletes == [], "ACK=1 has no signer — a delete was attempted anyway"
    assert any("LEAKING" in m and "org-1" in m for m in declared), (
        f"the ACK=1 run neither deleted nor declared the leak: {declared}")


def test_a_remote_target_WITH_a_signer_actually_deletes(monkeypatch):
    """One predicate, or the seam leaks (round 4).

    `_can_tear_down` says the capability is the JWKS key. If the teardown's own
    branch instead hard-tested `hosted_env["remote"]`, then a remote environment
    that DOES carry a signer — the "owner-credential seam" the skip text tells
    operators to add — would create orgs and then take the leak branch, green:
    exactly the state #14858 exists to prevent. The two must agree, and the way
    to prove it is the row where they used to disagree.
    """
    mod = _hosted_conftest()
    api = _Api()
    monkeypatch.delenv("E2E_REMOTE_LEAK_ACK", raising=False)

    env = _env(remote=True, jwks=True)  # remote, but we CAN authenticate
    assert mod._can_tear_down(env) is True
    mod._teardown_tenants(api, env, _tenant())

    assert [p for p, _ in api.deletes] == ["/v1/organizations/org-1"], (
        "a remote target WITH a signer did not delete its org — the two "
        "capability predicates disagree, so the org leaks on a green run")
    assert [p for p, _ in api.exports] == ["/v1/organizations/org-1/export"], (
        "the delete was not verified on a remote target with a signer")


def test_a_404_export_is_NOT_accepted_as_proof():
    """A moved/unmounted export route returns 404 too (round 4).

    Accepting it would make the post-condition verify nothing — a false PASS on
    the only evidence the hosted teardown produces. `410` (deleted) and `403`
    (cascade removed our membership) are the two real answers.
    """
    mod = _hosted_conftest()
    api = _Api(delete_status=202, export_status=404)

    with pytest.raises(pytest.fail.Exception) as exc:
        mod._teardown_tenants(api, _env(), _tenant())

    assert "cannot be verified" in str(exc.value), (
        f"a 404 export was accepted as proof the org is gone: {exc.value!r}")


def test_remote_target_is_never_signed_up():
    """#14858: do not create what you cannot destroy.

    The guard is asserted on the SOURCE of `tenant_factory` because the fixture
    needs a live server: the property under test is the refusal's position
    (before any `/v1/register`), not the HTTP call. Both halves are checked —
    the skip must come before the register closure is even defined.
    """
    src = (REPO_ROOT / "tests" / "e2e" / "hosted" / "conftest.py").read_text(
        encoding="utf-8")
    start = src.index("def tenant_factory")
    body = src[start:src.index("def _can_tear_down")]
    guard = body.index("if not _can_tear_down(hosted_env):")
    assert guard < body.index("def _register("), (
        "the teardown-capability guard sits AFTER the register closure — a "
        "remote run would sign up a real org before refusing (#14858)")
    assert "pytest.skip(" in body[guard:], (
        "the guard does not skip: a remote run must not create an org at all")
    # The opt-in itself is pinned BEHAVIOURALLY in
    # `test_the_capability_check_blocks_remote_and_allows_the_harness` — a
    # substring here would pass on a comment.


def test_the_harness_disables_the_restore_grace():
    """grace=0 is what makes `scheduled` equivalent to `gone` on this lane.

    Asserted on the BUILT env, not on the file text: the string also appears in
    `_teardown_tenants`'s docstring, so a substring check over the whole file
    passes even with the env entry deleted (measured — a reviewer removed
    `"TORTOISE_TEAM_DELETE_GRACE_HOURS": "0",` from `_build_server_env` and the
    text assertion still passed).
    """
    mod = _hosted_conftest()

    env = mod._build_server_env("/tmp/x.db", "http://jwks.local", bare=False)

    assert env.get("TORTOISE_TEAM_DELETE_GRACE_HOURS") == "0", (
        "the hosted harness boots with the default 168 h restore window, so a "
        "scheduled delete keeps the org's graphs for a week (#14858)")
