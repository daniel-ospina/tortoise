"""The installer: register the MCP, prove it, install the seam, and write the two
sentences an agent actually reads (#14607).

WHY THIS IS A MODULE AND NOT A DOC PAGE. Registration alone leaves the agent to
remember, and a hand-maintained config file is wrong in at least four independent
ways (missing spawn path, unset `${VAR}`, no credential in any store, unreachable
endpoint) with no surface that says which. The comparables converge on one shape
— installer + hooks + skill, with the MCP as the DEEP surface (Hindsight:
`install <harness>` registers MCP at user scope, adds hooks, installs a companion
skill; Supermemory: one-command install, hooks search before the model sees the
prompt) — and the pieces of that shape already exist here
(`tortoise.install_hooks`, `tortoise.mcp_bridge`, `tortoise mcp-status`). What was
missing is the one command that puts them in the right state and VERIFIES it.

THE TWO AX RULES THIS FILE IS BUILT AROUND (#14263, owner rulings):

* ⛔ **never a silent append** — every write to a user's instruction file is
  delimiter-marked, idempotent, reversible (`--uninstall` removes exactly the
  marked block), and its diff is PRINTED. A user who cannot see what was done to
  their `AGENTS.md` cannot consent to it.
* ⛔ **never a silent fallback** — the health verdict is a live call. An install
  that could not verify says so and exits non-zero; it does not print a green line
  it did not earn.

CREDENTIALS: no key is ever read into this module's output, written to a config, or
printed. The bridge resolves it per request from the environment or the stores —
which is precisely why the entry written here carries none (`mcp_bridge`'s
docstring is #10605's post-mortem: a config that carries a credential is a CAPTURE
of an environment variable that the harness read once, at spawn).
"""
from __future__ import annotations

import difflib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import mcp_selfcheck

#: The hosted default the repo's own `.mcp.json` already documents. A caller that
#: self-hosts passes `--url`; the bridge takes over `api_url` from a stored
#: credential anyway (co-source, #2369 D1.1), so this value cannot aim a stored
#: key at a host of its choosing.
DEFAULT_MCP_URL = "https://api.premiselabs.co/mcp/"


def default_url() -> str:
    """The endpoint an install targets when the caller does not name one.

    The operator's own configuration WINS over the built-in hosted default. A box
    that sets `TORTOISE_MCP_URL` (a self-hosted or local endpoint) must not have
    the installer write the HOSTED default into its config: that is exactly how
    the entry and the environment came apart — `onboard` wrote the hosted default
    while `mcp_selfcheck`'s probe graded the shell's endpoint, so the verification
    reported a working install for a config that pointed somewhere else. The
    probe now grades the ENTRY (`mcp_selfcheck.declared_endpoint`), so the two
    must AGREE at write time rather than only at verify time.
    """
    configured = (os.environ.get("TORTOISE_MCP_URL") or "").strip()
    return configured or DEFAULT_MCP_URL

#: The default command a written entry names (#17674): the distribution-unique
#: console script installed alongside `tortoise` by `tortoise-graph` (Python >= 3.12).
#: Like `python3` before it, this is a bare command on PATH — never an absolute
#: virtualenv path (#9475) — so committed configs stay portable across machines,
#: while its generated `#!` shebang pins the Python >= 3.12 environment where
#: `tortoise-graph` was installed and avoids colliding with the unrelated PyPI
#: `tortoise` (Tortoise ORM) package on a system `python3`.
DEFAULT_BRIDGE_COMMAND = "tortoise-mcp-bridge"

#: Legacy fallback interpreter name kept for callers that pass `--python` or
#: inspect the pre-#17674 default. Prefer `DEFAULT_BRIDGE_COMMAND`.
DEFAULT_PYTHON = "python3"

#: Which instruction file each harness reads. Verified per harness in the
#: `tortoise-onboarding` skill; `AGENTS.md` is the cross-harness convention and
#: the fallback for a harness with no dedicated file.
INSTRUCTION_FILES: dict[str, str] = {
    "pi": "AGENTS.md",
    "claude": "CLAUDE.md",
    "claude-code": "CLAUDE.md",
    "codex": "AGENTS.md",
    "cursor": "AGENTS.md",
    "copilot": "AGENTS.md",
    "gemini": "GEMINI.md",
    "windsurf": "AGENTS.md",
    "opencode": "AGENTS.md",
    "aider": "CONVENTIONS.md",
    "kiro": "AGENTS.md",
    "cline": "AGENTS.md",
    "kilocode": "AGENTS.md",
}

#: Harnesses with no MCP client (docs/onboarding recipes): onboarding installs
#: the instruction block only and says so, instead of writing an MCP config
#: no loader would read.
INSTRUCTIONS_ONLY_HARNESSES: frozenset[str] = frozenset({"aider"})

#: Added MCP-only harnesses with no capture/recall seam yet: onboarding warns
#: that recall is not automatic instead of refusing an otherwise verified
#: install over an out-of-scope hook seam.
MCP_ONLY_HARNESSES: frozenset[str] = frozenset({
    "copilot", "gemini", "windsurf", "opencode", "kiro", "cline", "kilocode",
})

BEGIN_MARK = "<!-- tortoise:mcp-first:begin v1 -->"
END_MARK = "<!-- tortoise:mcp-first:end -->"

#: `--harness` values that are ALIASES of a canonical harness. `claude-code` is
#: advertised by the CLI and resolves the same config/instruction files as
#: `claude`, but `CAPTURE_SEAM` has no `claude-code` key — so looking the seam up
#: with the raw value refused a seam that is exactly the right artifact
#: ("no capture/recall seam for 'claude-code'"), installed no hooks, and still
#: exited 0. Normalising ONCE here keeps the alias from being a special case at
#: every lookup.
HARNESS_ALIASES: dict[str, str] = {
    "claude-code": "claude",
    "github-copilot": "copilot",
    "copilot-cli": "copilot",
    "copilot-vscode": "copilot",
    "gemini-cli": "gemini",
    "kilo": "kilocode",
    "kilo-code": "kilocode",
}

#: The harnesses with a loader that has a lifecycle tier — a server is either
#: connected at SESSION START or held behind a manual load call. Exactly one of the
#: five has one: `pi`'s `mcp-client` extension (`classifyServers` reads `cfg.lazy`,
#: `~/.pi/agent/extensions/mcp-client/index.ts`).
#:
#: ⛔ **pi DID NOT DISABLE ITS BUILT-IN LOADER** — this comment said it did, and that
#: sentence was the bug (#14904). The built-in ships ON and the extension does not
#: register `/mcp`, the only thing that would replace it (`docs/mcp.md` §"Other MCP
#: extensions"), so BOTH run and each reads its own pair. Consequence for this table:
#: `pi` is "tiered" only through ONE of its two loaders — the built-in has no `lazy`
#: at all (`exposure`/`timeout` instead), so a tier field written into the built-in's
#: file is a key its reader ignores. `_tier_layers` encodes exactly that.
#:
#: For the other four an unknown `lazy` key would be noise in a file we do not own, so
#: the field is written ONLY where `mcp_selfcheck.HARNESS_LOADERS` declares a
#: `tier_field`.
TIERED_HARNESSES: frozenset[str] = frozenset({"pi"})

#: The connect budget an EAGER entry needs on the hosted endpoint, in ms.
#: ⛔ NOT A ROUND NUMBER PICKED FOR LOOKS. `mcp-client`'s own eager-connect retry
#: note (#802) measured the hosted server COLD: the first request after ~45 s idle
#: took 15.55 s — exactly pi's 15 s default budget — and after ~100 s idle it
#: stalled 35.4 s before a zero-byte 503, against 0.30 s warm. An entry made eager
#: with the default budget therefore spends its connect at the edge of the timeout,
#: which is the flaky-session-start the hub base's `lazy: true` was chosen to
#: avoid. 60 s is the value that hub base already carries for this same endpoint;
#: writing less would be a knowingly-short connect budget.
EAGER_TIMEOUT_MS = 60000

#: The same budget in SECONDS, which is the unit pi's BUILT-IN loader reads
#: (`mcp.json` → `timeout`, "per-request timeout in seconds (default 60)").
#: Written rather than omitted so the budget is EXPLICIT and greppable. ⛔ THE REASON
#: THIS COMMENT USED TO GIVE WAS WRONG (a review caught it): it said 35.4 s was "above
#: the built-in default on a slow day", but pi's built-in default IS 60 s
#: (`docs/mcp.md`; `dist/extensions/mcp/runtime.js` `DEFAULT_TIMEOUT_SECONDS = 60`), so
#: 35.4 s is BELOW it. The field is written because 60 s is the budget we mean — the
#: endpoint's cold connect was measured at 35.4 s (#14897), leaving ~25 s of headroom —
#: and because a written value is inspectable in the file we tell the user to read.
EAGER_TIMEOUT_S = 60

#: The exposure that makes pi's BUILT-IN loader DECLARE the server's tools to the
#: model. The built-in default is `codemode`: connected, listed in the system
#: prompt's `mcp_servers` section, and reachable only from a script or
#: `tool_search` — which is the same "your agent has no `tortoise_*` tools" outcome
#: as `lazy: true`, one loader over (#14904). `direct` is the built-in loader's
#: own eager mechanism, so the installer states it instead of inheriting a default.
BUILTIN_EAGER_EXPOSURE = "direct"


#: The fields that carry a lifecycle tier, in the order they are carried.
#: `timeoutMs` travels with `lazy` — an eager entry on the loader's default
#: connect budget times out (see `EAGER_TIMEOUT_MS`), so carrying one without the
#: other is not a partial fix.
TIER_FIELDS: tuple[str, ...] = ("lazy", "timeoutMs")


def _layer_path(harness: str, rel: str, project_dir: Path, *,
                walkup: bool = True) -> Path:
    """Where `rel` resolves for READ/WRITE purposes, the way `_config_path` does.

    ⛔ NOT `project_dir / rel`. Inside a git work tree the project layer is the
    REPO ROOT file (`mcp_selfcheck.write_layer` → `_project_layer`), so an install
    run from `<repo>/tortoise` writes `<repo>/.mcp.json`. Resolving against
    `project_dir` instead made `_tiered_readers_of` answer `[]` for exactly that
    invocation, so the carry silently did not fire and the tier was dropped —
    measured: `write_config("claude", <repo>/tortoise)` wrote `<repo>/.mcp.json`
    with `lazy: None` and the pi tier returned to `('lazy', '~/.pi/agent/.mcp.json')`.

    ⛔ `walkup` MUST MATCH THE LOADER BEING DESCRIBED (#14904 review round, P2).
    `_config_path` writes with `walkup=primary.walkup_project is not False` — which
    is **False** for pi's built-in, whose project layer is `<cwd>/<rel>` and nothing
    else. With the default left in place here, a `--scope project` install run from
    `<repo>/sub` WROTE `<repo>/sub/.pi/mcp.json` while this function answered
    `<repo>/.pi/mcp.json`, so the caller's `==` never matched and the
    "this layer needs TRUST" note — the one message that says a trust-gated write may
    be ignored — was silently dropped in exactly the configuration the built-in's
    no-walk-up rule makes likely.
    """
    candidate = mcp_selfcheck._resolve_layer(rel)
    if candidate.is_absolute():
        return candidate.resolve()
    layer = mcp_selfcheck.write_layer(project_dir, rel, walkup=walkup)
    if layer is not None:
        return layer.resolve()
    # ⛔ THE SAME ROOT `_config_path` FALLS BACK TO. Falling back to `project_dir`
    # here (while the writer falls back to `_repo_root`) made `_tiered_readers_of`
    # answer `[]` for a subdirectory install BEFORE the repo file exists — so the
    # DRY RUN stayed silent where the real run refuses (measured: subdir + lazy
    # base + no project file → `refusals: []` dry, `inherited from
    # ~/.pi/agent/.mcp.json` real).
    root = (mcp_selfcheck._repo_root(Path(project_dir).resolve())
            or Path(project_dir).resolve()) if walkup else Path(project_dir).resolve()
    return (root / candidate).resolve()


def _tier_layers(harness: str) -> tuple[str, ...]:
    """The layers of the loader that HAS a tier — pi's `mcp-client` extension."""
    for loader in mcp_selfcheck.HARNESS_LOADERS.get(harness, ()):
        if loader.name == "mcp-client":
            return mcp_selfcheck._union_layers((loader,))
    return ()


def _tiered_readers_of(path: Path, project_dir: Path) -> list[str]:
    """The tiered harnesses that read `path` (`[]` when none does) (#14897).

    ⛔ THE TIER FIELDS ARE A PROPERTY OF THE **FILE**, NOT OF THE HARNESS THAT IS
    WRITING IT. `pi` and `claude`/`claude-code` all declare the project
    `.mcp.json`, so `tortoise onboard --harness claude` replaces the `tortoise`
    entry in the VERY file `pi`'s `mcp-client` extension reads.

    ⛔ AND ONLY THE TIERED LOADER'S OWN LAYERS COUNT (#14904). `pi` also has a
    built-in loader reading `mcp.json`, which has no `lazy` field at all: carrying a
    tier into that file would write a key its reader ignores and claim a tier a
    file cannot hold.
    """
    target = path.resolve()
    readers: list[str] = []
    for harness in sorted(TIERED_HARNESSES):
        for rel in _tier_layers(harness):
            if _layer_path(harness, rel, project_dir) == target:
                readers.append(harness)
                break
    return readers


def _layer_rank(harness: str, path: Path, project_dir: Path) -> int | None:
    """`path`'s position in the harness's read order — 0 is HIGHEST precedence.

    `HARNESS_CONFIG_PATHS` lists the layers most-specific first, and
    `read_entry` merges them in that order, so the index IS the precedence.
    """
    for index, rel in enumerate(_tier_layers(harness)):
        try:
            if _layer_path(harness, rel, project_dir) == path.resolve():
                return index
        except OSError:            # a path we cannot resolve ranks nothing
            continue
    return None


