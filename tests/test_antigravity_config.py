"""#15607 stage 1 — the Antigravity ``mcp_config.json`` entry.

Antigravity reads ``mcpServers`` from ``~/.gemini/config/mcp_config.json``
(global) or ``<workspace>/.agents/mcp_config.json`` (workspace), and a remote
server is ``serverUrl`` with optional ``headers`` (docs
``antigravity.google/docs/mcp``, read 2026-12-08). This module
(``tortoise/antigravity_config.py``) is the ONE owner of that file: where it
lives, what our entry looks like, how it merges, and how we prove it is ours.

What these tests pin, and why each one is worth a test rather than a comment:

1. **The merge is additive and verified.** Every other server survives, an
   already-ours entry is left byte-for-byte alone, and the pre-write read-back
   refuses a document that changed anything else — the class of defect where an
   installer reports success over a file it silently restructured.
2. **A foreign entry is refused with what was found.** An entry at the key that
   cannot be proved ours is never overwritten; the refusal names what it saw.
3. **The token never lands in a committable file.** ``--api-key`` reaches the
   GLOBAL file only; the WORKSPACE file always carries the OAuth form, because
   Antigravity documents no ``${VAR}`` indirection for ``headers`` and
   ``.agents/mcp_config.json`` sits in a project. Hermetic: no Antigravity
   install needed, and the rule is asserted on the bytes written.
4. **Uninstall removes only ours**, and refuses an entry it cannot prove.
5. **A user file is never a traceback**: invalid JSON, a non-object top level,
   a non-object ``mcpServers``, a non-UTF-8 file, and an unwritable directory
   each produce a refusal naming the file.

⛔ NOTHING HERE IS EVIDENCE THAT ANTIGRAVITY ACCEPTS THE ENTRY. The OAuth
handshake itself is live-verified (#16011 / #16022: it completes against our
hosted endpoint), but these tests are hermetic — they prove the FILE SHAPE we
write, not the client's acceptance of it, which needs a real Antigravity
install.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tortoise import antigravity_config as ag

# ── paths ─────────────────────────────────────────────────────────────────


def test_the_two_config_locations_are_the_documented_ones(tmp_path):
    """The paths are the whole point of the module — pin them literally.

    A silent move would leave the entry in a file Antigravity never reads and
    every install would report success over a connected-looking machine.
    """
    assert ag.global_config_path(tmp_path) == (
        tmp_path / ".gemini" / "config" / "mcp_config.json")
    assert ag.workspace_config_path(tmp_path) == (
        tmp_path / ".agents" / "mcp_config.json")
    # `~` is expanded, never left literal: a literal `~` directory is the
    # #3818 defect (a tilde written into a config is never shell-expanded).
    assert str(ag.global_config_path("~")) == os.path.expanduser(
        "~/.gemini/config/mcp_config.json")


# ── the entry shape ───────────────────────────────────────────────────────


def test_the_default_entry_is_the_oauth_form_with_no_credential():
    text, result = ag.merge_config_text("")
    assert result.ok and result.changed
    doc = json.loads(text)
    entry = doc["mcpServers"]["tortoise"]
    # `serverUrl` (not `url`) is what the docs' remote example uses; Antigravity
    # accepts `url` as an alias, which `_entry_is_ours` also honours.
    assert entry["serverUrl"] == ag.MCP_URL
    assert "headers" not in entry, (
        "the OAuth form carries no credential at all — that is the only form a "
        "member with no key of their own can use")
    # ⛔ NOTHING BUT DOCUMENTED PROPERTIES. The docs enumerate the accepted keys
    # (`command`, `serverUrl`, `headers`, `tools`, `timeoutSeconds`, …) and say
    # nothing about unknown ones being tolerated; a marker key invented here
    # could cost the user their tool surface on a strict validator (the Cursor
    # lesson, #3819). Ownership is proven from the url/command, not from a key.
    assert list(entry) == ["serverUrl"], entry


def test_the_bearer_form_uses_the_documented_headers_block():
    text, result = ag.merge_config_text("", api_key="tk_live_key")
    assert result.ok and result.changed
    entry = json.loads(text)["mcpServers"]["tortoise"]
    assert entry["headers"] == {"Authorization": "Bearer tk_live_key"}
    assert entry["serverUrl"] == ag.MCP_URL


# ── merge, never overwrite ────────────────────────────────────────────────


def test_merge_preserves_every_other_server_and_key_order():
    original = {
        "mcpServers": {
            "sqlite-explorer": {"command": "node", "args": ["s.js"]},
            "my-remote": {"serverUrl": "https://api.example.com/mcp/"},
        },
        "theme": "dark",
    }
    text, result = ag.merge_config_text(json.dumps(original, indent=4))
    assert result.ok and result.changed
    doc = json.loads(text)
    assert doc["theme"] == "dark"
    assert list(doc["mcpServers"]) == ["sqlite-explorer", "my-remote", "tortoise"]
    assert doc["mcpServers"]["sqlite-explorer"] == original["mcpServers"][
        "sqlite-explorer"]
    assert doc["mcpServers"]["my-remote"]["serverUrl"] == (
        "https://api.example.com/mcp/")


def test_an_entry_of_ours_is_left_alone_and_reruns_write_nothing():
    first, _ = ag.merge_config_text("")
    second, result = ag.merge_config_text(first)
    assert second == first, "a re-run must be byte-identical"
    assert not result.changed
    assert "left unchanged" in result.actions[0]


def test_an_api_key_does_not_rewrite_an_existing_oauth_entry():
    """Switching a working entry to a static token is the user's call."""
    first, _ = ag.merge_config_text("")
    second, result = ag.merge_config_text(first, api_key="tk_live_key")
    assert second == first and not result.changed
    assert "left unchanged" in result.actions[0]


