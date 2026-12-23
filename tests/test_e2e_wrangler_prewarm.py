"""The wrangler pin is one artefact, ASSERTED against what actually resolved (#8816).

The pin used to be a string repeated twelve times across nine `run:` blocks, and the guard that
"checked" it read that text. The old guard's text scan could not see a spec written as
`wran\\gler@4`, `"wrangler"@4` or `wrangler$X@4`, cannot see a bare `wrangler`,
and never looked at `deploy-pages.yml` at all — where `wrangler@4` floated in
production. Two measurements decided the replacement (bash 5, node 22):

  * `wrangler --version` prints the bare resolved version on stdout;
  * a DECLARED float fails that comparison whatever the cache holds and whatever
    lane resolves it: the comparison's right-hand side is the full `X.Y.Z` the
    pin must be, and `wrangler --version` never prints a bare `4`. What the
    assertion cannot see is a float SPELLING on the command line — an `npx` spec
    (`npx wrangler@4`) can be served the pinned tarball from a warm cache, and
    that prints the pin itself, which the comparison accepts (measured here:
    `npx --yes "wrangler@4" --version` printed 4.127.0). In the three e2e jobs a
    float spelling is not excused that way either — `npm install -g` resolves the
    range against the REGISTRY, so `wrangler@4` becomes 4.151.1 and the
    comparison reds. Either way the caveat is about a SPELLING the text arms must
    refuse, not about the assertion being blind to a float DECLARATION.

So the version now lives in ONE file, `config/wrangler-version`, and the lane
ASSERTS the version it got against it — a comparison between an observation and a
declaration, which is exact whenever the pin differs from what a float resolves
to. The boot steps then run bare `wrangler`, so there is no spec at the call site
to float, and the deploy steps assert before they upload.

What is left for THIS file is the shape that keeps those properties true:

  1. one artefact, full `X.Y.Z`, and no second copy of the value in any workflow;
  2. no workflow declares the version in `env:` (the spelling that would shadow
     nothing and let a consuming step act on a different version than the one
     verified) and no inline assignment other than the file read;
  3. every wrangler spec is the asserted `@${WRANGLER_VERSION:?...}` form;
  4. every e2e job has an unconditional install-and-VERIFY step that runs BEFORE
     its boot and keeps its three-attempt registry retry (a single npm
     `ECONNRESET` reded the required `legal-e2e` check on 2026-10-15, and the
     last attempt is the hard one now); each attempt first HEALS the runner's
     global prefix (#10523: npm retires the old directory to a name derived FROM
     THE PATH, so one interrupted install makes every later attempt fail the
     SAME `rename(2)` with ENOTEMPTY — a retry that cannot heal it is a retry
     that can only red the check three times for one cause);
  5. boot steps carry no spec and keep their two-attempt retry;
  6. every deploy step asserts before it uploads;
  7. every job that installs wrangler pins node 22 — `npm install` only WARNS
     (`EBADENGINE`) on an engines mismatch, so a node-20 job would install
     "successfully" and fail later, inside the readiness loop. An install inside a
     local COMPOSITE ACTION is that install of every job that `uses:` it, since
     the action's steps run inside the consuming job, under its `setup-node`.

A spec-LESS invocation is a second class, and it has no `wrangler@` token for the
spec arm to read: `npx --yes wrangler pages deploy` resolves to the registry's
latest without writing a spec down anywhere. Two arms cover it — one restricted
to the deploy paths, where the assertion validates the declared spec rather than
the spec on the upload line, and one over EVERY step: a bare `wrangler` is legal
only in the five declared boot steps and in the verify step's own quoted
`"$(wrangler --version …)"` probe (which is what proves the binary the boots then
run).

What this file replaced is gone: the pre-warm's own probe install, its reset of the
shared `_npx` prefix, and its version read out of script text. The install and the
assertion that remain are the lane's own, and the arms below REQUIRE them. The
division of labour is: the TEXT arms stop a float spelling being WRITTEN here, and
the assertion is the runtime check on the binary the lane actually runs — neither
alone is the guard.

Where the text arms stop is stated rather than hidden. Within a line the spec scan
resolves the two things bash does to a word that a reader would not see — quote
removal and backslash escaping — and nothing else; it does not join a word split
across a line continuation or a YAML fold. So these are NOT seen, by design: a spec
that reaches npm through an alias, a function, a wrapper script or a file written
first and executed later; a spec assembled at run time (`$(printf …)`); and a
version passed to a third-party ACTION rather than a shell (`uses:
cloudflare/wrangler-action` with `with: wranglerVersion:`), which no `run:` scan
reads. A NEW step can always be written with `wrangler@4` — the spec and
invocation arms refuse that in every workflow file, every composite action and the
command docs, the executed harnesses in `tests/test_pages_bindings.py` prove the
deploy step's assertion, and the arms below EXECUTE the manual deploy script
rather than grepping its path.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests._fork_guard import gates_a_mergeable_pr, without_fork_guard  # noqa: E402

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
VERSION_FILE = REPO_ROOT / "config" / "wrangler-version"
VERSION_SOURCE = "config/wrangler-version"

PREWARM_JOBS = frozenset({"welcome-e2e", "legal-e2e", "dashboard-e2e"})
VERIFY_STEP = "Install and verify the wrangler toolchain (#8816)"
WEDGE_SCRIPT = REPO_ROOT / ".github" / "scripts" / "npm-global-wedge.sh"

#: The install PREFIX `legal-e2e` resolved on the runner that redded it
#: (2026-11-02T03:58Z, `gh-runner-x64-7`). npm retired `<prefix>/wrangler` to a
#: destination it RE-DERIVES on every later install, which is why one interrupted
#: install reds all of them — reconstructed below from npm's own formula rather
#: than trusted from a log.
MEASURED_PREFIX = "/opt/gh-runner-x64-7/_work/_tool/node/22.23.4/x64/lib/node_modules"
MEASURED_RESIDUE = f"{MEASURED_PREFIX}/.wrangler-UdmJz4wm"
BOOT_STEP_PREFIX = "Start wrangler pages dev preview"
DEPLOY_STEP_PREFIX = "Deploy to Cloudflare Pages"

EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+")

#: The only legal spelling of a wrangler spec: the declared variable, with `:?`
#: so an empty declaration aborts instead of expanding to `wrangler@` (= latest).
LEGAL_SPEC = re.compile(r"wrangler@\$\{WRANGLER_VERSION:\?")

BARE_INVOCATION = re.compile(r"(?<![\w@$./-])wrangler(?![\w@])")

#: Pseudo job name for a step that lives in a composite action, which has no
#: `jobs:` — arms that read a JOB's config must skip it rather than look it up.
COMPOSITE = "<composite>"

#: A quoted LONE command word — `npx --yes "wrangler" pages deploy`. bash runs it as
#: the binary, but ``_strip_quoted`` deletes whole quoted SEGMENTS (so a diagnostic
#: is not an offence), and deleting the segment hid this spelling — one the module
#: header names explicitly. A message is never a LONE ``wrangler`` token, so matching
#: the quoted token itself cannot resurrect the diagnostic false positive.
QUOTED_WRANGLER = re.compile(r"""(?<![\w@$-])["']wrangler["'](?![\w@])""")

#: The only legal way the variable may be SET.
DECLARATION = 'WRANGLER_VERSION="$(cat config/wrangler-version)"'

#: Tokens that may legitimately accompany `${WRANGLER_VERSION…}` on a line: the
#: `:?` guard, an equality comparison, or a diagnostic. Anything else — notably
#: an inline `WRANGLER_VERSION="4.151.1"` — is an offender.
LEGAL_TOKENS = (
    "${WRANGLER_VERSION:?",
    "${WRANGLER_VERSION}",
    "$WRANGLER_VERSION",
    '= "$WRANGLER_VERSION"',
    '!= "$WRANGLER_VERSION"',
    "declared ${WRANGLER_VERSION}",
    "wrangler ${WRANGLER_VERSION}",
)



#: `if:` values that are false by construction: the boolean, the integer 0, and
#: their `${{ }}` spellings. `str(gate)` alone cannot tell `0` from `"0"`.
_CONSTANT_FALSE = re.compile(
    r"^(?:\$\{\{\s*)?(?:false|0(?:\.0*)?)(?:\s*\}\})?$", re.IGNORECASE
)


def _is_constant_false(gate: object) -> bool:
    if isinstance(gate, bool):
        return not gate
    if isinstance(gate, (int, float)):
        return not gate
    return bool(_CONSTANT_FALSE.match(str(gate).strip()))


def _fenced_blocks(text: str) -> list[list[tuple[int, str]]]:
    """Every ``` fence as its lines `(file line number, line)` — the parts a
    reader would PASTE. Grouped per FENCE (not flattened) so a fence can be
    judged on its own, and numbered with the FILE's line, because joining the
    fences and numbering the result points a reader at the wrong line."""
    blocks, inside, current = [], False, []
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            if inside:
                blocks.append(current)
                current = []
            inside = not inside
            continue
        if inside:
            current.append((lineno, line))
    if current:
        blocks.append(current)
    return blocks

def _workflow_paths() -> list:
    """Every file that can carry a `run:` — workflows AND composite actions.

    A composite action is invoked from a workflow with `uses:`, so a spec inside
    one reaches the lane exactly like a step's own: scanning only
    `.github/workflows/` leaves the four actions under `.github/actions/`
    unguarded.
    """
    paths = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    actions = REPO_ROOT / ".github" / "actions"
    if actions.is_dir():
        # Recursive: `uses: ./.github/actions/a/b` is legal, so a one-level glob
        # leaves the nested ones in no population at all (measured: a literal
        # `wrangler@4` there survived every arm).
        paths += sorted(p for p in actions.rglob("action.y*ml") if p.is_file())
    assert paths, "no workflows found — the repo root probe is wrong"
    return paths


#: Documents that show a copy-pasteable wrangler command. They are guidance, and
#: guidance that floats teaches the drift this file exists to stop.
COMMAND_DOCS = ("website/README.md",)


def _load(path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _declared_version() -> str:
    return VERSION_FILE.read_text(encoding="utf-8").strip()


def _all_steps(jobs: dict) -> list[tuple[str, dict]]:
    return [
        (name, step)
        for name, job in jobs.items()
        for step in (job.get("steps") or [])
    ]


def _document_steps(doc: dict) -> list[tuple[str, dict]]:
    """Steps from a WORKFLOW **or** a COMPOSITE ACTION.

    A composite action declares `runs: steps:`, never `jobs:` — so reading only
    `jobs:` yielded ZERO steps for every `.github/actions/*/action.yml`, and a
    spec-less invocation inside one was invisible to every step arm while the
    file was still in `_workflow_paths()` (the arm looked like it covered them).
    """
    steps = _all_steps(doc.get("jobs") or {})
    runs = doc.get("runs") or {}
    if isinstance(runs, dict) and runs.get("using") == "composite":
        steps += [(COMPOSITE, step) for step in (runs.get("steps") or [])]
    return steps


def _run(step: dict) -> str:
    return step.get("run") or ""


def _steps_named(name: str) -> list[tuple[str, dict]]:
    out = []
    for path in _workflow_paths():
        for job_name, step in _document_steps(_load(path)):
            if (step.get("name") or "") == name:
                out.append((job_name, step))
    return out


def _composite_action_docs() -> dict[str, dict]:
    """`<dir relative to the repo root>` → document, for every LOCAL composite action.

    Keyed by DIRECTORY, because that is what a `uses: ./.github/actions/<dir>`
    names. A workflow document is not in here: it has `jobs:`, so the jobs loop
    already reaches it.
    """
    out: dict[str, dict] = {}
    for path in _workflow_paths():
        if path.parent == WORKFLOWS:
            continue
        doc = _load(path) or {}
        runs = doc.get("runs") or {}
        if isinstance(runs, dict) and runs.get("using") == "composite":
            out[path.parent.relative_to(REPO_ROOT).as_posix()] = doc
    return out


def _steps_with_local_actions(
    steps: list[dict], actions: dict[str, dict], seen: tuple[str, ...] = ()
) -> list[dict]:
    """`steps` PLUS the steps of every LOCAL composite action they `uses:`.

    A composite action's steps run INSIDE the consuming job, so a job that
    `uses: ./.github/actions/x` runs x's commands: an `npm install -g` in there
    installs wrangler for that job, under that job's `setup-node`. Transitive
    (`uses` may itself `uses` a local action) and cycle-safe via `seen`.

    This is the resolution the node arm lacked: it iterated `jobs:` only, and a
    composite document has none, so a wrangler install inside one was in NO
    population the arm examined (#8874 review, ISSUE 1).
    """
    out = list(steps)
    for step in steps:
        uses = str(step.get("uses") or "").strip()
        if not uses.startswith("./"):
            continue
        key = uses[2:].rstrip("/")
        if key in seen or key not in actions:
            continue
        nested = list((actions[key].get("runs") or {}).get("steps") or [])
        out += _steps_with_local_actions(nested, actions, (*seen, key))
    return out


def _installs_wrangler(steps: list[dict]) -> bool:
    """Does any step's CODE name the wrangler command — with a spec or without one?"""
    return any(
        "wrangler@" in _run(step)
        or "npm install -g wrangler" in _run(step)
        or _bare_invocations(_run(step))
        for step in steps
    )


def _node22_offenders(
    docs: list[tuple[str, dict]], actions: dict[str, dict]
) -> tuple[int, list[str]]:
    """`(wrangler-installing jobs examined, offenders)` for the given documents.

    `docs` is `[(label, workflow document)]`: the arm passes every document in
    `_workflow_paths()`, the self-test passes synthetic ones, so the arm's
    verdict can be PROVED to red on the shape it names rather than asserted.
    """
    offenders: list[str] = []
    checked = 0
    for label, doc in docs:
        for job_name, job in ((doc or {}).get("jobs") or {}).items():
            # Includes the steps of any local composite action this job uses.
            steps = _steps_with_local_actions(job.get("steps") or [], actions)
            if not _installs_wrangler(steps):
                continue
            checked += 1
            node = None
            for step in steps:
                uses = step.get("uses") or ""
                if uses.startswith("actions/setup-node"):
                    node = str((step.get("with") or {}).get("node-version", ""))
            # No `setup-node` at all is an offender, not a crash: the job would
            # run whatever node the image ships, and `npm install` only WARNS on
            # an engines mismatch.
            if "22" not in (node or ""):
                offenders.append(f"{label}:{job_name} node-version={node!r}")
    return checked, offenders


def _deploy_steps() -> list[tuple[str, dict]]:
    return [
        (job, step)
        for job, step in _all_steps(_load(WORKFLOWS / "deploy-pages.yml")["jobs"])
        if (step.get("name") or "").startswith(DEPLOY_STEP_PREFIX)
    ]


# ------------------------------------------------- shell text, read honestly


def _cut_comment(line: str) -> str:
    """`line` with a COMMENT TAIL cut off — quoting honoured, so `"a#b"` is data.

    A `#` starts a comment only at the start of a word and outside quotes, which
    is shell's own rule, and a word starts after a blank OR a metacharacter — so a
    `;#` tail is a comment too. This file's subject is prose ABOUT the code: a
    comment that NAMES a retry loop on a step that has none must never satisfy the
    check, and `ci.yml`'s boot steps carry exactly that kind of prose.
    """
    quote = ""
    at_word_start = True
    i = 0
    while i < len(line):
        ch = line[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif quote == '"':
            if ch == '"':
                quote = ""
            elif ch == "\\" and i + 1 < len(line):
                i += 1
        elif ch in "'\"":
            quote = ch
            at_word_start = False
        elif ch == "\\" and i + 1 < len(line):
            at_word_start = False
            i += 1
        elif ch == "#" and at_word_start:
            return line[:i]
        elif ch in " \t;&|()<>":
            at_word_start = True
        else:
            at_word_start = False
        i += 1
    return line



def _strip_quoted(line: str) -> str:
    """`line` with quoted SEGMENTS removed — a diagnostic is not a command.

    `::error::resolved wrangler ${got} != …` NAMES wrangler in a message, and a
    `npx --yes "wrangler@${WRANGLER_VERSION:?}"` spec is judged by the spec arm
    (which keeps quotes, or a literal spec inside one would vanish).
    """
    out = []
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif quote == '"':
            if ch == '"':
                quote = ""
            elif ch == "\\" and i + 1 < len(line):
                i += 1
        elif ch in "'\"":
            quote = ch
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _retry_loop_bodies(run: str, header: str) -> list[str]:
    """The bodies of each `header` … `done` loop found in comment-stripped CODE."""
    bodies: list[str] = []
    current: list[str] | None = None
    for raw in str(run or "").splitlines():
        line = _cut_comment(raw)
        if current is None:
            if header in line:
                current = []
            continue
        if line.strip() == "done":
            bodies.append("\n".join(current))
            current = None
        else:
            current.append(line)
    return bodies


def _bare_invocations(code: str) -> list[str]:
    """Spec-less wrangler invocations — `npx wrangler`, `wrangler pages deploy`."""
    offences = []
    for lineno, line in enumerate(str(code or "").splitlines(), 1):
        uncommented = _cut_comment(line)
        if BARE_INVOCATION.search(_strip_quoted(uncommented)) or QUOTED_WRANGLER.search(
            uncommented
        ):
            offences.append(f"line {lineno}: {line.strip()}")
    return offences


# ---------------------------------------------------------------- 1. one artefact


def test_the_version_lives_in_one_artefact_and_is_a_full_version() -> None:
    assert VERSION_FILE.is_file(), f"{VERSION_SOURCE} is missing — the pin has no home"
    declared = _declared_version()
    assert EXACT_VERSION.fullmatch(declared), (
        f"{VERSION_SOURCE} holds {declared!r}, which is not a full X.Y.Z — a partial "
        "version resolves to whatever npm serves, which is the drift this replaces"
    )
    for path in _workflow_paths():
        text = path.read_text(encoding="utf-8")
        assert declared not in text, (
            f"{path.name} restates the pinned version verbatim ({declared}); it must read "
            f"{VERSION_SOURCE} instead, or a bump edits one place and drifts in another"
        )


def test_no_workflow_declares_the_version_as_an_env_key() -> None:
    """`env: {WRANGLER_VERSION: 4.151.1}` is the spelling a text scan cannot see."""

    def walk(node, where):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "env" and isinstance(value, dict):
                    assert "WRANGLER_VERSION" not in value, (
                        f"{where}: `env` sets WRANGLER_VERSION={value['WRANGLER_VERSION']!r}. "
                        "It must be read from "
                        f"{VERSION_SOURCE} in the step that uses it — an env declaration "
                        "lets a consuming step act on a different version than the one "
                        "the verify step asserted"
                    )
                walk(value, f"{where}.{key}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{where}[{i}]")

    for path in _workflow_paths():
        walk(_load(path), path.name)


#: The only legal VALUE of the variable, spelled out: what `DECLARATION` assigns.
_DECLARED_VALUE = '"$(cat config/wrangler-version)"'

#: An assignment of the variable, found by OCCURRENCE — not only at a segment's
#: start. bash lets an assignment follow a keyword (`then`, `do`, `else`) or a
#: prefix (`readonly`, `env`), and a segment-initial rule is blind to both: the
#: line's legal mention then carries the whole line through the token fallthrough.
_ASSIGNMENT = re.compile(
    r"(?:^|[\s;&|({])(?:export\s+|declare\s+|readonly\s+|local\s+|env\s+)?"
    r"WRANGLER_VERSION\s*="
)
_SEGMENT = re.compile(r"\|\||&&|[;|]")


def _mention_offences(text: str) -> list[str]:
    """Lines whose use of `WRANGLER_VERSION` is neither the declaration nor a read.

    Judged per SEGMENT, not per line or per token: a line may assign a literal and
    still name the variable elsewhere (`V="4.1"  # see $V`), and it may also hold
    the declaration AND a second assignment. An assignment is found ANYWHERE in a
    segment (however it is prefixed or introduced), and its value must be EXACTLY
    the declared one to the end of that segment — a prefix test would accept
    `"$(cat config/wrangler-version)"-beta`, which is a different version.
    """
    offenders = []
    for lineno, line in enumerate(text.splitlines(), 1):
        code = _cut_comment(line)
        if "WRANGLER_VERSION" not in code:
            continue
        assignment_bad = False
        for segment in _SEGMENT.split(code):
            segment = segment.strip()
            for match in _ASSIGNMENT.finditer(segment):
                if segment[match.end():].strip() != _DECLARED_VALUE:
                    assignment_bad = True
                    break
            if assignment_bad:
                break
        if assignment_bad:
            offenders.append(f"{lineno}: {code.strip()}")
            continue
        if DECLARATION in code:
            continue
        if any(token in code for token in LEGAL_TOKENS):
            continue
        offenders.append(f"{lineno}: {code.strip()}")
    return offenders


def test_every_version_mention_is_a_read_or_an_asserted_spec() -> None:
    offenders = [
        f"{path.name}:{hit}"
        for path in _workflow_paths()
        for hit in _mention_offences(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, "WRANGLER_VERSION used outside the declared shapes:\n" + "\n".join(
        offenders
    )


def test_every_wrangler_spec_is_the_asserted_form() -> None:
    """Every `wrangler@…` here must be the asserted form.

    The scan is a WORD-LEVEL model, and deliberately bounded: it cuts comments
    and resolves the two things bash does to a word that a reader would not see —
    it removes quotes and resolves backslash escapes — then looks for a
    `wrangler@` spec. Nothing else is modelled. A message that must NAME a bad
    spelling therefore belongs in a comment (`_cut_comment` removes it before this
    scan), which is the live style; no step in this repo writes `wrangler@…` into
    a message, and the earlier attempts to exempt one built a shell parser whose
    defects cost more than the exemption was worth (measured: with no exemption at
    all, every arm still passes).
    """
    offenders = set()
    for path in _workflow_paths():
        for where, token in _floating_specs(path.read_text(encoding="utf-8")):
            offenders.add(f"{path.name}:{where}: {token}")
    assert not offenders, (
        "wrangler spec is not the asserted variable form (a literal spec cannot be "
        "verified against what resolved):\n" + "\n".join(sorted(offenders))
    )


def _floating_specs(text: str) -> list[tuple[int, str]]:
    """`(line, token)` for every `wrangler@…` in CODE that is not the asserted form.

    CODE means: comments removed, then the two things bash does to a word that a
    reader would not see — quotes removed and backslash escapes resolved. A
    message is NOT exempt: a step that must name a bad spelling writes it in a
    comment, which this removes before the scan.
    """
    found = []
    for lineno, line in enumerate(text.splitlines(), 1):
        # `_cut_comment`, not a whole-line strip: a TRAILING comment naming a
        # spec (`… --version  # was wrangler@4`) is prose too, and reading it as
        # code makes the arm fail on a correct workflow.
        code = _cut_comment(line)
        # The word bash actually runs. A legal quoted spec still matches
        # LEGAL_SPEC in that form.
        for variant in (code, re.sub(r"[\"']|\\(.)", r"\1", code)):
            for match in re.finditer(r"wrangler@\S*", variant):
                token = match.group(0)
                if LEGAL_SPEC.match(token):
                    continue
                # A bare `wrangler@` followed by prose punctuation is a mention,
                # not a spec — anything shaped like a spec (digit, letter, `^`,
                # `~`, `$`, quote, backslash, `{`) is an offender.
                if len(token) > len("wrangler@") and token[len("wrangler@")] in "`).,;:":
                    continue
                found.append((lineno, token))
    return found


def test_a_spec_may_be_named_in_a_comment_but_not_in_a_message() -> None:
    """The exemption that kept re-staling is replaced by a rule.

    Three review cycles built a shell parser to tell a message from a command, and
    each one opened a spelling it did not see (`echo …; npx wrangler@4`,
    `| /bin/sh`, a spec staged in a variable). With no exemption at all every arm
    still passes on the real tree, so the rule is now unconditional: a step that
    must name a float writes it in a COMMENT, which the scan removes.
    """
    assert _floating_specs("        run: echo \"refusing wrangler@4\""), \
        "a message naming a float must be refused — the rule is stated, not inferred"
    assert not _floating_specs("  # was: npx --yes wrangler@4 pages deploy dist"), \
        "a COMMENT naming a float must pass — that is the sanctioned way to name it"
    assert not _floating_specs(
        '  run: npx --yes "wrangler@${WRANGLER_VERSION:?}" pages deploy dist'
    ), "the asserted form must pass, quoted or not"
    # Every capability the docstring advertises, pinned: removing any one of them
    # (a one-token edit) must red THIS arm, not sit green behind a claim.
    assert _floating_specs('  run: npx --yes "wrangler"@4 pages deploy dist'), \
        "a quote-split spec is the word bash builds — quote removal is advertised"
    assert _floating_specs(r"  run: npx --yes wran\gler@4 pages deploy"), \
        "a backslash-split spec is the word bash runs — resolving it is advertised"
    assert not _floating_specs(
        '  run: npx --yes "wrangler@${WRANGLER_VERSION:?}" --version  # was wrangler@4'
    ), "a TRAILING comment naming a spec is prose — cutting it is advertised"

    # The mention rule's own self-tests: this arm carried the false negative that
    # `V="4.1"  # see $V` slipped through, and nothing but a transcript pinned it.
    declared = 'WRANGLER_VERSION="$(cat config/wrangler-version)"'
    assert _mention_offences(declared) == [], "the declaration must pass"
    assert _mention_offences("  " + declared) == [], "an indented declaration must pass"
    assert _mention_offences("echo pinned; " + declared) == [], \
        "the declaration after a separator must pass"
    # The false negative this commit exists to fix: a SECOND assignment on the
    # same line, which the old `DECLARATION in line` shortcut waved through.
    assert _mention_offences(declared + '; WRANGLER_VERSION="4.151.1"'), \
        "a second assignment beside the declaration must red"
    assert _mention_offences(declared + ' || WRANGLER_VERSION="4.151.1"'), \
        "a literal reached through `||` must red"
    assert _mention_offences('WRANGLER_VERSION="4.151.1"  # see $WRANGLER_VERSION'), \
        "a literal behind a comment mention must red"
    assert _mention_offences('export WRANGLER_VERSION="4.151.1"'), \
        "`export` does not make a literal legal"
    assert _mention_offences('WRANGLER_VERSION="$(cat /tmp/elsewhere)"'), \
        "only the ONE artefact is a legal source — a second file is a second home"
    assert _mention_offences(
        'WRANGLER_VERSION="$(cat /tmp/elsewhere)"; echo "$WRANGLER_VERSION"'
    ), "a second source must red EVEN when the line also reads the variable legally"
    assert _mention_offences('echo "pinned: ${WRANGLER_VERSION}"') == [], \
        "a plain read must pass"
    assert _mention_offences('echo "WRANGLER_VERSION=$WRANGLER_VERSION"') == [], \
        "printing the NAME with the value assigns nothing"

    # The P3 this round exists to close: an assignment is judged by OCCURRENCE, so
    # one introduced by a keyword or a prefix is seen. Measured pre-fix: each of
    # these five lines was GREEN across all 25 arms, because `^`-anchored matching
    # skipped the assignment and the line's legal `$WRANGLER_VERSION` token then
    # carried the whole line through the fallthrough.
    for spelling in (
        'if [ -z "$WRANGLER_VERSION" ]; then WRANGLER_VERSION="4.151.1"; fi',
        'env WRANGLER_VERSION="4.151.1" true; echo "$WRANGLER_VERSION"',
        'if [ -n "$WRANGLER_VERSION" ]; then :; else WRANGLER_VERSION="4.151.1"; fi',
        'for x in 1; do WRANGLER_VERSION="4.151.1"; done; echo "$WRANGLER_VERSION"',
        'readonly WRANGLER_VERSION="4.151.1"; echo "$WRANGLER_VERSION"',
    ):
        assert _mention_offences(spelling), (
            "an assignment behind a keyword or prefix still gives the pin a second "
            f"home and must red: {spelling}"
        )
    # The value is compared WHOLE, not by prefix: a suffix is a different version.
    assert _mention_offences(declared + "-beta"), \
        "a suffix after the declared value is a different version — compare the value whole"
    # ... and the same keyword shapes with the LEGAL value must still pass, or the
    # rule would forbid the declaration's own spelling wherever it is introduced.
    assert _mention_offences(
        'if [ -n "$WRANGLER_VERSION" ]; then :; else ' + declared + '; fi'
    ) == [], "the legal declaration introduced after `else` must pass"


def test_each_workflow_reads_the_version_at_least_once() -> None:
    for path in _workflow_paths():
        text = path.read_text(encoding="utf-8")
        if "wrangler@" not in text:
            continue
        assert DECLARATION in text, (
            f"{path.name} uses a wrangler spec but never reads {VERSION_SOURCE}"
        )


# ------------------------------------------------- 2. the lane asserts, per job


def test_the_three_website_e2e_jobs_install_and_verify() -> None:
    found = _steps_named(VERIFY_STEP)
    jobs = {job for job, _step in found}
    assert jobs >= PREWARM_JOBS, (
        f"jobs without a {VERIFY_STEP!r} step: {sorted(PREWARM_JOBS - jobs)} — the pin is "
        "unverified there, so any spec that resolves elsewhere runs unnoticed"
    )
    for job, step in found:
        run = _run(step)
        assert DECLARATION in run, f"{job}: the verify step does not read {VERSION_SOURCE}"
        assert "npm install -g" in run, f"{job}: the verify step does not install"
        assert "--version" in run, f"{job}: the verify step never asks what resolved"
        assert '"$WRANGLER_VERSION"' in run, (
            f"{job}: the verify step installs/comares something other than the declared value"
        )
        assert _retry_loop_bodies(run, "for attempt in 1 2 3;"), (
            f"{job}: the install lost its three-attempt retry loop — one npm-registry "
            "ECONNRESET (2026-10-15) reded the required legal-e2e check when the fetch "
            "had none, and the last attempt is HARD now"
        )
        # The loop must END in a hard failure, or "three attempts" is prose: a
        # `done` that falls through leaves the pin unverified on a persistent
        # registry failure.
        assert re.search(r"after 3 attempts", run), (
            f"{job}: the install loop has no hard failure after the last attempt — "
            "a persistent registry failure would leave the pin unverified"
        )
        for body in _retry_loop_bodies(run, "for attempt in 1 2 3;"):
            assert "npm install -g" in body, (
                f"{job}: the retry does not wrap the install, so the install itself is "
                "still a single unprotected fetch"
            )
            assert re.search(r"sleep \$\(\(attempt \* 10\)\)", body), (
                f"{job}: the retry carries no backoff — all three attempts would burn "
                "inside the same second and fail together"
            )


def _npm_retired_name(absolute_path: str) -> str:
    """npm's retire name for `absolute_path`, per `arborist/lib/retire-path.js`:
    `.<basename>-<first 8 alnum chars of base64(sha1(<the absolute path>))>`.

    Reproduced so the mechanism the healer exists for is a MEASUREMENT, not prose:
    the name depends only on the path, which is why a residue survives the job that
    dropped it and wedges every later install of the same package in that prefix.
    """
    digest = hashlib.sha1(absolute_path.encode()).digest()
    safe = re.sub(r"[^a-zA-Z0-9]+", "", base64.b64encode(digest).decode())[:8]
    return os.path.join(
        os.path.dirname(absolute_path), f".{os.path.basename(absolute_path)}-{safe}"
    )


def _run_wedge(*args: str) -> subprocess.CompletedProcess:
    assert WEDGE_SCRIPT.is_file(), f"the healer the install steps call is missing: {WEDGE_SCRIPT}"
    return subprocess.run(
        ["bash", str(WEDGE_SCRIPT), *args], capture_output=True, text=True, timeout=120
    )


def _rename_onto(prefix: Path, residue: Path) -> None:
    """`rename(2)` — the syscall npm's install actually fails on.

    ⛔ NOT `subprocess.run(["mv", "-T", …])`. `-T` is a **GNU Coreutils** option
    (`--no-target-directory`); BSD/macOS `mv` documents no such flag and exits 64
    with `illegal option -- T`, so that form red the file on every dev host
    outside Linux while CI — Ubuntu-only — stayed green (#10523 review, P2).

    The leg's subject is the SYSTEM CALL, and `os.rename` IS `rename(2)` on POSIX,
    so the reproduction needs no subprocess and no option at all, and the failure
    can be keyed on `errno` rather than on a program's stderr prose. Plain `mv` is
    not a substitute: with an existing directory as the final operand it moves the
    source INTO it and succeeds, which hides the very defect this pins.
    """
    os.rename(prefix / "wrangler", residue)


def _prefix(tmp_path: Path) -> Path:
    """A throwaway global prefix with a package directory in it."""
    prefix = tmp_path / "node_modules"
    (prefix / "wrangler" / "lib").mkdir(parents=True)
    (prefix / "wrangler" / "lib" / "index.js").write_text("// old\n", encoding="utf-8")
    return prefix


def test_the_measured_runner_residue_reproduces_from_npms_own_formula() -> None:
    """The mechanism, pinned to the OBSERVED value from the red build.

    If npm's retired name were random, that runner's three identical failures would
    be inexplicable and a cleanup could never be aimed at the right directory.
    """
    assert _npm_retired_name(f"{MEASURED_PREFIX}/wrangler") == MEASURED_RESIDUE


def test_the_healer_clears_the_residue_that_blocks_npms_rename(tmp_path: Path) -> None:
    """The failure is a `rename(2)`, so this reproduces THAT — before and after.

    Pre-heal the rename fails with the exact syscall error npm reported; post-heal
    the same rename succeeds. Both halves are `os.rename`, i.e. `rename(2)` itself
    — no `mv`, so the arm is platform-neutral (see `_rename_onto`).
    """
    prefix = _prefix(tmp_path)
    residue = Path(_npm_retired_name(str(prefix / "wrangler")))
    (residue / "lib").mkdir(parents=True)
    (residue / "lib" / "stale.js").write_text("// residue\n", encoding="utf-8")

    with pytest.raises(OSError) as wedge:
        _rename_onto(prefix, residue)
    # POSIX leaves the code to the implementation: rename() onto a NON-EMPTY
    # directory "shall" fail, and the spec's own ERRORS list offers ENOTEMPTY or
    # EEXIST. Keying on the code is what makes this an assertion about the syscall
    # instead of about one `mv`'s wording.
    assert wedge.value.errno in (errno.ENOTEMPTY, errno.EEXIST), (
        f"the fixture is not a wedge: rename(2) failed with {wedge.value!r}"
    )

    healed = _run_wedge("clear", str(prefix / "wrangler"))
    assert healed.returncode == 0, healed.stderr
    assert f"CLEARED {residue}" in healed.stdout, healed.stdout
    assert not residue.exists()

    _rename_onto(prefix, residue)
    assert residue.is_dir() and (residue / "lib" / "index.js").is_file()


def test_the_healer_leaves_a_clean_prefix_alone(tmp_path: Path) -> None:
    """No residue is not a failure, and the installed package is never touched."""
    prefix = _prefix(tmp_path)
    healed = _run_wedge("clear", str(prefix / "wrangler"))
    assert healed.returncode == 0, healed.stderr
    assert "NO-STALE-STATE" in healed.stdout, healed.stdout
    assert (prefix / "wrangler" / "lib" / "index.js").is_file()


def test_the_healer_refuses_a_relative_path() -> None:
    """The name it removes is a hash of the ABSOLUTE path — a relative argument
    would heal whatever prefix the cwd happens to sit in."""
    out = _run_wedge("clear", "node_modules/wrangler")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "absolute path" in out.stderr, out.stderr


def test_the_healer_does_not_read_on_when_a_residue_survives(tmp_path: Path) -> None:
    """A residue it cannot remove is a red with a NAMED cause, never a quiet pass:
    the next `npm install -g` would fail ENOTEMPTY and blame npm."""
    if os.geteuid() == 0:
        pytest.skip("root ignores the directory mode this arm needs to make rm fail")
    prefix = _prefix(tmp_path)
    residue = Path(_npm_retired_name(str(prefix / "wrangler")))
    (residue / "lib").mkdir(parents=True)
    prefix.chmod(0o500)  # a directory entry cannot be unlinked from a readonly parent
    try:
        out = _run_wedge("clear", str(prefix / "wrangler"))
    finally:
        prefix.chmod(0o700)
    assert out.returncode == 2, out.stdout + out.stderr
    assert "ENOTEMPTY" in out.stderr and str(residue) in out.stderr, out.stderr
    assert residue.exists(), "the fixture did not actually survive the removal"


def test_every_wrangler_install_step_heals_the_prefix_before_it_fetches() -> None:
    """The heal must be INSIDE the retry loop and BEFORE the install.

    Before 2026-11-02 the loop retried a failure that is deterministic in the
    runner's prefix, so all three attempts died on the same rename; each attempt
    now heals first, which is what makes the retry able to recover at all.
    """
    healed = 0
    for job, step in _steps_named(VERIFY_STEP):
        run = _run(step)
        for body in _retry_loop_bodies(run, "for attempt in 1 2 3;"):
            if "npm install -g" not in body:
                continue
            assert "npm-global-wedge.sh" in body, (
                f"{job}: the install loop does not heal the runner's npm prefix — a "
                "residue from an interrupted install makes every attempt fail on the "
                "SAME rename(2) (measured 2026-11-02T03:58Z, legal-e2e)"
            )
            assert body.index("npm-global-wedge.sh") < body.index("npm install -g"), (
                f"{job}: the heal runs AFTER the install, so a wedged prefix reds the "
                "attempt before it is ever healed"
            )
            assert "npm root -g" in body, (
                f"{job}: the heal does not resolve npm's OWN global root; a guessed "
                "prefix heals a directory the install never uses"
            )
            healed += 1
    assert healed, f"no install loop in any {VERIFY_STEP!r} step — the probe is wrong"


def test_the_retry_check_ignores_a_commented_out_loop() -> None:
    """Prose about the loop must not satisfy the check — and a 2-attempt loop is not it."""
    header = "for attempt in 1 2 3;"
    assert _retry_loop_bodies(f"{header} do\n  npm install -g x\ndone", header)
    assert not _retry_loop_bodies(
        "# old body used `for attempt in 1 2 3;`\nnpm install -g x", header
    )
    assert not _retry_loop_bodies("npm install -g x  # for attempt in 1 2 3;", header)
    assert not _retry_loop_bodies("for attempt in 1 2; do\nnpm install -g x\ndone", header)
    assert not _retry_loop_bodies("npm install -g x", header)


def test_the_verify_step_precedes_every_boot_in_the_same_job() -> None:
    """The boot must run the binary the verify step proved — asserted as an ORDER.

    ``test_the_three_website_e2e_jobs_install_and_verify`` proves a verify step
    EXISTS in each job, and ``test_boot_steps_carry_no_spec_and_keep_their_retry``
    proves the boot carries no spec. Neither asserts that the verify runs FIRST:
    with the order unasserted, moving the verify after the boot leaves the boot
    running whatever global ``wrangler`` happens to be on PATH, unverified, while
    every test in this file stays green.
    """
    verify_at: dict[str, list[int]] = {}
    boot_at: dict[str, list[int]] = {}
    steps = _all_steps(_load(WORKFLOWS / "ci.yml").get("jobs") or {})
    for idx, (job, step) in enumerate(steps):
        name = step.get("name") or ""
        if name == VERIFY_STEP:
            verify_at.setdefault(job, []).append(idx)
        elif name.startswith(BOOT_STEP_PREFIX):
            boot_at.setdefault(job, []).append(idx)

    for job in sorted(PREWARM_JOBS):
        verifies = verify_at.get(job) or []
        assert verifies, f"{job}: no {VERIFY_STEP!r} step at all"
        for boot in boot_at.get(job) or []:
            assert any(v < boot for v in verifies), (
                f"{job}: the boot at step {boot} runs BEFORE every verify step "
                f"{verifies} — the boot would use whatever wrangler is on PATH, "
                "which nothing asserted"
            )


def test_the_verify_step_is_unconditional() -> None:
    for job, step in _steps_named(VERIFY_STEP):
        assert "if" not in step, (
            f"{job}: the install-and-verify step is gated by `if: {step['if']}` — a gate "
            "that skips it leaves the pin unverified while the run is green"
        )
        if job == COMPOSITE:
            # Checked above for its own `if:`; a composite action has no job-level
            # gate to read (`jobs[job]` would KeyError).
            continue
        job_cfg = _load(WORKFLOWS / "ci.yml")["jobs"][job]
        gate = job_cfg.get("if")
        if gate is not None:
            assert not _is_constant_false(gate), (
                f"{job}: job-level `if: {gate!r}` is constant-false — the whole job, "
                "including the verify, can never run"
            )


def test_the_ci_yml_wrangler_wiring_is_exercised_by_an_ungated_job() -> None:
    """`ci.yml` is in no `changes` gate, so one job must run it on EVERY PR.

    `ci.yml` carries three of the five consumers and every assertion, and it is
    deliberately absent from the `website`/`dashboard_e2e` gates (a workflow-only
    change would otherwise run two full e2e suites). What makes that safe is
    this: one job with no PATH gate installs, verifies and boots from the same
    wiring, so the lane is executed on every PR that can change it.

    `legal-e2e` is that job, and it carries #15408's fork guard. The guard is
    NOT a path gate and must not be read as one: it skips FORK PRs only, so
    every member PR still exercises the wiring — and a fork PR cannot land a
    `ci.yml` change without a member branch carrying it. Before the guard existed
    this assertion was the reason `legal-e2e` was recorded as an exemption from
    #15408, which left fork code executing on a pool-eligible runner in a
    REQUIRED job — the gap the issue exists to close, kept open by a pin whose
    real contract ("no path gate") the guard does not touch. So the guard is
    stripped here, exactly as the five other pins that grade a different contract
    on the same `if:` do.
    """
    ci_jobs = _load(WORKFLOWS / "ci.yml")["jobs"]
    verified = {job for job, _step in _steps_named(VERIFY_STEP)} & set(ci_jobs)
    assert verified, f"no job in ci.yml carries {VERIFY_STEP!r} — the probe is wrong"
    # ⛔ `gates_a_mergeable_pr`, not a strip-and-truthiness test (#15408 review): the
    # strip maps a falsy `if:` to `""`, so `if: false` counted as "the ungated job that
    # exercises the wiring" — a disabled job standing in for the wiring proof.
    ungated = {
        job for job in verified if not gates_a_mergeable_pr(ci_jobs[job])
    }
    assert ungated, (
        "every job carrying the wrangler wiring is gated by `changes`, and ci.yml is in "
        f"no gate — a ci.yml-only wiring change would run none of them: gated={sorted(verified)},"
        f" fork-guard-stripped gates={ {job: without_fork_guard(ci_jobs[job].get('if')) for job in sorted(verified)} }"
    )


#: The comparison as the CONDITION of a test — `if [` / `elif [` on the same
#: comment-cut line. A bare mention is not an assertion: it cannot fail a job.
_EQUALITY_TEST = re.compile(r'\b(?:if|elif)\s+\[\s*"\$got"\s*=\s*"\$WRANGLER_VERSION"\s*\]')

#: `exit 1` standing alone as a COMMAND — see `_equality_offences`.
_EXIT_1 = re.compile(r"^\s*exit\s+1\s*$")


def _equality_offences(run: str) -> list[str]:
    """Why `run` does not ASSERT the resolved version — judged on comment-cut CODE.

    Two conditions, both of which a MESSAGE fails:

    * the comparison must be the condition of a test (`if`/`elif`), not a string
      that mentions it — `echo '[ "$got" = "$WRANGLER_VERSION" ]'` names the
      comparison in full;
    * the failure must be an `exit 1` command, not the words `exit 1` inside one.

    Cutting comments (the fix this PR ships) is not enough on its own: the arm
    then accepted a step that merely PRINTS the comparison, which is the same
    defect one level down — the class the sibling spec arm now refuses by rule.
    """
    code = [_cut_comment(line) for line in str(run or "").splitlines()]
    if not any(_EQUALITY_TEST.search(line) for line in code):
        return ['no `if [ "$got" = "$WRANGLER_VERSION" ]` TEST — the resolved version is not asserted']
    if not any(
        _EXIT_1.match(segment)
        for line in code
        for segment in _SEGMENT.split(_strip_quoted(line))
    ):
        return ["a mismatch would not fail the step: `exit 1` is in no command"]
    return []


def test_the_version_check_is_an_equality_against_the_declared_value() -> None:
    """The assertion must compare, not merely print — a print cannot fail a job."""

    for job, step in _steps_named(VERIFY_STEP):
        offences = _equality_offences(_run(step))
        assert not offences, f"{job}: " + "; ".join(offences)


def test_the_equality_arm_refuses_a_message_that_merely_prints_the_comparison() -> None:
    """Non-vacuity for the arm above: a print of the comparison must NOT satisfy it.

    Measured on the pre-fix body: `echo '[ "$got" = "$WRANGLER_VERSION" ]'`
    matched the bare `re.search`, and any other line carrying `exit 1` — even one
    inside another message — satisfied the second assertion.
    """
    real = (
        'if [ "$got" = "$WRANGLER_VERSION" ]; then\n'
        '  echo "wrangler ${got} installed and verified"\n'
        "  exit 0\n"
        "fi\n"
        'echo "::error::resolved wrangler ${got} != declared ${WRANGLER_VERSION}"\n'
        "exit 1\n"
    )
    assert _equality_offences(real) == [], "the shipped shape must pass"
    assert _equality_offences(
        'echo \'[ "$got" = "$WRANGLER_VERSION" ]\'\n'
        'echo "::error::resolved wrangler ${got} != declared ${WRANGLER_VERSION}"\n'
        "exit 0\n"
    ), "a step that only PRINTS the comparison cannot fail a job"
    assert _equality_offences(
        'if [ "$got" = "$WRANGLER_VERSION" ]; then\n  exit 0\nfi\n'
        'echo "a mismatch would exit 1 here"\n'
    ), "`exit 1` inside a message fails nothing"
    assert _equality_offences(
        '# if [ "$got" = "$WRANGLER_VERSION" ]; then\nexit 1\n'
    ), "a COMMENTED-OUT comparison asserts nothing"


# ------------------------------------------------------ 3. boot and deploy shape


def test_boot_steps_carry_no_spec_and_keep_their_retry() -> None:
    boots = [
        (job, step)
        for job, step in _all_steps(_load(WORKFLOWS / "ci.yml")["jobs"])
        if (step.get("name") or "").startswith(BOOT_STEP_PREFIX)
    ]
    assert len(boots) == 5, f"expected 5 boot steps, found {len(boots)}"
    for job, step in boots:
        run = _run(step)
        assert "wrangler pages dev" in run, f"{job}: boot does not start wrangler"
        assert "wrangler@" not in run, (
            f"{job}: the boot carries a spec — it must run the binary the verify step "
            "asserted, so that a spec has nowhere to float"
        )
        assert re.search(r"for attempt in 1 2;", run), (
            f"{job}: the boot lost its two-attempt retry"
        )


def test_each_deploy_step_asserts_before_it_uploads() -> None:
    deploys = [
        (job, step)
        for job, step in _all_steps(_load(WORKFLOWS / "deploy-pages.yml")["jobs"])
        if (step.get("name") or "").startswith(DEPLOY_STEP_PREFIX)
    ]
    assert len(deploys) == 2, f"expected 2 deploy steps, found {len(deploys)}"
    for job, step in deploys:
        run = _run(step)
        assert DECLARATION in run, f"{job}: the deploy step does not read {VERSION_SOURCE}"
        assert "--version" in run, f"{job}: the deploy step never asserts what resolved"
        assert run.index("--version") < run.index("pages deploy"), (
            f"{job}: `pages deploy` runs before the version is asserted — the upload "
            "would go out on an unverified spec"
        )
        assert '"$WRANGLER_VERSION"' in run, (
            f"{job}: the assertion compares something other than the value being used"
        )


# ------------------------------------------- 4. no spec-LESS invocation on a deploy path


def test_every_deploy_invocation_is_the_declared_spec() -> None:
    """A spec-LESS invocation ships an UNDECLARED version past the assertion.

    The runtime assertion validates the DECLARED spec, never the spec on the
    upload line — so a deploy step copied as `npx --yes wrangler pages deploy`
    would deploy an unverified version while every `wrangler@` arm stayed green
    (a bare invocation has no `@` to match). Bare `wrangler` is legal only in the
    boot steps, where the install-and-verify step already proved the binary.
    """
    deploys = _deploy_steps()
    assert len(deploys) == 2, f"expected 2 deploy steps, found {len(deploys)}"
    offenders = [
        f"{job}: {hit}" for job, step in deploys for hit in _bare_invocations(_run(step))
    ]
    script = REPO_ROOT / "website" / "apps" / "dashboard" / "deploy.sh"
    offenders += [f"deploy.sh: {hit}" for hit in _bare_invocations(script.read_text())]
    assert not offenders, (
        "a deploy path invokes wrangler without the declared spec, so the version it "
        "uploads with is not the one that was asserted:\n" + "\n".join(offenders)
    )


def test_the_bare_invocation_scan_ignores_messages_and_comments() -> None:
    for code in (
        'npx --yes wrangler pages deploy "$STAGE"',
        "npx wrangler --version",
        "wrangler pages deploy dist",
        # A QUOTED lone command word is still a command: `_strip_quoted` removes
        # quoted segments, so before #8852's review this spelling — named in the
        # module header — passed the scan untouched.
        'npx --yes "wrangler" pages deploy dist',
        "npx --yes 'wrangler' pages deploy dist",
    ):
        assert _bare_invocations(code), code
    for code in (
        'got="$(npx --yes "wrangler@${WRANGLER_VERSION:?}" --version)"',
        'echo "::error::resolved wrangler ${got} != declared ${WRANGLER_VERSION}"',
        "# npx --yes wrangler pages deploy (the old float)",
    ):
        assert not _bare_invocations(code), code


def test_no_step_invokes_wrangler_without_a_spec_outside_the_declared_boots() -> None:
    """The deploy-path arm above is keyed on the TWO deploy steps; this one is not.

    A spec-LESS invocation has no `wrangler@` token and, in a step that is not
    named `Deploy to Cloudflare Pages…`, no arm read it either — measured on this
    file's predecessor: a one-off `npx --yes wrangler pages deploy dist` inserted
    into `welcome-e2e`, and a whole new job booting a bare `npx wrangler`, BOTH
    survived every arm. A bare `wrangler` is therefore legal in exactly one place:
    the five declared boot steps, which run the binary the verify step proved
    (`test_boot_steps_carry_no_spec_and_keep_their_retry` pins that there are
    exactly five and that each carries no spec), and in the verify step's own
    DOUBLE-QUOTED `"$(wrangler --version …)"` probe — the same call unquoted is an
    offender (measured). Everything else — a new step, a new job, a deploy line —
    is an offender.

    The scan is quote- and comment-aware (`_strip_quoted` / `_cut_comment`), so a
    diagnostic that NAMES wrangler, or a commented-out old command, is not an
    offence; the count assertion keeps the arm from passing vacuously.
    """
    offenders = []
    boots = 0
    for path in _workflow_paths():
        for job, step in _document_steps(_load(path)):
            name = step.get("name") or ""
            hits = _bare_invocations(_run(step))
            if name.startswith(BOOT_STEP_PREFIX):
                assert hits, (
                    f"{path.name}:{job}: {name!r} is a declared boot but invokes no "
                    "wrangler — the probe is wrong"
                )
                boots += len(hits)
                continue
            offenders += [f"{path.name}:{job}: {name!r}: {hit}" for hit in hits]
    assert boots == 5, f"expected 5 spec-free boot invocations, found {boots}"
    assert not offenders, (
        "wrangler invoked WITHOUT a spec outside the five declared boots — a bare "
        "invocation resolves to whatever npm serves, which is the float this file "
        "exists to kill:\n" + "\n".join(offenders)
    )


# ------------------------------------------------------------- 5. node floor, derived


def test_every_job_that_installs_wrangler_pins_node_22() -> None:
    """Derived, not a list: a new wrangler job joins the arm automatically.

    A wrangler install that lives in a COMPOSITE ACTION joins it too: its steps
    run inside the consuming job, so `_steps_with_local_actions` resolves them
    into that job and that job's `setup-node` is what covers them. This arm used
    to iterate `jobs:` alone — a composite document has none, so such an install
    was in no population it examined, while the sentence above promised
    derivation from the tree (#8874 review, ISSUE 1).
    """

    checked, offenders = _node22_offenders(
        [(path.name, _load(path)) for path in _workflow_paths()],
        _composite_action_docs(),
    )
    assert checked >= 4, f"only {checked} wrangler-installing jobs found — the probe is wrong"
    assert not offenders, (
        "a job installs wrangler without node 22; `npm install` only WARNS on an engines "
        "mismatch, so it would 'succeed' and break later in the readiness loop:\n"
        + "\n".join(offenders)
    )


def test_a_composite_action_that_installs_wrangler_reaches_the_node_arm() -> None:
    """Non-vacuity for the arm above: a composite install must reach its job.

    Synthetic documents, never the tree. On the pre-fix body — which read
    `jobs[job]['steps']` and never resolved a `uses:` — this composite action was
    in no population at all: `checked` was 0 and no offender was produced, so a
    job pinning node 20 while installing a floating wrangler through an action
    passed the arm.
    """
    action = {
        "runs": {
            "using": "composite",
            "steps": [{"run": 'npm install -g "wrangler@${WRANGLER_VERSION:?}"'}],
        }
    }
    job_pinning_20 = {
        "jobs": {
            "e2e": {
                "steps": [
                    {"uses": "actions/setup-node@v4", "with": {"node-version": "20"}},
                    {"uses": "./.github/actions/wrangler-toolchain"},
                ]
            }
        }
    }
    actions = {".github/actions/wrangler-toolchain": action}
    checked, offenders = _node22_offenders([("ci.yml", job_pinning_20)], actions)
    assert checked == 1, (
        "a composite action's install did not reach the consuming job — the arm would "
        "report nothing about a job that installs wrangler through an action"
    )
    assert offenders == ["ci.yml:e2e node-version='20'"], offenders

    # The same job pinning node 22 is clean, and an action NOTHING uses is not an
    # offender (nothing runs its install, so no node version can be required of it).
    job_pinning_22 = {
        "jobs": {
            "e2e": {
                "steps": [
                    {"uses": "actions/setup-node@v4", "with": {"node-version": "22"}},
                    {"uses": "./.github/actions/wrangler-toolchain"},
                ]
            }
        }
    }
    assert _node22_offenders([("ci.yml", job_pinning_22)], actions) == (1, [])
    assert _node22_offenders([("ci.yml", {"jobs": {"x": {"steps": []}}})], actions) == (0, [])

    # Transitive: an action that `uses` another local action inherits its steps.
    wrapping = {
        "runs": {
            "using": "composite",
            "steps": [{"uses": "./.github/actions/wrangler-toolchain"}],
        }
    }
    nested = dict(actions, **{".github/actions/wrap": wrapping})
    job_using_wrapper = {
        "jobs": {
            "e2e": {
                "steps": [
                    {"uses": "actions/setup-node@v4", "with": {"node-version": "20"}},
                    {"uses": "./.github/actions/wrap"},
                ]
            }
        }
    }
    assert _node22_offenders([("ci.yml", job_using_wrapper)], nested)[1], (
        "a wrangler install one `uses:` level deeper is still that job's install"
    )


# ------------------------------------------------ 6. the manual deploy script


def test_the_manual_deploy_script_pins_the_same_version() -> None:
    """`website/apps/dashboard/deploy.sh` is the documented manual deploy.

    It is outside the workflows, so no other arm reaches it — and a bare
    `npx wrangler pages deploy` there ships whatever npm serves, with nothing
    asserting what that was. It reads the same artefact.
    """

    script = REPO_ROOT / "website" / "apps" / "dashboard" / "deploy.sh"
    assert script.is_file(), f"{script} is missing"
    text = script.read_text(encoding="utf-8")
    code = "\n".join(_cut_comment(ln) for ln in text.splitlines())
    # The read must go through an ABSOLUTE script dir resolved BEFORE any `cd`.
    # This arm used to pin the literal `cat "$(dirname "$0")/…config/wrangler-version"`,
    # which pinned the BUG: after `cd "$(dirname "$0")"`, a RELATIVE `$0` makes that
    # path double-apply the prefix, so the documented
    # `bash website/apps/dashboard/deploy.sh` aborted with "No such file or
    # directory" — and no arm could see it, because the arm asserted the broken
    # text verbatim (#8816 review).
    assert 'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"' in code, (
        "the manual deploy does not resolve an ABSOLUTE script dir — a relative `$0` "
        "re-derived after `cd` points at a path that does not exist"
    )
    assert 'cat "$SCRIPT_DIR/../../../config/wrangler-version"' in code, (
        "the manual deploy does not read config/wrangler-version through SCRIPT_DIR — "
        "it would deploy an unasserted wrangler"
    )
    assert 'cat "$(dirname "$0")/../../../config/wrangler-version"' not in code, (
        "the relative-`$0` read is back: after `cd`, it double-applies the prefix and "
        "the documented manual deploy aborts"
    )
    assert "--version" in code, "the manual deploy never asserts what resolved"
    declared = VERSION_FILE.read_text(encoding="utf-8").strip()
    assert declared not in code, (
        f"the manual deploy restates the pinned version ({declared}); it must read "
        f"{VERSION_SOURCE}, or a bump edits one place and drifts in another"
    )
    # The SAME word model as the workflow arm: a quote- or backslash-split spec
    # here is the word bash runs, and a second regex would not see it (measured:
    # `npx --yes "wrangler"@4 pages deploy` in this script passed every arm).
    for _where, token in _floating_specs(code):
        raise AssertionError(
            f"manual deploy spec {token!r} is not the asserted variable form"
        )


#: Stub `npm` for the executed arms: `npm ci` is skipped by a pre-existing
#: node_modules and `npm run build` is not the subject.
STUB_NPM = "#!/bin/sh\nexit 0\n"

#: Stub `npx`: answers the `--version` probe with the declared value and records
#: its argv, so the harness can prove WHICH spec the deploy would use.
STUB_NPX_MANUAL = """#!/bin/bash
printf '%s\\n' "$@" > "$STUB_DIR/npx_args"
for arg in "$@"; do
  if [ "$arg" = "--version" ]; then
    cat "$STUB_DIR/config/wrangler-version"
    break
  fi
done
exit 0
"""


def _run_manual_deploy(tmp_path: Path, *, from_repo_root: bool):
    """Execute the SHIPPED deploy.sh from a scratch tree, stubs on PATH.

    The tree mirrors the checkout layout (`website/apps/dashboard/deploy.sh` +
    `config/wrangler-version`), so the script's own path arithmetic is under test
    rather than a string in a file.
    """
    dashboard = tmp_path / "website" / "apps" / "dashboard"
    dashboard.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "website" / "apps" / "dashboard" / "deploy.sh",
                 dashboard / "deploy.sh")
    (dashboard / "node_modules").mkdir()  # skips `npm ci`
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "wrangler-version").write_text(
        VERSION_FILE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("npm", STUB_NPM), ("npx", STUB_NPX_MANUAL)):
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
    }
    if from_repo_root:
        # Exactly what docs/infra-runbook.md documents.
        cwd, argv = tmp_path, "./website/apps/dashboard/deploy.sh"
    else:
        cwd, argv = dashboard, "./deploy.sh"
    return subprocess.run(
        ["bash", argv], cwd=str(cwd), capture_output=True, text=True, env=env
    )


@pytest.mark.parametrize("from_repo_root", [True, False])
def test_the_manual_deploy_resolves_the_version_from_either_invocation(
    tmp_path, from_repo_root: bool
) -> None:
    """EXECUTED, because a text pin cannot see a path that does not resolve.

    The text arm above pins the shape. This one runs the shipped script the way
    the runbook documents (`./website/apps/dashboard/deploy.sh` from the repo
    root) AND from its own directory, and requires the deploy to carry the
    declared version. On the pre-fix script (re-derived `$(dirname "$0")` after
    the `cd`) the repo-root invocation aborts inside `cat` under `set -e` with
    `…/website/apps/dashboard/../../../config/wrangler-version: No such file or
    directory` — one of these two arms would have failed and the other passed,
    which is exactly the blind spot the old single text pin had.
    """
    r = _run_manual_deploy(tmp_path, from_repo_root=from_repo_root)
    out = r.stdout + r.stderr
    where = "the repo root" if from_repo_root else "its own directory"
    assert r.returncode == 0, f"deploy.sh failed when invoked from {where}:\n{out}"
    args = (tmp_path / "npx_args").read_text(encoding="utf-8").splitlines()
    declared = VERSION_FILE.read_text(encoding="utf-8").strip()
    assert args[:2] == ["--yes", f"wrangler@{declared}"], (
        f"the manual deploy ran {args!r} — it must carry the version it read"
    )


# ------------------------------------------- 6. the documentation that teaches it


def test_no_document_shows_a_floating_wrangler_spec() -> None:
    """A README example is a command someone will paste.

    `website/README.md` recommended `npx --yes wrangler@4 pages deploy` while the
    workflows pinned 4.127.0 — the exact drift this change removes, stated as
    copy-pasteable guidance in a fence. Every spec in these files must be the asserted form, and
    the version must come from the one artefact.
    """

    for rel in COMMAND_DOCS:
        path = REPO_ROOT / rel
        assert path.is_file(), f"{rel} is missing"
        text = path.read_text(encoding="utf-8")
        # Only FENCED code, not prose: a doc may legitimately name the bad
        # spelling while explaining why it is bad.
        blocks = [
            [(n, line) for n, line in block if not line.lstrip().startswith("#")]
            for block in _fenced_blocks(text)
        ]
        code = "\n".join(line for block in blocks for _n, line in block)
        # Same word model as the workflow arm — quote- and backslash-split specs
        # are the words bash builds, and a separate regex missed them (measured).
        offenders = [token for _where, token in _floating_specs(code)]
        assert not offenders, (
            f"{rel} still shows a copy-pasteable wrangler spec that is not the "
            f"asserted form ({offenders}) — it would ship whatever npm serves"
        )
        # Per LINE, so the reported number is the file's.
        bare = [
            f"line {lineno}: {hit.split(': ', 1)[-1]}"
            for block in _fenced_blocks(text)
            for lineno, line in block
            for hit in _bare_invocations(line)
        ]
        assert not bare, (
            f"{rel} shows a spec-less wrangler command ({bare}) — a paste of it "
            "runs whatever npm serves, with nothing asserting what that was"
        )
        # Per FENCE, not file-wide: a fence that shows a wrangler spec must also
        # show where the version comes from, or it teaches a literal (`V=4`) while
        # another fence satisfies a whole-file substring check.
        for block in blocks:
            shown = "\n".join(line for _n, line in block)
            # EVERY fence: a reader copies a literal even from a fence that shows
            # no spec, and the next command they type uses it.
            assert not re.search(r"WRANGLER_VERSION=[\"']?\d", shown), (
                f"{rel}: a fence assigns WRANGLER_VERSION a literal — it must read "
                "config/wrangler-version, or a bump drifts here"
            )
            if "wrangler@" not in shown:
                continue
            assert "config/wrangler-version" in shown, (
                f"{rel}: a fence shows a wrangler spec without reading "
                "config/wrangler-version — the version has one home"
            )


#: `cd` into the REPOSITORY ROOT — correct for reading (`cat
#: config/wrangler-version`), wrong for uploading, because wrangler takes
#: `functions/` from the cwd.
_ROOT_CD = re.compile(
    r"^cd\s+[\"']?\$\(\s*git\s+rev-parse\s+--show-toplevel\s*\)[\"']?\s*$"
)

#: An UPLOAD — the two wrangler subcommands that read `functions/` off the cwd.
_UPLOAD = re.compile(r"\bpages\s+(?:deploy|dev)\b")


def test_no_document_uploads_from_the_repository_root() -> None:
    """A fence that uploads must `cd` into the upload root first.

    `wrangler` resolves `functions/` against the process cwd — never against the
    directory it uploads — so a fence that reads the version from the repo root
    and then uploads from there ships a site with NO Functions: dead auth on a
    green deploy (#3620). Reading the version from the root is right; uploading
    from it is not.

    What earned this arm: the troubleshooting fence THIS BRANCH added in
    `dc46eb705` had exactly that shape (`cd "$(git rev-parse --show-toplevel)"`
    and the upload two lines later), and `20a717661` corrected it to serve
    `website/` from inside `website/`. `origin/main` never carried the fence at
    all — it had only the prose `npx wrangler pages deploy <dir> still works` —
    so the RED this arm demonstrates on that shape is measured on a MUTATED COPY
    of the corrected fence, not on a historical commit.

    Judged PER FENCE and in reading order, splitting on `&&`/`;` so
    `cd "$STAGE" && … pages deploy` counts as the `cd` it is. A comment naming
    the command does not count (`_cut_comment`, as elsewhere in this file), and
    `uploads_seen` keeps the arm from passing green having examined no upload at
    all.
    """

    uploads_seen = 0
    for rel in COMMAND_DOCS:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        offenders = []
        for block in _fenced_blocks(text):
            cwd_is_upload_root = False
            for lineno, line in block:
                for segment in re.split(r"&&|;", _cut_comment(line)):
                    segment = segment.strip()
                    if segment.startswith("cd "):
                        cwd_is_upload_root = not _ROOT_CD.match(segment)
                        continue
                    if not _UPLOAD.search(segment):
                        continue
                    uploads_seen += 1
                    if not cwd_is_upload_root:
                        offenders.append(
                            f"{rel}:{lineno}: uploads with the repository root as "
                            f"the cwd ({segment}) — `functions/` is resolved from "
                            "the cwd, so this ships a site with no Functions"
                        )
        assert not offenders, "\n".join(offenders)
    assert uploads_seen, (
        f"no wrangler upload found in any fence under {COMMAND_DOCS} — the arm would "
        "pass green having examined nothing, so a fence that changed shape (or a "
        "wrong `COMMAND_DOCS`) would read as compliance"
    )


# ------------------------------- 7. the browser install waits for apt's lock

#: A Playwright browser install run DIRECTLY in a step's `run:`, i.e. the shape
#: that races apt: `--with-deps` shells out to `apt-get install` for chromium's
#: system libraries, and apt's default is to FAIL the moment a co-tenant holds
#: `/var/lib/apt/lists/lock` (measured 2026-10-30, PR #10214 run 41022359663 job
#: 123952387502: the REQUIRED `legal-e2e` check reded on its FIRST step, so the
#: preview boot and the whole suite behind it never ran).
INLINE_PLAYWRIGHT_INSTALL = re.compile(r"\bpython -m playwright install\b")

#: The one place a browser install may live now: the composite action that
#: retries through a co-tenant's apt lock before installing. (It also writes a
#: `Dpkg::Lock::Timeout` apt.conf fragment, which covers the DPKG lock — NOT the
#: `/var/lib/apt/lists/lock` named above: apt's lists-lock path,
#: `pkgAcquire::GetLock` → `::GetLock(string, bool)`, takes no timeout. The retry
#: is the mitigation for the measured red. See #10337.)
PLAYWRIGHT_ACTION = "./.github/actions/playwright-install"

#: Its document, as `_workflow_paths()` labels it. Exempt from the INLINE arm
#: because `test_the_playwright_action_waits_then_retries_and_fails_hard` reads
#: that file in detail — the two arms would otherwise contradict each other.
PLAYWRIGHT_ACTION_FILE = PLAYWRIGHT_ACTION.removeprefix("./") + "/action.yml"


def _code(step: dict) -> str:
    """A step's `run:` with comment tails cut — prose must not satisfy or red an arm."""
    return "\n".join(_cut_comment(line) for line in str(step.get("run") or "").splitlines())


def _inline_playwright_installs(docs: list[tuple[str, dict]]) -> list[str]:
    """`label:job` for every step that installs a browser WITHOUT the action.

    `docs` is `[(label, document)]` so a self-test can hand it a synthetic
    workflow and PROVE the verdict reds on the shape the arm names, instead of
    asserting that it would.
    """
    offenders: list[str] = []
    for label, doc in docs:
        if label == PLAYWRIGHT_ACTION_FILE:
            continue
        for job_name, step in _document_steps(doc or {}):
            if INLINE_PLAYWRIGHT_INSTALL.search(_code(step)):
                offenders.append(f"{label}:{job_name}")
    return offenders


def test_every_browser_install_goes_through_the_lock_waiting_action() -> None:
    docs = [(p.relative_to(REPO_ROOT).as_posix(), _load(p)) for p in _workflow_paths()]
    sites = [
        f"{label}:{job_name}"
        for label, doc in docs
        for job_name, step in _document_steps(doc or {})
        if str(step.get("uses") or "").strip() == PLAYWRIGHT_ACTION
    ]
    # The population this arm is about must be complete: the six `--with-deps`
    # call sites #10214 converted (ci.yml x3, deploy-pages, prod-csp-monitor,
    # welcome-e2e-monitor). A seventh site added later is a site that races apt.
    assert len(sites) >= 6, (
        f"only {len(sites)} job(s) use {PLAYWRIGHT_ACTION}: {sites} — every job that "
        "installs a browser must go through it, or its install races a co-tenant's "
        "apt and reds this check for a reason that is not this branch's code"
    )
    offenders = _inline_playwright_installs(docs)
    assert not offenders, (
        "these steps install a Playwright browser directly, so apt FAILS instead of "
        f"WAITING when a co-tenant holds its lock (#10214): {offenders}"
    )


def test_the_apt_lock_arm_reds_on_the_shape_it_names() -> None:
    """Non-vacuity, on synthetic documents — the arm above must be able to fail."""
    inline = {
        "jobs": {
            "legal-e2e": {
                "steps": [{"run": "python -m playwright install --with-deps chromium"}]
            }
        }
    }
    assert _inline_playwright_installs([("synthetic.yml", inline)]) == [
        "synthetic.yml:legal-e2e"
    ]
    # Through the action: nothing for the arm to say.
    via_action = {"jobs": {"legal-e2e": {"steps": [{"uses": PLAYWRIGHT_ACTION}]}}}
    assert _inline_playwright_installs([("synthetic.yml", via_action)]) == []
    # A COMMENT that names the command is not an install (the action's own prose
    # and deploy-pages.yml's recipe both mention it).
    commented = {
        "jobs": {
            "j": {
                "steps": [
                    {
                        "run": "# playwright install --with-deps chromium → pytest\n"
                        "pip install -e '.[test]'"
                    }
                ]
            }
        }
    }
    assert _inline_playwright_installs([("synthetic.yml", commented)]) == []
    # The action file itself is exempt HERE because the arm below reads it in
    # full; without the exemption the two arms would contradict each other.
    assert (
        _inline_playwright_installs(
            [
                (
                    PLAYWRIGHT_ACTION_FILE,
                    {
                        "runs": {
                            "using": "composite",
                            "steps": [
                                {"run": "python -m playwright install --with-deps chromium"}
                            ],
                        }
                    },
                )
            ]
        )
        == []
    )


def _playwright_action_offenders(actions: dict[str, dict]) -> list[str]:
    """What is wrong with the `playwright-install` action, if anything.

    Takes `actions` (as `_composite_action_docs()` returns it) so a self-test can
    hand it a broken synthetic action and prove each arm reds.
    """
    key = PLAYWRIGHT_ACTION.removeprefix("./")
    doc = actions.get(key)
    if doc is None:
        return [f"no composite action at {PLAYWRIGHT_ACTION}"]
    steps = list((doc.get("runs") or {}).get("steps") or [])
    installing = [step for step in steps if INLINE_PLAYWRIGHT_INSTALL.search(_code(step))]
    if not installing:
        return [f"{key}: no step runs a Playwright browser install"]
    problems: list[str] = []
    for step in installing:
        run = _code(step)
        if "DPkg::Lock::Timeout" not in run:
            problems.append(
                f"{key}: the install does not make apt WAIT for its lock — apt's default "
                "is to fail immediately, which is the #10214 red"
            )
            continue
        if run.index("DPkg::Lock::Timeout") > run.index("python -m playwright install"):
            problems.append(
                f"{key}: the lock wait is written AFTER the install it must cover"
            )
        if not re.search(r"apt-config\s+dump", run):
            problems.append(
                f"{key}: the lock-wait write is never read back from apt's OWN configuration "
                "space — grepping the file this step just wrote can only fail if `tee` did "
                "(which `pipefail` already catches), so a fragment apt never loaded would "
                "read as compliance. `apt-config dump` is the read-back that can answer it"
            )
        elif run.index("apt-config dump") > run.index("python -m playwright install"):
            problems.append(
                f"{key}: the lock-wait read-back runs AFTER the install it must guard"
            )
        bodies = _retry_loop_bodies(run, "for attempt in 1 2 3;")
        if not any(INLINE_PLAYWRIGHT_INSTALL.search(body) for body in bodies):
            problems.append(
                f"{key}: the install is a single unprotected call — one contended lock "
                "still reds the job"
            )
        for body in bodies:
            if not re.search(r"sleep \$\(\(attempt \* \d+\)\)", body):
                problems.append(f"{key}: the retry carries no backoff")
        if not re.search(r"after 3 attempts", run):
            problems.append(
                f"{key}: the loop has no hard failure after the last attempt — falling "
                "through reports a green step for an install that never happened"
            )
        if "|| true" in run or "set +e" in run:
            problems.append(f"{key}: the install is allowed to fail")
    return problems


def _synthetic_action(run: str) -> dict[str, dict]:
    return {
        PLAYWRIGHT_ACTION.removeprefix("./"): {
            "runs": {"using": "composite", "steps": [{"name": "install", "run": run}]}
        }
    }


def test_the_playwright_action_waits_then_retries_and_fails_hard() -> None:
    problems = _playwright_action_offenders(_composite_action_docs())
    assert not problems, "\n".join(problems)


def test_the_playwright_action_arm_reds_on_a_no_op_lock_wait() -> None:
    """Each arm above is PROVED to fail on the shape it names (#10214)."""
    good = (
        "set -euo pipefail\n"
        'printf \'DPkg::Lock::Timeout "600";\\n\' | sudo tee /etc/apt/apt.conf.d/x >/dev/null\n'
        'apt_conf="$(apt-config dump)"\n'
        'grep -qi "DPkg::Lock::Timeout \"600\"" <<<"$apt_conf"\n'
        "for attempt in 1 2 3; do\n"
        '  if python -m playwright install --with-deps chromium; then exit 0; fi\n'
        "  sleep $((attempt * 20))\n"
        "done\n"
        "echo failed after 3 attempts\n"
        "exit 1\n"
    )
    assert _playwright_action_offenders(_synthetic_action(good)) == []

    # No lock wait at all — apt fails immediately and the red comes back.
    no_wait = good.replace("DPkg::Lock::Timeout", "someone_elses_key")
    assert any(
        "WAIT" in p
        for p in _playwright_action_offenders(_synthetic_action(no_wait))
    )
    # The wait written AFTER the install it must cover.
    after = (
        "python -m playwright install --with-deps chromium\n"
        'printf \'DPkg::Lock::Timeout "600";\\n\' | sudo tee /etc/apt/apt.conf.d/x\n'
        'apt_conf="$(apt-config dump)"\n'
        'grep -qi "DPkg::Lock::Timeout \"600\"" <<<"$apt_conf"\n'
        "echo failed after 3 attempts\n"
    )
    assert any("AFTER" in p for p in _playwright_action_offenders(_synthetic_action(after)))
    # Written but never read back from apt: a fragment apt never loaded is a no-op.
    unasserted = good.replace(
        'apt_conf="$(apt-config dump)"\n'
        'grep -qi "DPkg::Lock::Timeout \"600\"" <<<"$apt_conf"\n',
        "",
    )
    assert any(
        "read back" in p for p in _playwright_action_offenders(_synthetic_action(unasserted))
    )
    # ...and a read-back spelled against the FILE it just wrote is the same thing:
    # it cannot fail, so it certifies nothing about apt.
    self_grep = good.replace(
        'apt_conf="$(apt-config dump)"\n'
        'grep -qi "DPkg::Lock::Timeout \"600\"" <<<"$apt_conf"\n',
        'grep -q "DPkg::Lock::Timeout" /etc/apt/apt.conf.d/x\n',
    )
    assert any(
        "read back" in p for p in _playwright_action_offenders(_synthetic_action(self_grep))
    )
    # A single unprotected call: no retry at all.
    once = (
        'printf \'DPkg::Lock::Timeout "600";\\n\' | sudo tee /etc/apt/apt.conf.d/x\n'
        'apt_conf="$(apt-config dump)"\n'
        'grep -qi "DPkg::Lock::Timeout \"600\"" <<<"$apt_conf"\n'
        "python -m playwright install --with-deps chromium\n"
        "echo failed after 3 attempts\n"
    )
    assert any(
        "single unprotected" in p for p in _playwright_action_offenders(_synthetic_action(once))
    )
    # The loop falls through instead of failing the step.
    soft = good.replace("exit 1\n", "").replace("echo failed after 3 attempts", "")
    assert any(
        "hard failure" in p for p in _playwright_action_offenders(_synthetic_action(soft))
    )
    # A retry that cannot fail is not a gate.
    swallowed = good.replace(
        "if python -m playwright install --with-deps chromium; then exit 0; fi",
        "python -m playwright install --with-deps chromium || true",
    )
    assert any(
        "allowed to fail" in p for p in _playwright_action_offenders(_synthetic_action(swallowed))
    )
    # A missing action is a problem, not an empty offender list.
    assert _playwright_action_offenders({})


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _playwright_action_run() -> str:
    doc = _composite_action_docs()[PLAYWRIGHT_ACTION.removeprefix("./")]
    return str(doc["runs"]["steps"][0]["run"])


def _cypher_diff_psql_step_run() -> str:
    doc = _load(REPO_ROOT / ".github" / "workflows" / "cypher-diff.yml")
    steps = doc["jobs"]["differential"]["steps"]
    for step in steps:
        if "install postgresql-client" in str(step.get("name") or ""):
            return str(step["run"])
    raise AssertionError("cypher-diff.yml is missing the install postgresql-client step")


def test_playwright_action_skips_sudo_when_lock_timeout_prebaked_and_no_new_privs(
    tmp_path: Path,
) -> None:
    """Sandboxed (#15267) runners must not invoke sudo when config is pre-baked (#16452)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo_marker = tmp_path / "sudo-called"
    log_file = tmp_path / "calls.log"
    status_file = tmp_path / "proc-status"
    status_file.write_text("Name:\tbash\nNoNewPrivs:\t1\n", encoding="utf-8")

    _write_exec(
        bin_dir / "sudo",
        f"#!/usr/bin/env bash\necho called > {sudo_marker}\nexit 99\n",
    )
    _write_exec(
        bin_dir / "apt-config",
        '#!/usr/bin/env bash\nprintf \'DPkg::Lock::Timeout "600";\\n\'\n',
    )
    _write_exec(
        bin_dir / "ldd",
        "#!/usr/bin/env bash\necho '\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6'\n",
    )
    _write_exec(
        bin_dir / "python",
        f"""#!/usr/bin/env bash
if [ "$1" = "-m" ] && [ "$2" = "playwright" ]; then
  echo "pw:$*" >> {log_file}
  exit 0
fi
if [ "$1" = "-" ]; then
  cat >/dev/null
  echo "verify" >> {log_file}
  exit 0
fi
exit 2
""",
    )

    script = _playwright_action_run().replace("/proc/self/status", str(status_file))
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "BROWSER": "chromium",
        "LOCK_TIMEOUT": "600",
    }
    res = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert not sudo_marker.exists(), "sudo must not run when lock timeout is pre-baked"
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == ["pw:-m playwright install chromium", "verify"]


def test_playwright_action_fails_closed_on_missing_shared_libs_under_no_new_privs(
    tmp_path: Path,
) -> None:
    """The NoNewPrivs=1 path must fail loudly if ldd reports a missing library."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo_marker = tmp_path / "sudo-called"
    status_file = tmp_path / "proc-status"
    status_file.write_text("Name:\tbash\nNoNewPrivs:\t1\n", encoding="utf-8")

    # Stub playwright module so the action's real Python verification snippet executes.
    site_dir = tmp_path / "site"
    pw_dir = site_dir / "playwright"
    pw_dir.mkdir(parents=True)
    (pw_dir / "__init__.py").write_text("", encoding="utf-8")
    (pw_dir / "sync_api.py").write_text(
        """
class _Launcher:
    executable_path = "/fake/chrome"
    def launch(self):
        raise AssertionError("launch must not run when ldd finds missing libs")

class _P:
    chromium = _Launcher()

class sync_playwright:
    def __enter__(self):
        return _P()
    def __exit__(self, *_a):
        return False
""",
        encoding="utf-8",
    )
    _write_exec(
        bin_dir / "sudo",
        f"#!/usr/bin/env bash\necho called > {sudo_marker}\nexit 99\n",
    )
    _write_exec(
        bin_dir / "apt-config",
        '#!/usr/bin/env bash\nprintf \'DPkg::Lock::Timeout "600";\\n\'\n',
    )
    _write_exec(
        bin_dir / "ldd",
        "#!/usr/bin/env bash\necho '\tlibnss3.so => not found'\n",
    )
    _write_exec(
        bin_dir / "python",
        """#!/usr/bin/env bash
if [ "$1" = "-m" ] && [ "$2" = "playwright" ]; then
  exit 0
fi
exec python3 "$@"
""",
    )

    script = _playwright_action_run().replace("/proc/self/status", str(status_file))
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "PYTHONPATH": str(site_dir),
        "BROWSER": "chromium",
        "LOCK_TIMEOUT": "600",
    }
    res = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    assert res.returncode == 1, res.stdout + res.stderr
    assert not sudo_marker.exists()
    assert "libnss3.so => not found" in (res.stdout + res.stderr)


def test_cypher_diff_psql_step_skips_sudo_when_usable_and_fails_cleanly_under_nnp(
    tmp_path: Path,
) -> None:
    """cypher-diff skips sudo apt-get if psql works, and fails clearly under NoNewPrivs=1."""
    step_script = _cypher_diff_psql_step_run()

    # Case 1: usable psql on PATH -> sudo is never called.
    bin_ok = tmp_path / "bin_ok"
    bin_ok.mkdir()
    sudo_ok = tmp_path / "sudo_ok"
    gh_path_ok = tmp_path / "gh_path_ok"
    gh_path_ok.write_text("", encoding="utf-8")
    status_nnp = tmp_path / "status_nnp"
    status_nnp.write_text("NoNewPrivs:\t1\n", encoding="utf-8")
    _write_exec(
        bin_ok / "sudo",
        f"#!/usr/bin/env bash\necho called > {sudo_ok}\nexit 99\n",
    )
    _write_exec(
        bin_ok / "psql",
        "#!/usr/bin/env bash\necho 'psql (PostgreSQL) 16.15'\n",
    )
    res_ok = subprocess.run(
        ["bash", "-c", step_script.replace("/proc/self/status", str(status_nnp))],
        env={"PATH": f"{bin_ok}:/usr/bin:/bin", "GITHUB_PATH": str(gh_path_ok)},
        capture_output=True,
        text=True,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert not sudo_ok.exists(), "sudo apt-get must not run when psql already works"
    assert str(bin_ok) in gh_path_ok.read_text(encoding="utf-8")

    # Case 2: broken psql + NoNewPrivs=1 -> fails cleanly without calling sudo.
    bin_bad = tmp_path / "bin_bad"
    bin_bad.mkdir()
    sudo_bad = tmp_path / "sudo_bad"
    gh_path_bad = tmp_path / "gh_path_bad"
    gh_path_bad.write_text("", encoding="utf-8")
    _write_exec(
        bin_bad / "sudo",
        f"#!/usr/bin/env bash\necho called > {sudo_bad}\nexit 99\n",
    )
    _write_exec(
        bin_bad / "psql",
        "#!/usr/bin/env bash\necho 'You must install a client' >&2\nexit 1\n",
    )
    # Hide any host /usr/lib/postgresql/*/bin so the test is hermetic.
    hermetic_script = (
        step_script.replace("/proc/self/status", str(status_nnp)).replace(
            "/usr/lib/postgresql", str(tmp_path / "no-pg-dir")
        )
    )
    res_nnp = subprocess.run(
        ["bash", "-c", hermetic_script],
        env={"PATH": f"{bin_bad}:/usr/bin:/bin", "GITHUB_PATH": str(gh_path_bad)},
        capture_output=True,
        text=True,
    )
    assert res_nnp.returncode == 1, res_nnp.stdout + res_nnp.stderr
    assert not sudo_bad.exists(), "sudo must not run under NoNewPrivs=1"
    assert "NoNewPrivs=1" in (res_nnp.stdout + res_nnp.stderr)

    # Case 3: broken psql + NoNewPrivs=0 -> falls back to sudo apt-get.
    status_open = tmp_path / "status_open"
    status_open.write_text("NoNewPrivs:\t0\n", encoding="utf-8")
    apt_log = tmp_path / "apt.log"
    bin_fb = tmp_path / "bin_fb"
    bin_fb.mkdir()
    gh_path_fb = tmp_path / "gh_path_fb"
    gh_path_fb.write_text("", encoding="utf-8")
    _write_exec(
        bin_fb / "psql",
        "#!/usr/bin/env bash\necho 'broken wrapper' >&2\nexit 1\n",
    )
    _write_exec(
        bin_fb / "sudo",
        f"""#!/usr/bin/env bash
echo "$*" >> {apt_log}
case "$*" in
  *" install "*)
    cat > {bin_fb}/psql <<'EOF'
#!/usr/bin/env bash
echo 'psql (PostgreSQL) 16.15'
EOF
    chmod +x {bin_fb}/psql
    ;;
esac
exit 0
""",
    )
    fb_script = (
        step_script.replace("/proc/self/status", str(status_open)).replace(
            "/usr/lib/postgresql", str(tmp_path / "no-pg-dir")
        )
    )
    res_fb = subprocess.run(
        ["bash", "-c", fb_script],
        env={"PATH": f"{bin_fb}:/usr/bin:/bin", "GITHUB_PATH": str(gh_path_fb)},
        capture_output=True,
        text=True,
    )
    assert res_fb.returncode == 0, res_fb.stdout + res_fb.stderr
    logged = apt_log.read_text(encoding="utf-8")
    assert "apt-get -o DPkg::Lock::Timeout=120 update -qq" in logged
    assert "apt-get -o DPkg::Lock::Timeout=120 install -y -qq postgresql-client postgresql-client-common" in logged


# ─────────────────────────────────────────────────────────────────────────────
# The pip wedge (#14407) — the SAME defect class as the npm one above, on the
# Python side of the same pool runner.
#
# `pip install -e .` REPLACES the installed distribution, so it uninstalls the old
# one first, and it does that by MOVING files aside inside the prefix. A job
# cancelled between the move-aside and the clean-up leaves pip's `~`-prefixed
# stash directory AND a `dist-info` that lost its `RECORD`. Every later install in
# that prefix then dies, and it is not a flake — pip re-reads the same RECORD-less
# metadata and recomputes the same refusal:
#
#   WARNING: Ignoring invalid distribution ~ortoise-graph (…/site-packages)
#   Found existing installation: tortoise-graph None
#   error: uninstall-no-record-file
#   × Cannot uninstall tortoise-graph None
#   ╰─> The package's contents are unknown: no RECORD file was found for tortoise-graph.
#
# MEASURED 2026-11-24T04:09:32Z — the REQUIRED `legal-e2e` job, step
# `Run pip install -e '.[test]'`, on the pool runner `pi-runner-vm-2`
# (run 45323932558, job 138208901025), exit 1. The residue lives in the shared
# `setup-python` tool cache, so it is inherited by every job the scheduler puts on
# that runner: the red belongs to a state the job did not create, and no retry can
# clear it.
# ─────────────────────────────────────────────────────────────────────────────

PIP_WEDGE_SCRIPT = REPO_ROOT / ".github" / "scripts" / "pip-wedge.sh"

#: The purelib the failing job resolved, and the stash directory pip printed —
#: both quoted from the build that redded, so the fixture below is the measured
#: shape rather than an imagined one. The bare `~` is the same residue after a
#: partial move: pip prints `Ignoring invalid distribution ~` for it.
MEASURED_PIP_PURELIB = (
    "/home/danielospina/actions-runner-2/_work/_tool/Python/3.12.14/arm64"
    "/lib/python3.12/site-packages"
)
MEASURED_PIP_RESIDUE = f"{MEASURED_PIP_PURELIB}/~ortoise-graph"

#: The two workflows whose red BLOCKS a merge — the required contexts. Every job
#: in them that installs the repo package heals the prefix first; the other
#: workflows (manual/perf/blog/timing/prod) are not on the required surface and
#: are out of this sweep's scope, stated rather than silently skipped.
PIP_HEAL_WORKFLOWS = ("ci.yml", "python-ci.yml")


def _run_pip_wedge(*args: str) -> subprocess.CompletedProcess:
    assert PIP_WEDGE_SCRIPT.is_file(), (
        f"the healer the install steps call is missing: {PIP_WEDGE_SCRIPT}"
    )
    return subprocess.run(
        ["bash", str(PIP_WEDGE_SCRIPT), *args], capture_output=True, text=True, timeout=120
    )


def _pip_wedged_prefix(tmp_path: Path, *, record: bool = False) -> Path:
    """A prefix in the state the failing job found.

    Three entries, and each one is a half of the measured residue:
      * `~ortoise-graph/` — pip's stash, printed as an "invalid distribution";
      * `~`               — the same stash after a partial move;
      * `tortoise_graph-0.2.1.dist-info/` — the distribution, WITHOUT a `RECORD`
        unless `record=True` (that flag is what separates "pip refuses this" from
        "pip can uninstall this itself").
    """
    prefix = tmp_path / "site-packages"
    (prefix / "~ortoise-graph" / "lib").mkdir(parents=True)
    (prefix / "~ortoise-graph" / "lib" / "stale.py").write_text("# residue\n", encoding="utf-8")
    (prefix / "~" / "lib").mkdir(parents=True)
    dist_info = prefix / "tortoise_graph-0.2.1.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: tortoise-graph\nVersion: 0.2.1\n", encoding="utf-8"
    )
    if record:
        (dist_info / "RECORD").write_text("", encoding="utf-8")
    return prefix


def test_the_measured_residue_is_the_name_the_healer_globs_for(tmp_path: Path) -> None:
    """The healer's glob is built on pip's OWN stash naming, and that naming is the
    MEASUREMENT: the build that redded printed `~ortoise-graph` and a bare `~`, both of
    which begin with the tilde pip prepends when it moves a distribution aside. A fixture
    named after anything else would grade the healer against a residue pip never makes.
    """
    measured = Path(MEASURED_PIP_RESIDUE)
    assert measured.parent == Path(MEASURED_PIP_PURELIB)
    assert measured.name.startswith("~"), measured.name
    prefix = _pip_wedged_prefix(tmp_path)
    assert (prefix / measured.name).is_dir(), (
        f"the fixture does not carry the measured residue name ({measured.name})"
    )


def test_the_pip_healer_clears_the_state_that_blocks_the_next_install(tmp_path: Path) -> None:
    """Before the heal the prefix carries the residue; after it, it does not."""
    prefix = _pip_wedged_prefix(tmp_path)
    blocked = prefix / "tortoise_graph-0.2.1.dist-info"
    assert blocked.is_dir() and not (blocked / "RECORD").exists(), (
        "the fixture is not the measured state: a dist-info with a RECORD is one pip "
        "can uninstall itself"
    )

    healed = _run_pip_wedge("clear", "--at", str(prefix), "tortoise-graph")
    assert healed.returncode == 0, healed.stdout + healed.stderr
    assert f"CLEARED {prefix / '~ortoise-graph'}" in healed.stdout, healed.stdout
    assert f"CLEARED {prefix / '~'}" in healed.stdout, healed.stdout
    assert f"CLEARED {blocked} (no RECORD)" in healed.stdout, healed.stdout
    assert not (prefix / "~ortoise-graph").exists()
    assert not (prefix / "~").exists()
    assert not blocked.exists()


def test_the_pip_healer_leaves_a_distribution_pip_can_uninstall(tmp_path: Path) -> None:
    """A `dist-info` WITH a `RECORD` is not residue — deleting it would be wider
    than the wedge requires, and it is the only difference between the two arms."""
    prefix = _pip_wedged_prefix(tmp_path, record=True)
    healed = _run_pip_wedge("clear", "--at", str(prefix), "tortoise-graph")
    assert healed.returncode == 0, healed.stdout + healed.stderr
    assert (prefix / "tortoise_graph-0.2.1.dist-info" / "RECORD").is_file()
    # The stash half is still healed: it is residue whatever the dist-info holds.
    assert not (prefix / "~ortoise-graph").exists()


def test_the_pip_healer_reports_a_clean_prefix_and_touches_nothing(tmp_path: Path) -> None:
    """No residue is not a failure, and a healthy install is never removed."""
    prefix = _pip_wedged_prefix(tmp_path, record=True)
    shutil.rmtree(prefix / "~ortoise-graph")
    shutil.rmtree(prefix / "~")
    healed = _run_pip_wedge("clear", "--at", str(prefix), "tortoise-graph")
    assert healed.returncode == 0, healed.stdout + healed.stderr
    assert "NO-STALE-STATE" in healed.stdout, healed.stdout
    assert (prefix / "tortoise_graph-0.2.1.dist-info" / "RECORD").is_file()


def test_the_pip_healer_refuses_a_relative_prefix() -> None:
    """The prefix is the interpreter's OWN purelib; a relative argument would heal
    whatever directory the cwd happens to sit in."""
    out = _run_pip_wedge("clear", "--at", "site-packages", "tortoise-graph")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "absolute path" in out.stderr, out.stderr


def test_the_pip_healer_refuses_an_import_name() -> None:
    """`tortoise` is the IMPORT name; the dist-info directory is named after the
    DISTRIBUTION (`tortoise_graph`). Healing the wrong name would report a clean
    prefix and leave the wedge in place — a false pass."""
    out = _run_pip_wedge("clear", "--at", "/tmp", "tortoise/graph")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "not a distribution name" in out.stderr, out.stderr


def test_the_pip_healer_does_not_read_on_when_a_residue_survives(tmp_path: Path) -> None:
    """A residue it cannot remove is a red with a NAMED cause, never a quiet pass:
    the next `pip install -e` would fail `uninstall-no-record-file` and blame pip."""
    if os.geteuid() == 0:
        pytest.skip("root ignores the directory mode this arm needs to make rm fail")
    prefix = _pip_wedged_prefix(tmp_path)
    prefix.chmod(0o500)  # a directory entry cannot be unlinked from a readonly parent
    try:
        out = _run_pip_wedge("clear", "--at", str(prefix), "tortoise-graph")
    finally:
        prefix.chmod(0o700)
    assert out.returncode == 2, out.stdout + out.stderr
    assert "could not remove" in out.stderr and str(prefix) in out.stderr, out.stderr
    assert "uninstall-no-record-file" in out.stderr, out.stderr
    # Neither residue went anywhere: the arm proves a fail-CLOSED report, so nothing
    # may be half-removed while the exit code still says the prefix is wedged.
    assert (prefix / "~ortoise-graph").is_dir(), "the fixture did not survive the removal"
    assert (prefix / "~").is_dir(), "the fixture did not survive the removal"


def _executed_heal_and_install(run: str) -> tuple[int | None, int | None]:
    """Line numbers of the EXECUTED heal and install commands inside one `run:`.

    Comment lines are skipped on purpose: a step whose own commentary mentions
    `pip install -e` before the heal would otherwise read as an install that ran
    first, and the arm would red on the prose it is asking for.
    """
    heal = install = None
    for index, line in enumerate(run.splitlines()):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if heal is None and "pip-wedge.sh" in stripped:
            heal = index
        if install is None and "pip install -e" in stripped:
            install = index
    return heal, install


def test_every_repo_package_install_step_heals_the_pip_prefix_first() -> None:
    """The heal must come BEFORE the install, in every job of the required surface.

    An install that runs first has already failed by the time the heal could run,
    so the order is the whole property — the same arm the npm healer carries.
    """
    healed = 0
    for name in PIP_HEAL_WORKFLOWS:
        path = WORKFLOWS / name
        assert path.is_file(), f"{path} is missing — the sweep is aimed at the wrong tree"
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_name, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            steps = [s for s in (job.get("steps") or []) if isinstance(s, dict)]
            for index, step in enumerate(steps):
                run = _run(step)
                if "pip install -e" not in run:
                    continue
                heal_line, install_line = _executed_heal_and_install(run)
                inline = heal_line is not None and (
                    install_line is None or heal_line < install_line
                )
                previous = _run(steps[index - 1]) if index else ""
                assert inline or "pip-wedge.sh" in previous, (
                    f"{name}:{job_name}: the step installing the package does not heal the "
                    "runner's pip prefix first — a `~` stash plus a RECORD-less dist-info "
                    "left by ONE cancelled job makes every later `pip install -e` in that "
                    "prefix fail `uninstall-no-record-file` (measured 2026-11-24T04:09:32Z, "
                    "legal-e2e on pi-runner-vm-2)"
                )
                healed += 1
    assert healed, f"no `pip install -e` step in any of {PIP_HEAL_WORKFLOWS} — the sweep is wrong"


# ─────────────────────────────────────────────────────────────────────────────
# The `pricing-artifact` install step: a REQUIRED check must not blame the runner
# for an egress failure, and a shell `echo` must never EXECUTE its own message
# (#15106).
#
# MEASURED 2026-12-03, job 144557765597 — the required `pricing-artifact` context
# at PR #15106's head. pip's index read for `/simple/falkordblite/` timed out five
# times at pip's 15 s default; the step took the `--ignore-installed` FALLBACK, and
# its own log shows what that fallback does:
#
#   WARNING: Retrying … ReadTimeoutError("…read timeout=15") … /simple/falkordblite/
#   ERROR: Could not find a version that satisfies the requirement falkordblite>=0.10
#   …/ca9b6e8d….sh: line 2: --ignore-installed: command not found
#   ##[warning]pip could not uninstall the pre-existing tortoise-graph … its recovery hint is
#   …the same five timeouts again…  ->  Process completed with exit code 1.
#
# Two defects on one line. The backticks around the recovery hint are bash COMMAND
# SUBSTITUTION, so bash ran `--ignore-installed` as a program and the warning
# printed the hint as an empty hole — agent-infra#672's class, in a workflow. And
# the fallback fired on a NETWORK failure, so the diagnostic blamed a runner
# corrupt-distribution that the `pip-wedge` heal in the step above had just
# reported clean (`NO-STALE-STATE`), while re-running the same doomed install took
# another 99.6 s against the same dead index (job 144557765597: 20:10:09.28 -> 20:11:48.87).
#
# These arms EXECUTE the step's own shell against a stub `pip`, so they grade the
# behaviour rather than the prose: the same script is run three ways, once per
# failure class, and each way has one demanded outcome.
# ─────────────────────────────────────────────────────────────────────────────

PRICING_ARTIFACT_JOB = "pricing-artifact"
PRICING_ARTIFACT_INSTALL_STEP = "Install package (parity check imports tortoise.pricing)"

#: pip's own words for the two classes the step separates. Quoted from the log the
#: failing job printed, so the fixtures are the measured shape.
MEASURED_PIP_TIMEOUT = (
    "WARNING: Retrying (Retry(total=4)) after connection broken by "
    "'ReadTimeoutError(\"HTTPSConnectionPool(host='pypi.org', port=443): Read timed out. "
    "(read timeout=15)\")': /simple/falkordblite/"
)
# ⛔ THE LINES AND THEIR ORDER ARE THE JOB'S, not a paraphrase (#15106 review round 10,
# P2). Job 138208901025 (`legal-e2e`, 2026-11-24T04:09:32Z) prints `error:
# uninstall-no-record-file` FIRST and then the pip-vs-pip `× Cannot uninstall …` line; it
# does not print an `ERROR: Cannot uninstall` line at all (measured `grep -c` -> 0 in both
# cited jobs). The step greps only `uninstall-no-record-file`, so this is provenance
# rather than behaviour — which is exactly why it must not claim to be quoted.
MEASURED_PIP_WEDGED = (
    "Found existing installation: tortoise-graph None\n"
    "error: uninstall-no-record-file\n"
    "\n"
    "  × Cannot uninstall tortoise-graph None\n"
    "  ╰─> The package's contents are unknown: no RECORD file was found for tortoise-graph."
)


def _pricing_artifact_install_run() -> str:
    doc = _load(WORKFLOWS / "ci.yml")
    job = (doc.get("jobs") or {}).get(PRICING_ARTIFACT_JOB)
    assert job, f"ci.yml has no `{PRICING_ARTIFACT_JOB}` job — this arm is aimed at the wrong tree"
    for step in job.get("steps") or []:
        if (step or {}).get("name") == PRICING_ARTIFACT_INSTALL_STEP:
            return _run(step)
    raise AssertionError(
        f"the `{PRICING_ARTIFACT_JOB}` job has no `{PRICING_ARTIFACT_INSTALL_STEP}` step — "
        "the parity check imports tortoise.pricing, so it needs the package installed and "
        "this arm has nothing to execute"
    )


def _execute_install_step(
    tmp_path: Path, pip_outcomes: list[str], body: str | None = None
) -> tuple[subprocess.CompletedProcess, list[str], str]:
    """Run the step's OWN `run:` body with a stub `pip` and a no-op `sleep`.

    `pip_outcomes[i]` is what the i-th `pip` invocation prints and fails with; the
    empty string means "succeed". Returns the process, every argv the stub
    received, and the script's combined output.
    """
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    outcomes = tmp_path / "outcomes"
    # One FILE per invocation: a stub message can be multi-line (pip's wedged failure
    # is three lines), so a line-per-record file would silently truncate it.
    outcomes.mkdir()
    for index, message in enumerate(pip_outcomes, start=1):
        (outcomes / str(index)).write_text(message, encoding="utf-8")
    calls = tmp_path / "calls"
    argv_log = tmp_path / "argv"
    script = tmp_path / "step.sh"
    script.write_text(body if body is not None else _pricing_artifact_install_run(), encoding="utf-8")

    pip_stub = bin_dir / "pip"
    pip_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'calls="{calls}"\n'
        f'printf "%s :: %s\\n" "$*" >> "{argv_log}"\n'
        'n=$(( $(cat "$calls" 2>/dev/null || echo 0) + 1 ))\n'
        'printf "%s" "$n" > "$calls"\n'
        f'[ -s "{outcomes}/$n" ] || exit 0\n'
        f'code="$(cat "{outcomes}/$n")"\n'
        # A synthetic SIGKILL: 128+9, with no output — the shape `--kill-after` produces
        # and the shape an OOM kill / runner shutdown ALSO produces (#15106 round 8).
        '[ "$code" = EXIT137 ] && exit 137\n'
        f'cat "{outcomes}/$n" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    pip_stub.chmod(0o755)
    # A no-op `sleep`: the retry arm must not cost the suite the real backoff.
    (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (bin_dir / "sleep").chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        ["bash", "-e", str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    argv = argv_log.read_text(encoding="utf-8").splitlines() if argv_log.exists() else []
    return proc, argv, proc.stdout + proc.stderr


def test_a_transient_index_failure_is_retried_and_never_called_a_corrupt_distribution(
    tmp_path: Path,
) -> None:
    """The measured 2026-12-03 red: egress, not a runner defect, and not the fallback.

    All three attempts time out, so the step must fail CLOSED — but with pip's own
    words and a transient diagnosis, having NEVER run `--ignore-installed` (which
    repairs a RECORD-less distribution and cannot repair a dead index).
    """
    proc, argv, output = _execute_install_step(
        tmp_path, [MEASURED_PIP_TIMEOUT, MEASURED_PIP_TIMEOUT, MEASURED_PIP_TIMEOUT]
    )
    assert proc.returncode != 0, f"a step that never installed cannot exit 0\n{output}"
    assert not any("--ignore-installed" in call for call in argv), (
        "the fallback ran on a NETWORK failure — `--ignore-installed` repairs a "
        f"RECORD-less distribution, not an unreachable index; calls: {argv}"
    )
    # The fallback's CLAIM, not the word: the transient warning itself says
    # "not a corrupt distribution", and that sentence is the one we want.
    assert "carries a corrupt distribution" not in output, (
        f"a transient index failure was reported as a runner corrupt-distribution\n{output}"
    )
    assert "transient pip index/network failure" in output, output
    assert "ReadTimeoutError" in output, f"pip's own words were swallowed\n{output}"
    assert len(argv) == 3, f"expected the bounded 3 attempts, got {len(argv)}: {argv}"
    # ⛔ `--timeout 60` is the headline of defect (a) and was graded by NOTHING:
    # measured, deleting it left all 47 tests green (#15106 review round 5, P2).
    assert all("--timeout 60" in call for call in argv), (
        "the raised index timeout is not on every install — 15 s is what timed out on "
        f"the measured run, so reverting it silently restores the defect; calls: {argv}"
    )


def test_the_retry_budget_fits_inside_the_job_cap() -> None:
    """The retry loop must leave room to fail CLOSED inside `timeout-minutes`.

    ⛔ P1 (#15106 review round 6): `--timeout` is pip's SOCKET timeout — connect AND
    read (`pip install --help`: "Set the socket timeout (default 15 seconds)") — NOT a
    wall clock — a transfer that is slow but never silent
    is bounded by nothing — so no `--timeout`/`--retries` pair is a bound on the step,
    and the job cap could still fire before `cat "$log"`, concluding the job `cancelled`
    (non-red) with no diagnostic. The attempt is therefore bounded by coreutils
    `timeout`, and THIS arm derives the arithmetic from that deadline.

    ⛔ And the fallback is an install too (#15106 review round 6, P2): the
    `uninstall-no-record-file` arm runs `pip_install --ignore-installed`, so the model
    counts `attempts + fallbacks` installs. Without that term a plausible `--retries 3`
    edit overflowed the cap while all 48 tests stayed green.

    ⛔ WHAT THIS PIN DOES NOT COVER, stated with its direction (#15106 review round 9,
    P2): the 900 s job cap is SHARED with checkout, setup-python, the `pip-wedge` heal,
    `pricing.json present` and the parity step, and this model charges only the install
    step. `740 + 192` (this repo's recorded worst checkout) `= 932 > 900`, so the
    fail-closed path holds only while those other steps stay under ~2 min 40 s (160 s) — against
    a measured whole-job max of 44 s. Over-reporting the budget would be the wrong fix
    (it would false-red a healthy step); the honest fix is a pinned allowance constant,
    which is a decision, so it is declared instead.
    """
    run = _pricing_artifact_install_run()
    # ⛔ A CONTINUATION REWRAP IS SHELL-IDENTICAL, and the structural matchers below must
    # not red on it while claiming the construct is ABSENT (#15106 review round 10, P2).
    # The arithmetic matchers keep using `run`, because they are line-anchored by design.
    norm = re.sub(r"[ \t]*\\\r?\n[ \t]*", " ", run)
    job = (_load(WORKFLOWS / "ci.yml").get("jobs") or {})[PRICING_ARTIFACT_JOB]
    cap_minutes = job["timeout-minutes"]
    budgets = [int(b) for b in re.findall(r"attempt_budget=(\d+)", run)]
    assert len(budgets) == 1, (
        "exactly one `attempt_budget=<n>` may appear — `pip_install` reads the variable at CALL "
        f"time, so a second assignment rewrites the real deadline while the model keeps the first: {budgets}"
    )
    # ⛔ ANCHORED ON THE GUARD ITSELF (#15106 review round 7, P2). This used to take the
    # FIRST `-lt <n>` anywhere in the step body, so an unrelated earlier comparison
    # re-anchored the whole model: measured, `-lt 6` alone REDs, but the same `-lt 6`
    # beside `[ "$rc" -lt 1 ]` parsed as `[1, 6]`, modelled `attempts = 1`, and returned
    # GREEN over a 7 x 150 + 50 = 1100 s budget against a 900 s cap — a false PASS in the
    # one pin that exists to reject an over-budget loop.
    # `[ "$attempt" -le 2 ]` is `-lt 3`; both spell the same loop.
    attempt_bounds = [
        int(t) for t in re.findall(r'"\$attempt"\s+-lt\s+(\d+)', run)
    ] + [int(t) + 1 for t in re.findall(r'"\$attempt"\s+-le\s+(\d+)', run)]
    backoffs = [int(s) for s in re.findall(r"^\s*sleep\s+(\d+)", run, re.M)]
    retries = [int(t) for t in re.findall(r"--retries[=\s]+(\d+)", run)]
    timeouts = [int(t) for t in re.findall(r"--timeout[=\s]+(\d+)", run)]
    # The KILL grace is part of every install's worst case, not decoration (#15106 review
    # round 7): `timeout` sends the signal at the deadline and only KILLS at deadline + N.
    # ⛔ EVERY EQUIVALENT SPELLING (#15106 review round 8, P2): the grace is either an
    # assignment or inline on the `timeout` call, and `--kill-after=$v` / a literal are both
    # the same shell. Parsing only `kill_after=<digits>` made a shell-identical rewrite RED
    # with a message claiming the flag was ABSENT.
    # The set is DISTINCT values, so "exactly one" means one VALUE rather than one textual
    # occurrence: an inline literal (`--kill-after=30`) adds a second match for the same
    # number and must not red, while a real disagreement (assignment `30`, inline `45`) must:
    # measured -> `the --kill-after grace is declared inconsistently … [30, 45]`.
    kill_afters = sorted(
        {
            int(a or b)
            for a, b in re.findall(r"(?m)^\s*kill_after=(\d+)|--kill-after=(\d+)\b", run)
        }
    )
    # The `uninstall-no-record-file` arm is a further install with the same budget.
    fallbacks = len(re.findall(r"^\s*pip_install --ignore-installed", run, re.M))

    assert budgets, (
        "no wall-clock `attempt_budget`: `--timeout` is pip's SOCKET timeout — connect AND "
        "read (`pip install --help`: \"Set the socket timeout (default 15 seconds)\") — not a "
        "wall clock, so a slow-but-never-silent transfer bounds nothing and the job cap can fire "
        "before `cat \"$log\"` — the fail-closed path becomes unreachable"
    )
    deadline = re.search(
        r'timeout\s+--signal=TERM\s+--kill-after=(?:"\$\{?kill_after\}?"|\$\{?kill_after\}?|\d+)\s+'
        r'(?:"\$\{?attempt_budget\}?"|\d+)\s+pip\s+install',
        norm,
    )
    # ⛔ THE CLOCK MUST BE PER-ATTEMPT (#15106 review round 9, P3): both SIGKILL arms
    # exercise attempt 1 only, and BOTH stay GREEN if `started=$SECONDS` is hoisted out
    # of the loop — after which attempt 2/3's `elapsed` includes the earlier attempts and
    # a foreign SIGKILL is re-classified as egress, re-opening the round-8 defect for
    # attempts 2-3 with no red. A behavioural row cannot see it (the stub's attempts are
    # instantaneous), so the SHAPE is asserted.
    starts = [m.start() for m in re.finditer(r"^\s*started=\$\{?SECONDS\}?\s*$", norm, re.M)]
    assert len(starts) == 1, (
        f"`started=$SECONDS` must appear exactly once (it is the per-attempt clock): {run[:400]}"
    )
    loop_body = re.search(r"while :; do\n(.*?)\ndone", norm, re.S)
    assert loop_body, f"the retry loop is not a `while :; do ... done`: {run[:400]}"
    assert loop_body.start(1) <= starts[0] < loop_body.end(1), (
        "`started=$SECONDS` must be INSIDE the retry loop body — hoisted out, `elapsed` spans the "
        f"earlier attempts and a foreign SIGKILL is re-classified as egress: {run[:400]}"
    )
    assert deadline, (
        "the install is not wrapped in a bounded `timeout --signal=… --kill-after=N` around `$attempt_budget`: "
        "Without `--kill-after` the deadline only SENDS the signal and then WAITS, so a child that "
        "ignores TERM outlives its budget indefinitely (measured, coreutils 9.4: a `trap '' TERM` "
        "child ran 30 s on a 2 s budget and returned 124 only when it chose to). Without the wrapper "
        "at all, pip's flags bound READS, not the attempt, and a slow-but-never-silent transfer is "
        f"bounded by nothing: {run[:400]}"
    )
    assert re.search(r"started=\$\{?SECONDS\}?", norm) and re.search(
        r"elapsed=\$\(\(\s*SECONDS\s*-\s*started\s*\)\)", norm
    ), (
        "the elapsed stamp is gone, so `137` cannot be told apart from a foreign SIGKILL: "
        "unset `started` makes `elapsed` the whole shell's uptime, which reads a peer's KILL on "
        f"a later attempt as the deadline: {run[:400]}"
    )
    assert len(timeouts) == 1, (
        f"exactly one `--timeout` may appear on the install — a second can shadow it: {timeouts}"
    )
    assert len(retries) == 1, (
        f"pip's `--retries` must stay pinned explicitly so the READ budget is deliberate: {retries}"
    )
    assert len(attempt_bounds) == 1, (
        "the retry loop's attempt bound must be EXACTLY ONE `\"$attempt\" -lt <n>`; with a "
        "second (or a re-anchored) comparison the arithmetic grades the wrong number and an "
        f"over-budget loop can pass GREEN: {attempt_bounds}"
    )
    assert kill_afters, (
        f"the install's `--kill-after=<n>` grace is gone, so the deadline only SENDS a signal: {run[:400]}"
    )
    assert kill_afters[0] >= 1, (
        f"`kill_after=0` DISABLES the escalation instead of bounding it — that IS \"without "
        "it\", the round-7 defect: `timeout` then only SENDS TERM at the deadline and WAITS, so "
        "a child that ignores the signal outlives its budget. Measured (coreutils 9.4, 2 s "
        "budget): kill_after=0 -> rc=124 after 25 s; kill_after=1 -> rc=137 after 3 s. The "
        f"arithmetic is a CEILING check and cannot see this: {kill_afters}"
    )
    assert len(kill_afters) == 1, (
        f"the `--kill-after` grace is declared inconsistently — one number, or the arithmetic below "
        f"cannot be trusted: {kill_afters}"
    )
    assert fallbacks, (
        "the `--ignore-installed` fallback install is gone — if it was removed deliberately, drop "
        "the term from this arithmetic too, do not leave the model claiming a path that cannot run"
    )
    attempts = attempt_bounds[0]
    installs = attempts + fallbacks
    # Worst case per install is deadline + KILL grace: `timeout` returns only after the
    # child dies, and it may need the KILL — so one attempt can spend the budget AND the
    # escalation window, and both terms belong in the model.
    worst = installs * (budgets[0] + kill_afters[0]) + sum(backoffs) * (attempts - 1)
    assert worst < cap_minutes * 60, (
        f"the retry budget ({worst}s = {installs} installs ({attempts} attempts + {fallbacks} "
        f"fallback) x ({budgets[0]}s deadline + {kill_afters[0]}s KILL grace) + backoff) does not "
        f"fit inside the {cap_minutes}-minute "
        "job cap, so the cap fires FIRST and the step ends `cancelled` — non-red, no "
        "`cat \"$log\"`, no diagnostic — instead of failing CLOSED with pip's own words"
    )


def test_a_foreign_sigkill_is_not_called_egress_and_is_not_retried(tmp_path: Path) -> None:
    """137 BEFORE the deadline is somebody else's SIGKILL — an OOM kill or a runner shutdown.

    ⛔ (#15106 review round 8, P2) 137 is 128+SIGKILL and is produced BOTH by
    `--kill-after`'s escalation and by an unrelated OOM/shutdown, so the exit code alone
    cannot support "this is runner egress" — a rule this repo already records in
    `tests/test_pytest_attribution.py` and `tools/test_lane.py`. ELAPSED is the
    discriminator: only a 137 that used its whole clock is the deadline.
    """
    proc, argv, output = _execute_install_step(tmp_path, ["EXIT137"])
    assert proc.returncode != 0, output
    assert len(argv) == 1, f"a SIGKILL from outside the step was retried: {argv}"
    assert "SIGKILL from OUTSIDE this step" in output, output
    assert "transient pip index/network failure" not in output, (
        f"a foreign SIGKILL was diagnosed as network egress\n{output}"
    )


def test_a_sigkill_at_the_deadline_is_the_transient_class(tmp_path: Path) -> None:
    """The same 137, but with the clock run out, IS `--kill-after` — and must be retried.

    Without this arm, deleting the `[ "$rc" -eq 137 ]` clause left the entire file green
    (#15106 review round 8, P2): the hardest hang — the exact case `--kill-after` exists
    for — silently reverted to a single hard red.
    """
    body = _pricing_artifact_install_run().replace("attempt_budget=150", "attempt_budget=0")
    proc, argv, output = _execute_install_step(tmp_path, ["EXIT137", "EXIT137", "EXIT137"], body=body)
    assert proc.returncode != 0, output
    assert len(argv) == 3, f"a deadline SIGKILL was not retried: {argv}"
    assert output.count("transient pip index/network failure") == 2, output


def test_the_wedged_prefix_still_takes_the_ignore_installed_fallback(tmp_path: Path) -> None:
    """The state the fallback exists for (#14407) must keep behaving as documented.

    `uninstall-no-record-file` is the only failure `--ignore-installed` repairs, and
    gating on it must not have removed the recovery.
    """
    proc, argv, output = _execute_install_step(tmp_path, [MEASURED_PIP_WEDGED, ""])
    assert proc.returncode == 0, f"the documented recovery no longer recovers\n{output}"
    assert len(argv) == 2, f"expected a plain install then the fallback, got {argv}"
    assert "--ignore-installed" not in argv[0], argv
    assert "--ignore-installed" in argv[1], argv
    assert "carries a corrupt distribution" in output, output


def test_a_real_install_failure_is_surfaced_once_and_not_retried(tmp_path: Path) -> None:
    """A deterministic resolve/build failure is not a flake.

    It must reach the log unchanged (it is the only thing that explains the red) and
    must not be retried or pushed through the fallback.
    """
    genuine = "ERROR: No matching distribution found for frobnicate>=1.0"
    proc, argv, output = _execute_install_step(tmp_path, [genuine])
    assert proc.returncode != 0, output
    assert genuine in output, f"the real cause never reached the log\n{output}"
    assert len(argv) == 1, f"a deterministic failure was retried: {argv}"
    assert not any("--ignore-installed" in call for call in argv), argv


def _quote_state_at(line: str, index: int) -> str:
    """The shell QUOTING in force at `index`: `''` (bare), `"'"`, or `'"'`.

    ⛔ A test on the character immediately before the token is not a quoting test
    (#15106 review round 6, P2): `echo 'note'::warning::`id`` is valid bash that closes a
    single-quoted span and then word-concatenates a LIVE substitution, and a heuristic
    keyed on `prefix.endswith("'")` cleared it. This walks the line instead, so the
    DECISION is about the token's position, not about an adjacent byte.
    """
    quote = ""
    i = 0
    while i < index:
        ch = line[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                quote = ""
        else:
            if ch == "\\":
                i += 2
                continue
            if ch in ("'", '"'):
                quote = ch
        i += 1
    return quote or "''"


def _logical_lines(body: str) -> list:
    """`body` split into LOGICAL lines, with `\\`+newline continuations joined.

    ⛔ A backslash-newline continuation is REMOVED by bash and the message simply
    continues on the next physical line — so a per-line scan puts the token on one
    line and its executed backtick on the next and reports GREEN.
    """
    out: list = []
    buffer = ""
    start = 1
    for number, text in enumerate(body.splitlines(), start=1):
        if not buffer:
            start = number
        stripped = text.rstrip()
        if stripped.endswith("\\"):
            buffer += stripped[:-1]
            continue
        buffer += text
        out.append((start, buffer))
        buffer = ""
    if buffer:
        out.append((start, buffer))
    return out


def _scan_annotation_lines(pairs) -> tuple:
    """Offenders, tokens seen, tokens in shell-text position, for (number, text) pairs."""
    offenders: list = []
    seen = 0
    examined = 0
    for number, text in pairs:
        # A COMMENT tail is not shell text; `_cut_comment` honours quoting, so a `#`
        # inside a double-quoted message stays data.
        code = _cut_comment(text)
        # KEYED ON THE TOKEN, not on `echo "::`: `echo -e "::warning::…` and
        # `printf "::warning::…` were in no population the older key examined.
        for match in re.finditer(r"::(?:warning|error|notice)::", code):
            seen += 1
            # A SINGLE-quoted span is literal shell text: `printf '::error::%s\n'` is
            # clean and must not be flagged.
            if _quote_state_at(code, match.start()) == "'":
                continue
            examined += 1
            if re.search(r"(?<!\\)`", code[match.end() :]):
                offenders.append((number, text.strip()[:160]))
    return offenders, seen, examined


def _annotation_offenders(body: str) -> tuple:
    """Union of the PHYSICAL-line and JOINED-line scans of one `run:` body.

    ⛔ BOTH, AND UNIONED (#15106 review round 8, P2). Joining alone is NOT strictly safer:
    `_cut_comment` applied to a joined string erases a `#`-comment line whose continuation
    reaches a real `echo`, so a shape the per-line scan caught became GREEN — a false
    negative introduced by the fix for a false negative. A union can only ADD detections,
    so neither scan can hide what the other sees.
    """
    physical = list(enumerate(body.splitlines(), start=1))
    joined = _logical_lines(body)
    p_off, p_seen, p_exam = _scan_annotation_lines(physical)
    j_off, j_seen, j_exam = _scan_annotation_lines(joined)
    merged: dict = {}
    for number, text in p_off + j_off:
        merged.setdefault(text, number)
    return [(n, txt) for txt, n in merged.items()], max(p_seen, j_seen), max(p_exam, j_exam)


def test_the_sweep_sees_a_continuation_wrapped_message() -> None:
    """A `\\`+newline continuation puts the token and its backtick on different lines.

    Bash removes the continuation, so the backtick IS executed. A per-physical-line scan
    sees neither fence (#15106 review round 7, P2). Caught by the JOINED scan.
    """
    body = 'echo "::warning::hint is \\\n`--ignore-installed`"\n'
    offenders, _seen, _examined = _annotation_offenders(body)
    assert offenders, f"a continuation-wrapped executed backtick was reported clean: {body!r}"


def test_the_sweep_sees_a_comment_line_continuation_into_a_real_echo() -> None:
    """A `#` line whose continuation reaches a real `echo` must still be caught.

    ⛔ REGRESSION ARM (#15106 review round 8, P2). Joining first and THEN cutting the
    comment erases the joined line at the `#`, so this shape — which the per-line scan
    caught — became GREEN once joining was added. The union of both scans is what keeps
    it RED; without the union this test is the only thing that notices.
    """
    body = (
        "# the documented recovery form is \\\n"
        'echo "::warning::hint is `--ignore-installed`"\n'
    )
    offenders, _seen, _examined = _annotation_offenders(body)
    assert offenders, (
        "a comment-line continuation into a real echo was reported clean — joining before "
        f"cutting the comment has hidden a live substitution: {body!r}"
    )


def test_the_sweep_exempts_literal_quoting_and_comment_tails() -> None:
    """The false-RED direction: legal lines must not be flagged."""
    clean = [
        # single-quoted span: the backtick is literal, not executed
        "printf '::error::the form is `--retries 1`\\n'\n",
        # a real comment tail after a closed, well-formed annotation
        'echo "::warning::msg"  # the literal form is `--retries 1`\n',
        # fully-commented documentation
        '# `::warning::` is passed through unchanged\n',
    ]
    for body in clean:
        offenders, _seen, _examined = _annotation_offenders(body)
        assert not offenders, f"a legal line was reported as an executed backtick: {body!r} -> {offenders}"


def test_no_workflow_echo_executes_its_own_annotation_text() -> None:
    """A `::warning::`/`::error::`/`::notice::` message in DOUBLE quotes is shell text.

    An unescaped backtick inside it is COMMAND SUBSTITUTION: bash runs the span as a
    program and prints the hole it left. Measured on this repo — ci.yml's
    `pricing-artifact` warning printed `recovery hint is ` (empty) and logged
    `--ignore-installed: command not found` (job 144557765597). The fix everywhere is
    `\\`` — which every other annotation line here already does, so this arm has no
    baseline to excuse.
    """
    offenders = []
    seen = 0
    examined = 0
    for path in _workflow_paths():
        doc = _load(path)
        for job_name, step in _document_steps(doc):
            found, step_seen, step_examined = _annotation_offenders(_run(step))
            seen += step_seen
            examined += step_examined
            offenders += [
                f"{path.name}:{job_name}:{number}: unescaped backtick at `{text}`"
                for number, text in found
            ]
    # ⛔ NON-VACUITY (#15106 review round 5, P2): without this floor the arm passes
    # GREEN when it examines NOTHING — measured, a matcher narrowed to match no token
    # at all left this test `1 passed`. Every sibling arm in this file refuses that
    # shape (`boots == 5`, `checked >= 4`, `uploads_seen`). The floors are set well
    # under the MEASURED population — `COUNTS 367 335` at this head (367 tokens in
    # code position after cutting comment tails, 335 of them in shell-text quoting) —
    # precisely so a legitimate trim does not false-red. Set
    # `ANNOTATION_SWEEP_COUNTS=1` to re-print them. (An earlier draft quoted 417/28;
    # those were raw grep counts INCLUDING comment lines, i.e. the wrong population
    # for a floor this arm has to satisfy, and the arm's own counters refuted them.)
    if os.environ.get("ANNOTATION_SWEEP_COUNTS"):
        print(f"COUNTS {seen} {examined}")
    assert seen >= 100, (
        f"only {seen} annotation token(s) found across {len(_workflow_paths())} workflow/action "
        "files — the sweep is examining nothing and would report compliance it never measured"
    )
    assert examined >= 50, (
        f"only {examined} of {seen} annotation tokens were in shell-text position — the quoting "
        "test is examining nothing (a single-quoted span is literal; almost all are not)"
    )
    assert not offenders, (
        "an annotation's own text is executed by the shell it is written in — escape the "
        "backtick (\\`) or drop it:\n  " + "\n  ".join(offenders)
    )