def _other_active_declaration(harness: str, loaders, chosen: str | None,
                             project_dir: Path) -> tuple[str, str] | None:
    """`(loader, path)` where ANOTHER active loader also declares `tortoise`.

    ⛔ TWO LIVE DECLARATIONS ARE TWO CONNECTIONS (#14904 review round, P2). The
    installer writes ONE pair — the one belonging to the loader that actually runs —
    precisely so the same server name is not connected twice and the agent does not
    get a duplicate `mcp__tortoise__*` tool surface. But a box that had the
    `mcp-client` extension installed AFTER the first install leaves the built-in's
    user-layer declaration behind, and BOTH loaders then read a live entry while the
    install reports only the new file. Measured, plain-pi box: `write_config("pi",
    <repo>)` wrote `<home>/.pi/agent/mcp.json`; then the extension appeared and the
    same call wrote `<repo>/.mcp.json`, `refusals: []`, actions naming only the new
    loader — with `<home>/.pi/agent/mcp.json` still declaring `mcpServers.tortoise`.

    Reported, never silently deleted: removing an entry from a loader's layer is a
    user decision (that loader may be the ONLY one a different pi process uses), but
    leaving it unmentioned is how the duplicate goes unnoticed.

    ⛔ "DECLARED" IS NOT "CONNECTED" (round 2, P2). Asking the raw file made this fire
    on entries the other loader would NOT connect: an `enabled: false` user layer (the
    module's own verdict for it is `entry-disabled` — "the tools are NOT present"),
    and a trust-gated PROJECT layer pi has not been trusted for (verdict
    `entry-absent`). Both produced "the agent gets TWO connections" beside a verdict
    that says otherwise, and prescribed deleting a committed, correct project config.
    The two gates below are the SAME ones `read_entry_ex` applies, so the warning and
    the verdict cannot disagree.
    """
    base = Path(project_dir).resolve()
    for loader in loaders:
        if loader.name == chosen:
            continue
        rels = (*loader.project, *loader.user)
        if loader.trust_gated_project is True and \
                mcp_selfcheck.pi_project_trust(base) is not True:
            # pi skips this loader's project layer until the project is trusted, so an
            # entry living only there is not a live connection.
            rels = loader.user
        try:
            source, entry, _read, _status = mcp_selfcheck._read_entry_for_layers(
                harness, base, rels,
                walkup=loader.walkup_project is not False,
                merge_mode=loader.merge_mode, loader=loader)
        except Exception:            # a layer we cannot read declares nothing
            continue
        if not source or entry is None:
            continue
        # `enabled: false` is a retained entry pi does not connect, and an entry pi's
        # validator rejects is dropped entirely — neither is a second connection.
        if mcp_selfcheck.loader_entry_disabled(loader, entry):
            continue
        if (canonical_harness(harness) == "pi"
                and mcp_selfcheck._entry_validation_error(entry) is not None):
            continue
        # ⛔ AND THE PROJECT-SCOPE `auth` EXCLUSION (round 8, P2). pi's built-in loader
        # DROPS a project entry that declares a credential provider — "auth is only
        # allowed in the global mcp.json" (`dist/extensions/mcp/config.js`) — so such
        # an entry is not a second connection. This is the SAME gate
        # `_read_entry_for_layers`' replacement arm applies; the warn/verdict pair
        # disagreed here only because that arm needs BOTH layers present, and a
        # project-only declaration never reaches it. Measured: both loaders live,
        # project trusted, `<proj>/.pi/mcp.json` carrying `url` + `auth` → this warning
        # fired and advised deleting a valid, committed project config.
        if loader.merge_mode == "replace" and "url" in entry and "auth" in entry:
            user_layers = {str(mcp_selfcheck._resolve_layer(rel))
                           for rel in loader.user}
            if source not in user_layers:
                continue
        return loader.name, source
    return None


def _carry_tier_fields(out: InstallResult, harness: str, path: Path,
                       project_dir: Path, entry: dict,
                       existing: object, *, dry_run: bool = False) -> None:
    """Keep the tier fields when a NON-tiered harness rewrites a shared file.

    The other half of `bridge_entry`'s explicit `lazy: false`: the field must not
    be UNDONE by an install that has no tier of its own but writes the same file.
    Only fields the new entry does not already set are carried, so this can never
    override an explicit decision — and only on a file a tiered harness reads, so
    no unknown key is invented for a harness that has no tier.
    """
    if canonical_harness(harness) in TIERED_HARNESSES:
        return
    if not isinstance(existing, dict):
        return
    readers = _tiered_readers_of(path, project_dir)
    if not readers:
        return
    # ⛔ GATE ON EITHER TIER FIELD, NOT ONLY `lazy`. An existing entry may carry
    # `timeoutMs` WITHOUT `lazy` — `read_entry`'s own comment names that shape as the
    # extension's recovery hint ("set ONLY `timeoutMs` in `.mcp.json`") — and returning
    # early on it dropped the connect budget, leaving an eager entry on pi's 15 s
    # default: the very failure `EAGER_TIMEOUT_MS` exists to prevent. Measured: an
    # existing entry with `timeoutMs: 60000` and no `lazy` → `write_config("claude", …)`
    # wrote no `timeoutMs` at all.
    if not any(f in existing for f in TIER_FIELDS):
        return
    carried = [f for f in TIER_FIELDS if f in existing and f not in entry]
    for field_name in carried:
        entry[field_name] = existing[field_name]
    if carried:
        kept = ", ".join(f"`{c}`" for c in carried)
        reader_list = ", ".join(readers)
        # ⛔ ONLY WHEN THE TIER FIELD WAS ACTUALLY CARRIED. Reading
        # `entry.get(TIER_FIELD)` unconditionally made the `timeoutMs`-only carry —
        # `mcp-client`'s own documented recovery shape ("raise `timeoutMs` … set only
        # that field") — report `lazy: null` as a kept value and assert "because the
        # entry now SETS it, no machine-level base can override it": the entry sets no
        # `lazy` at all, so a base declaring `lazy: true` DOES decide the tier, and
        # the very next line of the same command said so ("NO layer declares `lazy` …
        # WILL re-lazify it"). Measured on `{timeoutMs: 60000}` with no `lazy`, with
        # and without a `lazy: true` base, dry and real.
        value = (entry.get(mcp_selfcheck.TIER_FIELD)
                 if mcp_selfcheck.TIER_FIELD in carried else _TIER_ABSENT)
        if value is _TIER_ABSENT:
            # `timeoutMs` without a tier field: the budget travelled, the TIER DID
            # NOT — say exactly that, including who still decides it.
            # ⛔ THE REMEDY MUST BE THE ONE THAT CAN DO IT. "re-run `tortoise onboard
            # --harness <this install's harness>`" cannot pin a tier when this
            # install is `claude`/`cursor`/`codex`: those entries carry no `lazy`
            # field at all (`bridge_entry` writes it for `TIERED_HARNESSES` only), so
            # the re-run leaves the tier exactly as undecided as it was. The harness
            # that CAN pin it is the tiered READER of this file — `readers[0]` — which
            # is also what `_report_tier`'s own line below says. Measured: `claude`
            # install over `{timeoutMs: 60000}` printed "re-run … --harness claude to
            # pin it"; re-running it left `lazy` absent from the file again.
            pin_by = readers[0]
            out.actions.append(
                f"tier: kept {kept} on the "
                f"`{mcp_selfcheck.SERVER_NAME}` entry — {path} is also read by "
                f"{reader_list}, and NO tier field was carried: a machine-level base "
                f"that sets `\"{mcp_selfcheck.TIER_FIELD}\": true` still decides the "
                f"tier for that reader, so re-run "
                f"`tortoise onboard --harness {pin_by}` to pin it "
                f"(#14897)"
                + (" (planned)" if dry_run else ""))
            return
        # ⛔ ASK THE LOADER'S QUESTION, NOT A LITERAL. The gate used to be
        # `value is False`, so every other carried value — `1`, `"true"`, `0`,
        # `"false"`, `null` — was announced as "NOT eager", while the loader's own
        # `cfg.lazy === true` (and `effective_tier`) calls all of them EAGER. The
        # same command then printed the opposite sentence about the same file.
        # Measured: existing entry `lazy: 1`, `write_config("claude", …)` → "the
        # value kept is `lazy: 1`, which is NOT eager … stay behind `mcp_load`"
        # alongside "connected at SESSION START because … declares `lazy: 1`".
        if value is True:
            # The value IS the lazy landing: say so, and say what fixes it.
            out.actions.append(
                f"tier: kept {kept} on the "
                f"`{mcp_selfcheck.SERVER_NAME}` entry — {path} is also read by "
                f"{reader_list}, and the value kept is "
                f"`{mcp_selfcheck.TIER_FIELD}: {json.dumps(value)}`, which IS lazy: "
                f"the `{mcp_selfcheck.SERVER_NAME}_*` tools stay behind `mcp_load` "
                f"for that reader until `\"{mcp_selfcheck.TIER_FIELD}\": false` is "
                f"declared on {path} (#14897)"
                # ⛔ --dry-run WRITES NOTHING, so "kept" must not be a past-tense
                # accomplished action: every sibling planned message in this file
                # says "(planned)", and the whole-document re-write message was
                # already corrected for exactly this.
                + (" (planned)" if dry_run else ""))
        else:
            # ⛔ TWO DIFFERENT REASONS THE KEPT VALUE IS NOT LAZY, AND NEITHER IS
            # "the field is protecting you" unless the value is literally `false`.
            #   * `false` — a DECLARATION: it is what stops a base that sets
            #     `lazy: true`. Drop it and the entry is eager only until such a
            #     base appears — which is the honest cost, not "back behind
            #     `mcp_load`" (measured: entry `lazy: false` and NO base at all →
            #     dropping the field leaves `('eager', '')`).
            #   * anything else (`1`, `"true"`, `0`, `"false"`, `null`) — the loader
            #     compares `cfg.lazy === true`, so all of these read EAGER, but none
            #     of them SAYS eager. The old gate was `value is False`, so all of
            #     them were announced as "NOT eager … stay behind `mcp_load`" while
            #     `effective_tier` reported the same file EAGER in the next line.
            if value is False:
                why = ("that DECLARES the tier, so a machine-level base that sets "
                       f"`\"{mcp_selfcheck.TIER_FIELD}\": true` cannot re-lazify it; "
                       "dropping the field would leave the tools eager only until "
                       "such a base appears")
            else:
                # ⛔ THE CARRY ITSELF IS THE IMMUNITY. This value is now SET on the
                # entry, and the merge gives the repo every field it SETS — so a base
                # declaring `lazy: true` cannot override it. The old wording said the
                # opposite ("not immune to a base that sets `lazy: true`"), which is
                # false for every value this branch covers. `false` is still the value
                # to prefer, because it STATES the intent instead of relying on the
                # loader's strict `=== true`.
                why = ("the loader compares `cfg.lazy === true`, so this value reads "
                       "EAGER and, because the entry now SETS it, no machine-level "
                       "base can override it; `false` is still the value to prefer "
                       "because it states the intent instead of leaving the tier to a "
                       "non-boolean")
            out.actions.append(
                f"tier: kept {kept} on the "
                f"`{mcp_selfcheck.SERVER_NAME}` entry — {path} is also read by "
                f"{reader_list}, and the value kept is "
                f"`{mcp_selfcheck.TIER_FIELD}: {json.dumps(value)}`; {why} "
                f"(#14897)"
                + (" (planned)" if dry_run else ""))


def canonical_harness(harness: str) -> str:
    """The harness key the seam/version tables are keyed by."""
    return HARNESS_ALIASES.get(harness, harness)

#: THE TWO SENTENCES (#14607 part B), plus the one command that makes them
#: actionable. Wording is the issue's own; the fix line is the AX admission test
#: ("if the third part cannot be written, the surface must not refuse").
INSTRUCTIONS = f"""{BEGIN_MARK}
## Tortoise: reads go through the MCP

Reads go through the Tortoise MCP (`tortoise_*` tools). Never hand-roll HTTP to
`/v1/…` and never query the graph directly.

If the `tortoise_*` tools are absent, or the server reports not-loaded, that is a
**product defect**: stop, report it, and fix the MCP — do not silently work around
it. One command names the reason:

```bash
tortoise mcp-status
```
{END_MARK}
"""


@dataclass
class InstallResult:
    harness: str
    wrote: list[str] = field(default_factory=list)      # files actually written
    planned: list[str] = field(default_factory=list)    # files that would change
    diffs: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)   # things NOT done, and why
    actions: list[str] = field(default_factory=list)    # writes that LANDED (#10241)
    verdict: mcp_selfcheck.Verdict | None = None

    @property
    def ok(self) -> bool:
        return bool(self.verdict and self.verdict.ok)


# ── The credential-free entry ─────────────────────────────────────────────

def bridge_entry(*, url: str | None = None,
                 python: str | None = None,
                 harness: str | None = None,
                 loader: str | None = None) -> dict:
    """The harness entry for the bridge: no credential, no `${VAR}`, nothing stale.

    By default (`python is None`) this emits the distribution-unique console
    script `tortoise-mcp-bridge` on PATH (#17674) with an explicit empty `args`
    list — NOT an absolute virtualenv path (#9475) and NOT bare `python3 -m
    tortoise.mcp_bridge` (which collides with the unrelated PyPI `tortoise` ORM
    package or resolves Python < 3.12 on systems where `python3` is not the
    `tortoise-graph` environment). Setting `"args": []` explicitly ensures a
    repo-level entry overrides any legacy `args: ["-m", "tortoise.mcp_bridge"]`
    inherited from a machine-level base layer under per-field merging.

    Passing an explicit Python interpreter via `python=` (e.g. `"python3.12"`)
    preserves the compatibility form `{"command": python, "args": ["-m",
    "tortoise.mcp_bridge"]}`. Passing `tortoise-mcp-bridge` (or a path ending
    in `tortoise-mcp-bridge`) emits `"args": []`.

    ⛔ **THE ENTRY IS EXPLICITLY EAGER ON A TIERED HARNESS, AND THAT KEY IS THE
    WHOLE FIX (#14897).** An entry that OMITS `lazy` does not mean "eager" — it
    means "whatever the layer underneath says". pi's loader merges
    `~/.pi/agent/.mcp.json` under the repo's file *"repo winning each field it SETS
    and inheriting each field it OMITS"* (`mergeMcpLayers`), and `lazy` is in
    neither transport-field list, so nothing ever deletes it: a machine-local base
    carrying `lazy: true` re-lazified every install, and `mcp_selfcheck` — whose
    live call proves the ENDPOINT — reported `26 tools registered` for an entry the
    agent would only reach through a manual `mcp_load`. MEASURED in this repo's own
    worktree before this: the merged effective entry was
    `{lazy: True, idleTimeoutMs: 900000, timeoutMs: 60000}` inherited from
    `~/.pi/agent/.mcp.json` over an installer entry that declared none of them.

    Writing `lazy: false` makes the repo layer WIN that field, so the base can no
    longer decide it. `timeoutMs` travels with it for the reason on
    `EAGER_TIMEOUT_MS`: an eager connect on the cold hosted endpoint runs at the
    edge of pi's 15 s default budget, and an eager entry that times out is a
    session start with no tools — the same defect, louder.

    ⛔ **THE EAGER KEY IS THE LOADER'S, NOT THE HARNESS'S (#14904).** pi has TWO
    loaders and they do not share a vocabulary: `mcp-client` reads `lazy` /
    `timeoutMs`, pi's BUILT-IN loader reads `exposure` / `timeout` and has no
    `lazy` at all. Writing one loader's keys into the other's file would be a key
    nothing reads (and, worst case, the built-in's `codemode` default would leave
    the tools reachable only from a script). `loader` names which mechanism the
    entry is FOR; omitted means the tiered `mcp-client` shape, which is what every
    pre-#14904 caller wrote.
    """
    command = python or DEFAULT_BRIDGE_COMMAND
    args = [] if mcp_selfcheck._is_bridge_command(command) else [
        "-m", "tortoise.mcp_bridge"
    ]
    entry = {
        "type": "stdio",
        "command": command,
        "args": args,
        "env": {"TORTOISE_MCP_URL": url or default_url()},
    }
    builtin = loader == "pi-builtin"
    if canonical_harness(harness or "") in TIERED_HARNESSES and not builtin:
        entry["lazy"] = False
        entry["timeoutMs"] = EAGER_TIMEOUT_MS
    elif builtin:
        # The built-in loader has no tier field; `exposure: direct` is how an entry
        # asks it to DECLARE the tools to the model on the first turn.
        entry["exposure"] = BUILTIN_EAGER_EXPOSURE
        entry["timeout"] = EAGER_TIMEOUT_S
    entry["_comment"] = (
        "Registered by `tortoise onboard`. Deliberately carries NO "
        "credential: the bridge resolves the key on every request from "
        "TORTOISE_API_KEY / TORTOISE_MCP_API_KEY (in that precedence: the "
        "first one SET AND NON-BLANK wins — an exported-but-empty name falls "
        "through) / ./.tortoise / ~/.tortoise/credentials.json "
        "(#10605 — a credential in a config is a capture of an env var the "
        "harness read once, at spawn; #5200 — the fleet exports the second "
        "name, so naming only the first here read as 'your key is not "
        "supported')."
        + (" `\"lazy\": false` is EXPLICIT so a machine-level base config "
           "cannot inherit `lazy: true` onto this entry and hide the "
           "`tortoise_*` tools behind a manual load (#14897); `timeoutMs` "
           "covers the hosted endpoint's measured cold connect."
           if "lazy" in entry else "")
        + (" `\"exposure\": \"direct\"` is pi's BUILT-IN loader's eager "
           "mechanism (its default, `codemode`, leaves the tools reachable "
           "only from a script or `tool_search`), and `timeout` is seconds "
           "on that loader (#14904)."
           if builtin else "")
        + " Diagnose with `tortoise mcp-status`."
    )
    return entry