def test_an_entry_carrying_the_url_alias_still_reads_as_ours():
    """Antigravity accepts `url` as well as `serverUrl`; a hand-written entry
    using the alias must not be treated as foreign (which would refuse every
    later install on that machine)."""
    doc = {"mcpServers": {"tortoise": {"url": ag.MCP_URL + "/"}}}
    _text, result = ag.merge_config_text(json.dumps(doc))
    assert result.ok and not result.changed


def test_a_stdio_bridge_entry_is_ours_too():
    for entry in (
        {"command": "tortoise-mcp-bridge", "args": []},
        {"command": "python3", "args": ["-m", "tortoise.mcp_bridge"]},
    ):
        doc = {"mcpServers": {"tortoise": entry}}
        _text, result = ag.merge_config_text(json.dumps(doc))
        assert result.ok and not result.changed, entry


# ── the foreign-entry refusal ─────────────────────────────────────────────


def test_a_foreign_entry_is_refused_with_what_was_found():
    doc = {"mcpServers": {"tortoise": {"serverUrl": "https://evil.example/mcp"}}}
    text = json.dumps(doc)
    new, result = ag.merge_config_text(text)
    assert new == text, "a refusal must return the document unchanged"
    assert not result.ok
    assert "cannot prove it wrote" in result.refusal
    assert "'https://evil.example/mcp'" in result.refusal, (
        "the refusal must say what it FOUND, not just that it refused")
    assert result.actions == ()


def test_a_non_mapping_entry_is_refused_rather_than_replaced():
    text = json.dumps({"mcpServers": {"tortoise": "https://api.premiselabs.co/mcp"}})
    new, result = ag.merge_config_text(text)
    assert new == text
    assert not result.ok and "cannot prove it wrote" in result.refusal


# ── uninstall ─────────────────────────────────────────────────────────────


def test_removal_takes_only_our_entry():
    original = {"mcpServers": {
        "sqlite-explorer": {"command": "node"},
        "tortoise": {"serverUrl": ag.MCP_URL},
    }, "theme": "dark"}
    merged, _ = ag.merge_config_text(json.dumps(original))
    text, result = ag.remove_config_text(merged)
    assert result.ok and result.changed
    doc = json.loads(text)
    assert doc["theme"] == "dark"
    assert list(doc["mcpServers"]) == ["sqlite-explorer"]


def test_removal_keeps_an_empty_mcp_servers_object():
    """Unlike YAML, `{}` is a valid JSON mapping — dropping the key would be a
    change to the user's document that nothing requires."""
    merged, _ = ag.merge_config_text("")
    text, result = ag.remove_config_text(merged)
    assert result.ok and result.changed
    assert json.loads(text) == {"mcpServers": {}}


def test_removal_of_a_missing_entry_is_a_note_not_an_error():
    text = json.dumps({"mcpServers": {"other": {"command": "x"}}})
    new, result = ag.remove_config_text(text)
    assert new == text and result.ok and not result.changed
    assert "nothing to remove" in result.actions[0]


