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


class _Api:
    """Records the delete/export calls the teardown makes."""

    def __init__(self, *, delete_status=202, export_status=410):
        self.delete_status = delete_status
        self.export_status = export_status
        self.deletes: list[tuple[str, dict]] = []
        self.exports: list[tuple[str, dict]] = []

    def delete(self, path, headers=None):
        self.deletes.append((path, headers or {}))
        return _Resp(self.delete_status, "{}")

    def get(self, path, headers=None):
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


def test_direct_registrations_are_LEASED_so_they_are_torn_down():
    """Modules that register outside `tenant_factory` still get a teardown.

    `test_14` (5 sites) and `test_12` (1) called `/v1/register` themselves, so
    their orgs were in no ledger — six orgs and six graphs per run on a target
    whose store outlives the session, from the very files whose subject is org
    creation (#14896). They now go through the `leased_org` fixture, whose
    finalisation is `_teardown_tenants` (a refused delete FAILS the test).
    """
    import re
    root = REPO_ROOT / "tests" / "e2e" / "hosted"

    for name in ("test_14_onboarding_journey.py",
                 "test_12_selfhost_migration.py"):
        src = (root / name).read_text(encoding="utf-8")
        # ⛔ BOTH ORG-MINTING DOORS. `/internal/provision` creates an org too
        # (Team + APIKey + owner Membership), so a pin that only greps
        # `/v1/register` is about ONE SPELLING, not about the invariant — it
        # missed test_12's provisioned tenant entirely (#14858 review 8).
        direct = (re.findall(r'api\.post\("/v1/register"', src)
                  + re.findall(r'api\.post\("/internal/provision"', src))
        # test_12 keeps ONE direct call on purpose: it re-submits a LEASED
        # address to prove the 409, so it must not create a second org.
        allowed = 1 if name.startswith("test_12") else 0
        assert len(direct) <= allowed, (
            f"{name} posts /v1/register directly {len(direct)} time(s): each "
            f"one creates an org that no fixture tears down (#14896)")
        if allowed:
            assert "leased_org.last[\"email\"]" in src, (
                "the duplicate-email leg no longer re-uses a LEASED address, so "
                "its direct call creates an unledgered org")
        else:
            assert "leased_org(" in src, f"{name} does not lease its orgs"

    # …and the fixture's finalisation is the real teardown, not a no-op.
    hosted = (root / "conftest.py").read_text(encoding="utf-8")
    assert "def leased_org(" in hosted
    start = hosted.index("def leased_org(")
    body = hosted[start:hosted.index("def _teardown_tenants")]
    assert "_teardown_tenants(api, hosted_env, created)" in body, (
        "leased_org does not tear its orgs down")
    # ⛔ AND THE LEASED DOOR REFUSES A TARGET IT CANNOT CLEAN. Without this the
    # fixture signs up orgs on a remote target that provably cannot delete them
    # and every test passes with the orgs surviving — the #14896 population,
    # from the file whose subject is org creation (#14858 review 8).
    assert body.index("if not _can_tear_down(hosted_env):") < body.index(
        'api.post("/v1/register"'), (
        "leased_org does not apply the create-side refusal before registering")
    assert "register.provision = provision" in body, (
        "the /internal/provision door is not leased — an org minted that way "
        "is in no ledger and is never deleted")
    assert 'uid = t.get("owner_user_id") or register_identity(t["email"])' in hosted, (
        "the teardown does not authenticate a provisioned org's delete as the "
        "principal that created it")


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