def native_bridge_entry(harness: str, base: dict | None = None, *,
                        url: str | None = None, python: str | None = None,
                        loader: str | None = None) -> dict:
    """Shape the credential-free bridge entry for `harness`'s native dialect.

    The existing harnesses (`claude`, `codex`, `cursor`, `pi`) use the portable
    `mcpServers` entry verbatim (`type: stdio`, command/args/env, `_comment`).
    The seven added harnesses document narrower/different local-entry shapes:
    Copilot wants `type: stdio` + `tools`; Gemini/Kiro/Windsurf/Cline omit
    `type`; OpenCode/Kilo take a `command` ARRAY plus an `environment` map, and
    Kilo adds `enabled`. Writing the wrong dialect would be a config the loader
    ignores or rejects, so each shape is pinned by tests.
    """
    base = base if base is not None else bridge_entry(
        url=url, python=python, harness=harness, loader=loader)
    canonical = canonical_harness(harness)
    command = base.get("command", DEFAULT_BRIDGE_COMMAND)
    args = list(base.get("args") or [])
    env = dict(base.get("env") or {})
    if canonical == "copilot":
        return {"type": "stdio", "command": command, "args": args,
                "env": env, "tools": ["*"]}
    if canonical in ("gemini", "windsurf", "kiro", "cline"):
        return {"command": command, "args": args, "env": env}
    if canonical == "opencode":
        return {"type": "local", "command": [command, *args],
                "environment": env}
    if canonical == "kilocode":
        return {"type": "local", "command": [command, *args],
                "environment": env, "enabled": True}
    return base


# ── Config merge (idempotent, diffs shown, foreign entries preserved) ─────

def _config_path(harness: str, project_dir: Path, *,
                 scope: str = "auto") -> Path | None:
    """The config file to WRITE, for the requested scope.

    Scope is explicit rather than inferred from whichever file happens to exist,
    because "write the one that is there" is how an installer silently edits a
    user's GLOBAL config while the command was run inside a project — a change
    that is neither reviewable in a diff nor scoped to the repository the user
    asked about.

    ⛔ **`auto` WRITES WHERE THE RUNNING LOADER READS (#14904).** Two facts decide
    it, and neither is a preference:

      * pi's TWO loaders read DIFFERENT FILES — `.mcp.json` for the `mcp-client`
        extension, `.pi/mcp.json` for pi's built-in loader. A path chosen without
        asking which loader runs is a coin flip that lands green either way.
      * of pi's two project layers, only the extension's is read
        unconditionally: the built-in's project layer is IGNORED until the project
        is trusted (measured — `pi mcp list` says so in as many words). So for the
        built-in loader the layer that is read on every session is the USER one,
        and `auto` targets it rather than writing a project file whose effect
        depends on a trust decision the user has not made yet.

    An explicit `--scope project` is still honoured exactly: the caller asked for
    that layer, and the verdict then reports what that layer actually does — a
    TRUSTED project greens it (pi's own `~/.pi/agent/trust.json` decision is read),
    and an untrusted or undecided one abstains with `project-not-trusted` instead of
    greening a file the loader skips.

    ⛔ THE PROMISE IS "WITHIN THE PROJECT", NOT "INSIDE `project_dir`". Inside a git
    work tree `project` resolves to the layer the HARNESS loads, which is the
    repo-root file — so an install run from `<repo>/tortoise` edits `<repo>/.mcp.json`
    and `<repo>/AGENTS.md` on purpose (a nested file would shadow it). Outside a
    work tree it never escapes `project_dir` (see `mcp_selfcheck.write_layer`):
    `cd ~/scratch && tortoise onboard --harness pi` used to write `~/AGENTS.md`
    while reporting project scope.
    """
    # ⛔ RESOLVE FIRST: the CLI's default is the RELATIVE `Path(".")`, and
    # `Path(".").parents == []`, so every walk below stayed in the cwd and the
    # installer wrote `<cwd>/.mcp.json` — a nested file that SHADOWS the repo root
    # for every session started below it. `read_entry` resolves, so installer and
    # verifier disagreed about which file is the repo layer.
    project_dir = Path(project_dir).resolve()
    loaders = mcp_selfcheck.active_loaders(harness, project_dir)
    if not loaders:
        # Nothing would read the file: writing is not a partial fix, it is litter.
        return None
    # ⛔ ONE LOADER'S LAYERS. The union across loaders is the READ set (a file any
    # of them may consult); a WRITE must belong to exactly one mechanism, or the
    # same server ends up declared twice and connected twice.
    primary = loaders[0]
    if scope == "auto":
        # `auto` = the project layer, EXCEPT where that layer is KNOWN to be
        # ignored until project trust — then the layer read on every session is the
        # user one. Only a KNOWN gate flips it: `None` means "not established for
        # this loader", and inventing a policy from an unknown would move a
        # harness's config on a guess.
        scope = ("user" if (primary.trust_gated_project is True
                           or primary.default_scope == "user"
                           or not primary.project) else "project")
    project_rels = list(primary.project)
    user_rels = list(primary.user)
    # ⛔ THE WRITE WALK IS THE LOADER'S WALK. `primary.walkup_project is False` means
    # the loader joins the cwd and searches no ancestor (pi's built-in), so writing
    # the repo-root file from `<repo>/sub` puts the entry where a session started in
    # `<repo>/sub` — the cwd the install was run from — never looks. Measured from
    # `<repo>/sub`: the installer wrote `<repo>/.pi/mcp.json` and the verdict then
    # reported that path as read.
    if scope == "user":
        for rel in user_rels:
            path = mcp_selfcheck._resolve_layer(rel)
            if path.exists():
                return path
        return (mcp_selfcheck._resolve_layer(user_rels[0])
                if user_rels else None)
    if not project_rels:
        # ⛔ A HARNESS WITH NO PROJECT LAYER HAS NO `project` SCOPE. There is no file
        # to name, and inventing `<repo>/.mcp.json` made the TOML refusal tell a
        # Codex user to paste a `[mcp_servers.tortoise]` table into a file Codex
        # never reads, while claiming it was "TOML" (`--scope` defaults to project).
        # `write_config` refuses TOML harnesses by their REAL path before this; `None`
        # is the honest answer for any other caller.
        return None
    for rel in project_rels:
        # ⛔ Resolve the project layer the SAME way `read_entry` does. Writing
        # `<project_dir>/<rel>` while the verifier walks UP to the git top-level
        # created a NEW nested `.mcp.json` that then SHADOWED the repo-root config
        # for every session started below it (hiding that file's other servers),
        # and the verification agreed because it read back the file the installer
        # had just made. Measured from `<repo>/tortoise`: wrote
        # `<repo>/tortoise/.mcp.json` while the root one already existed.
        found = mcp_selfcheck.write_layer(
            project_dir, rel, walkup=primary.walkup_project is not False)
        if found is not None and found.exists():
            return found
    root = project_dir if primary.walkup_project is False else (
        mcp_selfcheck._repo_root(project_dir) or project_dir)
    # ⛔ The layer to CREATE is not always the most specific READ layer: Devin's
    # local override outranks its shared project file on read but is auto-excluded
    # from Git, so `--scope project` must still create the shared, diff-reviewable
    # file (`Loader.project_create`).
    create_rel = primary.project_create or (
        project_rels[0] if project_rels else ".mcp.json")
    return root / create_rel


_JSON_WS = " \t\n\r"