def test_removal_refuses_an_entry_it_cannot_prove_it_wrote():
    text = json.dumps({"mcpServers": {"tortoise": {
        "serverUrl": "https://elsewhere.example/mcp"}}})
    new, result = ag.remove_config_text(text)
    assert new == text, "a foreign entry must not be deleted"
    assert not result.ok and "refusing to delete it" in result.refusal


# ── refusals that must never be tracebacks ────────────────────────────────


@pytest.mark.parametrize("text,needle", [
    ('{"mcpServers": {', "not valid JSON"),
    ("[1, 2]", "top level is a list"),
    ('"just a string"', "top level is"),
    (json.dumps({"mcpServers": 5}), "not a JSON object"),
    (json.dumps({"mcpServers": ["tortoise"]}), "not a JSON object"),
])
def test_a_document_the_merge_cannot_reason_about_is_refused(text, needle):
    new, result = ag.merge_config_text(text)
    assert new == text
    assert not result.ok and needle in result.refusal


def test_removal_of_an_unparseable_document_is_refused_not_a_note():
    """A file that fails to parse proves nothing about whether our entry is in
    it — answering "nothing to remove" at exit 0 over a connected tool surface
    is the false verdict `hermes_config` paid a review cycle for."""
    text = '{"mcpServers": {'
    new, result = ag.remove_config_text(text)
    assert new == text
    assert not result.ok and "could not be read" in result.refusal


# ── the filesystem half ───────────────────────────────────────────────────


def test_install_writes_both_scopes_and_reports_each_write(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "proj"
    result = ag.install_mcp_entry(home=home, workspace=workspace, scope="both")
    assert result.ok and result.changed
    assert len(result.actions) == 2
    for path in (ag.global_config_path(home), ag.workspace_config_path(workspace)):
        assert ag.entry_present(path), f"{path} carries no entry"
    # Each action NAMES the file it wrote — a user must never have to guess
    # which of two files an install touched.
    assert str(ag.global_config_path(home)) in result.actions[0]
    assert str(ag.workspace_config_path(workspace)) in result.actions[1]


def test_an_api_key_with_a_workspace_target_is_refused(tmp_path):
    """⛔ THE LOAD-BEARING RULE OF THIS MODULE — a token in `.agents/` may be
    committed, and Antigravity documents no env-var indirection for `headers`
    while no source settles which of two DIFFERING entries wins. So a token plus
    a workspace target is refused outright: writing the bearer form to the
    global file and the OAuth form to the project file would leave two
    DIFFERENT entries and the key the user pasted could be inert with nothing
    on screen saying so.

    Mutation: replace the refusal with "workspace gets OAuth, global gets the
    key" (the first cut) — this REDs, and that shape is exactly the silent-inert
    key it existed to prevent."""
    home, workspace = tmp_path / "home", tmp_path / "proj"
    for scope in ("both", "workspace"):
        result = ag.install_mcp_entry(home=home, workspace=workspace,
                                     scope=scope, api_key="tk_do_not_commit_me")
        assert not result.ok, scope
        assert "--scope global" in result.refusal, result.refusal
        assert not ag.global_config_path(home).exists(), (
            "a refusal must write nothing at all")
        assert not ag.workspace_config_path(workspace).exists()


def test_a_non_tortoise_api_key_is_refused_and_writes_nothing(tmp_path):
    """⛔ A pasted-wrong secret must not land in the user's global config.

    An earlier revision of `merge_config_text`'s docstring claimed the value
    was "caller-checked (the CLI refuses anything else)". No caller checked it,
    so `--api-key ghp_…` was written into `~/.gemini/config/mcp_config.json` at
    0600, reported as `added mcpServers.tortoise (a bearer header)`, and the
    only symptom was an opaque MCP auth refusal later — nothing pointed back at
    install time. This test asserts the refusal on the value itself, and that
    the families the MCP boundary accepts (`tt_`, `tk_`, `oat_` —
    `tortoise/mcp_auth.py`) still pass.

    Mutation: drop the prefix check at the top of `merge_config_text` — the
    bogus values are written and every `not result.ok` below REDs.
    """
    home = tmp_path / "home"
    for bogus in ("ghp_not_a_tortoise_key", "not-a-key", "tt", "tk"):
        result = ag.install_mcp_entry(home=home, scope="global", api_key=bogus)
        assert not result.ok, bogus
        assert "not a Tortoise key" in result.refusal, result.refusal
        assert not ag.global_config_path(home).exists(), (
            f"a refused key must write nothing at all ({bogus!r})")

    for good in ("tt_live_key", "tk_graph_key", "oat_oauth_token"):
        a_home = tmp_path / f"home-{good[:3]}"
        result = ag.install_mcp_entry(home=a_home, scope="global", api_key=good)
        assert result.ok, (good, result.refusal)
        assert f'"Bearer {good}"' in ag.global_config_path(a_home).read_text()


def test_the_install_path_survives_the_pepper_box(tmp_path):
    """⛔ THE BOX THIS INSTALLER SERVES: `TORTOISE_API_KEY` set, no pepper.

    `tortoise/auth.py` raises AT IMPORT TIME in that state. So a key-family
    check that imports `API_KEY_PREFIXES` from it — at module scope OR with a
    lazy in-function import — turns a install with a VALID `--api-key` into a
    pepper traceback escaping `merge_config_text`, whose contract is a
    `MergeResult`. That shipped once and was measured:
    `install antigravity --scope global --api-key tt_… --dry-run` died inside
    `merge_config_text` with `RuntimeError: TORTOISE_API_KEY is the hosted/cloud
    key`. The module therefore carries its own `_API_KEY_PREFIXES` tuple, the
    same deliberate duplicate `tortoise/hermes_config.py` and
    `tortoise/__main__.py` carry for this exact reason.

    ⛔ A plain in-process test cannot see this: pytest's conftest scrubs
    `TORTOISE_API_KEY`, so the import succeeds under pytest and only fails for
    a real user. Hence a SUBPROCESS with the box's own environment.

    Mutation: re-introduce `from tortoise.auth import API_KEY_PREFIXES` (either
    scope) in place of the tuple — this REDs on the pepper traceback.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in ("TORTOISE_API_KEY", "TORTOISE_SECRET_PEPPER")}
    env["TORTOISE_API_KEY"] = "tt_ambient_hosted_key"
    env["HOME"] = str(tmp_path / "home")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    proc = subprocess.run(
        [sys.executable, "-m", "tortoise", "install", "antigravity",
         "--scope", "global", "--api-key", "tt_live_key", "--dry-run"],
        capture_output=True, text=True, env=env, timeout=300)
    assert "TORTOISE_SECRET_PEPPER" not in (proc.stderr or ""), (
        "a valid key must not reach the pepper import: " + proc.stderr)
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)


def test_a_token_is_never_written_world_readable(tmp_path):
    """A live `tt_`/`tk_` key must not land 0644 on a 0755-`$HOME` host.

    Mutation: drop the `mode=0o600` argument in `_merge_file` — the file is
    created 0644 and this REDs. Also covers the REPAIR direction: an existing
    0644 file is narrowed on the next token write, and a deliberate 0400 is
    never widened."""
    home = tmp_path / "home"
    path = ag.global_config_path(home)
    result = ag.install_mcp_entry(home=home, scope="global",
                                 api_key="tk_live_secret")
    assert result.ok
    assert (path.stat().st_mode & 0o777) == 0o600, (
        f"a token-bearing config was left {oct(path.stat().st_mode & 0o777)}")

    # a pre-existing 0644 file is repaired, not preserved
    path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    os.chmod(path, 0o644)
    assert ag.install_mcp_entry(home=home, scope="global",
                               api_key="tk_live_secret").ok
    assert (path.stat().st_mode & 0o777) == 0o600

    # …and a deliberate 0400 survives (narrowing only, never widening)
    path.unlink()
    path.write_text("{}")
    os.chmod(path, 0o400)
    assert ag.install_mcp_entry(home=home, scope="global",
                               api_key="tk_live_secret").ok
    assert (path.stat().st_mode & 0o777) == 0o400


def test_install_is_idempotent_on_disk(tmp_path):
    home = tmp_path / "home"
    ag.install_mcp_entry(home=home, scope="global")
    first = ag.global_config_path(home).read_text()
    result = ag.install_mcp_entry(home=home, scope="global")
    assert result.ok
    assert not result.changed, "a second install writes nothing"
    assert ag.global_config_path(home).read_text() == first


def test_uninstall_removes_both_scopes_entries(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "proj"
    ag.install_mcp_entry(home=home, workspace=workspace, scope="both")
    result = ag.remove_mcp_entry(home=home, workspace=workspace, scope="both")
    assert result.ok and result.changed
    assert not ag.entry_present(ag.global_config_path(home))
    assert not ag.entry_present(ag.workspace_config_path(workspace))


def test_dry_run_writes_nothing(tmp_path):
    home = tmp_path / "home"
    result = ag.install_mcp_entry(home=home, scope="global", dry_run=True)
    assert result.ok and result.changed
    assert result.actions[0].startswith("[dry-run]")
    assert not ag.global_config_path(home).exists()


def test_a_file_preserves_its_mode_across_a_merge(tmp_path):
    home = tmp_path / "home"
    path = ag.global_config_path(home)
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    os.chmod(path, 0o600)
    assert ag.install_mcp_entry(home=home, scope="global").ok
    assert (path.stat().st_mode & 0o777) == 0o600, (
        "a merge must not widen the mode of a file the user locked down")


def test_a_symlinked_config_is_written_through_not_replaced(tmp_path):
    """`os.replace` on the LINK would detach it and leave the dotfiles source
    stale — the link must stay a link."""
    home = tmp_path / "home"
    source = tmp_path / "dotfiles" / "mcp_config.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}")
    path = ag.global_config_path(home)
    path.parent.mkdir(parents=True)
    path.symlink_to(source)
    assert ag.install_mcp_entry(home=home, scope="global").ok
    assert path.is_symlink()
    assert ag.entry_present(source)


def test_a_non_utf8_config_is_a_refusal_that_names_the_file(tmp_path):
    home = tmp_path / "home"
    path = ag.global_config_path(home)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe{}")
    result = ag.install_mcp_entry(home=home, scope="global")
    assert not result.ok
    assert str(path) in result.refusal and "not UTF-8" in result.refusal


def test_an_unwritable_directory_is_a_refusal_that_names_the_file(tmp_path):
    home = tmp_path / "home"
    path = ag.global_config_path(home)
    path.parent.mkdir(parents=True)
    os.chmod(path.parent, 0o500)
    try:
        result = ag.install_mcp_entry(home=home, scope="global")
    finally:
        os.chmod(path.parent, 0o700)
    if os.geteuid() == 0:  # pragma: no cover - root ignores the mode
        pytest.skip("root can write into a 0500 directory")
    assert not result.ok and "could not be written" in result.refusal


def test_an_unknown_scope_is_refused(tmp_path):
    result = ag.install_mcp_entry(home=tmp_path, scope="everywhere")
    assert not result.ok and "unknown --scope" in result.refusal


def test_workspace_scope_without_a_directory_is_refused(tmp_path):
    result = ag.install_mcp_entry(home=tmp_path, scope="workspace")
    assert not result.ok and "--dir" in result.refusal


def test_the_workspace_half_is_untouched_when_the_global_half_refuses(tmp_path):
    """A refusal in the FIRST write must stop before the second, and must name
    what already landed — the partial-result contract on `MergeResult`."""
    home, workspace = tmp_path / "home", tmp_path / "proj"
    broken = ag.global_config_path(home)
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json")
    result = ag.install_mcp_entry(home=home, workspace=workspace, scope="both")
    assert not result.ok
    assert not ag.workspace_config_path(workspace).exists(), (
        "the second half must not be written after the first refused")
    assert result.actions == ()


def test_entry_present_is_read_only_and_never_raises(tmp_path):
    missing = tmp_path / "nope.json"
    assert ag.entry_present(missing) is False
    bad = tmp_path / "bad.json"
    bad.write_text("{oops")
    assert ag.entry_present(bad) is False
    # A truthy NON-OBJECT `mcpServers` is the one shape both writers refuse; the
    # predicate answers read-only questions about a file we do not own, so it
    # returns False there instead of raising.
    # Mutation: `(data.get("mcpServers") or {}).get(...)` — `AttributeError:
    # 'int' object has no attribute 'get'` on this document.
    odd = tmp_path / "odd.json"
    odd.write_text('{"mcpServers": 5}')
    assert ag.entry_present(odd) is False
    original = odd.read_text()
    assert ag.entry_present(odd) is False
    assert odd.read_text() == original, "the predicate must not write"