def _read_text(path: Path) -> str:
    """Read `path` WITHOUT newline translation, so `\\r\\n` survives the round trip.

    ⛔ `Path.read_text` opens in universal-newline mode, so every `\\r\\n` became
    `\\n` BEFORE the merge and the diff were computed: a CRLF config then landed
    all-LF while the diff shown for approval was a one-member change with no `\\r`
    in it (measured: 6 `\\r` in, 0 out, one `-` line). That is the
    reformat-the-user-did-not-ask-for class this module exists to prevent, hidden by
    the very diff the installer shows to justify it.
    """
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_text(path: Path, text: str) -> None:
    """Write `text` with `newline=""`, so an existing `\\r\\n` is not translated out."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def _newline_of(text: str) -> str:
    """The file's OWN line terminator: `\\r\\n` when it uses one, else `\\n`.

    Used for the lines this installer INSERTS, so a CRLF config does not end up
    with LF members (the same reformat, one line at a time).
    """
    return "\r\n" if "\r\n" in text else "\n"


def _skip_ws(text: str, i: int) -> int:
    while i < len(text) and text[i] in _JSON_WS:
        i += 1
    return i


def _member_span(text: str, key: str, start: int = 0) -> tuple[int, int] | None:
    r"""`(value_start, value_end)` of `key` in the JSON OBJECT that begins at `start`.

    ⛔ NESTING-AWARE BY CONSTRUCTION, and that is the fix: the previous
    implementation was `re.search(rf'"{name}"\s*:\s*', text)`, which matched the
    FIRST occurrence **anywhere** in the document. A file whose `profiles` object
    held a `"tortoise"` key had that unrelated object overwritten with the server
    entry, the entry never reached `mcpServers`, and `write_config` reported the
    file as updated — two silent consequences reported as success, reachable on
    an advertised path (`--scope user` for `claude` targets `~/.claude.json`,
    whose `projects` map holds arbitrary per-project state).

    Each value is consumed by `json.JSONDecoder.raw_decode`, which skips a whole
    object/array, so a `"key"` inside a nested object can never be mistaken for
    this object's member. Returns None when the object has no such member, or
    when the text at `start` is not a JSON object.
    """
    decoder = json.JSONDecoder()
    i = _skip_ws(text, start)
    if i >= len(text) or text[i] != "{":
        return None
    i = _skip_ws(text, i + 1)
    while i < len(text) and text[i] == '"':
        try:
            name, i = decoder.raw_decode(text, i)
        except ValueError:
            return None
        if not isinstance(name, str):
            return None
        i = _skip_ws(text, i)
        if i >= len(text) or text[i] != ":":
            return None
        i = _skip_ws(text, i + 1)
        value_start = i
        try:
            _value, value_end = decoder.raw_decode(text, i)
        except ValueError:
            return None
        if name == key:
            return value_start, value_end
        i = _skip_ws(text, value_end)
        if i < len(text) and text[i] == ",":
            i = _skip_ws(text, i + 1)
            continue
        return None
    return None


def _splice_entry(text: str, name: str, entry: dict) -> str:
    """Replace ONE entry's value in the JSON TEXT, preserving every other byte.

    Why text surgery instead of `json.dumps(whole document)`: a round trip
    reformats what the installer was not asked to touch (this repo's own
    `.mcp.json` mixes `\\u2014`-escaped and literal em-dashes by hand), so a
    one-entry change would arrive as a whole-file rewrite — the opposite of the
    "merge, never overwrite" promise, and unreviewable in a diff.

    The entry is located by walking the document's STRUCTURE
    (`mcpServers` → `name`), never by text search, so an identically-named key in
    an unrelated object can never be the thing that gets rewritten.

    ⛔ BOTH shapes are spliced, because the FIRST INSTALL is the common path: when
    `name` is absent from an existing `mcpServers` object, the member is INSERTED
    into it (comma + the same indentation the file already uses) rather than the
    caller re-dumping the document — measured before this: a config holding another
    server came back with its `\\u2014` escapes expanded and its objects re-flowed,
    which is exactly the reformat this function exists to prevent. An EMPTY
    `mcpServers` object is spliced too, without a leading comma.

    LINE ENDINGS ARE THE FILE'S OWN: `\r\n` is never translated (the text comes
    from `_read_text`) and every line this function INSERTS uses the terminator the
    document already uses, so a CRLF config stays CRLF.

    Returns the edited text, or "" when there is no spliceable **TOP-LEVEL**
    `mcpServers` object: the key is absent, it exists only NESTED inside another
    object (`~/.claude.json`'s `projects.<path>.mcpServers` is the real shape), or
    its FIRST occurrence is not a JSON object (`json.loads` keeps the LAST duplicate,
    this walker reads the FIRST). ⛔ It does NOT police the round trip — `write_config`
    re-parses what will be written and refuses there; this function never sees the
    caller's intended document. ⛔ NO member/brace LAYOUT is refused — the closing
    brace sharing the last member's line is spliced like any other (an earlier cut
    of this docstring listed it as a bail-out, which sent that common hand-written
    shape through a whole-document dump). The caller then falls back to a full dump,
    and SAYS so.
    """
    servers = _member_span(text, "mcpServers")
    if servers is None:
        return ""
    if servers[0] >= len(text) or text[servers[0]] != "{":
        return ""
    span = _member_span(text, name, servers[0])
    if span is None:
        return _insert_member(text, name, entry, servers[0], servers[1])
    start, end = span
    nl = _newline_of(text)
    # Match the indentation of the value being replaced: everything after the
    # first line of the dumped entry shifts right by the original indent.
    line_start = text.rfind("\n", 0, start) + 1
    indent = text[line_start:start]
    indent = indent[:len(indent) - len(indent.lstrip())]
    dumped = json.dumps(entry, indent=2, ensure_ascii=False)
    body = dumped.replace("\n", nl + indent)
    return text[:start] + body + text[end:]


def _insert_member(text: str, name: str, entry: dict,
                   obj_start: int, obj_end: int) -> str:
    """Add `name: entry` to the JSON object spanning `[obj_start, obj_end)`.

    Every byte outside that object is returned unchanged, and the member's
    indentation is taken from the file (the object's own line indent + two
    spaces) rather than hard-coded, so a 4-space or tab-preferring config keeps
    its own style. An object written INLINE (`{"other": …}`) gets an inline
    member, because inserting a multi-line value there would reformat the line it
    shares. Inserted lines use the document's OWN terminator (`_newline_of`).

    ⛔ This function NEVER returns "" — the caller has already proved the object is
    a JSON object, so every member/brace LAYOUT is spliced, including the closing
    brace sharing the last member's line (an earlier cut returned "" for that
    layout, which sent the common hand-written shape through a whole-document
    re-dump).
    """
    nl = _newline_of(text)
    close = obj_end - 1                       # the object's own `}`
    inner = text[obj_start + 1:close]
    one_line = "\n" not in inner
    dumped = json.dumps(entry, indent=2, ensure_ascii=False)
    if one_line:
        compact = json.dumps(entry, ensure_ascii=False)
        member = f'"{name}": {compact}'
        if not inner.strip():
            return text[:obj_start + 1] + member + text[close:]
        return text[:close].rstrip() + ", " + member + text[close:]
    # ── multi-line object: find the line holding the closing brace, insert ABOVE it
    line_start = text.rfind("\n", 0, close) + 1
    obj_line_start = text.rfind("\n", 0, obj_start) + 1
    base = text[obj_line_start:obj_start]
    base = base[:len(base) - len(base.lstrip())]
    # The file's OWN member indent wins when it already has a member (a 4-space or
    # tab-preferring config must not receive a 2-space member); the object's line
    # indent + two spaces is the fallback for an object that is empty.
    own = re.search(r'\n([ \t]*)"', text[obj_start:close])
    member_indent = own.group(1) if own else base + "  "
    body = dumped.replace("\n", nl + member_indent)
    line = f'{member_indent}"{name}": {body}'
    if not inner.strip():
        return text[:line_start] + line + nl + text[line_start:]
    if text[line_start:close].strip():
        # ⛔ The closing brace SHARES its line with the last member's value — the
        # common hand-written shape (`"other": {"a": 1}}`), and the shape an
        # earlier cut of this function REFUSED, which re-dumped the whole document
        # over a layout it simply did not anticipate. Insert AT the brace instead:
        # the comma lands after that value and the new member starts its own line.
        return text[:close] + "," + nl + line + nl + text[close:]
    return (text[:line_start].rstrip("\n").rstrip() + "," + nl + line + nl
            + text[line_start:])


def _splice_member_path(text: str, container: tuple[str, ...], name: str,
                        entry: dict, *, scan_text: str | None = None) -> str:
    """Splice `container -> name: entry` into JSON/JSONC text, preserving the rest.

    Used for the nested dialect containers (`mcp.servers` on OpenCode, top-level
    `mcp` on Kilo Code). `scan_text` is the comment-blanked copy whose offsets
    match `text`; spans are read from it and written into `text`, so comments and
    formatting outside the touched member survive byte for byte. Returns "" when
    no splice is possible (the caller falls back to a whole-document dump).
    """
    scan = scan_text if scan_text is not None else text
    decoder = json.JSONDecoder()
    start = _skip_ws(scan, 0)
    if start >= len(scan) or scan[start] != "{":
        return ""
    try:
        _value, doc_end = decoder.raw_decode(scan, start)
    except ValueError:
        return ""

    def has_comma_between(lo: int, hi: int) -> bool:
        """Is there a real `,` in `text[lo:hi]` outside comments?"""
        k = lo
        while k < hi:
            ch = text[k]
            if ch in " \t\r\n":
                k += 1
                continue
            if ch == "/" and k + 1 < hi and text[k + 1] == "/":
                k += 2
                while k < hi and text[k] not in "\r\n":
                    k += 1
                continue
            if ch == "/" and k + 1 < hi and text[k + 1] == "*":
                k += 2
                while k + 1 < hi and not (text[k] == "*" and text[k + 1] == "/"):
                    k += 1
                k += 2
                continue
            return ch == ","
        return False

    def insert_member(obj_start: int, obj_end: int, key: str, value: dict) -> str:
        """Insert `key: value` into the object, comment-safe (JSONC)."""
        close = obj_end - 1
        j = close - 1
        while j > obj_start and scan[j] in " \t\r\n":
            j -= 1
        has_members = j > obj_start
        trailing_comma = has_members and has_comma_between(j + 1, close)
        nl = _newline_of(text)
        dumped = json.dumps(value, indent=2, ensure_ascii=False)
        line_start = text.rfind("\n", 0, close) + 1
        close_on_own_line = scan[line_start:close].strip() == ""
        base = scan[text.rfind("\n", 0, obj_start) + 1:obj_start]
        base = base[:len(base) - len(base.lstrip())]
        own = re.search(r'\n([ \t]*)"', scan[obj_start:close])
        member_indent = own.group(1) if own else base + "  "
        if not has_members and close_on_own_line:
            line = f'{member_indent}"{key}": {dumped.replace(chr(10), nl + member_indent)}'
            return text[:line_start] + line + nl + text[line_start:]
        if not has_members:
            if "\n" not in scan[obj_start:obj_end]:
                compact = json.dumps(value, ensure_ascii=False)
                member = f'"{key}": {compact}'
                return text[:close] + member + text[close:]
            line = f'{member_indent}"{key}": {dumped.replace(chr(10), nl + member_indent)}'
            return text[:close] + line + nl + text[close:]
        insert_text = text
        extra = 0
        if not trailing_comma:
            insert_text = text[:j + 1] + "," + text[j + 1:]
            extra = 1
        body = dumped.replace("\n", nl + member_indent)
        line = f'{member_indent}"{key}": {body}'
        if close_on_own_line:
            at = line_start + extra
            return insert_text[:at] + line + nl + insert_text[at:]
        at = close + extra
        return insert_text[:at] + nl + line + nl + base + insert_text[at:]

    def walk(obj_start: int, obj_end: int, keys: tuple[str, ...]) -> str:
        if not keys:
            span = _member_span(scan, name, obj_start)
            if span is None:
                return insert_member(obj_start, obj_end, name, entry)
            value_start, value_end = span
            nl = _newline_of(text)
            line_start = text.rfind("\n", 0, value_start) + 1
            indent = scan[line_start:value_start]
            indent = indent[:len(indent) - len(indent.lstrip())]
            dumped = json.dumps(entry, indent=2, ensure_ascii=False)
            body = dumped.replace("\n", nl + indent)
            return text[:value_start] + body + text[value_end:]
        key = keys[0]
        span = _member_span(scan, key, obj_start)
        if span is not None:
            value_start, value_end = span
            if scan[value_start] != "{":
                return ""
            return walk(value_start, value_end, keys[1:])
        nested: dict = {name: entry}
        for deeper in reversed(keys[1:]):
            nested = {deeper: nested}
        return insert_member(obj_start, obj_end, key, nested)

    return walk(start, doc_end, container)


def _parse_config(text: str, config_format: str) -> object:
    """Parse a config document; raises ValueError on invalid JSON/JSONC."""
    if config_format == "jsonc":
        return json.loads(mcp_selfcheck.strip_jsonc(text))
    return json.loads(text)


def _config_container(data: dict, container: tuple[str, ...]) -> dict | None:
    """The server-name map at `container`, creating missing nested objects.

    Returns None when an existing intermediate key is not an object (refusal, not
    clobber). Mutates `data` to add missing containers so a later dump writes the
    same document the splice would have produced.
    """
    cur: dict = data
    for key in container:
        nxt = cur.get(key)
        if nxt is None:
            nxt = {}
            cur[key] = nxt
        if not isinstance(nxt, dict):
            return None
        cur = nxt
    return cur


def _toml_table(entry: dict) -> str:
    """The equivalent `[mcp_servers.tortoise]` table, for a harness that reads TOML.

    Offered instead of written: this installer does not own the TOML format, so
    the honest output is the table to paste — not a JSON document in a `.toml`
    file that the harness silently fails to parse.
    """
    args = ", ".join(json.dumps(str(a)) for a in entry.get("args") or [])
    lines = [
        "[mcp_servers.tortoise]",
        f"command = {json.dumps(str(entry.get('command', DEFAULT_BRIDGE_COMMAND)))}",
        f"args = [{args}]",
    ]
    env = entry.get("env") or {}
    if isinstance(env, dict) and env:
        lines.append("")
        lines.append("[mcp_servers.tortoise.env]")
        for key, value in env.items():
            lines.append(f"{key} = {json.dumps(str(value))}")
    return "\n".join(lines)


def write_config(harness: str, project_dir: Path, *, url: str | None = None,
                 dry_run: bool = False, python: str | None = None,
                 scope: str = "auto") -> InstallResult:
    """Merge the bridge entry into the harness config — never overwrite the file.

    Other servers, other keys and unknown fields are preserved verbatim: this is a
    merge, and a merge that reformats a user's unrelated config is a change they
    did not ask for.

    On a harness whose loader has a lifecycle tier the entry is written EAGER and
    the result says so (`_report_tier`); on the others no tier field exists to
    write. ⛔ WHICH FILE, and WHICH EAGER KEY, are both decided by the loader that
    is RUNNING (#14904) — see `_config_path` and `bridge_entry`.
    """
    out = InstallResult(harness=harness)
    canonical = canonical_harness(harness)
    if canonical in INSTRUCTIONS_ONLY_HARNESSES:
        out.refusals.append(
            f"{harness}: no MCP client support (documented in website/setup.md) — "
            f"no MCP config exists to register. The instruction block is written "
            f"to {INSTRUCTION_FILES.get(canonical, 'CONVENTIONS.md')} by "
            f"`tortoise onboard --harness {harness}`; load it with "
            f"`aider --read {INSTRUCTION_FILES.get(canonical, 'CONVENTIONS.md')}` "
            f"or `read:` in `.aider.conf.yml`")
        return out
    loaders = mcp_selfcheck.active_loaders(harness, Path(project_dir).resolve())
    if not loaders and harness not in mcp_selfcheck._TOML_HARNESSES:
        # ⛔ NOTHING WOULD READ THE FILE. Writing one anyway is the exact defect
        # this class exists for: a written, diffed, verified file that no loader
        # consults. The fix names the LOADER, because that is what is missing.
        # ⛔ THE CAUSE IS NOT ALWAYS "no loader is enabled" (round 4, P2). An
        # un-creditable `PI_CODING_AGENT_DIR` also empties `active_loaders`, and the
        # old text then told the user to enable the built-in they already had while
        # this same command's capture half printed the true cause — two contradicting
        # diagnoses in one run. Ask the one declaration of it.
        unresolvable = (mcp_selfcheck.pi_agent_dir_unresolvable()
                        if harness == "pi" else None)
        if unresolvable is not None:
            out.refusals.append(
                f"{harness}: {unresolvable}. No config file would be read, so "
                f"NOTHING was written — set `PI_CODING_AGENT_DIR` to an absolute "
                f"path, `~`, a `~/…` value or a well-formed `file:///abs/path` URL "
                f"(or unset it), then re-run `tortoise onboard --harness {harness}`")
            return out
        out.refusals.append(
            # ⛔ NOT "no MCP loader is enabled" (round 26, P2): a global `!` token this
            # module cannot evaluate — any `..`-bearing spelling, e.g. `!../**` — makes
            # the disabled-ness UNDECIDED, and undecided disables by policy, while pi
            # ENABLES the builtin on that box (measured). The remedy sentence then told
            # the user to keep enabled what was already enabled. Both causes are named.
            # ⛔ AND THE SETTINGS PATH IS RESOLVED, NOT SPELLED (round 27, P2): the
            # predicate reads `_pi_agent_dir()/settings.json`, so a literal
            # `~/.pi/agent/settings.json` on a `PI_CODING_AGENT_DIR` box points at a file
            # pi does not read — #14904 one environment variable over, in the sentence
            # that explains the fix.
            f"{harness}: no MCP loader could be CREDITED on this box, so NO config "
            f"file would be read — nothing written. Check "
            f"`{mcp_selfcheck._pi_agent_dir() / 'settings.json'}` `extensions` for a "
            f"global `!`/`-` token that DISABLES it — either one this module cannot "
            f"evaluate (`!../**` steps out of its base directory, so it is treated as "
            f"disabling) or one that turns the built-in off (`-builtin:mcp`); "
            f"otherwise enable "
            f"{harness}'s MCP support (for pi: keep the built-in MCP support enabled, or "
            f"install the `mcp-client` extension), then re-run "
            f"`tortoise onboard --harness {harness}`")
        return out
    loader_for_entry = loaders[0].name if loaders else None
    stale = _other_active_declaration(harness, loaders, loader_for_entry,
                                      project_dir)

    def _announce_stale(mode: str) -> None:
        """Name the OTHER live declaration — worded for what this run ACTUALLY did.

        ⛔ NOT AT THE TOP OF THE FUNCTION (round 3, P2). Appended unconditionally
        there, the advice "delete … if this box should use only the loader written
        below" was printed on `--dry-run` (where nothing is written) and on a
        REFUSED write (where the write did not happen) — telling a user to delete
        the only live `tortoise` entry on the box in favour of a write that never
        occurred. That is the same false-statement-under-a-mode class this module
        refuses for `redumped`, so the message is emitted where the outcome is
        already known, and never on a refusal.
        """
        if stale is None:
            return
        tail = {
            # ⛔ "ABOVE", NOT "below" (round 4, P2): this action is emitted LAST, and
            # the `loader:` line that names the loader is appended earlier in the list,
            # so "the loader written below" pointed at a block that never names it.
            "wrote": "named on the `loader:` line above",
            "planned": "already on disk (this run changed nothing)",
            "dry": "this run WOULD write (planned; nothing was written)",
        }[mode]
        out.actions.append(
            f"ALSO DECLARED by {stale[0]} in {stale[1]} — both loaders read a live "
            f"`{mcp_selfcheck.SERVER_NAME}` entry, so the agent gets TWO connections "
            f"and a duplicate `mcp__{mcp_selfcheck.SERVER_NAME}__*` tool surface. "
            f"Nothing was removed (that loader may be the one another process "
            f"runs); delete the `{mcp_selfcheck.SERVER_NAME}` member of "
            f"`mcpServers` in that file if this box should use only the loader "
            f"{tail}")

    base_entry = bridge_entry(url=url, python=python, harness=harness,
                              loader=loader_for_entry)
    entry = native_bridge_entry(harness, base_entry)
    if harness in mcp_selfcheck._TOML_HARNESSES:
        # ⛔ FORMAT IS CHECKED BEFORE ANY PATH IS RESOLVED, AND THE PATH NAMED IS THE
        # ONE THE HARNESS READS. This used to run after `_config_path`, so a Codex
        # install at the DEFAULT scope reported `<repo>/.mcp.json` — three false
        # statements in one refusal (that file is not TOML, it is not Codex's
        # config, and Codex never reads it) and the reader was told to paste a TOML
        # table into it. `--scope project` is not a Codex concept: `config.toml` is
        # the harness's single global file.
        rels = mcp_selfcheck.HARNESS_CONFIG_PATHS.get(harness, ())
        real = next((mcp_selfcheck._resolve_layer(r)
                     for r in rels if r.startswith("~")), None)
        out.refusals.append(
            f"{harness}: this installer writes JSON configs only — {harness} reads "
            f"TOML ({real if real else 'its own TOML config'}), and a JSON document "
            f"there would leave {harness} unable to parse the file while the "
            f"install reported success. NOTHING was written"
            + (" — and `--scope project` is not a " + harness
               + " concept; it has one global config, not one per project"
               if real is not None else "")
            + f". Add this table to {real if real else 'that file'} by hand:\n"
            + _toml_table(entry))
        return out
    path = _config_path(harness, project_dir, scope=scope)
    if path is None:
        out.refusals.append(f"{harness}: no known config path — nothing written")
        return out
    # ⛔ SAY WHICH LOADER READS IT, AND WHETHER THAT LAYER NEEDS TRUST (#14904).
    # The reader's next question after "which file did you change" is "does anything
    # read it" — and on `pi` that answer is not implied by the path, because the
    # built-in loader ignores its project layer until the project is trusted. A
    # silent `wrote: <path>` there is the false pass, in one line, before the
    # verdict is even reached.
    _loaders = mcp_selfcheck.active_loaders(harness, Path(project_dir).resolve())
    if _loaders:
        _primary = _loaders[0]
        _gate = ""
        if _primary.trust_gated_project is True and any(
                not rel.startswith("~")
                and _layer_path(harness, rel, project_dir,
                                walkup=_primary.walkup_project is not False)
                == path.resolve() for rel in _primary.project):
            _gate = (" — note: this is a PROJECT layer that " + _primary.name
                     + " reads only after the project is TRUSTED; `--scope user`"
                     " writes the layer that is read unconditionally")
        out.actions.append(
            f"loader: {_primary.name} ({_primary.runs_when}) is the mechanism that "
            f"reads {path}{_gate}")
    if path.suffix.lower() == ".toml":
        # ⛔ FORMAT IS CHECKED BEFORE CONTENT. This path used to write a JSON
        # document into `~/.codex/config.toml`, which Codex cannot parse — so the
        # install did nothing while `wrote:` reported the file updated — and, in
        # the other direction, told an existing Codex user their valid TOML was
        # "not valid JSON". Writing the wrong format and calling it written is
        # the silent-fallback class this module exists to remove, so the answer
        # is a NAMED refusal plus the table to paste, never a write.
        out.refusals.append(
            f"{harness}: this installer writes JSON configs only — {path} is "
            f"TOML, and a JSON document there would leave {harness} unable to "
            f"parse the file while the install reported success. NOTHING was "
            f"written. Add this table to {path} by hand:\n"
            + _toml_table(entry))
        return out
    _primary = _loaders[0] if _loaders else None
    config_format = _primary.config_format if _primary else "json"
    container = _primary.entry_container if _primary else ("mcpServers",)
    before = ""
    data: dict = {}
    if path.exists():
        try:
            before = _read_text(path)
            data = _parse_config(before, config_format)
        except (OSError, ValueError) as exc:
            # A config we cannot parse is REFUSED, not clobbered — rewriting it
            # would delete servers we never read.
            kind = "JSONC" if config_format == "jsonc" else "JSON"
            out.refusals.append(
                f"{path}: not valid {kind} ({type(exc).__name__}) — refusing to "
                f"rewrite it; fix the file (or move it aside) and re-run")
            return out
    if not isinstance(data, dict):
        out.refusals.append(f"{path}: expected a JSON object at the top level")
        return out
    if canonical == "kilocode" and container == ("mcp",):
        # Kilo Code also reads OpenCode's `mcp.servers` shape. When that map is
        # present (and owns the tortoise entry, or there is no top-level one),
        # write there with the OpenCode entry dialect instead of creating a
        # duplicate `mcp.tortoise` the verifier would ignore in favour of the
        # existing nested entry.
        mcp_block = data.get("mcp")
        if isinstance(mcp_block, dict) and isinstance(mcp_block.get("servers"), dict):
            nested = mcp_block["servers"]
            if (mcp_selfcheck.SERVER_NAME in nested
                    or mcp_selfcheck.SERVER_NAME not in mcp_block):
                container = ("mcp", "servers")
                entry = native_bridge_entry("opencode", base_entry)
    servers = _config_container(data, container)
    if servers is None:
        out.refusals.append(
            f"{path}: `{'.'.join(container)}` is not an object")
        return out
    existing = servers.get(mcp_selfcheck.SERVER_NAME)
    # ⛔ BEFORE the idempotency comparison, so the tier survives the write and
    # every re-install after it converges. (The FIRST cross-harness write really
    # does write — the claude entry's `_comment` differs from the pi one — so the
    # guarantee is "the field is kept", not "nothing changes".)
    _carry_tier_fields(out, harness, path, project_dir, entry, existing,
                       dry_run=dry_run)
    if existing == entry:
        out.planned.append(str(path))
        # ⛔ "Nothing to write" is not "nothing to say". An upsert with no delta
        # still leaves whatever the harness will actually merge — and on a tiered
        # harness that answer is not visible in this file at all (#14897).
        _report_tier(out, harness, project_dir, entry,
                     dry_run=dry_run, path=path)
        _announce_stale("planned")
        return out                      # idempotent: byte-identical, no write
    servers[mcp_selfcheck.SERVER_NAME] = entry
    if before and container == ("mcpServers",):
        spliced = _splice_entry(before, mcp_selfcheck.SERVER_NAME, entry)
    elif before:
        scan_text = (mcp_selfcheck.strip_jsonc(before)
                     if config_format == "jsonc" else before)
        spliced = _splice_member_path(
            before, container, mcp_selfcheck.SERVER_NAME, entry,
            scan_text=scan_text)
    else:
        spliced = ""
    if spliced:
        after = spliced
        redumped = False
    else:
        # No spliceable TOP-LEVEL `mcpServers` object: the key is absent, it exists
        # only NESTED (the `~/.claude.json` shape, whose servers live under
        # `projects.<path>.mcpServers`), or its FIRST occurrence is not a JSON object.
        # Dump, and SAY that the whole file was written rather than implying a
        # one-entry merge. ⛔ A file that merely LACKS the entry is NOT this branch —
        # `_splice_entry` inserts into an existing object — and ⛔ neither is a LAYOUT:
        # every member/brace shape, including the closing brace sharing the last
        # member's line, is spliced. ⛔ The parenthetical says TOP-LEVEL and FIRST
        # because the walker starts at the document root and `json.loads` keeps the
        # LAST duplicate: neither "the file has none" nor a bare "`mcpServers` is not
        # an object" is true of every shape that lands here.
        nl = _newline_of(before)
        after = json.dumps(data, indent=2, ensure_ascii=False).replace("\n", nl) + nl
        # ⛔ The action is appended WHERE THE WRITE LANDS, not here: saying "the whole
        # document was re-written" under `--dry-run` (nothing written) or after a
        # backup refusal (the write is abandoned) is the same false-statement class
        # this branch exists to remove. `redumped` carries the reason forward.
        redumped = before != ""
    # ⛔ RE-PARSE WHAT WILL BE WRITTEN and refuse unless it is the document this
    # function intended. Splicing is byte surgery, so a duplicate key, a
    # structural surprise or a stale offset could otherwise land a file whose
    # parsed content differs from `data` — with `wrote:` still reporting success.
    try:
        rewritten = _parse_config(after, config_format)
    except ValueError as exc:
        out.refusals.append(
            f"{path}: the merged document did not re-parse "
            f"({type(exc).__name__}) — NOTHING was written; the file is "
            f"unchanged. Re-run with the file moved aside to write a fresh one")
        return out
    if rewritten != data:
        out.refusals.append(
            f"{path}: the merged text does not round-trip to the intended "
            f"document (it would write something other than the entry this "
            f"installer built) — NOTHING was written; the file is unchanged. "
            f"Re-run with the file moved aside to write a fresh one")
        return out
    diff = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path.name}", tofile=f"b/{path.name}"))
    out.diffs.append(diff)
    out.planned.append(str(path))
    reason = (f"{path}: no `mcpServers` object this installer can splice "
              f"(the file has no TOP-LEVEL `mcpServers` key, or its first one is "
              f"not an object)")
    if dry_run:
        if redumped:
            out.actions.append(
                f"{reason} — the whole document WILL be re-written "
                f"(planned; nothing was written)")
        _report_tier(out, harness, project_dir, entry, dry_run=True, path=path)
        _announce_stale("dry")
        return out
    if before and not _git_tracks(path):
        # A backup ONLY for a file git is not already keeping: in a repository
        # the previous content is in the history this very diff is committed to,
        # and a `*.bak` left in a checkout is litter the next `git status` shows
        # to someone who never asked for it (measured: this installer left one).
        backup = path.with_suffix(path.suffix + ".bak-14607")
        try:
            # ⛔ A USER-scope config is 0600 because it carries key material
            # (`env`, prompt history). `write_text` creates at `0666 & ~umask`, so
            # a measured backup of a `0600 ~/.claude.json` landed at **0644** with
            # the secrets inside — the installer widening the permissions of a file
            # it was only reading. Copy the SOURCE mode, and create exclusively so
            # an existing backup is never silently overwritten.
            mode = stat.S_IMODE(path.stat().st_mode)
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(before)
            os.chmod(backup, mode)
            out.actions.append(
                f"{path}: previous content saved to {backup.name} (mode "
                f"{oct(mode)}) — delete it yourself once the install looks right")
        except FileExistsError:
            out.actions.append(
                f"{path}: a backup already exists at {backup.name} — left as is")
        except OSError as exc:
            # Refuse rather than write a backup we could not protect: a 0644 copy
            # of a 0600 config is worse than no backup at all.
            out.refusals.append(
                f"{path}: could not create a protected backup ({exc}) — the config "
                f"was NOT rewritten; back it up yourself and re-run")
            return out
    _write_text(path, after)
    if redumped:
        out.actions.append(f"{reason} — the whole document was re-written")
    out.wrote.append(str(path))
    _report_tier(out, harness, project_dir, entry, dry_run=dry_run, path=path)
    _announce_stale("wrote")
    return out


#: Distinguishes "the pending entry declares no tier" from "it declares `null`".
_TIER_ABSENT = object()


def _layer_index_of(tiered: str, source: Path, project_dir: Path) -> int | None:
    """The `HARNESS_CONFIG_PATHS` index whose layer IS `source`, by the READ walk.

    ⛔ `_layer_rank` RANKS THE WRITE TARGET; `read_entry` ranks the file it READ, and
    OUTSIDE A GIT WORK TREE those are different resolutions of the SAME layer: the
    read walk finds `<ancestor>/.mcp.json` while `write_layer` names the
    not-yet-existing `<project_dir>/.mcp.json`. Ranking only the write form made the
    supplying layer unrankable (`None`), so the dry run kept a refusal the real run
    disproves — measured: no `.git` anywhere, an ancestor `.mcp.json` declaring
    `lazy: true`, `--harness pi --scope project` → the DRY run refused ("set
    `lazy`: false` on <ancestor>") while the REAL run landed eager in
    `<project_dir>/.mcp.json`, which SHADOWS the ancestor. Same layer, so the
    precedence question is the ordinary `ours <= theirs` and the answer is EAGER.
    """
    try:
        target = source.resolve()
    except OSError:
        return None
    for index, rel in enumerate(mcp_selfcheck.HARNESS_CONFIG_PATHS.get(tiered, ())):
        if not rel.startswith("~"):
            read_path = mcp_selfcheck._project_layer(project_dir, rel)
            if read_path is not None and read_path.resolve() == target:
                return index
        try:
            if _layer_path(tiered, rel, project_dir) == target:
                return index
        except OSError:            # a path we cannot resolve ranks nothing
            continue
    return None


def _declared_tier(tiered: str, project_dir: Path,
                   entry: dict) -> tuple[object, bool, bool]:
    """`(value the MERGED entry carries, found?, does `entry` ITSELF declare it)`.

    ⛔ THE VALUE, NOT A BOOLEAN. `effective_tier` compares the merged field with
    `is True` — the loader's own `cfg.lazy === true` — so every value that is not
    literally `true` reads EAGER, including `1` and `"true"`. Rendering
    `lazy: false` for those is the same class of false statement about a file
    that this module exists to remove (measured: base `{"lazy": 1}` → the eager
    action said the file "declares `lazy: false`").

    `found` is False when the merged entry cannot be read or carries no tier; the
    caller then says what it knows instead of inventing a value.
    """
    try:
        _src, merged, _read, _status = mcp_selfcheck.read_entry(
            tiered, project_dir=project_dir)
    except Exception:                 # an unreadable layer is not a claim
        merged = None
    found = isinstance(merged, dict) and mcp_selfcheck.TIER_FIELD in merged
    value = merged[mcp_selfcheck.TIER_FIELD] if found else None
    return value, found, mcp_selfcheck.TIER_FIELD in entry


def _report_tier(out: InstallResult, harness: str, project_dir: Path,
                 entry: dict, *, dry_run: bool,
                 path: Path | None = None) -> None:
    """Say whether the agent will HAVE the tools at session start (#14897).

    ⛔ THE INSTALL WAS GREEN EITHER WAY, AND THAT WAS THE DEFECT. `mcp_selfcheck`
    proves the ENDPOINT with a live call, so an install that landed behind a lazy
    tier still reported `26 tools registered` — a suite of tools the customer's
    agent only reaches by typing `mcp_load tortoise`, which they have no reason to
    know exists. The tier is a separate fact from loadability and it is reported
    as its own line here, computed from the entry the harness will ACTUALLY run
    (the merged one), never from the file this function just wrote: a repo entry
    declaring `lazy: false` is the fix precisely because the MERGE is where the
    old one lost that field.
    ⛔ A NON-TIERED HARNESS CAN STILL GREEN A LAZY LANDING FOR A TIERED ONE, and
    returning early here was that hole. The tier fields belong to the FILE (#14897),
    so a `claude` install on the shared project `.mcp.json` writes the entry `pi`
    reads — and on a box whose machine base declares `lazy: true`, that entry
    inherits it. `_carry_tier_fields` cannot close this: on a FIRST claude install
    there is no field to carry. Measured before this arm existed:
    `write_config("claude", <repo>/tortoise)` → `refusals: []`, `actions: []`,
    pi tier `('lazy', '~/.pi/agent/.mcp.json')` — the #14897 defect, through a
    supported command, reported as success.
    """
    tiered = canonical_harness(harness)
    if path is not None and tiered in TIERED_HARNESSES:
        # ⛔ THE TIER IS THE LOADER'S VOCABULARY, NOT THE HARNESS'S (#14904). The
        # file just written may belong to pi's BUILT-IN loader, which has no `lazy`
        # field: reporting "eager because NO layer declares lazy, and a base that
        # sets lazy:true WILL re-lazify it" about `~/.pi/agent/mcp.json` is a
        # sentence about a loader that never reads it — and it was printed on a
        # built-in install until this gate existed.
        _tier_owner = next((ld for ld in mcp_selfcheck.HARNESS_LOADERS.get(tiered, ())
                            if ld.name == "mcp-client"), None)
        if _tier_owner is not None:
            _owned = {_layer_path(tiered, rel, project_dir)
                      for rel in mcp_selfcheck._union_layers((_tier_owner,))}
            if path.resolve() not in _owned:
                return
    if tiered not in TIERED_HARNESSES:
        readers = (_tiered_readers_of(path, project_dir)
                   if path is not None else [])
        if not readers:
            return
        tiered = readers[0]
    # ⛔ AN ENTRY THE LOADER DISCARDS HAS NO TIER TO REPORT. `read_entry` re-classes
    # a dropped entry (non-string transport, …) as `entry-absent`, and `_with_tier`
    # already skips the tier there — this function called `effective_tier` DIRECTLY
    # and so bypassed that guard, attributing `lazy` to a layer the merge discarded
    # and prescribing "edit that file" for a drop its `lazy` field cannot cause.
    # Measured: project `.mcp.json` = `{"lazy": true, "url": ["…"]}`, `--harness pi
    # --scope user` → the DRY run refused (exit 1, "inherited from <proj>/.mcp.json")
    # while the REAL run landed eager (exit 3) without touching the drop. A
    # rehearsal that refuses where the install succeeds is the asymmetry this
    # function's heading claims is closed, one layer up.
    try:
        _r_src, _r_entry, _r_read, _r_status = mcp_selfcheck.read_entry(
            tiered, project_dir=project_dir)
    except Exception:                 # an unreadable layer is not a claim
        _r_status = None
    if _r_status == mcp_selfcheck.ENTRY_ABSENT:
        return
    tier, source = mcp_selfcheck.effective_tier(tiered, project_dir=project_dir)
    if dry_run:
        # Nothing was written yet, so the merged entry still describes the state
        # BEFORE this install — and a pending entry is not yet the entry the
        # loader will run. ⛔ PRECEDENCE DECIDES, NOT DIFFERENCE: the write only
        # loses to a layer that OUTRANKS it. `fetching the written file and
        # comparing it to the layer that supplied `lazy` got this backwards for a
        # PROJECT-scope write, which is the highest-precedence layer — measured:
        # base `lazy: true`, repo entry omitting `lazy`, `scope="project"`; the
        # dry run refused while the real run immediately after landed eager.
        # ⛔ THE PENDING ENTRY DECIDES, IN BOTH DIRECTIONS. The old test only knew
        # one: "the pre-write merge is LAZY and the entry declares `false`" → flip
        # to EAGER. `_carry_tier_fields` can manufacture the OPPOSITE — it copies the
        # existing SENTRY's tier onto the entry being written, so a pre-write merge
        # that reads EAGER (its surviving entry is one the loader IGNORES) becomes a
        # post-write LAZY (the carried `true` now sits in a loadable entry) — and
        # nothing flipped it back. Measured: 2 of 264 cells INVERTED (dry "connected
        # at SESSION START (planned)", real "NOT present at session start") and 8
        # dropped the lazy sentence the real run prints.
        pending = entry.get(mcp_selfcheck.TIER_FIELD, _TIER_ABSENT)
        if pending is not _TIER_ABSENT:
            our_rank = (_layer_rank(tiered, path, project_dir)
                        if path is not None else None)
            their_rank = (_layer_index_of(tiered, Path(source), project_dir)
                          if source and path is not None else None)
            # ⛔ PROVE THE WRITE WINS; AN UNRESOLVED RANK PROVES NOTHING. Outside a
            # git work tree the supplying layer can sit ABOVE `project_dir` —
            # `_layer_rank` is bounded to the repo root while `read_entry` walks to
            # the filesystem root — so the dry run claimed a landing the real run
            # refuses. Measured: no git anywhere, an ancestor `.mcp.json` declaring
            # `lazy: true`, `--scope user` from `<anc>/work` → `DRY refusals: []`
            # ("eager (planned)"), `REAL refusals: ['… inherited from
            # <anc>/.mcp.json']`.
            if pending is True:
                # Whatever wins, a `true` on the entry this layer writes is the lazy
                # landing — the merge hands it to this layer when it wins.
                tier = mcp_selfcheck.TIER_LAZY
                source = str(path) if path is not None else ""
            elif our_rank is not None and (
                    not source or (their_rank is not None and our_rank <= their_rank)):
                # This layer wins (or nothing declared the field pre-write), and the
                # value it sets is not `true` — the loader calls that EAGER.
                tier, source = mcp_selfcheck.TIER_EAGER, ""
    if tier == mcp_selfcheck.TIER_LAZY:
        # ⛔ "INHERITED" IS A CLAIM ABOUT TWO FILES. `source` is the layer that
        # SUPPLIED the field — for a field the entry's own file declares, that same
        # file, and nothing was inherited (measured: a repo entry declaring
        # `lazy: true` with no base at all → "inherited from <proj>/.mcp.json").
        origin = mcp_selfcheck.tier_origin(tiered, source)
        # ⛔ NAME THE READER THE VERDICT IS ABOUT. On a non-tiered harness this arm
        # reports ANOTHER harness's reader (that is the whole point of the shared
        # file), so a bare "the tools are not present at session start" asserts a
        # consequence for a harness whose tier nobody knows — and sends the reader
        # to edit a machine-wide file for an agent they may not use. Measured:
        # `write_config("claude", …)` over a lazy base said exactly that.
        subject = (f"for `{tiered}` — which also reads {path or 'this file'} — "
                   if tiered != canonical_harness(harness) else "")
        # ⛔ THE REMEDY MUST WORK WHERE IT IS PRINTED — ON BOTH PATHS. This arm is
        # only REACHABLE when the write does not win the field (the precedence test
        # above flips the tier to EAGER exactly when it does), so "re-run without
        # `--dry-run`" — which the dry run used to print here — is the one command
        # that provably cannot change the answer: it IS that real run. Measured over
        # base ∈ {none, true, false} × repo entry ∈ {absent, lazy:true, no-lazy} ×
        # scope ∈ {project, user}: all 3 reachable pi dry-run refusals advised the
        # re-run, and all 3 refused identically when re-run. Editing the layer that
        # supplies `lazy` is the fix in every one of them, so it is the only remedy
        # printed — and it makes the dry and real refusals byte-identical, which is
        # what lets the pin compare them whole instead of up to the em dash.
        remedy = f"set `\"lazy\": false` on {source or 'the entry'}"
        # ⛔ NOT `eager:`. This message says the entry IS lazy — the label contradicted
        # its own sentence, and the carry lines use `tier:` for the same category, so
        # a caller filtering tier lines by one prefix could not see them together.
        message = (
            f"tier: the effective `{mcp_selfcheck.SERVER_NAME}` entry is `lazy` "
            f"({origin}), so {subject}the `{mcp_selfcheck.SERVER_NAME}_*` tools are "
            f"NOT present at session start — the agent has to know to call "
            f"`mcp_load {mcp_selfcheck.SERVER_NAME}` first (#14897). The endpoint "
            f"verifies either way, which is why this is said separately. Fix: "
            f"{remedy}")
        # ⛔ ANOTHER HARNESS'S TIER IS NOT THIS INSTALL'S VERDICT. On the non-tiered
        # arm this is an observation about a reader the user may not run, and a
        # refusal now carries a non-zero exit — so it is REPORTED, not refused.
        # Measured: fresh repo, base declaring `lazy: true`, `write_config("claude",
        # …)` refused and `tortoise onboard --harness claude` exited 1 on a
        # machine-level `pi` setting, where the claude entry the install wrote is
        # eager. The owner's own rationale for rejecting "make a lazy verdict exit
        # non-zero" was that it "would red every legitimate lazy configuration on
        # box one"; a claude-only bootstrap is that box.
        if tiered != canonical_harness(harness):
            out.actions.append(message)
        else:
            out.refusals.append(message)
        return
    if entry.get(mcp_selfcheck.TIER_FIELD) is not False:
        # ⛔ THE ENTRY MAY CARRY NO TIER AT ALL, AND THE TIER MAY STILL BE DECLARED BY
        # A LAYER — two different facts, and the message must name the one that is
        # true. The non-tiered arm reports a TIERED reader's tier, so the entry just
        # written can declare nothing.
        #
        #   (a) a layer declares it (here: the base's explicit `lazy: false`) — say
        #       WHICH layer, or the reader is told "nothing declares it" about a file
        #       that does (measured: base `lazy: false` → "NO layer declares `lazy`").
        #   (b) nothing declares it — then the entry is eager only by absence, and a
        #       base that later sets `lazy: true` WOULD re-lazify it, which is the one
        #       thing the reader needs to know.
        if source:
            # ⛔ EVERY CLAUSE FROM DATA, NOT FROM THE BRANCH. The old sentence
            # hard-coded three facts it had never read: that the layer declares
            # `false` (it may declare `1` or `"true"` — `effective_tier` calls any
            # value that is not literally `true` EAGER), that this entry carries no
            # tier (it may carry one), and that a layer might outrank the supplying
            # one (measured: the supplying layer was the project file, rank 0, with
            # nothing above it). A green that misdescribes the file is the defect.
            declared, found, entry_declares = _declared_tier(tiered, project_dir, entry)
            rank = (_layer_rank(tiered, Path(source), project_dir)
                    if path is not None else None)
            what = (f"`{mcp_selfcheck.TIER_FIELD}: {json.dumps(declared)}`"
                    if found else "a non-lazy tier")
            above = (" — and it is the highest-precedence layer, so no layer above "
                     "it can change the answer"
                     if rank == 0 else
                     f" — a layer that outranks {source} could still change it")
            out.actions.append(
                f"eager: the effective `{mcp_selfcheck.SERVER_NAME}` entry is "
                f"connected at SESSION START because {source} declares {what}"
                + ("" if entry_declares else ", and this entry itself carries no tier")
                + above
                + (" (planned)" if dry_run else ""))
            return
        # ⛔ THE ENTRY ITSELF MAY BE THE DECLARER, AND THEN "NO LAYER DECLARES IT" IS
        # FALSE ABOUT THE VERY FILE THE READER IS LOOKING AT. The dry-run arm above
        # clears `source` when the pending write WINS the field, so a carried value
        # that is not literally `true` (the carry copies `1`, `"true"`, `0`,
        # `"false"`, `null` off an existing sentry — `effective_tier` calls any of
        # them EAGER, because the loader tests `cfg.lazy === true`) fell through to
        # this arm's old sentence, which said NO layer declares `lazy` and that a
        # machine base WILL re-lazify the entry — two lines below the `tier: kept`
        # line naming the value the entry now sets. Measured: entry `lazy: 1`, base
        # `lazy: true`, `write_config("claude", …, dry_run=True)`; the REAL run of
        # the same config said the opposite ("because … declares `lazy: 1`").
        #
        # The value comes from the ENTRY, not from `_declared_tier`'s merged read:
        # on a dry run that read describes the state BEFORE this install, so it can
        # name the base's value while this sentence names the entry's file.
        carried = entry.get(mcp_selfcheck.TIER_FIELD, _TIER_ABSENT)
        if carried is not _TIER_ABSENT:
            rank = (_layer_rank(tiered, path, project_dir)
                    if path is not None else None)
            above = (" — and it is the highest-precedence layer, so no layer above "
                     "it can change the answer"
                     if rank == 0 else
                     " — a layer that outranks it could still change the answer")
            out.actions.append(
                f"eager: the effective `{mcp_selfcheck.SERVER_NAME}` entry is "
                f"connected at SESSION START because "
                f"{path if path is not None else 'the entry just written'} declares "
                f"`{mcp_selfcheck.TIER_FIELD}: {json.dumps(carried)}`"
                + above
                + (" (planned)" if dry_run else ""))
            return
        out.actions.append(
            f"eager: the effective `{mcp_selfcheck.SERVER_NAME}` entry is connected "
            f"at SESSION START because NO layer declares "
            f"`{mcp_selfcheck.TIER_FIELD}` — {path if path is not None else 'the entry just written'} "
            f"itself declares no tier, so a machine-level base that sets "
            f"`\"{mcp_selfcheck.TIER_FIELD}\": true` WILL re-lazify it; re-run "
            f"`tortoise onboard --harness {tiered}` to pin it"
            + (" (planned)" if dry_run else ""))
        return
    out.actions.append(
        f"eager: `{mcp_selfcheck.SERVER_NAME}` is connected at SESSION START "
        + (f"for `{tiered}` — which also reads {path} — "
           if tiered != canonical_harness(harness) and path is not None else "")
        + f"(`\"lazy\": false` on the entry, so a machine-level base config cannot "
        f"inherit `lazy: true` onto it) — the `{mcp_selfcheck.SERVER_NAME}_*` "
        f"tools need no `mcp_load`" + (" (planned)" if dry_run else ""))


def _git_tracks(path: Path) -> bool:
    """Is `path` tracked by git? Unknown ⇒ False (write the backup, be safe)."""
    import subprocess
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--error-unmatch", str(path.name)],
            cwd=str(path.parent), capture_output=True, text=True, timeout=10,
            check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


# ── Instruction file (the two sentences), delimiter-marked + reversible ───

#: How far a CLOSING fence may be indented beyond its opener, in COLUMNS.
#: CommonMark: "the closing fence may be indented up to three spaces". Read by
#: `_fence_scan`'s LENIENT pass only — see the two-pass note there for why the
#: strict reading is tried first.
CLOSER_ALLOWANCE_COLUMNS = 3


def _indent_columns(line: str) -> int:
    """The line's leading whitespace width in COLUMNS, not characters.

    ⛔ NOT `len(line) - len(line.lstrip(" \t"))`. That counts a TAB as ONE, so a
    tab-indented opener (1 character, 4 columns) compared against a 4-space closer
    (4 characters, 4 columns) read as "deeper than its opener" and a legal
    CommonMark closer was refused. The tab stop is 4, which is CommonMark's own.
    """
    width = 0
    for char in line:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4 - (width % 4)
        else:
            break
    return width


def _fence_scan(text: str) -> tuple[list[tuple[int, int]], int | None]:
    """Fenced spans, plus the 1-based line an UNCLOSED fence opened on (or None).

    ⛔ A FENCED EXAMPLE OF THE BLOCK IS NOT THE BLOCK. The marker scan was a plain
    `text.count(...)` and `_strip_block` removed from the first BEGIN to the next
    END, so an instruction file that DOCUMENTS the block — a fenced example, which
    is how a repo explains what the installer appends — read as well-formed and was
    EDITED: measured, `--uninstall` left the fence's body empty and exited 0 with no
    refusal. The sibling installer (`install-tortoise-skills.sh`) skips every
    CommonMark fence for the count AND the rewrite; this is the same rule, so the
    two cannot disagree about what a marker means.

    ⛔ ANY INDENT IS A FENCE HERE, and that is deliberate. `indent <= 3` is what
    CommonMark requires for a fence at TOP level, but the same three backticks
    inside a list item are a fence at 4+ spaces — and an indented documentation
    example is exactly how a repo writes one down. Excluding it made the classifier
    disagree with CommonMark and with the user: measured, `--uninstall` DELETED the
    body of a 4-space-indented example and exited 0 with no refusal. The markers are
    literal text in both cases; erring toward "this is documentation, leave it" is
    the only direction that cannot destroy text.

    ⛔ AN UNCLOSED FENCE IS NOT "FENCED TO EOF". That reading hid every real marker
    below it, so `_marker_pair` saw (0, 0) — "nothing to do" — and
    `write_instructions` APPENDED one more copy of the block per run, inside the
    open fence, where `--uninstall` could then never remove it: measured, three runs
    produced three BEGINS and the removal still wrote the file while deleting
    nothing. The sibling installer learned the same lesson (`fenceopen` → *"An
    UNCLOSED fence would hide every real marker below it, and 'no markers' means
    APPEND — one more copy per run"*). So the tail is NOT silently treated as
    fenced: the caller REFUSES by name, which costs a clear error instead of an
    unreversible file. The returned line number is what the refusal names.
    """
    spans, open_line = _fence_scan_pass(text, allowance=0)
    # ⛔ STRICT IS PREFERRED, BUT ITS "CLOSING" IS NOT EVIDENCE THAT IT IS RIGHT.
    # Two independent ways strict goes wrong, and each is measured:
    #
    #   * it leaves a fence OPEN, because a closer indented +1/+2/+3 beyond a TOP-LEVEL
    #     opener is LEGAL (`_closer_ceiling`) and strict refuses it. Then both writers
    #     hard-refused a file they had handled correctly — `onboard` and `--uninstall`
    #     each printed `an unclosed code fence opened on line N` on a file whose only
    #     fault was a legal `+2` closer;
    #   * it CLOSES, wrongly: given a ```md fence whose legal closer is at `+2` and the
    #     installer-appended block below it, strict skips the legal closer and pairs the
    #     opener with the BLOCK's own closing fence, swallowing the block — `start
    #     markers: 0 / end markers: 1`, so `--uninstall` refused a file it had written.
    #     That is the asymmetry test below: the fence reader consults the LENIENT reading
    #     when the strict one leaves the marker pair MALFORMED.
    #
    # ⛔ WHAT MUST NOT MOVE: the nested-example decision. A documentation example whose
    # fence is indented +1..+4 inside an outer one leaves strict's counts SYMMETRIC
    # (`0 BEGIN / 0 END` — the markers are fenced, i.e. documentation), so strict is kept
    # and `--uninstall` never reads the example as the real block.
    #
    # ⛔ THE TRIGGER, STATED ACCURATELY (a review measured this and the earlier wording
    # denied it): it is NOT "strict left it malformed, full stop". The code below takes
    # the lenient reading when strict leaves the pair MALFORMED **or when the lenient
    # reading's own counts are BALANCED** — i.e. it prefers the SELF-CONSISTENT reading.
    # The nested-example decision survives because strict is symmetric there (`0/0`), so
    # the first branch already returned and lenient is never consulted; that is a
    # property of that fixture, not of the trigger.
    #
    # ⛔ KNOWN RESIDUAL, recorded rather than implied (2 of 200,000 randomly generated
    # documents, both containing U+2028 or `\v` inside fence lines): a document where
    # STRICT is asymmetric and LENIENT is symmetric flips from REFUSAL to WRITE. Measured
    # on this head against the pre-`2249288c654c` reader. It needs exotic line separators
    # inside a fence AND a marker pair that only one reading sees, so no realistic
    # document reached it in 2,646 + 2,500 structured and 133 writer-level round trips;
    # the honest discriminator would be a design decision, and the obvious candidate
    # (`lenient spans ⊆ strict spans`) does NOT separate the two cases. Preferring
    # REFUSAL whenever the two readings disagree is the conservative fix and is NOT taken
    # here because it would refuse the legal-`+2`-closer file this change exists to stop
    # refusing. Do not read the sentence above as "the lenient branch cannot lose text".
    if open_line is None and _marker_counts_balanced(text, spans):
        return spans, None
    lenient_spans, lenient_open = _fence_scan_pass(text, allowance=CLOSER_ALLOWANCE_COLUMNS)
    if lenient_open is None and (open_line is not None
                                 or _marker_counts_balanced(text, lenient_spans)):
        return lenient_spans, None
    if open_line is None:
        return spans, None
    return spans, open_line


def _marker_counts_balanced(text: str, spans: list[tuple[int, int]]) -> bool:
    """Do BEGIN and END markers occur equally often OUTSIDE ``spans``?

    The signals `_fence_scan` uses to decide whether the STRICT reading is trustworthy:
    a reading that leaves 0 BEGIN / 1 END has demonstrably paired the opener with the
    wrong fence (see `_fence_scan`). A reading that leaves 0/0 is the nested-example
    case and is deliberately NOT treated as evidence against strict.
    """
    begins = ends = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        if not any(start <= offset < end for start, end in spans):
            if _is_marker_line(line, BEGIN_MARK):
                begins += 1
            elif _is_marker_line(line, END_MARK):
                ends += 1
        offset += len(line)
    return begins == ends


def _closer_ceiling(open_indent: int, allowance: int) -> int:
    """The deepest indent a CLOSING fence may carry — measured from its CONTAINER.

    ⛔ NOT `open_indent + allowance` for every opener, which was a text-destruction
    regression on the first attempt at the lenient reading. CommonMark: *"the closing
    code fence may be preceded by up to three spaces of indentation"* and *"this is not
    a closing fence, because it is indented 4 spaces"* — the three spaces are relative to
    the CONTAINING BLOCK, not to the opener. So a TOP-level fence (opener at 0..3) closes
    at most at column `allowance`, and only a deeper opener — a fence inside a list item,
    where the container itself is indented — gets `open_indent + allowance`.

    Measured cost of getting it wrong: an opener at 2 accepted a closer at 5, so a
    4-space CONTENT fence of a documentation example became the "closer", the example's
    markers fell OUTSIDE a fence, `_markers_well_formed` flipped to `(True, "")`, and
    `--uninstall` deleted the example's body with exit 0 and NO refusal — on a shape the
    pre-change code refused.
    """
    if open_indent <= allowance:
        return allowance
    return open_indent + allowance


def _fence_scan_pass(
    text: str, *, allowance: int,
) -> tuple[list[tuple[int, int]], int | None]:
    """One scan of `text`; `allowance` is how far a closer may out-indent its opener.

    Split out of `_fence_scan` only so the strict/lenient pair can share one loop —
    the two differ in that single comparison and nothing else, so they cannot drift.
    """
    spans: list[tuple[int, int]] = []
    open_char: str | None = None
    open_len = 0
    open_at = 0
    open_line = 0
    open_indent = 0
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        indent = _indent_columns(line)
        stripped = line.lstrip(" \t")
        candidate = stripped[:1]
        run = 0
        while run < len(stripped) and stripped[run] == candidate:
            run += 1
        is_fence = candidate in ("`", "~") and run >= 3
        if open_char is None:
            if is_fence:
                open_char, open_len, open_at, open_line = candidate, run, offset, number
                open_indent = indent
        elif (is_fence and candidate == open_char and run >= open_len
              and indent <= _closer_ceiling(open_indent, allowance)
              # ⛔ A CLOSER CARRIES NO INFO STRING (CommonMark). Without this clause
              # ` ```bash ` closes a backtick fence, so every marker below it reads as
              # OUTSIDE the fence and `--uninstall` deletes the user's own text with
              # exit 0 — measured: a doc whose closing example line was ` ```bash `
              # lost `user's own line — never delete this` and reported no refusal.
              # The commonest real trigger is an example that shows a LANGUAGED fence
              # while being closed by an unlabelled one, which is exactly what
              # documentation about fenced blocks writes down.
              and not stripped[run:].strip()):
            spans.append((open_at, offset + len(line)))
            open_char = None
        offset += len(line)
    if open_char is not None:
        return spans, open_line
    return spans, None


def _fence_spans(text: str) -> list[tuple[int, int]]:
    """CLOSED fenced spans only — see `_fence_scan` for the unclosed case."""
    spans, _unclosed = _fence_scan(text)
    return spans


def _outside_fences(text: str) -> str:
    """`text` with every CLOSED fenced span blanked, preserving offsets and lines.

    Blanking (rather than deleting) keeps a character offset in the result equal to
    the offset in the original. An unclosed fence is NOT blanked to EOF — see
    `_fence_scan`; callers refuse that case instead of guessing.
    """
    spans = _fence_spans(text)
    if not spans:
        return text
    out = list(text)
    for start, end in spans:
        for index in range(start, min(end, len(out))):
            if out[index] != "\n":
                out[index] = " "
    return "".join(out)


def _is_marker_line(line: str, marker: str) -> bool:
    """Is this line the MARKER ITSELF, and nothing else?

    ⛔ NOT A SUBSTRING MATCH. `_strip_block` tested `marker in line`, so a prose
    line that merely MENTIONS a marker was removed as if it were the block, and a
    line carrying both markers set `inside` and never cleared it — measured:
    `"Our installer writes <BEGIN>" … "and <END> at the end."` lost both lines, and
    `"<BEGIN><END>"` on one line swallowed everything after it. The sibling
    installer matches the anchored form (nothing but whitespace/BOM around the
    marker); this does the same.
    """
    return line.strip().lstrip("\ufeff").strip() == marker


def _marker_pair(text: str) -> tuple[int, int]:
    """How many BEGIN and END markers a file carries OUTSIDE fenced examples.

    ⛔ THE PAIRING IS THE SAFETY PROPERTY. `_strip_block` removes from a BEGIN to
    the next END, so a file carrying a BEGIN with NO END makes that removal swallow
    everything the user wrote after it — measured: an instruction file whose block
    had been hand-trimmed took the append branch on install (BEGIN count 2), and
    `--uninstall` then left `'# House rules\n'`, deleting `My own later notes: never
    delete this.` Reversibility is advertised as "removes exactly the marked
    block"; a malformed pair must therefore be REFUSED, never guessed at.

    Fenced spans are excluded here and in `_strip_block` (`_fence_spans`), so a
    documented example of the block is neither counted nor removed.
    """
    scan = _outside_fences(text)
    return (sum(1 for line in scan.splitlines() if _is_marker_line(line, BEGIN_MARK)),
            sum(1 for line in scan.splitlines() if _is_marker_line(line, END_MARK)))


def _markers_well_formed(text: str) -> tuple[bool, str]:
    """True when the file carries exactly ONE BEGIN before exactly ONE END."""
    _spans, unclosed = _fence_scan(text)
    if unclosed is not None:
        # Refuse rather than guess: an open fence hides whatever follows it, and
        # "no markers" means APPEND — which would write the block where no later run
        # can remove it (see `_fence_scan`).
        return False, (f"an unclosed code fence opened on line {unclosed} — close it "
                       f"(or delete the stray fence) so the markers can be read")
    begins, ends = _marker_pair(text)
    if begins == 0 and ends == 0:
        return True, ""
    if begins != 1 or ends != 1:
        return False, (f"start markers: {begins} / end markers: {ends} — the "
                       f"marked block is malformed")
    scan = _outside_fences(text)
    first_begin = next(index for index, line in enumerate(scan.splitlines())
                       if _is_marker_line(line, BEGIN_MARK))
    first_end = next(index for index, line in enumerate(scan.splitlines())
                     if _is_marker_line(line, END_MARK))
    if first_begin > first_end:
        return False, "the END marker appears BEFORE the BEGIN marker"
    return True, ""


def _strip_block(text: str) -> str:
    """Remove the marked block, leaving the rest of the file untouched.

    Assumes the pair has been validated by `_markers_well_formed`; callers must
    refuse a malformed file rather than silently deleting the text between a
    dangling BEGIN and some later END. A fenced EXAMPLE of the block is left alone
    — it is documentation, not ours to remove — and a marker must be ALONE on its
    line (`_is_marker_line`) rather than mentioned in prose.

    ⛔ DECIDED BY OFFSET, NOT BY A PARALLEL LINE LIST. This used to walk `text`'s
    lines and compare each against the SAME INDEX of
    `_outside_fences(text).splitlines()` — two decompositions assumed to be the same
    length. `_outside_fences` blanks a fenced span character by character, keeping
    only `\n`, but `str.splitlines()` also breaks on `\v`, `\f`, `\x1c`-`\x1e`,
    `\x85`, `\u2028` and `\u2029`. So ONE such character INSIDE a fence removes a
    line from the blanked view, every index after it shifts by one, and the marker
    test then fires on the WRONG line: measured on the pre-fix code, `--uninstall`
    over a file whose fenced example carried a `\u2028` DELETED the user's own
    "never delete this" line, kept the block's body, and left the block's END
    behind — user text destroyed outside the block, and the residue makes every
    later run REFUSE. A fenced span is a character range, so the fence question is
    asked about the line's OFFSET and the two decompositions can never disagree.
    """
    spans = _fence_spans(text)
    out: list[str] = []
    inside = False
    offset = 0
    for line in text.splitlines(keepends=True):
        fenced = any(start <= offset < end for start, end in spans)
        if not fenced and _is_marker_line(line, BEGIN_MARK):
            inside = True
        elif not fenced and _is_marker_line(line, END_MARK):
            inside = False
        elif not inside:
            out.append(line)
        offset += len(line)
    # Collapse the blank run the removal may leave at the tail, with the document's
    # OWN terminator (a CRLF file must not come back with an LF tail).
    stripped = "".join(out)
    return stripped.rstrip("\r\n") + _newline_of(text) if stripped else ""


def _instruction_path(project_dir: Path, name: str) -> Path:
    """The instruction file to write, resolved the way `read_entry` resolves config.

    ⛔ Writing `<project_dir>/<name>` while the CONFIG is resolved up to the git
    top-level split the install in two: measured from `<repo>/tortoise`, the config
    landed at `<repo>/.mcp.json` (correct) but the two sentences created a NEW
    `<repo>/tortoise/AGENTS.md`, and `--uninstall` run from `<repo>` then reported
    "nothing to remove". The agent in that subdirectory reads the new file; the one
    at the root never sees the sentences.

    ⛔ But never an ANCESTOR outside the project: `_instruction_path` delegates to
    `write_layer`, not `_project_layer`, so outside a git work tree the file stays
    in `project_dir` (a write following the READ walk put the block in
    `/tmp/ancestor/AGENTS.md`, i.e. a reachable `~/AGENTS.md`).
    """
    project_dir = Path(project_dir).resolve()   # see `_config_path`
    return (mcp_selfcheck.write_layer(project_dir, name)
            or (mcp_selfcheck._repo_root(project_dir) or project_dir) / name)


def write_instructions(harness: str, project_dir: Path, *,
                       dry_run: bool = False) -> InstallResult:
    """Write the two sentences idempotently; show the diff; add nothing twice."""
    out = InstallResult(harness=harness)
    name = INSTRUCTION_FILES.get(canonical_harness(harness))
    if name is None:
        out.refusals.append(
            f"{harness}: no instruction file known — the two sentences were NOT "
            f"written; add them to this harness's instruction file by hand")
        return out
    path = _instruction_path(project_dir, name)
    # ⛔ THE SAME READ, THE SAME HAZARD: universal newlines flattened a CRLF
    # instruction file to LF BEFORE the diff was computed, so installing two
    # sentences rewrote every line ending of the user's own AGENTS.md and the diff
    # showed only the appended block. `_read_text` keeps the file's bytes, and the
    # block this function appends uses the file's own terminator.
    before = _read_text(path) if path.exists() else ""
    nl = _newline_of(before)
    block = INSTRUCTIONS if nl == "\n" else INSTRUCTIONS.replace("\n", nl)
    ok, why = _markers_well_formed(before)
    if not ok:
        out.refusals.append(
            f"{path}: {why}. The two sentences were NOT written — finish or remove "
            f"the partial `{BEGIN_MARK}` / `{END_MARK}` pair by hand first, so the "
            f"block stays reversible")
        return out
    if _marker_pair(before) == (1, 1):
        # ⛔ `_marker_pair`, NOT a substring test. The well-formed check above already
        # guarantees the pair is (0, 0) or (1, 1) OUTSIDE fences, so the only question
        # left is whether OUR block exists — and `BEGIN_MARK in before` answers a
        # different one: a repo that DOCUMENTS the block in a fenced example carries
        # both strings without carrying the block (`_is_marker_line` is the rule, and
        # this is the same branch decision, one layer up).
        # HONESTLY: because the gate above admits only (0, 0) or (1, 1) and
        # `_strip_block` is a NO-OP on a (0, 0) file, this branch and the substring
        # test are OBSERVATIONALLY IDENTICAL today (measured: the mutant survives the
        # whole suite). It is kept as DEFENCE IN DEPTH — if `_strip_block` ever stopped
        # being a no-op on a (0, 0) file, the substring test would silently rewrite a
        # fenced example. The protection itself comes from `_strip_block`'s idempotence,
        # not from this predicate; do not read this line as the guard.
        # Idempotent: the block is STRIPPED and RE-APPENDED at the end of the file,
        # preserving everything else around it — ⛔ NOT "in place": the user's own
        # text keeps its bytes but not its position relative to the block (measured: a
        # block sitting mid-file comes back below the user's trailing lines).
        # ⛔ Edits the user made INSIDE the block are NOT preserved — the block is
        # ours and is rewritten whole. (The previous comment claimed otherwise; the
        # `v1` tag in `BEGIN_MARK` is the seam for changing what we own — bump it and
        # the old block is no longer matched, so both blocks show up in the diff
        # instead of one silently rewriting the other.)
        after_body = _strip_block(before)
        after = (after_body.rstrip("\r\n") + nl + nl + block
                 if after_body.strip() else block)
    else:
        after = (before.rstrip("\r\n") + nl + nl + block
                 if before.strip() else block)
    # ⛔ THE APPEND MUST NOT REPAIR THE FILE'S FENCES. Measured P0: a file that only
    # DOCUMENTS the block (` ``` `/`   ``` `/` ``` `/BEGIN/sentinel/` ``` `) reads
    # `_marker_pair == (0, 0)` — the BEGIN is fenced, i.e. documentation — so we take
    # the append branch. Appending our own fences RE-PAIRS the file, so the SAME file
    # now reads `(1, 1)` with the USER's documented BEGIN as the block's BEGIN. The
    # next run strips from that BEGIN to our END and the user's own prose is gone, with
    # no refusal and exit 0 (192 of the 41,619 `(0, 0)` documents an exhaustive 4-6 line
    # enumeration produced, all plain backticks — no exotic separator needed).
    # The installer must not change what a later run REMOVES; if it would, refuse.
    if _strip_block(after) != _strip_block(before):
        out.refusals.append(
            f"{path}: writing the block would change what a later run removes "
            f"(appending it re-pairs the file's fences) — the two sentences were "
            f"NOT written, because a later `--uninstall` would then take your own "
            f"text with it")
        return out
    if after == before:
        out.planned.append(str(path))
        return out
    diff = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{name}", tofile=f"b/{name}"))
    out.diffs.append(diff)
    out.planned.append(str(path))
    if dry_run:
        return out
    _write_text(path, after)
    out.wrote.append(str(path))
    return out


def remove_instructions(harness: str, project_dir: Path, *,
                       dry_run: bool = False) -> InstallResult:
    """The reversal: remove ONLY the marked block (never a user's own text)."""
    out = InstallResult(harness=harness)
    name = INSTRUCTION_FILES.get(canonical_harness(harness))
    if name is None:
        out.refusals.append(
            f"{harness}: no instruction file known — nothing was removed")
        return out
    path = _instruction_path(project_dir, name)
    if not path.exists():
        out.planned.append(str(path))
        return out
    before = _read_text(path)
    ok, why = _markers_well_formed(before)
    if not ok:
        out.refusals.append(
            f"uninstall: {path}: {why} — REFUSING to remove, because a malformed "
            f"pair would take your own text with it. Remove the block by hand")
        return out
    # ⛔ `_marker_pair`, NOT `BEGIN_MARK not in before`. A marker inside a fenced
    # example is DOCUMENTATION, so counting it here took a documentation-only file
    # down the removal path: `_strip_block` then removed nothing, an empty diff was
    # recorded, the file was written back byte-identical, and `onboard` printed
    # NOTHING — because "nothing to remove" is only reported when `not diffs`.
    # Measured before this fix: `--uninstall` over a repo that documents the block
    # exited 0 in silence. The user could not tell it from a failed removal.
    if _marker_pair(before)[0] == 0:
        out.planned.append(str(path))    # nothing of ours is there
        return out
    after = _strip_block(before)
    diff = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{name}", tofile=f"b/{name}"))
    out.diffs.append(diff)
    out.planned.append(str(path))
    if not dry_run:
        _write_text(path, after)
        out.wrote.append(str(path))
    return out


# ── The one command ───────────────────────────────────────────────────────

def onboard(harness: str = "pi", *, project_dir: Path | None = None,
            url: str | None = None, api_key: str | None = None,
            python: str | None = None,
            dry_run: bool = False,
            verify_only: bool = False, live: bool = True,
            hooks: bool = True, instructions: bool = True,
            uninstall: bool = False, scope: str = "auto") -> InstallResult:
    """Register → verify → hooks → skill → instructions → ONE health verdict.

    ORDER IS LOAD-BEARING: verify BEFORE writing the instructions, because writing
    "reads go through the MCP" into an agent's instructions while the MCP is down
    would instruct the agent to use a door that does not open — the exact silent
    fallback the sentences exist to end.
    """
    project_dir = Path(project_dir or Path.cwd()).resolve()
    out = InstallResult(harness=harness)

    if uninstall:
        # ⛔ `_absorb`, not `.refusals` alone. The reversal EDITS THE USER'S
        # `AGENTS.md`, so its diff is the consent artifact (#14263's first AX
        # rule) — forwarding only the refusals printed NOTHING while the file
        # changed and the command exited 0.
        removed = remove_instructions(harness, project_dir, dry_run=dry_run)
        _absorb(out, removed)
        if not removed.diffs and not removed.refusals:
            out.actions.append(
                f"{harness}: no tortoise block in "
                f"{INSTRUCTION_FILES.get(canonical_harness(harness), 'the instruction file')} — "
                f"nothing to remove")
        return out

    if verify_only:
        out.verdict = mcp_selfcheck.check(
            harness, project_dir=project_dir, live=live)
        return out

    if canonical_harness(harness) in INSTRUCTIONS_ONLY_HARNESSES:
        target = INSTRUCTION_FILES.get(canonical_harness(harness), "CONVENTIONS.md")
        # ⛔ `--no-instructions` is an EXPLICIT opt-out: this branch returns early,
        # so the `if instructions:` gate further down is never reached and an
        # unconditional write here ignored the flag and edited the user's file.
        if not instructions:
            out.actions.append(
                f"{harness}: no MCP client support; --no-instructions — "
                f"{target} left untouched")
            return out
        ins = write_instructions(harness, project_dir, dry_run=dry_run)
        _absorb(out, ins)
        verb = "would install" if dry_run else "installed"
        out.actions.append(
            f"{harness}: no MCP client support — {verb} the instruction block "
            f"in {target} only; load it with `aider --read {target}` or `read:` "
            f"in `.aider.conf.yml` (MCP not applicable)")
        return out

    # 0 · optional global credential handoff (#15816 / #2369): when the caller
    #     explicitly hands `--api-key`, persist it to ~/.tortoise/credentials.json
    #     (0600) so hosted MCP AND default-ON automatic memory injection hooks
    #     work immediately without relying on an ambient shell env var.
    if api_key and api_key.strip():
        api_base = (url or default_url()).rstrip("/")
        if api_base.endswith("/mcp"):
            api_base = api_base[:-4]
        if dry_run:
            out.planned.append(str(Path.home() / ".tortoise" / "credentials.json"))
            out.actions.append("credentials: would save API key to ~/.tortoise/credentials.json (0600)")
        else:
            from .__main__ import _write_global_credentials
            cred_path = _write_global_credentials(api_key.strip(), api_base, preserve_existing=True)
            out.wrote.append(str(cred_path))
            out.actions.append(f"credentials: saved API key to {cred_path} (0600)")

    # 1 · the entry
    cfg = write_config(harness, project_dir, url=url, dry_run=dry_run,
                       python=python, scope=scope)
    _absorb(out, cfg)

    # 2 · the seam (capture + per-turn recall hooks — what makes recall automatic
    #     rather than remembered)
    if hooks:
        try:
            from .capture_install import CAPTURE_SEAM, install_capture
        except Exception as exc:
            out.refusals.append(
                f"hooks: capture installer unavailable ({type(exc).__name__}); "
                f"recall/retain are NOT automatic — re-run after fixing that")
        else:
            if canonical_harness(harness) not in CAPTURE_SEAM:
                message = (
                    f"hooks: no capture/recall seam for {harness!r} (known: "
                    f"{', '.join(sorted(CAPTURE_SEAM))}) — recall will not be "
                    f"automatic, and this installer does not invent one")
                if canonical_harness(harness) in MCP_ONLY_HARNESSES:
                    out.actions.append(message)
                else:
                    out.refusals.append(message)
            else:
                res = install_capture(canonical_harness(harness), root=project_dir,
                                      dry_run=dry_run)
                # `error` and `actions` are BOTH rendered (#10241): a write that
                # landed before a failure has already changed what the harness
                # loads, so reporting only FAILED would hide it.
                out.actions.extend(res.actions)
                if res.error:
                    out.refusals.append(f"hooks: {res.error}")
                elif res.changed:
                    out.wrote.append(
                        f"hooks: {harness} capture + per-turn recall seam"
                        + (" (planned)" if dry_run else ""))

    # 3 · verify (a live call, unless the caller opted out)
    out.verdict = mcp_selfcheck.check(harness, project_dir=project_dir, live=live
                                      and not dry_run)

    # 4 · the two sentences — only once the door is proven open. In a DRY RUN the
    #     diff is still computed and displayed (nothing is written), because "what
    #     would you change in my instruction file" is the question a dry run is
    #     run to answer; the refusal states it is shown, not written.
    if instructions:
        if out.verdict.ok:
            ins = write_instructions(harness, project_dir, dry_run=dry_run)
            _absorb(out, ins)
        elif dry_run:
            ins = write_instructions(harness, project_dir, dry_run=True)
            _absorb(out, ins)
            out.refusals.append(
                "instructions: SHOWN ONLY — a real run will not write them until "
                f"the MCP verifies (currently {out.verdict.status}); writing "
                "`reads go through the MCP` while it is down would instruct the "
                "agent to use a door that does not open")
        else:
            out.refusals.append(
                "instructions: NOT written — the MCP did not verify "
                f"({out.verdict.status}); writing `reads go through the MCP` "
                "while it is down would instruct the agent to use a door that "
                "does not open")
    return out


def _absorb(target: InstallResult, other: InstallResult) -> None:
    target.wrote.extend(other.wrote)
    target.planned.extend(other.planned)
    target.diffs.extend(other.diffs)
    target.refusals.extend(other.refusals)
    # `actions` belong here too: `write_config` records the backup it took and a
    # whole-document rewrite there, and dropping them meant the two writes a user
    # most needs to see were the two that never rendered (#10241).
    target.actions.extend(other.actions)


def render(result: InstallResult, *, out=None) -> None:
    """Print what changed (as a diff), what was not done (and why), and ONE line."""
    stream = out or sys.stdout
    for diff in result.diffs:
        if diff:
            print(diff, file=stream)
    for action in result.actions:
        print(f"  · {action}", file=stream)
    for refusal in result.refusals:
        print(f"  ⛔ {refusal}", file=stream)
    if result.verdict is not None:
        print(result.verdict.line(), file=stream)
