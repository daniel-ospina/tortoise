"""Hermetic tests for `tools/substrate_map_check.py` (#5086).

The substrate map (`docs/architecture/SUBSTRATE-REBUILD-MAP.md`) replaced an
issue-only artifact that went stale **three times**, each time silently. This
file pins the guard that makes the machine-checkable half of it falsifiable.

No network, no DB, no gh: the tracker half of the map is deliberately NOT
guarded (see the tool's docstring), so nothing here depends on it.

EVERY TEST STATES, IN ITS DOCSTRING, (a) THE EXACT VALUE/STATE THAT MAKES IT
FAIL and (b) WHY THAT STATE IS REACHABLE. A guard whose negative case cannot be
reached is a test that cannot fail — it proves the code ran, not that the tree
agrees with the document. The negative controls below therefore mutate a COPY of
the real document / a tmp index / a tmp source tree, rather than asserting only
that the shipped tree is clean.

Registered in `config/ci-surfaces.yml` (`manifest-integrity` fails on an
unregistered test file).
"""
from __future__ import annotations

import ast
import contextlib
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

import substrate_map_check as smc  # noqa: E402

DOC = REPO / "docs" / "architecture" / "SUBSTRATE-REBUILD-MAP.md"


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


#: §5's `:Document` measurement, as the document states it: LINES across FILES.
#: The `files` half is optional in the PATTERN so a document that states only a
#: line count is compared on that number (rather than reported as "the sentence is
#: gone") — its absence is then the failure, not an unparsed match.
_LABEL_CLAIM = re.compile(
    r"occurs on \*\*(\d+)\*\*\s+lines(?:\s+across\s+\*\*(\d+)\*\*\s+files)?"
)

#: §5's `:Document` claim paragraph, pinned as ONE canonical form: the
#: `⚠️ **The claim …**` line and the measurement sentence it leads into.
#:
#: Without this, §5 could say `files under `tests/`` and stay green — measured: 43 passed
#: and `substrate_map_check --check` CLEAN while the sentence claimed the `tortoise/`
#: figure for `tests/`. The adjacent quoted `git grep` still carried `-- tortoise/`, so only
#: the prose population was free to lie — and §5's own next sentence ("re-derives both
#: numbers over the **same** population this sentence is stated in") asserts the very thing
#: nothing read.
#:
#: ⛔ Every earlier version of this pin tried to ENUMERATE the ways a second population
#: could be smuggled into the sentence — connectors, parens, backtick pairs, path shapes,
#: slashless words, command spellings — and each version was defeated by a spelling it had
#: not listed (seven rounds, each measured GREEN on a sentence that was false about the
#: repo). The list approach cannot win: there is always another spelling.
#:
#: So the sentence is pinned VERBATIM instead, with only the four figures free. Anything
#: inserted anywhere in it — a second population, a third command, a dotted filename, a
#: differently-cased word, a prose phrase like "the whole repository" — breaks the match,
#: because the match is the whole sentence and not a scan of its parts. The cost is
#: deliberate and fail-closed: a reworded sentence REDS, and the fix is to re-measure and
#: update this constant together with the sentence, which is exactly the re-measure the
#: document exists to force.
#:
#: ⛔ The span starts at §5's `⚠️ **The claim …**` line, not at `:Document`, and the pin
#: requires it to BEGIN a paragraph. A span that starts inside the sentence is a SUFFIX:
#: text in front of it never reaches the match, so a second population could sit there —
#: measured at the head before this boundary existed, all three GREEN (43 passed) while the
#: sentence stated the `tortoise/` figure over `tests/`, a population several times larger:
#:
#:     and the reason is measured: in `tests/`, `:Document` occurs on …   -> GREEN
#:     and the reason is measured over `tests/`: `:Document` occurs on …  -> GREEN
#:     For `tests/`: ⚠️ **The claim "`:Document` is not minted" …             -> GREEN
#:
#: The first two are now inside the match (they break the lead-in literal); the third is
#: caught by the line anchor the pattern carries (`^`, `re.MULTILINE` — the span must start
#: a LINE) together with the paragraph-boundary assertion in the pin (that line must start
#: the PARAGRAPH, so a scope phrase on its own line above the span is read too). `search`
#: can always be preceded by text, so the boundary — not the literal alone — is what makes
#: "the whole sentence" true.
_MEASUREMENT_TEMPLATE = (
    '⚠️ **The claim "`:Document` is not minted" is deliberately NOT regex-checked**,\n'
    "and the reason is measured: `:Document` occurs on **{lines}** lines across **{files}**\n"
    "files under `{pop}/` (`git grep -n ':Document' -- {pop}/` → {{quoted_lines}} lines,\n"
    "`git grep -l ':Document' -- {pop}/` → {{quoted_files}} files — "
    "the file count is not the line count)."
)


def _measurement_paragraph() -> re.Pattern[str]:
    """§5's claim paragraph as a pattern, with only the four figures free."""
    literal = _MEASUREMENT_TEMPLATE.format(lines="{lines}", files="{files}", pop=_TRACKED_DIR)
    pieces = re.split(r"(\{lines\}|\{files\}|\{quoted_lines\}|\{quoted_files\})", literal)
    pattern = ""
    for piece in pieces:
        if piece in ("{lines}", "{files}", "{quoted_lines}", "{quoted_files}"):
            pattern += r"(\d+)"
        else:
            pattern += re.escape(piece)
    # Anchored at a LINE START on purpose: the template begins at the sentence's own
    # lead-in, so text inserted between that lead-in and the figure — "measured: as in
    # `tests/`, `:Document` occurs …" — breaks the match instead of sliding in before it.
    return re.compile("^" + pattern, re.MULTILINE)

#: ⛔ `eleven` joined at #14592, when that PR's two prose mentions took the narrow
#: `\(\w*:Document` count past `nine` — the list is EXTENDED deliberately here, which is
#: the "or extend _COUNT_WORDS deliberately" arm of the assertion below, not a widening.
_COUNT_WORDS = ("one", "two", "three", "four", "five", "six", "seven", "eight",
                "nine", "ten", "eleven")

#: The narrow pattern §5 quotes as its evidence, as ONE owner: `_label_hits()`
#: measures with this constant and the pin below asserts the document quotes THIS
#: pattern. It used to be written inline in `_label_hits` and quoted separately in
#: the doc, so the doc could state a pattern nothing measured (measured: `:Document\\b`
#: in §5 — matching every line — left 43 passed and `substrate_map_check` CLEAN)
#: while the guard kept measuring six with its own copy: the document asserting
#: evidence for a pattern no guard used, in the sentence the no-regex-check
#: decision rests on.
_NARROW_PATTERN = r"\(\w*:Document"

#: The narrow-pattern half of §5's measurement, as the document states it — a
#: WORD, not a digit (`still matches **six** lines`). Parsed rather than left to
#: the literal pin in the test below, because that literal is a number hard-coded
#: HERE: a document saying "seven" against a tree that measures six used to pass,
#: since `narrow == N` never reads the doc. This is the doc→tree link the
#: LINES/FILES pair already gets from `_LABEL_CLAIM`, applied to the third number
#: §5 states.
_NARROW_CLAIM = re.compile(r"still matches \*\*(\w+)\*\*")

#: §5's narrow clause as ONE anchored span: the lead-in phrase, the pattern named in
#: backticks, and the bold count word — all three in the same match. Binding them
#: together is what stops a DECOY; pinning each on its own let two independent
#: searches be satisfied by two different sentences. Measured before this shape
#: existed: reword the clause's lead-in and leave an earlier copy of the phrase naming
#: `\(\w*:Document`, and §5 could state a pattern that matches ZERO lines as the one
#: that "still matches **six**" with the whole suite green (43 passed).
_NARROW_CLAUSE = re.compile(
    r"one narrow enough.*?`([^`]*)`\)\s*still matches \*\*(\w+)\*\*", re.DOTALL
)

#: The SAME two numbers restated in §5 as the quoted `git grep` output — a second
#: statement of the measurement, inside the same sentence and outside
#: `_LABEL_CLAIM`'s shape, so a hand-edit there could contradict the bold claim
#: and stay green (measured: the quote alone set to 57 / 18 passed). Pinned to the
#: same `_label_hits()` tuple, exactly once, because §5 stating a number twice is
#: the drift the document exists to stop.
#:
#: ⛔ The pathspec is PART of the pinned text. §5 quotes these commands as the way to
#: reproduce its figure, and the figure is stated over `tortoise/`; a bare
#: `git grep -n ':Document'` run from the repo root answers a population several
#: times larger, spread across `tests/`, `docs/`, `tools/` and this file itself — so
#: a reader following the quote wrote the figure off as stale. Requiring
#: `-- tortoise/` here means the quote cannot drift back onto a population this pin
#: does not measure. (No numerals: that population moves every time a line mentions
#: the label, including the lines of this comment.)
_QUOTED_GREP = re.compile(
    r"`git grep -n ':Document' -- tortoise/` → (\d+) lines,\s*\n"
    r"`git grep -l ':Document' -- tortoise/` → (\d+) files"
)

#: The population §5's claim is stated in: every **tracked** file under
#: `tortoise/`, any suffix. Derived from the index rather than from an extension
#: filter so the check measures the same set the sentence's `git grep` does —
#: `rglob("*.py")` omitted the tracked non-`.py` files under `tortoise/`
#: (`SKILL.md`, `config/*.json|*.yaml`, `pi-hooks/*.ts`, …), so a `:Document`
#: added to one of them raised the true figure while the check still saw the old and
#: passed: a latent false CLEAN on the number the no-regex-check decision rests
#: on (#5086 review P3, cycle 4).
_TRACKED_DIR = "tortoise"

#: Bound on the index read. `git ls-files` is local (it reads the index, it never
#: fetches), so anything slower means the checkout is broken — a state error.
_INDEX_TIMEOUT_S = 60


def _tracked_files_under(rel: str) -> list[Path]:
    """Every tracked path under `rel`, in index order.

    Not a failure-tolerant read: if git cannot answer, that is a STATE ERROR
    (exit 2), never a quietly narrower population — the exact way a guard and
    the claim it checks end up agreeing because both looked at less.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--", rel],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=_INDEX_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise smc._state_error(f"cannot enumerate tracked files under {rel}/ ({exc})") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        why = detail[0] if detail else "git gave no detail"
        raise smc._state_error(f"cannot enumerate tracked files under {rel}/: {why}")
    return [REPO / p for p in proc.stdout.split("\0") if p]


def _label_hits() -> tuple[int, int, int]:
    """`(lines, files, narrow)` for `:Document` under `tortoise/`.

    Over EVERY tracked file, any suffix — the population §5's sentence is stated
    in (`git grep` over `tortoise/`), not the `.py`-only subset the first cut
    walked. Counting is still done directly rather than through `git grep`, so a
    broken `grep` cannot make the claim and its check agree by both failing;
    the *file list* comes from the index, and a git that cannot supply it is a
    state error rather than an empty population.
    """
    lines = files = narrow = 0
    for path in _tracked_files_under(_TRACKED_DIR):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            # NOT a silent skip: a tracked non-text file under `tortoise/` may
            # carry the literal bytes `:Document`, so excluding it would narrow
            # the population the figure is stated in — the false-CLEAN this
            # function was fixed to close. There are zero such files at this
            # head, so this is a bound that cannot fire today; if one appears,
            # the honest answer is a decision about it, not a quiet subtraction.
            raise smc._state_error(
                f"{path.relative_to(REPO)} is a tracked file under {_TRACKED_DIR}/ "
                f"that is not UTF-8 text, so the `:Document` prose count cannot "
                f"include it — decide whether to count or explicitly exclude it "
                f"({exc})"
            ) from exc
        except OSError as exc:
            # A tracked file that cannot be READ is a state error, exactly as in
            # `_tracked_files_under`: dropping it would shrink the population and
            # red the §5 claim against a correct document with a confusing
            # "the tree has fewer lines" message.
            raise smc._state_error(
                f"cannot read {path.relative_to(REPO)}, a tracked file under "
                f"{_TRACKED_DIR}/ ({exc})"
            ) from exc
        hits = [line for line in text.splitlines() if ":Document" in line]
        if not hits:
            continue
        files += 1
        lines += len(hits)
        narrow += sum(1 for line in hits if re.search(_NARROW_PATTERN, line))
    return lines, files, narrow


#: The UNPATCHED `Path.read_text`, captured at import — LOAD-BEARING, not a
#: convenience. `_spy` below passes every read through to THIS callable, and
#: `monkeypatch.setattr(Path, "read_text", _spy)` replaces the attribute on the
#: CLASS for the whole process (pytest's documented `setattr` behaviour: the
#: attribute on the object is replaced and undone at teardown, so there is no
#: per-thread or per-instance view to fall back on). A pass-through that named
#: `Path.read_text` at CALL time would therefore resolve to `_spy` itself and
#: recurse until the stack dies. Captured here, before any recorder installs, so
#: no test's patch order can change what the pass-through is.
_REAL_READ_TEXT = Path.read_text


#: The ONE code object whose `Path.read_text` calls belong to `_label_hits`.
#: Attribution is by frame, not by thread — see `_label_hits_reads`.
#:
#: ⛔ Identified by CODE OBJECT, never by `f_code.co_name`: a name is a string, so a
#: same-named function anywhere else in the process (a helper in another module, a
#: local closure, a vendored copy) would have its reads attributed to `_label_hits`
#: and red the population control on a file `_label_hits` never reads — the very
#: false-RED class #13699 is. The name is still what `everything` reports, because a
#: failure message a reader can follow matters more there than the identity does.
#:
#: ⛔ THREE SPELLINGS ONE REFACTOR APART ARE PINNED, and the arm next door carries
#: them: `co_name` and `co_qualname` from ONE fixture — the imposter rewrites BOTH in a
#: single `__code__.replace` call, and `caller.co_qualname == _LABEL_HITS_CODE.co_qualname`
#: (a qualname carries no module, so a same-named function in another module shares it)
#: takes the imposter's read and reds there; `co_filename` from BOTH exclusion arms,
#: because that spelling matches every frame this module defines (the imposter's and the
#: sibling arm's `_probe`), so it reds twice. `test_a_same_thread_ambient_read_is_not_
#: attributed_to_label_hits` is the arm both first two red in. The qualname item needed no
#: new fixture, which is why it is pinned rather than merely declared.
#:
#: ⛔ THE LAST SUPERSET — `caller is _LABEL_HITS_CODE or self.suffix == ".py"`, a
#: widening that re-admits EVERY ambient `.py` read — IS PINNED TOO, and by a path this
#: file already stages: `test_a_same_thread_ambient_read_is_not_attributed_to_label_
#: hits` reads `tests/test_substrate_map.py` — a real `.py` OUTSIDE the population — from
#: an AMBIENT frame, which the shipped rule refuses and the widening takes. ⛔ NAMED BY
#: PATH AND NOT BY A LOCAL, deliberately: that path is bound as a different name in each
#: arm (`in_checkout_stale` in the ambient arm, `inside_checkout` in the drift arm), and
#: naming the wrong one would send the reader to the arm that CANNOT pin this clause.
#: ⛔ THE TWO HALVES ARE A FIXTURE PAIR, not interchangeable: the drift arm reads the
#: SAME PATH through `_label_hits`'s own frame, where every rule takes it already, so a
#: suffix disjunct is invisible there — which is why that arm could not pin the widening
#: and the AMBIENT read had to be added (measured: the widening reds the ambient arm, and
#: was GREEN before that read existed).
#:
#: ⛔ THE ONE BOUND THIS FILE CANNOT PIN, stated so the pins above are not read as total:
#: the recorder sees a read only when it goes THROUGH `Path.read_text`. A helper that
#: read via `open()`/`io` would be invisible to it and every arm here would stay green
#: over that helper — pinning it would mean patching the other entry points too.
#:
#: ⛔ EVERY UNION THAT RE-ADMITS A TRACKED READ BY ANOTHER FRAME IS PINNED TOO, in
#: `test_a_same_thread_ambient_read_is_not_attributed_to_label_hits`. Two such rules
#: measured GREEN at an earlier head —
#: `caller is _LABEL_HITS_CODE or self in set(_tracked_files_under(_TRACKED_DIR))` and
#: `… or str(self).startswith(str(REPO / _TRACKED_DIR))` — because membership cannot
#: distinguish a second attribution from `_label_hits`'s own read of the same tracked
#: file, so neither the exclusion arms (their stales are untracked) nor the population
#: control's IDENTITY assertion can see them. That arm therefore stages a read of a
#: TRACKED file from the helper frame and asserts the COUNT: the shipped rule records
#: it once, a union rule twice. Both now red (1 failed, 47 passed).
_LABEL_HITS_CODE = _label_hits.__code__


def _label_hits_reads(
    monkeypatch,
    *,
    during=None,
    everything: list | None = None,
    run=None,
) -> list[Path]:
    """Every path `_label_hits()` read via `Path.read_text`, in read order.

    Attribution is by the read's IMMEDIATE CALLER FRAME, and that is
    load-bearing rather than tidy. `monkeypatch.setattr(Path, "read_text", …)`
    patches an attribute on a class, so the patch is GLOBAL TO THE PROCESS until
    teardown (pytest's own documented behaviour: the attribute is replaced, not a
    per-thread view of it) — every OTHER reader in the window is recorded as if
    the function under test had read it. `_label_hits` calls `path.read_text(...)`
    itself (`:221`), so its own reads are exactly the ones whose caller frame is
    `_label_hits`.

    Measured on CI rather than argued, TWICE, and the second one is why the
    attribution is a frame and not a thread:

    * `test (a)` of run 41319892722 (job 124892295398) reddened
      `test_the_label_population_is_every_tracked_file_not_just_py` with
      `PosixPath('/proc/2839/stat')` — `tortoise/embedded_reaper._pid_alive`
      (`embedded_reaper.py:991`) reading on the SWEEP'S WORKER THREAD. The first
      fix scoped the recorder to the calling thread, which closed that half.
    * `test (e)` of run 44442459469 (job 135291987758, #13699) reddened the same
      control on the same `/proc/<pid>/stat` read made on the RECORDING THREAD —
      which no thread scoping can exclude. It is a synchronous reaper path or a
      finalizer inside the window; the origin does not matter, because no
      `git ls-files`-derived path can be under `/proc`.

    A frame has no such hole: the read is attributed to the code that made it, so
    both classes are excluded by the same rule (pinned deterministically in
    `test_a_same_thread_ambient_read_is_not_attributed_to_label_hits` and
    `test_a_read_from_another_thread_is_not_attributed_to_label_hits`).

    `everything` receives `(path, caller frame name)` for EVERY read in the
    window, attributed or not — so a test can prove that the read it means to
    exclude was really made, which is what stops the exclusion assertions from
    being vacuously true. Prefer it to a second patch: a non-vacuity arm that
    patched `Path.read_text` twice in a row added a second variable (what the
    previous patch left installed) to a test whose whole point is to be
    deterministic.

    `during` runs after the patch is installed and before `_label_hits()`, so a
    caller can stage an unrelated read deterministically instead of hoping for
    one.

    `run` replaces the `_label_hits()` pass itself, defaulting to it. It exists so
    an arm can put the SAME pass on a worker thread and observe what the rule
    attributes there: the rule is a FRAME rule, and a frame has no thread, so a
    narrowing that added `threading.current_thread() is threading.main_thread()`
    would attribute nothing and must red an arm rather than leave the file green
    (the residual declared open by #13699's round-5 review).
    """
    read: list[Path] = []

    def _spy(self, *args, **kwargs):
        try:
            caller = sys._getframe(1).f_code
        except ValueError:  # pragma: no cover - a spy always has a caller frame
            caller = None
        if everything is not None:
            everything.append(
                (self, caller.co_name if caller is not None else "<no frame>")
            )
        if caller is _LABEL_HITS_CODE:
            read.append(self)
        return _REAL_READ_TEXT(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _spy)
    if during is not None:
        during()
    (run or _label_hits)()
    return read


def _population_drift(read: list[Path]) -> list[Path]:
    """Every path in `read` that is not a tracked file under `tortoise/`.

    Sorted, so a failure names the offender instead of leaving the reader to
    reconstruct it from two truncated set reprs — the shape the CI failure at
    `6a938c002` arrived in (`Extra items in the left set: PosixPath('/proc/…')`,
    with neither side of the comparison visible).
    """
    tracked = set(_tracked_files_under(_TRACKED_DIR))
    return sorted({p for p in read if p not in tracked})


def _checkout_history_is_complete() -> bool:
    """Whether THIS clone can walk its WHOLE history.

    Asked of git directly rather than via `smc._is_shallow_clone()`, so a bug in
    the tool's helper cannot make the oracle agree with it. This is the fact the
    tool corroborates before it may read status **1** as drift: in a shallow clone
    the graft boundary cuts the ancestry walk, so a commit that IS an ancestor in
    the complete history answers with the same status an unrelated tree does
    (#10406, the depth-1 `test` job). Anything other than a positive "not shallow"
    is False — a clone whose completeness cannot be established cannot support an
    expectation of CLEAN either.
    """
    try:
        probe = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=smc.ANCESTRY_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return probe.returncode == 0 and probe.stdout.strip() == "false"


def _ancestry_is_verifiable_here() -> bool:
    """Whether THIS clone can ADJUDICATE the `measured_at_commit` claim.

    Probed with its own `git` call on purpose — NOT via `smc._is_shallow_clone()`,
    so a bug in the helper cannot make the test agree with it. `actions/checkout`
    fetches one commit by default, so in the CI `test` job this is False and the
    ancestry claim is unprovable there; the REQUIRED `docs` job (fetch-depth 0)
    is where it is proved.

    ⛔ **Status 1 needs the same corroboration the tool applies.** Three of the
    four answers are arm-deciding on their own: `0` is proved ancestry, an absent
    object (128) and a timeout are unverified in ANY clone. Status `1` is the one
    that depends on the checkout — in a shallow clone a TRUNCATED walk returns it
    for a true claim (#10406), so it only means drift where the history is
    complete. Without this mirror the oracle would expect `CLEAN` from a run that
    correctly said `UNVERIFIED` and fail in both branches.

    ⛔ **Bounded with the tool's own bounds, probe for probe.** Unbounded, this
    oracle ran the exact probe the tool deliberately caps: on a partial clone
    whose absent object costs ~24 s of lazy fetch it could finish and answer
    "verifiable" AFTER the tool had already given up at 10 s, so the two
    disagreed about which arm to expect and both integration tests failed in
    both branches (#5086 review P2, cycle 6). A probe that cannot answer within
    the tool's own bound is not verifiable HERE — the tool will say the same.

    ⛔ **The mirror is TWO probes, because the tool asks two questions with two
    different bounds.** Asking the ancestry question alone is what let a loaded
    runner read as an absent object (#15204): presence is asked first at
    `ANCESTRY_TIMEOUT_S` (the only probe that can fetch the object it ASKS ABOUT),
    and the local walk that follows is bounded at `ANCESTRY_WALK_TIMEOUT_S` — it
    is local only while this store also holds the object's ancestors, and can
    still fetch for missing parents, which is why its bound is a runaway guard. An
    oracle still capped at 10 s for the walk would answer "not verifiable" on a
    slow-but-correct box and then demand `UNVERIFIED` from a tool that correctly
    said `CLEAN` — re-creating the disagreement this docstring's previous
    paragraph exists to prevent, in the opposite direction.
    """
    sha = smc._FRONTMATTER_SHA.search(_doc()).group(1)
    try:
        present = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=smc.ANCESTRY_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    if present.returncode != 0:
        return False
    try:
        probe = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=smc.ANCESTRY_WALK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return False
    if probe.returncode == 0:
        return True
    if probe.returncode == 1:
        # "Not an ancestor" — or a graft-truncated walk. Only a complete history
        # tells the two apart, which is exactly what the tool corroborates.
        return _checkout_history_is_complete()
    return False


def _stub_two_probe_git(
    monkeypatch,
    *,
    present: int = 0,
    present_detail: str = "",
    walk: int = 0,
    walk_detail: str = "",
) -> list[list[str]]:
    """Stub `smc.subprocess.run` as the tool's TWO git probes, addressed by argv.

    The tool asks git twice — `cat-file -e` (is the object in THIS store?) and then
    `merge-base --is-ancestor` (the walk) — and the two calls do **not** share a
    status vocabulary: `cat-file -e` exits **1** for ABSENT, while `--is-ancestor`
    exits **1** for NOT AN ANCESTOR. A blanket stub therefore cannot express
    either question on its own, and a stub keyed on the status alone silently
    asserts the WRONG arm (a drift control passing because the tool said
    "unverified", or the reverse). This keys on the command instead, and returns
    the argv of every call so a control can assert what was actually run.
    """
    calls: list[list[str]] = []

    def _run(argv, **_kwargs):
        calls.append(list(argv))
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, present, "", present_detail)
        return subprocess.CompletedProcess(argv, walk, "", walk_detail)

    monkeypatch.setattr(smc.subprocess, "run", _run)
    return calls


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr}"
    return done.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    """Commit the staged tree and return the new sha (hermetic identity).

    `commit.gpgsign=false` is pinned alongside the identity: without it a
    developer box with signing enabled globally fails the commit with
    `gpg failed to sign the data`, which would red the ancestry controls below
    for a non-bug (the hazard `test_ci_timing.py` keeps a dedicated case for).
    """
    done = subprocess.run(
        [
            "git", "-c", "user.name=substrate-map", "-c", "user.email=t@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", message,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return _git(repo, "rev-parse", "HEAD")


def _deepened_shallow_clone(tmp_path: Path) -> tuple[Path, str]:
    """A depth-1 PR-merge-ref clone that ANOTHER ref has since deepened.

    The state the `test` job's clone is in by the time this guard runs, built here
    with real git rather than described: `actions/checkout` fetches the merge ref
    at `--depth=1`, then another test in the SAME shard fetches `origin main` into
    the same object store (`tests/test_9397_about_edge_properties.py::_ensure_commit`
    does exactly that, by design — it is what makes that leg run in CI). Main's
    history therefore arrives while HEAD stays the shallow boundary.

    Returns `(clone, sha)` where `sha` is an ancestor of HEAD in the full history
    and is PRESENT in the object store, yet unreachable through the boundary.
    """
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", ".")
    _git(src, "symbolic-ref", "HEAD", "refs/heads/main")
    (src / "f").write_text("1", encoding="utf-8")
    _git(src, "add", "f")
    reachable = _commit(src, "A")
    (src / "f").write_text("2", encoding="utf-8")
    _git(src, "add", "f")
    base = _commit(src, "M0")
    _git(src, "checkout", "-q", "-b", "feature")
    (src / "g").write_text("3", encoding="utf-8")
    _git(src, "add", "g")
    _commit(src, "X")
    _git(src, "checkout", "-q", "main")
    (src / "f").write_text("4", encoding="utf-8")
    _git(src, "add", "f")
    _commit(src, "M1")
    _git(src, "checkout", "-q", "-b", "pr", base)
    (src / "h").write_text("5", encoding="utf-8")
    _git(src, "add", "h")
    _commit(src, "X2")
    _git(
        src, "-c", "user.name=substrate-map", "-c", "user.email=t@example.invalid",
        "-c", "commit.gpgsign=false",
        "merge", "-q", "--no-ff", "-m", "P", "main",
    )
    clone = tmp_path / "clone"
    _git(
        tmp_path, "clone", "-q", "--depth=1", "--branch", "pr",
        f"file://{src}", str(clone),
    )
    assert _git(clone, "rev-parse", "--is-shallow-repository") == "true"
    # The deepen: main's history enters the object store; HEAD's boundary stays.
    _git(clone, "fetch", "-q", "--depth=200", "origin", "main")
    _git(clone, "cat-file", "-e", f"{reachable}^{{commit}}")
    return clone, reachable


def test_the_shipped_map_is_clean() -> None:
    """Fails if the document and the tree disagree about any guarded claim.

    Reachable today: `measure()` reads the real document, the real
    `docs/00_index.md`, the real `tortoise/` tree and `git merge-base`. Dropping
    any one of them (e.g. unregistering the doc from the index) reds this.

    ⚠️ The ancestry claim is the ONE exception and it is stated, not silently
    skipped: a `fetch-depth: 1` checkout (the CI `test` job's) cannot walk the
    history, so the question is unanswerable THERE — the object may be ABSENT
    (`git` exits 128) or PRESENT but graft-unreachable under the shallow graft
    (`git` exits **1** about a real ancestor, the status that otherwise means
    drift, so it is NOT drift there — #10356). The offline half is asserted
    FIRST — in a shallow clone a real offline drift still reds this — and only
    then is the ancestry half handed to the job that has the
    history.

    The unverified arm accepts EVERY wording the tool uses for "this checkout
    cannot answer": the absent-object status arm, the shallow status-1 arm (a
    grafted graph answers "not an ancestor" about a real ancestor — #10356), the
    status-1 arm where the completeness probe itself could not answer
    (`_is_shallow_clone()` -> `None`, #10420), and the bounded-probe timeout arm.
    All four are one verdict, so they carry one token — before that they did not,
    and this test FAILED (rather than skipped) whenever the bound tripped (#5086
    review P2, cycle 6).
    """
    result = smc.measure()
    assert result["problems"] == [], result["problems"]
    if not _ancestry_is_verifiable_here():
        assert result["verdict"] == "UNVERIFIED", result
        assert len(result["unverified"]) == 1, result["unverified"]
        assert "cannot be verified here" in result["unverified"][0], result["unverified"]
        pytest.skip(
            "this checkout cannot adjudicate the ancestry claim (`measured_at_commit` "
            "is absent, or present but graft-unreachable in a shallow clone), so the "
            "offline half is all this job proves; the ancestry claim is proved by "
            "the REQUIRED `docs` job, which checks out at fetch-depth: 0 and runs "
            "`tools/substrate_map_check.py --check` unconditionally"
        )
    assert result["verdict"] == "CLEAN", result["problems"]


def test_a_lane_family_that_does_not_resolve_is_drift() -> None:
    """Fails if a §3/§4 path is not checked for existence.

    Reachable: the mutated copy names `tortoise/does_not_exist.py` inside the
    lane table — a family a lane row could plausibly declare and a rename could
    plausibly break.
    """
    doc = _doc().replace("`tortoise/fanout.py`", "`tortoise/does_not_exist.py`", 1)
    problems = smc.check_lane_families(doc)
    assert any("tortoise/does_not_exist.py" in p for p in problems), problems


def test_a_family_outside_the_five_prefixes_is_checked_not_skipped() -> None:
    """Fails if a lane row outside `tortoise|tools|config|tests|docs/` is skipped.

    Reachable: `battery/`, `graph-scripts/`, `integrations/`, `operations/`,
    `packs/`, `supabase/` and `validation/` all exist in this repo, and the map
    is the artifact the review history shows GROWING (L8 was added by this very
    PR) — so a lane row naming a family there is a plausible next edit. Under
    the old five-prefix `_BACKTICK_PATH` such a path never entered the match,
    never reached the existence test, and never entered `seen`, so the guard
    reported CLEAN over a family nobody checked (#5086 review P3, cycle 7).
    """
    doc = _doc()
    anchor = "`tortoise/fanout.py`"
    in_tables = smc._section(doc, "## 3.") + smc._section(doc, "## 4.")
    assert anchor in in_tables, "the §3 anchor is gone — this control measures nothing"

    resolved = doc.replace(anchor, "`battery/runner`", 1)
    assert smc.check_lane_families(resolved) == [], (
        "an EXISTING family under a non-allowlisted prefix must resolve, not "
        "vanish from the population"
    )

    missing = doc.replace(anchor, "`battery/does_not_exist.py`", 1)
    problems = smc.check_lane_families(missing)
    assert any("battery/does_not_exist.py" in p for p in problems), problems


def test_a_lane_row_with_a_prose_only_family_is_reported() -> None:
    """Fails if a §3 lane row can declare its family in prose and go unmeasured.

    Reachable: L6's shipped cell reads `tortoise/consistency.py` ·
    `tortoise/backup.py` · *"the provenance read paths"* and L7's used to read
    *"the three compile seams + pack templates"* — a lane row whose family cell
    carries no backticked path is invisible to `_BACKTICK_PATH`, and the
    document-wide `seen` floor is satisfied by the OTHER rows, so the guard
    reported CLEAN over a family nobody checked (the same narrower-population
    class, one door along). The two-state control is what makes this
    discriminating: a row that keeps a path, or that declares itself prose with
    the marker, must stay clean (#5086 review P3, cycle 8).
    """
    doc = _doc()
    #: The WHOLE cell, not one path in it: a row that keeps any backticked path
    #: is still measured, so substituting a single path would leave this control
    #: proving nothing (the first draft did exactly that and stayed green).
    anchor = (
        "`tortoise/assembly.py` · `tortoise/subgraph.py` · "
        "`tortoise/fanout.py` · `tortoise/search_engine.py`"
    )
    assert anchor in smc._section(doc, "## 3."), (
        "the L4 family cell is gone — this control would substitute nothing the "
        "row checker reads"
    )

    problems = smc.check_lane_families(doc.replace(anchor, "the retrieval seams", 1))
    assert any("declares no checkable file family" in p for p in problems), problems

    declared = smc.check_lane_families(
        doc.replace(anchor, f"the retrieval seams {smc.PROSE_FAMILY_MARKER}", 1)
    )
    assert declared == [], (
        "a prose family that SAYS it is prose must be accepted — the marker is "
        "the document's admission, not a reason to red it"
    )

    named = smc.check_lane_families(doc.replace(anchor, "`tortoise/api.py`", 1))
    assert named == [], named

    #: A backticked token the existence loop SKIPS is not a measured family: a
    #: glob is a rule about a directory and a `.md`/`.yml` is a registry citation,
    #: so a row whose cell holds only those is still measuring nothing. Without
    #: this arm the per-row floor would be satisfied by a token that never enters
    #: the population — the same gap one door along.
    glob_only = smc.check_lane_families(doc.replace(anchor, "`tests/*.py`", 1))
    assert any("declares no checkable file family" in p for p in glob_only), glob_only

    registry_only = smc.check_lane_families(
        doc.replace(anchor, "`config/ci-surfaces.yml`", 1)
    )
    assert any(
        "declares no checkable file family" in p for p in registry_only
    ), registry_only

    #: The row's IDENTIFIER is a population too: a row that renders the same but
    #: is not literally `| **L` must still be measured, or its family is skipped
    #: silently — the same narrower-population class one door along. Both variants
    #: below returned `[]` before the identifier was normalised (measured against
    #: this file's previous head), so each is a reachable control.
    for variant in ("| L4 retrieval-traversal", "| **l4** retrieval-traversal"):
        reformatted = doc.replace(anchor, "the retrieval seams", 1).replace(
            "| **L4** retrieval-traversal", variant, 1
        )
        assert variant in reformatted, f"the L4 row did not take the {variant!r} form"
        found = smc.check_lane_families(reformatted)
        assert any("declares no checkable file family" in p for p in found), (
            f"a lane row written {variant!r} must still be measured; got {found}"
        )


def test_an_unreadable_measurement_input_is_exit_2_not_the_drift_code(monkeypatch) -> None:
    """Fails if an unreadable input escapes as a traceback (exit 1 = DRIFTED).

    Reachable: a symbol file removed, or one blocked by permissions. The module
    contract says exit 2 covers "a measurement input … unreadable/ABSENT here",
    but an unguarded `read_text` escapes `measure()` as a bare `OSError`, so
    `main()` never returns and CPython exits **1** — the code reserved for a
    document that drifted. An operator reading the exit code is then told the map
    is wrong when the checkout could not answer (#5086 review P3, cycle 9).
    """
    target = REPO / smc.INTERFACE_SYMBOLS[0][1]
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)
    with pytest.raises(SystemExit) as excinfo:
        smc.check_interface_symbols(_doc())
    assert excinfo.value.code == 2, (
        f"an unreadable measurement input is a state error (2), never the drift "
        f"code; got {excinfo.value.code!r}"
    )


def test_an_unparseable_leaf_module_is_exit_2_not_the_drift_code(tmp_path: Path) -> None:
    """Fails if `ast.parse` throwing `SyntaxError` becomes the drift code.

    Reachable: a leaf module edited into a syntax error. The document is then
    correct and the TREE is unreadable, so the answer is the state error (2), not
    "the document and the tree disagree" (1) — the same wrong-branch failure the
    exit-code contract exists to prevent (#5086 review P3, cycle 9).
    """
    broken = tmp_path / "broken.py"
    broken.write_text("def oops(:\n    pass\n", encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        smc._module_level_internal_imports(broken)
    assert excinfo.value.code == 2, f"got {excinfo.value.code!r}"


def test_a_lane_row_that_stops_looking_like_a_LANE_row_is_still_measured() -> None:
    """Fails if the §3 row population is a ROW-SHAPE allowlist (`| **L`).

    Reachable: the checker used to enumerate rows by a `| **L` text prefix, so
    the SAME prose-family row it was added to catch went unseen the moment its
    id was written unbolded (`| L4 retrieval-traversal |`) — `check_lane_families`
    returned `[]` while the family was measured by nothing. Measured at the
    pre-fix head: the first arm below returns `[]`, i.e. CLEAN over an
    unmeasured lane. A lane table is a table; the population is its body rows,
    not the ones whose first cell happens to start with a bold `L` — and not the
    ones whose first cell starts with `L<digit>` either, which is the same
    allowlist one door along (the `| **Retrieval traversal**` arm below).
    (#5086 review P3, cycle 9).

    The two-state control keeps it discriminating: dropping the bold from the id
    ALONE must stay clean, so the arm proves the row is still PARSED (rather than
    reported for its own sake).
    """
    doc = _doc()
    anchor = "| **L4** retrieval-traversal |"
    family = (
        "`tortoise/assembly.py` · `tortoise/subgraph.py` · "
        "`tortoise/fanout.py` · `tortoise/search_engine.py`"
    )
    assert anchor in smc._section(doc, "## 3."), (
        "the L4 row is gone — this control substitutes nothing the row checker reads"
    )
    assert family in smc._section(doc, "## 3."), (
        "the L4 family cell is gone — the prose arm below would prove nothing"
    )

    unbolded = doc.replace(anchor, "| L4 retrieval-traversal |", 1)
    problems = smc.check_lane_families(unbolded.replace(family, "the retrieval seams", 1))
    assert any("declares no checkable file family" in p for p in problems), (
        f"an unbolded lane row with a prose family is a CLEAN over nothing: {problems}"
    )

    #: The shape test one door further along: normalising the IDENTIFIER (`L\d`)
    #: only moves the allowlist — a row in §3's lane table whose first cell does
    #: not start with `L<digit>` is still a lane row, and is STILL measured by
    #: nothing under a shape rule (measured: that version returns `[]`).
    renamed = doc.replace(anchor, "| **Retrieval traversal** |", 1)
    renamed_problems = smc.check_lane_families(
        renamed.replace(family, "the retrieval seams", 1)
    )
    assert any("declares no checkable file family" in p for p in renamed_problems), (
        "a lane-table row whose id is not `L<n>` must not escape measurement: "
        f"{renamed_problems}"
    )
    assert smc.check_lane_families(renamed) == [], (
        "a renamed row whose family still resolves is still MEASURED, not drift"
    )

    assert smc.check_lane_families(unbolded) == [], (
        "the unbolded row must still be MEASURED — its family still resolves, so "
        "dropping the bold alone is not drift"
    )

    #: A table whose header/separator cannot be found cannot be enumerated at
    #: all; that must be REPORTED, never read as an empty population.
    broken = doc.replace("|---|---|---|---|---|", "| not a separator |", 1)
    assert any("cannot be enumerated" in p for p in smc.check_lane_families(broken)), (
        "an unenumerable lane table must be a stated problem, not silence"
    )


def test_the_lane_table_is_actually_enumerated() -> None:
    """Fails if §3's families stop being parsed, leaving only §4's checked.

    Reachable: §3 originally wrote its families WITHOUT the `tortoise/` prefix
    (`fanout.py`), so the checker silently saw zero of that table's paths and
    this guard would have gone green over an entirely unchecked lane table. The
    floor below is the measured count at the tree of THIS head (22 distinct cited
    paths, 20 of them code — re-derived after L7's family was named, #5086 review
    P3, cycle 8), so a table-shape change reds here rather than passing quietly.
    """
    doc = _doc()
    section = smc._section(doc, "## 3.") + smc._section(doc, "## 4.")
    cited = {raw.split(":")[0].rstrip("/") for raw in smc._BACKTICK_PATH.findall(section)}
    code = {
        p
        for p in cited
        if not p.endswith((".md", ".yml")) and "*" not in p and (REPO / p).exists()
    }
    assert len(code) >= 20, sorted(code)
    assert "tortoise/fanout.py" in code
    #: `tools/` is a bare directory cell with an EMPTY tail. It pins one half of
    #: the widening and only that half: the OLD pattern's tail quantifier was
    #: `+`, so `` `tools/` `` matched neither the old nor a prefix-narrowed
    #: pattern — the empty-tail case was simply never matched. (The cycle-7
    #: review said exactly that, so the first version of this comment had it
    #: backwards; #5086 review P3, cycle 8.) The PREFIX half is pinned by
    #: `test_a_family_outside_the_five_prefixes_is_checked_not_skipped`.
    assert "tools" in code


def test_a_glob_is_not_a_family_path() -> None:
    """Fails if the checker treats `tests/*.py` (a rule) as a required file.

    Reachable: the hotspot section legitimately says `tests/*.py`, and an
    existence check over a glob would report a permanent false drift — a guard
    that reds on a correct document is the failure mode this asserts against.

    ⚠️ The substitution is only meaningful if its anchor is IN a section
    `check_lane_families` reads: a `== []` over a substitution that landed
    nowhere passes silently. So the anchor is asserted first (#5086 review P1
    cycle 1, closing the one vacuity the reviewer flagged).
    """
    doc = _doc()
    substituted = doc.replace("`config/ci-surfaces.yml`", "`tests/*.py`", 1)
    assert substituted != doc, "the §4 anchor `config/ci-surfaces.yml` is gone"
    in_tables = smc._section(doc, "## 3.") + smc._section(doc, "## 4.")
    assert "`config/ci-surfaces.yml`" in in_tables, (
        "the anchor must sit inside §3/§4, or this control substitutes nothing "
        "the checker reads and its `== []` proves nothing"
    )
    assert smc.check_lane_families(substituted) == []


def test_an_interface_symbol_missing_from_its_file_is_drift(
    monkeypatch,
) -> None:
    """Fails if §5's symbol placement is trusted rather than verified.

    Reachable: the retargeted pair below is a real file (`tortoise/fanout.py`)
    that genuinely does not declare `stub_key` — exactly what a move/rename in
    `projection/edges.py` would produce.
    """
    monkeypatch.setattr(smc, "INTERFACE_SYMBOLS", (("def stub_key", "tortoise/fanout.py"),))
    problems = smc.check_interface_symbols(_doc())
    assert any("stub_key" in p and "tortoise/fanout.py" in p for p in problems), problems


def test_an_interface_symbol_dropped_from_the_document_is_drift() -> None:
    """Fails if the doc can stop making a claim while the guard keeps checking it.

    Reachable: deleting the symbol's name from the document is a one-line edit
    that leaves the interface map claiming nothing while the tool still reports
    CLEAN — i.e. the guard silently widening past what anyone reads.
    """
    doc = _doc().replace("compile_value_brief", "compile_value_summary")
    problems = smc.check_interface_symbols(doc)
    assert any("compile_value_brief" in p and "dropped" in p for p in problems), problems


def test_the_d10_retirement_mechanism_is_checked(monkeypatch) -> None:
    """Fails if the retired-key allowlist / relabel migration stops being measured.

    Reachable: `migrate_kinds.py` does not declare `build_master_list`, so
    retargeting the pair is a real file that genuinely lacks the symbol — exactly
    what deleting the migration would leave behind. The `:Document` label itself
    is deliberately NOT regex-checked (the figure §5 states
    at this head — pinned by `test_the_document_label_prose_count_is_the_LINE_count`), so
    the retirement is guarded through these two symbols instead.
    """
    monkeypatch.setattr(
        smc,
        "INTERFACE_SYMBOLS",
        (("def relabel_legacy_documents", "tortoise/migrate_kinds.py"),),
    )
    assert smc.check_interface_symbols(_doc()) == []

    monkeypatch.setattr(
        smc,
        "INTERFACE_SYMBOLS",
        (("def relabel_legacy_documents", "tortoise/extractor_v2.py"),),
    )
    problems = smc.check_interface_symbols(_doc())
    assert any("relabel_legacy_documents" in p for p in problems), problems


def test_an_unregistered_document_is_drift(monkeypatch, tmp_path: Path) -> None:
    """Fails if docs registration is assumed rather than checked.

    Reachable: an unindexed doc is unfindable from `docs/00_index.md`, which is
    how the map would return to existing only where someone remembers it.
    """
    index = tmp_path / "00_index.md"
    index.write_text("| Area | Path |\n| --- | --- |\n", encoding="utf-8")
    monkeypatch.setattr(smc, "INDEX", index)
    problems = smc.check_registered(_doc())
    assert any("not registered" in p for p in problems), problems


def test_an_absent_object_is_a_state_error_not_document_drift(monkeypatch) -> None:
    """Fails if an object this clone does NOT have is scored as document drift.

    Reachable, and MEASURED in CI before this fix: `actions/checkout` fetches one
    commit by default, so the `test` job's clone does not carry the
    `measured_at_commit` object and `git merge-base --is-ancestor` exits **128**
    (reproduced in a real depth-1 clone of this repo: `fatal: Not a valid commit
    name`, exit 128). Scoring that as `DRIFTED` redded three tests in the shard AND
    told the reader "the document and the tree disagree — do not delete the row to
    make this green", the wrong instruction for a shallow clone: nothing is wrong
    with the document. It must read as a STATE ERROR (exit 2) — never a pass, and
    never a drift. The probe is stubbed here on purpose: the real 128 path costs
    ~24 s on this box's partial clone (git attempts a lazy fetch).
    """
    doc = _doc().replace(
        "measured_at_commit: 4f68a2aa73be4572c3ea88367981ca874ca0e54b",
        "measured_at_commit: 0123456789abcdef0123456789abcdef01234567",
        1,
    )
    # The presence probe answers 128 (this checkout does not carry the object) —
    # the same condition `actions/checkout`'s depth-1 clone produces, and the
    # same stderr git prints for it. Stubbed on `cat-file`, because the absent
    # case now ends there and never reaches the ancestry walk.
    _stub_two_probe_git(
        monkeypatch, present=128, present_detail="fatal: Not a valid commit name"
    )
    monkeypatch.setattr(smc, "_is_shallow_clone", lambda: True)
    problems, unverified = smc.check_measured_at_commit(doc)
    assert problems == [], problems
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0]
    # The report must name the CAUSE, so the reader is not sent to the document.
    assert "SHALLOW" in unverified[0]
    assert "not a valid commit" in unverified[0].lower()


def test_a_sha_that_is_not_an_ancestor_is_drift(monkeypatch) -> None:
    """Fails if a genuinely unrelated tree is reported as merely unverified.

    Reachable: exit **1** is `git merge-base --is-ancestor`'s "no, not an
    ancestor" — a re-cut against a branch, a rebase that dropped the commit, or a
    sha from another repository. That IS a disagreement between the document and
    the tree, so it must never collapse into the state-error arm.

    The completeness stub states the premise the status alone cannot carry: this
    answer only means drift in a clone that CAN walk its whole history (see
    `test_a_shallow_checkout_cannot_call_an_ancestor_drift` for the other half).

    ⛔ Stubbed per COMMAND: presence answers 0 (the object IS here, which is what
    makes status 1 mean "not an ancestor" rather than "absent object"), and only
    the walk answers 1. A blanket status-1 stub would now stop at the presence
    probe and prove the OTHER arm.
    """
    _stub_two_probe_git(monkeypatch, present=0, walk=1)
    monkeypatch.setattr(smc, "_is_shallow_clone", lambda: False)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert any("not an ancestor" in p for p in problems), problems
    assert unverified == [], unverified


def test_a_shallow_checkout_cannot_call_an_ancestor_drift(monkeypatch) -> None:
    """Fails if a SHALLOW clone's status-1 answer is scored as document drift.

    Reachable, and MEASURED in CI: the `test` job checks out at the default
    `fetch-depth: 1`, and a shallow graft truncates the graph at its boundary —
    so a commit that IS an ancestor answers status **1** as soon as its object
    is present (a partial/deeper fetch, a pack that carried it), with no error
    text. Reproduced in a real depth-1 clone: absent object → 128; the same
    object fetched explicitly → status 1 about a commit that is its own
    ancestor. Before this arm the tool printed "measured_at_commit … is not an
    ancestor of HEAD" — DRIFT, i.e. "the document and the tree disagree, do not
    delete the row" — about a correct document, and redded the CI `test` job
    (run 41167511516). A shallow checkout cannot adjudicate ancestry whatever
    status it returns, so this is the same state error the 128 arm is.

    ⛔ This control landed on `main` independently as #10356 and #10406 keeps it
    — same name, every assertion — rather than retiring it for the sibling it
    adds. On #10406 (`test (e)` in the Python CI run 41183423096, 2026-10-31,
    head `d0cd6c38c`): the depth-1 `test` job reported `measured_at_commit
    4f68a2aa7… is not an ancestor of HEAD` and reded two required tests, while
    the `docs` job of the sibling `CI` run 41183423210 — the same check at
    `fetch-depth: 0`, on the same head — passed, because the merge commit IS a
    descendant of that commit.

    Reproduced in a real depth-1 clone of this repo: writing the object into the
    clone's object DB makes `cat-file -t` succeed and `--is-ancestor` still exit
    1 with `rev-parse --is-shallow-repository` answering `true`.

    ⛔ Non-vacuous: on the pre-fix tool this test FAILS — the drift problem comes
    back and `unverified` is empty. The fix corroborates status 1 with the
    repository's own completeness and defers the claim to the `docs` job.

    The unresolvable arm (`_is_shallow_clone()` → None: git answered the ancestry
    probe but not this one) is asserted too, and it is the arm this control did
    NOT carry before #10406: it cannot certify drift either, and it must not
    claim the checkout IS shallow. Only a positive `False` may accuse the
    document.

    ⛔ Stubbed per COMMAND, for the same reason as the control above: presence
    must answer 0 or the tool never reaches the walk whose status this test is
    about.
    """
    _stub_two_probe_git(monkeypatch, present=0, walk=1)
    monkeypatch.setattr(smc, "_is_shallow_clone", lambda: True)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], (
        f"a shallow clone cannot prove a non-ancestor, so this is not drift: "
        f"got problems={problems}")
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0], unverified[0]
    assert "SHALLOW" in unverified[0], unverified[0]
    assert "not an ancestor" in unverified[0], unverified[0]
    assert "is not an ancestor" not in unverified[0], unverified

    monkeypatch.setattr(smc, "_is_shallow_clone", lambda: None)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], problems
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0]
    assert "SHALLOW" not in unverified[0], unverified


def test_an_unreadable_completeness_answer_cannot_certify_drift(monkeypatch) -> None:
    """Fails if an exit-0 payload this code cannot READ is scored as "complete".

    `_is_shallow_clone()` is a tri-state — `True` (this checkout is shallow),
    `False` (it can walk its whole history), `None` (git could not say) — and only
    a positive `False` may promote git's status 1 to DRIFT. The pre-#10406 shape,
    `return proc.stdout.strip() == "true"`, collapses every UNRECOGNISED exit-0
    payload onto `False`, i.e. onto the strongest claim the probe can make ("this
    clone can walk its whole history"). A status-1 ancestry answer then reds the
    REQUIRED `docs` job with "the document and the tree disagree — do not delete
    the row to make this green" about a document that is right: the exact defect
    this module exists to stop, reached through the one input the docstring
    already reserved `None` for.

    git prints exactly `true` or `false` today, so this arm is unreachable on the
    versions measured — the #10406 reviewer recorded it as noted-not-a-finding.
    It is closed anyway because the fallthrough is INVERTED (an unanswerable
    probe is the one path that may accuse a correct document), which is the same
    asymmetry `test_a_shallow_checkout_cannot_call_an_ancestor_drift` guards.

    ⛔ Non-vacuous: on the pre-fix tool BOTH halves fail — the first loop gets
    `False` for the unrecognised payloads, and the end-to-end arm gets a drift
    problem instead of the state error.
    """
    # The two words git actually prints keep their meaning (positive controls).
    for payload, expected in (("true\n", True), ("false\n", False)):
        monkeypatch.setattr(
            smc.subprocess,
            "run",
            lambda *a, _p=payload, **k: subprocess.CompletedProcess(a[0], 0, _p, ""),
        )
        assert smc._is_shallow_clone() is expected, payload

    # Anything else is "git could not say" — never "the history is whole".
    for payload in ("yes\n", "TRUE\n", "\n", "fatal: not a git repository\n"):
        monkeypatch.setattr(
            smc.subprocess,
            "run",
            lambda *a, _p=payload, **k: subprocess.CompletedProcess(a[0], 0, _p, ""),
        )
        assert smc._is_shallow_clone() is None, payload

    # End to end, through the LIVE `_is_shallow_clone` (not a stub of it): the
    # ancestry probe answers status 1 and the completeness probe answers an
    # unreadable exit-0 word, which must land in the state error, not in drift.
    def _unreadable_completeness(argv, **_kwargs):
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "--is-shallow-repository" in argv:
            return subprocess.CompletedProcess(argv, 0, "yes\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(smc.subprocess, "run", _unreadable_completeness)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], (
        f"an unanswerable completeness probe cannot certify drift: {problems}")
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0], unverified[0]
    # It must not claim the checkout IS shallow either — the honest cause is that
    # git did not answer, and the two causes read differently on purpose.
    assert "SHALLOW" not in unverified[0], unverified


def test_status_1_for_a_PRESENT_yet_grafted_commit_is_the_real_git_verdict(
    monkeypatch, tmp_path: Path
) -> None:
    """Fails if the arm above rests on a git behaviour that does not happen.

    The stub above asserts the tool's DECISION for status 1 in a shallow clone;
    this asserts its PREMISE with real git, which is what makes that decision
    reachable rather than hypothetical — and what makes it non-vacuous if git's
    own behaviour changes: a dead arm would otherwise keep passing its stub.

    Measured on the runner's git (2.56.0) and on 2.43.0: with the object ABSENT
    `--is-ancestor` exits **128**; after the deepening fetch it is PRESENT
    (`cat-file -e` succeeds) and exits **1** — the same status a genuinely
    unrelated tree produces — while `rev-parse --is-shallow-repository` still
    answers `true`. So in that state the tool must report the STATE arm: the
    document is not wrong, the history is cut.
    """
    clone, sha = _deepened_shallow_clone(tmp_path)
    probe = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
        cwd=clone,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 1, (
        f"this control exists for the state where git answers 'not an ancestor' "
        f"about a PRESENT commit; got rc={probe.returncode} ({probe.stderr.strip()})"
    )
    monkeypatch.setattr(smc, "ROOT", clone)
    problems, unverified = smc.check_measured_at_commit(
        f"---\nmeasured_at_commit: {sha}\n---\n"
    )
    assert problems == [], (
        f"a truncated history cannot prove non-ancestry — the document is not "
        f"wrong; got problems={problems}"
    )
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0], unverified
    assert "SHALLOW" in unverified[0], unverified
    assert "not an ancestor" in unverified[0], unverified


def test_an_unbounded_ancestry_probe_cannot_hang_the_gate(monkeypatch) -> None:
    """Fails if a slow/hanging git probe is allowed to read as clean — or as drift.

    `_boom` raises on ANY argv, so the probe that times out is whichever runs
    FIRST — which, now that the split asks presence before ancestry, is the
    presence probe (`git cat-file -e`). This test therefore pins the PRESENCE
    probe's timeout arm; the WALK's arm has its own control
    (`test_a_walk_timeout_does_not_claim_the_object_is_missing`).

    Reachable: measured on this box's partial clone, an absent sha makes the
    presence probe spend ~24 s attempting a lazy fetch. Without the bound the gate
    blocks; with the bound as a PASS it would silently certify a tree nobody
    verified — so the timeout must not be clean. It must not be DRIFT either: the
    claim was never adjudicated, and "the document and the tree disagree" is a
    false instruction about a correct document on a slow clone.
    The split keys on git's own status (`--is-ancestor` errors with "a non-zero
    status that is not 1"), so the timeout joins the status-128 arm:
    unverified, exactly one entry, exit 2 (#5086 review P2, cycle 4).
    """
    def _boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git", timeout=smc.ANCESTRY_TIMEOUT_S)

    monkeypatch.setattr(smc.subprocess, "run", _boom)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], (
        f"a timeout is not drift — the document is not wrong, the clone cannot "
        f"answer; got problems={problems}"
    )
    assert len(unverified) == 1, unverified
    assert "could not be verified within" in unverified[0], unverified


def test_a_present_object_whose_walk_outruns_the_network_bound_is_not_unverified(
    monkeypatch,
) -> None:
    """Fails if a SLOW BOX is scored as an ABSENT OBJECT — the #15204 false red.

    Reachable, and MEASURED: on run `47317375426` (2026-12-04) the REQUIRED `docs`
    job's `merge-base --is-ancestor` exceeded 10 s with the object PRESENT and the
    walk purely local, so the tool printed `cannot be verified here` about a claim
    that was TRUE — the checkout had fetched `--unshallow` + `refs/heads/*`, and
    `4f68a2aa` is an ancestor of the merge commit (`git merge-base --is-ancestor`
    exits 0 in this repo). The same job's sibling `python3 tools/...` steps took
    **20 s and 34 s** for work that takes ~2 s on an idle box, so that bound was
    measuring the RUNNER, not the claim.

    The stub models exactly that: presence answers at once, and the walk outruns
    the NETWORK bound but not the runaway guard. ⛔ Non-vacuous: the pre-fix tool
    asks no presence question, so its single call carries `ANCESTRY_TIMEOUT_S`,
    the stub raises, and the test observes `UNVERIFIED` where a correct walk would
    have said CLEAN.
    """
    def _slow_walk(argv, **kwargs):
        seen.append((list(argv), kwargs["timeout"]))
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if kwargs["timeout"] <= smc.ANCESTRY_TIMEOUT_S:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    seen: list[tuple[list[str], float]] = []
    monkeypatch.setattr(smc.subprocess, "run", _slow_walk)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], problems
    assert unverified == [], (
        "the object is present and the walk answered — a loaded runner is not an "
        f"absent object; got unverified={unverified}"
    )
    # The property, asserted on what git was actually TOLD rather than on a
    # constant's value: the local walk must be given more than the bound that
    # governs the network-capable probe.
    walk_timeouts = [t for argv, t in seen if "merge-base" in argv]
    assert walk_timeouts, f"the walk never ran: {seen}"
    assert walk_timeouts[0] > smc.ANCESTRY_TIMEOUT_S, (
        f"the local walk was bounded at {walk_timeouts[0]}s — the same wall-clock "
        "bound as the network probe, which is what made a loaded runner read as "
        "an absent object"
    )
    # ⛔ The OTHER bound, pinned separately: the walk widening is only ONE half of
    # the split. The presence probe is the one that can lazy-fetch for the object
    # it ASKS ABOUT, so it must keep the network bound — a test that asserted only
    # the walk would stay green if this one were widened to
    # `ANCESTRY_WALK_TIMEOUT_S`, letting a typo hang the required `docs` gate for
    # the walk's bound instead (#15204 review).
    presence_timeouts = [t for argv, t in seen if "cat-file" in argv]
    assert presence_timeouts, f"the presence probe never ran: {seen}"
    assert presence_timeouts[0] == smc.ANCESTRY_TIMEOUT_S, (
        f"the presence probe was bounded at {presence_timeouts[0]}s, not "
        f"ANCESTRY_TIMEOUT_S ({smc.ANCESTRY_TIMEOUT_S}s) — it is the probe that "
        "can fetch the object it asks about, so widening its bound restores the "
        "hang-on-a-typo the bound exists to stop"
    )
    # …and the ORDER is load-bearing: presence must be asked before the walk, or a
    # typo pays the lazy-fetch wait to learn what `cat-file -e` answers in ~7 ms.
    assert ["cat-file" in argv for argv, _ in seen].index(True) < [
        "merge-base" in argv for argv, _ in seen
    ].index(True), f"the walk ran before the presence probe: {seen}"


def test_an_absent_object_is_refused_without_running_the_ancestry_walk(
    monkeypatch,
) -> None:
    """Fails if the absent case still pays the lazy fetch the split removes.

    On a partial clone the ancestry walk for an object this store does NOT have is
    the ~24 s lazy fetch — the hang the bound exists to stop, and the reason a
    typo took 10 s to produce a verdict `cat-file -e` answers in ~7 ms. Presence is
    therefore asked FIRST, and a non-zero answer ends the check: the walk must
    never run.

    ⛔ Non-vacuous: the pre-fix tool has no presence probe at all, so `calls`
    contains no `cat-file` argv and the first assertion fails.
    """
    calls = _stub_two_probe_git(monkeypatch, present=1)
    monkeypatch.setattr(smc, "_is_shallow_clone", lambda: False)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], problems
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0], unverified
    assert any("cat-file" in argv for argv in calls), (
        f"the object's presence was never asked; calls={calls}"
    )
    assert not any("merge-base" in argv for argv in calls), (
        "the ancestry walk ran for an object this store does not have — on a "
        f"partial clone that IS the lazy fetch the presence probe avoids: {calls}"
    )


def test_a_walk_timeout_does_not_claim_the_object_is_missing(
    monkeypatch,
) -> None:
    """Fails if the walk's timeout reports the presence probe's cause verbatim.

    Both arms are one VERDICT (`UNVERIFIED`, one token) but they are not one
    CAUSE: a walk that times out has already proved the object is in this store,
    so "git is trying to fetch an object it does not have" would be a false
    statement about the checkout — the exact species of wrong-cause reporting this
    module's docstring exists to avoid.

    ⛔ It does NOT assert the walk cannot fetch: a present object whose PARENTS are
    missing still makes `merge-base --is-ancestor` fetch, which is why
    `ANCESTRY_WALK_TIMEOUT_S` is a runaway guard rather than a race. The pinned
    fact is the narrower one — the OBJECT is not what is absent (review P2 at
    `be24974e`, where this docstring's earlier "cannot be happening" wording
    contradicted the constant's own justification).

    ⛔ Non-vacuous: pre-fix there is one probe, so its timeout arm necessarily
    prints the lazy-fetch cause and the negative assertion fails.
    """
    def _stuck_walk(argv, **_kwargs):
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=0)

    monkeypatch.setattr(smc.subprocess, "run", _stuck_walk)
    problems, unverified = smc.check_measured_at_commit(_doc())
    assert problems == [], problems
    assert len(unverified) == 1, unverified
    assert "cannot be verified here" in unverified[0], unverified[0]
    assert "could not be verified within" in unverified[0], unverified[0]
    assert "fetch an object it does not have" not in unverified[0], (
        "the object IS present, so its absence is not the cause — but the walk may "
        f"legitimately have fetched for missing ancestors: {unverified[0]}"
    )


def test_the_unverified_arm_carries_one_token_whichever_probe_produced_it(
    monkeypatch, capsys
) -> None:
    """Fails if the timeout arm's report is worded differently from the status arm's.

    `_boom` raises on ANY argv, so this exercises the probe that runs FIRST — the
    presence probe (`git cat-file -e`) — and pins that arm's token. The WALK arm's
    token is pinned by `test_a_walk_timeout_does_not_claim_the_object_is_missing`;
    the two arms are not asserted here in one shot, because their CAUSES differ
    while their verdict does not.

    Reachable on a PARTIAL clone: the 10 s presence bound trips (measured ~24 s of
    lazy fetch on this box), so the timeout arm — not the status-128 arm — produces
    the `UNVERIFIED` report. Both arms mean the same thing ("this checkout cannot
    answer the claim"), and every caller keys on the token the 128 arm uses, so
    the timeout arm must carry it too. Before the fix it said only "could not be
    verified within", so `test_the_shipped_map_is_clean` and `test_cli_exit_codes`
    FAILED — not skipped — in that state, and the CLI's stdout could not be
    matched to the verdict it printed (#5086 review P2, cycle 6).
    """
    def _boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git", timeout=smc.ANCESTRY_TIMEOUT_S)

    monkeypatch.setattr(smc.subprocess, "run", _boom)
    code = smc.main(["substrate_map_check.py", "--check"])
    printed = capsys.readouterr().out
    assert code == 2, printed
    assert "UNVERIFIED" in printed, printed
    assert "cannot be verified here" in printed, printed
    assert "could not be verified within" in printed, printed
    # The drift instruction must NOT be printed: nothing is wrong with the document.
    assert "The document and the tree disagree" not in printed, printed


def test_the_test_oracle_cannot_outlive_the_tools_own_bound(monkeypatch) -> None:
    """Fails if the tests' own probe is unbounded, so it can out-vote the tool.

    Reachable on a partial clone whose absent object costs ~24 s: unbounded, this
    oracle finished and answered "verifiable" AFTER the bounded tool had given up
    at 10 s — so the tests expected `CLEAN`/exit 0 from a run that correctly said
    `UNVERIFIED`/exit 2 and failed in both branches. The oracle must give up where
    the tool does (#5086 review P2, cycle 6).
    """
    def _boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git", timeout=smc.ANCESTRY_TIMEOUT_S)

    monkeypatch.setattr(subprocess, "run", _boom)
    assert _ancestry_is_verifiable_here() is False


def test_a_missing_measured_at_commit_is_drift() -> None:
    """Fails if the provenance field is optional.

    Reachable: a re-cut that forgets the frontmatter field would otherwise read
    as clean while naming no tree at all (`tools/finding_provenance.py`'s rule).
    """
    doc = "\n".join(
        line for line in _doc().splitlines() if not line.startswith("measured_at_commit:")
    )
    assert smc.check_measured_at_commit(doc) == (
        ["frontmatter carries no `measured_at_commit: <sha>`"],
        [],
    )


def test_a_constant_the_document_places_must_be_DECLARED_not_mentioned(
    monkeypatch, tmp_path: Path
) -> None:
    """Fails if "still declared" is a bare substring match over the file.

    Reachable on the SHIPPED tree: `_DOC_RETIRED_KEYS` is declared once and
    mentioned on six further lines of `projection/entities.py` (a docstring, two
    comments, three `self.` readers — `_SOURCE_HANDLED` has seven). So blanking
    the D10 retirement ALLOWLIST itself — the mechanism §5 of the document and the
    tool docstring both say this guard holds, on the one claim the doc compensates
    for by dropping the `:Document` regex — still returned `[]`: a false CLEAN.
    The mutation below is exactly that state: the declaration line replaced, every
    mention kept.
    """
    monkeypatch.setattr(
        smc,
        "INTERFACE_SYMBOLS",
        (("_DOC_RETIRED_KEYS", "tortoise/projection/entities.py"),),
    )
    # Positive control first: the shipped declaration satisfies the check, so the
    # failure below cannot come from the pair simply never resolving.
    assert smc.check_interface_symbols(_doc()) == []

    lines = (REPO / "tortoise/projection/entities.py").read_text(encoding="utf-8").splitlines(
        keepends=True
    )
    decl = next(
        i for i, line in enumerate(lines) if line.lstrip().startswith("_DOC_RETIRED_KEYS:")
    )
    lines[decl] = "    # D10 allowlist declaration REMOVED by this test\n"
    mutated = "".join(lines)
    assert "_DOC_RETIRED_KEYS" in mutated, "the mentions must survive the mutation"

    (tmp_path / "tortoise" / "projection").mkdir(parents=True)
    (tmp_path / "tortoise" / "projection" / "entities.py").write_text(
        mutated, encoding="utf-8"
    )
    monkeypatch.setattr(smc, "ROOT", tmp_path)
    problems = smc.check_interface_symbols(_doc())
    assert any("_DOC_RETIRED_KEYS declaration missing" in p for p in problems), problems


def test_a_state_error_exits_2_not_the_drift_code(monkeypatch, tmp_path: Path) -> None:
    """Fails if "the map is GONE" reports the exit code that means "the map DRIFTED".

    Reachable: `raise SystemExit("<message>")` prints the message and exits **1**
    — the DRIFTED code — so the documented tri-state (0 clean · 1 drifted · 2 a
    state error) was implemented for USAGE only, and an operator separating the
    two by exit code re-measured the document instead of fixing the checkout. Both
    state paths are asserted here: the absent document in-process, and the whole
    CLI end-to-end (a copy of the tool with nothing beside it — the same state a
    `mv` of the document produces).
    """
    missing = tmp_path / "docs" / "architecture" / "SUBSTRATE-REBUILD-MAP.md"
    monkeypatch.setattr(smc, "ROOT", tmp_path)
    monkeypatch.setattr(smc, "DOC", missing)
    with pytest.raises(SystemExit) as excinfo:
        smc.measure()
    assert excinfo.value.code == 2, excinfo.value.code

    tool_dir = tmp_path / "tools"
    tool_dir.mkdir()
    tool = tool_dir / "substrate_map_check.py"
    tool.write_text(Path(smc.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    run = subprocess.run([sys.executable, str(tool), "--check"], capture_output=True, text=True)
    assert run.returncode == 2, run.stdout + run.stderr
    assert "state error" in run.stderr, run.stderr


def test_an_unverified_ancestry_probe_is_a_state_error_exit(monkeypatch) -> None:
    """Fails if UNVERIFIED becomes a pass (exit 0) or a drift (exit 1).

    Reachable in CI by construction: the `test` job's checkout is shallow, so
    `measure()` returns UNVERIFIED there. That must exit **2** — the documented
    "an input is unreadable/absent, a state error, NOT a pass" arm — so a caller
    that only checks for 0 cannot mistake it for a clean map.
    """
    monkeypatch.setattr(
        smc.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 128, "", "fatal: Not a valid commit name"),
    )
    monkeypatch.setattr(smc, "_is_shallow_clone", lambda: True)
    result = smc.measure()
    assert result["verdict"] == "UNVERIFIED", result
    assert result["problems"] == [], result["problems"]
    assert smc.main(["substrate_map_check.py", "--check"]) == 2


def test_the_json_manifest_names_what_it_does_not_check() -> None:
    """Fails if the tool ever implies it guards the tracker half.

    Reachable: issue state needs the network and the doc records a dated
    measurement instead. A guard that claimed it and silently could not would be
    the false PASS the document exists to prevent.
    """
    result = smc.measure()
    assert any("issue_state" in entry for entry in result["not_checked"]), result
    assert "lane_and_hotspot_file_families" in result["checked"]
    # The unverified channel is part of the manifest: a caller must be able to see
    # WHICH claim a state error stopped, instead of inferring it from the exit code.
    assert "unverified" in result, result


def test_the_label_population_is_every_tracked_file_not_just_py(monkeypatch) -> None:
    """Fails if the `:Document` count is measured over a NARROWER set than §5 claims.

    Reachable — and it WAS the shipped state: `_label_hits()` walked
    `(REPO / "tortoise").rglob("*.py")` while §5's sentence states its figure in
    `git grep`'s population (all tracked files under `tortoise/`). The two sets
    differ by the tracked non-`.py` files (`tortoise/onboarding/SKILL.md`,
    `tortoise/config/*.json|*.yaml`, `tortoise/pi-hooks/*.ts`, …), so a
    `:Document` occurrence added to one of them raises the true figure while a
    `.py`-only walk keeps reporting the OLD one — the assertion then compares that
    against a document stating the same figure and PASSES, leaving the stale
    number in place. That is the false-CLEAN class this file exists to close. (No
    numerals in this paragraph on purpose: the figure moves, and a numeral here is
    a statement of it that nothing reads — the failure mode §5's new pins close.)

    The control asserts on the POPULATION `_label_hits` ITSELF reads — recorded
    by spying on `Path.read_text` — not on the helper it happens to call. That
    distinction is load-bearing: the first cut of this fix asserted only that
    `_tracked_files_under()` returns a non-`.py` file, which stayed green with
    `_label_hits`'s own loop reverted to `rglob("*.py")` — the two populations
    are numerically identical today (every hit is in a `.py` file), so the
    count matches either way and the latent false CLEAN survives behind a green
    suite. A control on the helper is not a control on the count (#5086 review
    P2, cycle 5).

    The recorder attributes reads to `_label_hits`'s OWN FRAME (`_label_hits_
    reads`) so an unrelated reader cannot be mistaken for it — that false RED
    reddened CI twice, the second time on the recording thread itself (#13699),
    and `test_a_same_thread_ambient_read_is_not_attributed_to_label_hits` plus
    `test_a_read_from_another_thread_is_not_attributed_to_label_hits` pin both
    halves.
    """
    read = _label_hits_reads(monkeypatch)

    assert read, "`_label_hits` read no files at all"
    non_py = [p for p in read if p.suffix != ".py"]
    assert non_py, (
        "`_label_hits` read only `.py` files, so a `:Document` minted in a "
        "tracked SKILL.md / config *.yaml / *.ts under tortoise/ raises the true "
        "figure while this check keeps reporting the old number and PASSES — "
        "exactly the latent false CLEAN the index-derived population closed"
    )
    drifted = _population_drift(read)
    assert not drifted, (
        "`_label_hits` read a file that is not tracked under tortoise/ — the "
        "population drifted off the one §5's `git grep` sentence is stated in: "
        + ", ".join(str(p) for p in drifted[:5])
    )
    #: ⛔ The IDENTITY, not only the containment. `_label_hits` walks the whole
    #: indexed population, so the recorded set must EQUAL it — and since
    #: `_label_hits_reads` now attributes by caller frame, it can under-record in
    #: a way thread scoping never could (a future read routed through a helper
    #: would drop out). Containment, a non-empty list and a non-`.py` member are
    #: all still true of a recorder that lost one subtree, so without this the
    #: control would keep its name and lose the property the name states.
    tracked = _tracked_files_under(_TRACKED_DIR)
    assert set(read) == set(tracked), (
        "the recorder did not see every file `_label_hits` walks — "
        f"{len(set(tracked) - set(read))} tracked file(s) missing, "
        f"{len(set(read) - set(tracked))} unexpected: "
        + ", ".join(
            str(p)
            for p in sorted(set(tracked) - set(read))[:5] + sorted(set(read) - set(tracked))[:5]
        )
    )


def test_a_read_from_another_thread_is_not_attributed_to_label_hits(monkeypatch) -> None:
    """Fails if a read made by ANOTHER thread lands in `_label_hits`'s population.

    Reachable, and measured on CI: `test (a)` of run 41319892722 (job
    124892295398) reddened `test_the_label_population_is_every_tracked_file_
    not_just_py` with `Extra items in the left set: PosixPath('/proc/2839/stat')`.
    `_label_hits` never reads `/proc`; `tortoise/embedded_reaper._pid_alive` does
    (`embedded_reaper.py:991`), on the sweep's worker thread — and because
    `Path.read_text` is patched on the CLASS, every thread that reads a file
    inside the window is recorded. The control then compared a foreign path
    against the tracked population and failed: a false RED, the mirror of the
    false CLEAN it exists to close, reddening the required `test` job with no
    defect behind it.

    Both halves are asserted, so this cannot regress in either direction: the
    recorder `everything` list DOES see the other thread's read (the race is
    reproduced deterministically through `during`, not assumed), and the
    attributed population — the one the population control uses — does not.

    ⛔ The scoping is by CALLER FRAME (`_label_hits_reads`), not by thread, and
    that is what makes this arm's sibling (`test_a_same_thread_ambient_read_is_
    not_attributed_to_label_hits`) possible: thread scoping closed only the
    "other thread" instance of the class and structurally could not close the
    same-thread one (#13699).
    """
    #: A path `_label_hits()` provably never reads: not under `tortoise/`, and it
    #: need not exist — the recorder appends BEFORE the read, exactly as it did
    #: for `/proc/<pid>/stat`, so an `OSError` here is the steadiest case rather
    #: than a weak one.
    foreign = REPO / ".git" / "a-path-another-thread-read.txt"

    def _probe() -> None:
        with contextlib.suppress(OSError):
            foreign.read_text(encoding="utf-8")

    def _another_thread_reads() -> None:
        thread = threading.Thread(target=_probe, daemon=True)
        thread.start()
        thread.join(timeout=_INDEX_TIMEOUT_S)
        assert not thread.is_alive(), (
            "the probe thread did not finish inside the patched window, so this "
            "test would prove nothing about what a concurrent read is attributed to"
        )

    everything: list = []
    scoped = _label_hits_reads(
        monkeypatch, during=_another_thread_reads, everything=everything
    )
    assert foreign in [p for p, _ in everything], (
        "the recorder did not see the other thread's read, so the contamination "
        "this test guards against was not reproduced — the exclusion assertion "
        "below would then be vacuous"
    )
    #: `everything` carries the frame NAME as well as the path, and that half is
    #: asserted here rather than merely collected: the name recorded for the
    #: foreign read must be the frame that MADE it, not the recorder's own.
    #: ⛔ IT PINS THE NAME CAPTURE, NOT THE ATTRIBUTION RULE: the name is
    #: stored before that rule runs, so ANY rewrite of that rule leaves this
    #: assertion GREEN. What catches a rewrite is the exclusion and drift arms,
    #: and they catch a REPLACEMENT only (measured): replacing the rule with a
    #: path filter reds the drift arm alone; deleting it reds only the two
    #: exclusion assertions. ⛔ A STRENGTHENING of the rule is caught by the
    #: WORKER-THREAD window at the end of this test, not by this assertion:
    #: `caller is _LABEL_HITS_CODE and threading.current_thread() is
    #: threading.main_thread()` left this whole file green before that window
    #: existed (measured), which is the narrowing #13699 is about. `_probe` is
    #: hoisted out of the thread closure so the expected
    #: name comes from its own code object rather than a string literal, which a
    #: rename or an inline would red with a message blaming the recorder.
    assert ({name for p, name in everything if p == foreign}
            == {_probe.__code__.co_name}), (
        "the recorder attributed the other thread's read to "
        f"{[name for p, name in everything if p == foreign]} instead of the frame "
        "that made it — the `everything` payload is what makes that visible, and "
        "nothing else reads it"
    )

    assert scoped, (
        "`_label_hits` read no file from its own frame, so the recorder is "
        "blind and the exclusion below proves nothing"
    )
    assert foreign not in scoped, (
        "a read made on ANOTHER thread was attributed to `_label_hits`, which "
        "reds the population control on a foreign path and reports a defect "
        "that is not there (CI: `/proc/2839/stat` from the reaper's sweep thread)"
    )
    assert not _population_drift(scoped), (
        "the recorded population drifted off the tracked set under tortoise/ — "
        "the population §5's `git grep` sentence is stated in: "
        + ", ".join(str(p) for p in _population_drift(scoped)[:5])
    )

    #: ⛔ The rule must not care WHICH THREAD the frame runs on either. This is the
    #: residual #13699's round-5 review declared OPEN — a STRENGTHENING of the rule
    #: to `caller is _LABEL_HITS_CODE and threading.current_thread() is
    #: threading.main_thread()` left this whole file green (measured), because every
    #: arm above runs `_label_hits` on the MAIN thread. That narrowing is #13699 one
    #: refactor out, in the direction that fails loudest: a worker-thread
    #: `_label_hits` pass would record nothing, the population control would compare
    #: a set holding only foreign reads against the tracked one, and the required
    #: `test` job would red with no defect behind it. So the SAME pass is run on a
    #: worker thread here, and what it recorded must be the tracked population.
    def _label_hits_in_another_thread() -> None:
        thread = threading.Thread(target=_label_hits, daemon=True)
        thread.start()
        thread.join(timeout=_INDEX_TIMEOUT_S)
        assert not thread.is_alive(), (
            "the `_label_hits` thread did not finish inside the patched window, "
            "so this arm would prove nothing about what a worker-thread pass is "
            "attributed to"
        )

    #: `run=lambda: None` keeps a MAIN-thread `_label_hits()` out of this window, so
    #: `worker_read` holds only what the worker-thread pass recorded — otherwise the
    #: main-thread half would satisfy the assertion below and the thread narrowing
    #: would stay green.
    worker_read = _label_hits_reads(
        monkeypatch, during=_label_hits_in_another_thread, run=lambda: None
    )
    tracked = set(_tracked_files_under(_TRACKED_DIR))
    assert set(worker_read) == tracked, (
        "a `_label_hits` pass on a WORKER THREAD attributed "
        f"{len(set(worker_read))} of {len(tracked)} tracked file(s) — the "
        "recorder's rule consults the CALLING THREAD in addition to the frame, so "
        "a pass that does not run on the main thread is invisible to it; that is "
        "the narrowing #13699 is about, and the population control would then red "
        "the required `test` job with no defect behind it"
    )


def test_a_same_thread_ambient_read_is_not_attributed_to_label_hits(
    monkeypatch, tmp_path: Path
) -> None:
    """Fails if an unrelated read made on the RECORDING thread lands in the population.

    Reachable, and measured — this is #13699, the residual the thread scoping
    could not close. `test (e)` of run 44442459469 (job 135291987758) reddened
    `test_the_label_population_is_every_tracked_file_not_just_py` with

        AssertionError: `_label_hits` read a file that is not tracked under
        tortoise/ — the population drifted off ...: /proc/2932/stat

    `_label_hits` never reads `/proc`; `tortoise/embedded_reaper._pid_alive`
    (`embedded_reaper.py:991`) does, through `Path.read_text`. When that read
    happens on the thread the recorder was scoped to — a synchronous reaper path,
    a fixture, a `gc`-driven finalizer — thread scoping excludes nothing, the
    path is recorded as `_label_hits`'s own, and the required `test` job reds with
    no defect behind it. The file is `core`-registered
    (`config/ci-surfaces.yml:8825`) and in `tier1` (`:10984`), and is in NEITHER
    `slow_files` nor `carve_out`, so it belongs to the FAST pool: it is packed
    into ONE of the `test (x)` shards (11 bins, `config/ci-surfaces.yml:63`) —
    `test (e)` in the run above — never the `slow`/`carve-out` legs. That red
    reaches `python-ci-gate`, which gates every PR, so one occurrence is a
    repo-wide merge blocker rather than a one-shard nuisance.

    The read is STAGED through `during` rather than raced, so the reproduction is
    deterministic: pre-fix the staged path is recorded and this reds, post-fix it
    is not. The path is a real `tmp_path` file OUTSIDE the checkout rather than
    `/proc/<pid>/stat` because the staged read is NOT wrapped in
    `contextlib.suppress(OSError)` — a read that raised would propagate out of
    `during()` and ERROR this test, where the assertion it is here to make never
    runs. (Contrast the sibling arm, which DOES suppress: the recorder appends
    before it performs the read, so an `OSError` there is still a recorded read.)

    Both directions are asserted: the recorder's `everything` list sees the
    staged read (so the exclusion below is not vacuous), and the attributed
    population does not.
    """
    ambient = tmp_path / "an-ambient-same-thread-read.txt"
    ambient.write_text("read by a helper on the RECORDING thread\n", encoding="utf-8")
    assert not ambient.is_relative_to(REPO), (
        "the staged read is inside the checkout, so it cannot stand in for an "
        "ambient reader that `_label_hits` provably never performs"
    )
    #: A TRACKED file, read by the same helper frame. The untracked `ambient` above
    #: pins the `/proc` class; this one pins a different wrong rule — any union of the
    #: form `caller is _LABEL_HITS_CODE or <path is in the population>`, which re-admits
    #: a tracked file read by ANY frame and so re-opens the false-RED class #13699 is.
    #: ⛔ Membership cannot pin it: `_label_hits` reads this file itself, so the path is
    #: in `read` either way, and the population control's IDENTITY assertion is blind by
    #: construction (a tracked file is on both sides of `set(read) == set(tracked)`).
    #: The COUNT is what discriminates — the shipped rule records it exactly once, from
    #: `_label_hits`'s own pass; a union rule appends the helper's read as a second
    #: entry. Measured: with `caller is _LABEL_HITS_CODE or self in
    #: set(_tracked_files_under(_TRACKED_DIR))` and no count assertion, 48 passed.
    tracked_ambient = REPO / "tortoise" / "onboarding" / "SKILL.md"
    assert tracked_ambient in _tracked_files_under(_TRACKED_DIR), (
        "the staged tracked read is not in the population, so the rule it exists to "
        "catch could not attribute it and this arm would pin nothing"
    )
    #: The read a NAME-based rule would wrongly take. `_imposter` is a DIFFERENT code
    #: object that merely shares `_label_hits`'s `co_name` AND `co_qualname`, so
    #: `f_code.co_name` or `f_code.co_qualname` — the two natural spellings this rule is
    #: one refactor away from — attributes it to `_label_hits` and reds the control on a
    #: file `_label_hits` never reads. That is the false RED #13699 is, one refactor out,
    #: so the comment above `_LABEL_HITS_CODE` is pinned here rather than left as prose.
    #: Both attributes are set in ONE `replace()` call — `co_qualname` needs no second
    #: fixture, and pinning it is why it is not in that note's residual list.
    #: `CodeType.replace` keeps it ordinary local code, with no `exec` a linter would
    #: have to excuse.
    imposter_file = tmp_path / "read-by-a-same-named-imposter.txt"
    imposter_file.write_text("not `_label_hits`\n", encoding="utf-8")
    assert not imposter_file.is_relative_to(REPO), (
        "the imposter's file is inside the checkout, so a containment filter could "
        "explain its absence and this arm would pin nothing"
    )
    #: A REAL `.py` file OUTSIDE the tracked population, read below from an AMBIENT
    #: frame — the fixture the `self.suffix == ".py"` widening needs and the staged stales
    #: cannot supply (they are read by `_label_hits`'s OWN frame, so every rule takes them
    #: and no suffix clause is observable through them). Asserted outside the population,
    #: so a later re-registration of this module could not turn the pin into a no-op.
    in_checkout_stale = REPO / "tests" / "test_substrate_map.py"
    assert in_checkout_stale not in set(_tracked_files_under(_TRACKED_DIR)), (
        "the `.py` ambient-read fixture is inside the tracked population, so the "
        "suffix widening could not drift it and this arm would pin nothing"
    )

    def _imposter(path: Path) -> None:
        path.read_text(encoding="utf-8")

    imposter = _imposter
    imposter.__code__ = imposter.__code__.replace(
        co_name=_LABEL_HITS_CODE.co_name,
        co_qualname=_LABEL_HITS_CODE.co_qualname,
    )
    assert imposter.__code__.co_name == _LABEL_HITS_CODE.co_name, (
        "the imposter does not share `_label_hits`'s code name, so a name-based rule "
        "would not take its read and this arm would pin nothing"
    )
    assert imposter.__code__.co_qualname == _LABEL_HITS_CODE.co_qualname, (
        "the imposter does not share `_label_hits`'s code QUALNAME, so the qualname "
        "spelling could replace the rule and this arm would stay green — the pin the "
        "note above `_LABEL_HITS_CODE` claims to carry"
    )
    #: No `is not _LABEL_HITS_CODE` premise assert beside that one: `CodeType.replace`
    #: always constructs a NEW object (`f.__code__.replace() is f.__code__` -> False),
    #: so the assert could not fail and would be the vacuous assertion this file bars.
    #: That the imposter really is a different code object is what mutation (b) measures
    #: — reverting the rule to `co_name` reds HERE, and on nothing else.

    def _an_ambient_read() -> None:
        ambient.read_text(encoding="utf-8")
        tracked_ambient.read_text(encoding="utf-8")
        #: ⛔ A `.py` read from an AMBIENT frame — a pin, not decoration: it holds the
        #: `caller is _LABEL_HITS_CODE or self.suffix == ".py"` widening, which takes
        #: this read (the file is a `.py` OUTSIDE the population, so the recorded set then
        #: drifts). Same PATH as the drift arm's stale; the FRAME is the difference that
        #: makes it a pin.
        in_checkout_stale.read_text(encoding="utf-8")
        imposter(imposter_file)

    everything: list = []
    read = _label_hits_reads(monkeypatch, during=_an_ambient_read, everything=everything)
    assert ambient in [p for p, _ in everything], (
        "the recorder did not see the same-thread read, so the contamination "
        "this test guards against was not reproduced — the exclusion assertion "
        "below would then be vacuous"
    )
    assert ({name for p, name in everything if p == tracked_ambient}
            == {_an_ambient_read.__code__.co_name, _LABEL_HITS_CODE.co_name}), (
        "the recorder did not see the tracked ambient read made by "
        f"{_an_ambient_read.__code__.co_name} — it saw "
        f"{sorted({name for p, name in everything if p == tracked_ambient})}. ⛔ "
        "Membership CANNOT be this guard: `tracked_ambient` is in `_label_hits`'s own "
        "population, so it appears in `everything` whether or not the helper frame "
        "reads it, and the union arm below would go vacuous silently"
    )
    assert imposter_file in [p for p, _ in everything], (
        "the recorder did not see the IMPOSTER's read, so the code-object arm below "
        "would be vacuous — a name-based rule passed it by not running"
    )
    #: Non-vacuity for the `.py`-suffix pin, asserted for the same reason as its siblings:
    #: an exclusion cannot be pinned by a read that never reached the recorder.
    assert in_checkout_stale in [p for p, _ in everything], (
        "the recorder did not see the ambient read of the in-checkout `.py` stale, so "
        "the `.py`-suffix widening would re-admit every ambient `.py` read while this "
        "arm stayed green"
    )
    #: The frame NAME half of `everything` is asserted, not just collected: the
    #: name recorded for this read must be the frame that made it, not
    #: `_label_hits`'s own. ⛔ IT PINS THE NAME CAPTURE, NOT THE ATTRIBUTION RULE,
    #: and the difference is measurable: the name is stored before the rule that
    #: decides `scoped` runs, so replacing that rule — or deleting it — leaves
    #: this assertion GREEN. Measured: `if caller is _LABEL_HITS_CODE and
    #: self.is_relative_to(REPO):` reds ONLY the drift arm in the sibling test
    #: (`test_a_same_thread_read_outside_the_index_is_still_drift`), NOT the two
    #: exclusion assertions below; and `if caller is not None:` (rule deleted)
    #: reds only those two exclusion assertions. An earlier cut of this comment
    #: both claimed the name assertion covered that class AND named the wrong
    #: catcher for the filter; both are corrected here.
    assert ({name for p, name in everything if p == ambient}
            == {_an_ambient_read.__code__.co_name}), (
        "the recorder attributed the same-thread read to "
        f"{[name for p, name in everything if p == ambient]} instead of the frame "
        "that made it"
    )
    assert read, (
        "`_label_hits` read no file from its own frame, so the recorder is "
        "blind and the exclusion below proves nothing"
    )
    assert ambient not in read, (
        "a read made by ANOTHER FRAME on the recording thread was attributed to "
        "`_label_hits`, which reds the population control on a path it never "
        "reads and reports a defect that is not there (CI: `/proc/2932/stat`, "
        "test (e) of run 44442459469, #13699)"
    )
    assert imposter_file not in read, (
        "a read made by a DIFFERENT function that merely shares `_label_hits`'s "
        "CODE NAME was attributed to `_label_hits` — the rule compared "
        "`f_code.co_name`, a string, instead of the code object, so any same-named "
        "function anywhere in the process re-opens the false-RED class #13699 is"
    )
    assert in_checkout_stale not in read, (
        "an ambient read of a `.py` file OUTSIDE the population was attributed to "
        "`_label_hits` — the rule has grown a `self.suffix == \".py\"` widening, which "
        "re-admits every ambient `.py` read and is the false-RED class #13699 closes"
    )
    assert read.count(tracked_ambient) == 1, (
        f"a read of a TRACKED file made by ANOTHER FRAME was attributed to "
        f"`_label_hits` as well — it is recorded {read.count(tracked_ambient)} times, "
        "and the shipped rule records it once, from `_label_hits`'s own pass. A rule "
        "of the shape `caller is _LABEL_HITS_CODE or <path is in the population>` "
        "re-admits the whole #13699 class, and the population control's identity "
        "assertion cannot see it because a tracked file is on both sides of that "
        "comparison"
    )
    assert not _population_drift(read), (
        "the recorded population drifted off the tracked set under tortoise/: "
        + ", ".join(str(p) for p in _population_drift(read)[:5])
    )


def test_a_same_thread_read_outside_the_index_is_still_drift(monkeypatch, tmp_path: Path) -> None:
    """Non-vacuity for the frame attribution, which the population control cannot see.

    Attributing reads to one frame is a way to make the population control
    unfalsifiable — record nothing, assert nothing — and
    `test_a_same_thread_ambient_read_is_not_attributed_to_label_hits` does not
    exclude it: it asserts the recorded list is NON-EMPTY and that nothing in it
    drifted, both of which stay true of a recorder that drops every path outside
    the index. A read of a tracked file is not drift, so a recorder that only
    ever records the tracked population passes that test while reporting CLEAN
    for a `_label_hits` that had wandered off it.

    This is the missing direction: a file outside the index that `_label_hits`
    READS ITSELF is still recorded and still reported as drift. The reads are
    driven through `_label_hits`'s own frame (the population it walks is widened
    for the duration of the recording) rather than staged beside it, because a
    staged read is now — correctly — not `_label_hits`'s and would pin nothing
    about the guard against a `_label_hits` that wandered off its population.

    ⛔ TWO stales, one INSIDE the checkout and one OUTSIDE it, because a filter is
    only innocent if you know what it drops. An in-checkout stray alone is
    defeated by the most natural wrong reading of the CI red this whole change
    answers — "the reaper reads `/proc`, so bound the read to the checkout" —
    which is `self.is_relative_to(REPO)`: it keeps the in-checkout stray and
    drops every `/proc/<pid>/stat` read, i.e. exactly the class #13699 is. That
    mutant passed 48/48 before the out-of-checkout stale existed. Frame
    attribution keeps both; a containment filter keeps one and REDS here.
    """
    inside_checkout = REPO / "tests" / "test_substrate_map.py"
    #: A REAL file outside the checkout, so the read succeeds and the read the arm
    #: stages is the read `_label_hits` performs — a nonexistent path would be
    #: recorded by the spy but `_label_hits` would raise its `OSError` state error
    #: on the way out, and the assertion this arm exists to make would never run.
    outside_checkout = tmp_path / "an-untracked-out-of-checkout-read.txt"
    outside_checkout.write_text(
        "read by `_label_hits` through the widened population\n", encoding="utf-8"
    )
    real_population = _tracked_files_under
    assert inside_checkout not in real_population(_TRACKED_DIR), (
        "the fixture file is already in the tracked population, so it cannot "
        "stand in for a read that has wandered off it"
    )
    assert not outside_checkout.is_relative_to(REPO), (
        "the out-of-checkout stale is inside the checkout, so it cannot pin the "
        "containment-filter direction this arm exists for"
    )

    def _widened(rel: str) -> list[Path]:
        #: ⛔ Widened for `_label_hits`'s OWN call and for nothing else. If the
        #: widening were unconditional, it would also be visible to the RECORDER —
        #: so a recorder that derived its own view of the population
        #: (`if self in set(_tracked_files_under(_TRACKED_DIR)): read.append(self)`,
        #: or the same set precomputed beside the spy) would count the stales as
        #: tracked, record them, and pass this arm while silently dropping exactly
        #: the reads the arm exists to make visible. Measured before this scoping:
        #: that mutant passed 48/48. Scoped by FRAME, `_label_hits` sees both
        #: stales (so it really reads them) and a population-filtering recorder
        #: does not (so it drops them and this arm REDS).
        if sys._getframe(1).f_code is not _LABEL_HITS_CODE:
            return real_population(rel)
        return [*real_population(rel), inside_checkout, outside_checkout]

    #: Patch the NAME `_label_hits` resolves, for the recording only: the read of
    #: `inside_checkout` must come from `_label_hits`'s own frame, or the attribution rule
    #: (correctly) refuses it and this control pins nothing.
    with monkeypatch.context() as inside:
        inside.setattr(sys.modules[__name__], "_tracked_files_under", _widened)
        #: ⛔ THE SCOPING IS LOAD-BEARING AND PINNED HERE. Called from THIS frame
        #: (not `_label_hits`'s), the population must be the REAL one — `_widened`
        #: must not be visible to any caller that is not `_label_hits` itself.
        #: ⛔ BOTH stales are checked in ONE assertion, because they sit under the SAME
        #: frame guard: a second `assert` on the other path could never fire first and
        #: would be a vacuous assertion, which this file bars.
        leaked = [
            p for p in (inside_checkout, outside_checkout)
            if p in _tracked_files_under(_TRACKED_DIR)
        ]
        assert not leaked, (
            f"the widening leaks outside `_label_hits`'s frame ({leaked}), so any "
            "caller deriving its own view of the population would see the stale as "
            "tracked. ⛔ THIS ASSERTION IS THE ONLY CATCHER: `_population_drift` runs "
            "AFTER this patch window closes, so the leak cannot reach it and the "
            "`drifted ==` assertion below is satisfied under the leak — measured: "
            "delete the frame scoping AND this assertion and the file is 48 passed "
            "with the widening unconditional"
        )
        read = _label_hits_reads(monkeypatch)

    drifted = _population_drift(read)
    assert drifted == sorted({inside_checkout, outside_checkout}), drifted


def test_an_index_git_that_cannot_answer_is_a_state_error_not_an_empty_population(
    monkeypatch,
) -> None:
    """Fails if a broken git silently narrows the population to nothing.

    Reachable: exit 128 (outside a work tree, a corrupt index, a permissions
    fault). An empty population would make every `:Document` figure compare 0
    against 0 and report CLEAN, which is the fail-open this whole module is
    written against — so the read must raise the state error (exit 2) instead.
    """
    monkeypatch.setattr(
        smc.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 128, "", "fatal: not a git repository"),
    )
    with pytest.raises(SystemExit) as excinfo:
        _tracked_files_under(_TRACKED_DIR)
    assert excinfo.value.code == 2, (
        f"a git that cannot enumerate the population is a state error (2); got "
        f"{excinfo.value.code!r}"
    )


def test_a_leaf_row_that_imports_internally_is_drift() -> None:
    """Fails if §5 can call a module a `*leaf*` while it imports `tortoise/` code.

    Reachable, and it WAS the shipped state (#5086 review cycle 5, P2 — the half
    of finding 3 the inbound-count fix left behind): the interface map's `depends
    on` column said `*leaf*` for `vet_gate.py` while that file opens with a
    module-level `from . import value_gate` (`vet_gate.py:150`). Every other row
    lists the modules it depends on, so the `*leaf*` cells are the only ones
    asserting EMPTINESS — and emptiness is what a lane plans a rebase on.

    Three things are pinned, and each fails on a state that was real or is one
    edit away: (a) the shipped document has no such row; (b) restoring the
    pre-fix cell (`*leaf*` beside `vet_gate.py`) reds with that module named — on
    the pre-fix document this IS the shipped text, so the check reds there; (c)
    a document whose `*leaf*` cells have all been renamed reports that it is
    measuring nothing, rather than passing over an empty set.
    """
    doc = _doc()
    assert smc.check_leaf_rows(doc) == [], smc.check_leaf_rows(doc)

    drifted = doc.replace("| `vet_gate.py` | `value_gate` |", "| `vet_gate.py` | *leaf* |")
    assert drifted != doc, (
        "the substitution anchor is gone — the `vet_gate.py` row no longer reads "
        "`value_gate` in its `depends on` cell, so update this control's anchor "
        "(and re-check §5) rather than deleting the control"
    )
    problems = smc.check_leaf_rows(drifted)
    assert any("vet_gate.py" in p and "value_gate" in p for p in problems), (
        f"§5 calling `vet_gate.py` a *leaf* must be drift, naming the import it "
        f"hides; got: {problems}"
    )

    emptied = doc.replace("| *leaf* |", "| nothing |")
    assert emptied != doc, "§5 has no `*leaf*` cell to rename — see (a)"
    problems = smc.check_leaf_rows(emptied)
    assert any("no `*leaf*` depends-on row" in p for p in problems), (
        "a document with no `*leaf*` row must report that the check is measuring "
        f"nothing, not pass over an empty set; got: {problems}"
    )


def test_a_module_scope_try_wrapped_internal_import_is_not_a_leaf(tmp_path: Path) -> None:
    """Fails if "module level" means "a direct child of the module body".

    Reachable: `try: from .security import redact_error / except ImportError: ...`
    at module scope RUNS at import time and creates exactly the cycle the `*leaf*`
    cell denies, but it is an `ast.Try` at `body`, so a walk over `tree.body`'s
    direct `Import`/`ImportFrom` children never saw it and reported the module as
    a leaf — a false CLEAN on the property the map calls load-bearing
    ("emptiness is what a lane plans a rebase on"). The same holds for a
    module-scope `if` that is not the `TYPE_CHECKING` guard, and for `with`.

    The negative half is as load-bearing as the positive one: a
    `TYPE_CHECKING` block and an in-function import must stay exempt, because
    neither runs at import time — that is how `source_identity` and `quota`
    deliberately break their cycles, and the shipped tree is CLEAN on that
    reading (#5086 review P3, cycle 6).
    """
    module = tmp_path / "wrapped.py"
    module.write_text(
        "from __future__ import annotations\n"
        "try:\n"
        "    from . import security\n"
        "except ImportError:\n"
        "    security = None\n"
        "if True:\n"
        "    from . import value_gate\n"
        "if TYPE_CHECKING:\n"
        "    from . import entities\n"
        "if typing.TYPE_CHECKING:\n"
        "    from . import edges\n"
        "def lazy():\n"
        "    from . import redact\n",
        encoding="utf-8",
    )
    imports = smc._module_level_internal_imports(module)
    assert imports == [".security", ".value_gate"], imports

    clean = tmp_path / "clean.py"
    clean.write_text(
        "from __future__ import annotations\n"
        "import json\n"
        "if TYPE_CHECKING:\n"
        "    from . import entities\n"
        "def lazy():\n"
        "    from tortoise import projection\n",
        encoding="utf-8",
    )
    assert smc._module_level_internal_imports(clean) == []


def test_a_class_body_loop_body_or_type_checking_else_import_is_not_a_leaf(
    tmp_path: Path,
) -> None:
    """Fails if "module level" stops at the block types cycle 7 added.

    Reachable: every construct below is a BLOCK the language reference §4.1
    defines as "a piece of Python program text that is executed as a unit" — a
    `class` body, a `for`/`while` body, a `match` case body, and the `else:` arm
    of an `if TYPE_CHECKING:` guard (which runs precisely because the guard's
    body does not). Each executes at import time and each returned `[]` before
    the fix, so the control is reachable rather than vacuous: a module-scope
    `class C: from . import x` creates exactly the cycle the `*leaf*` cell
    denies, and the guard reported the file as a leaf.

    The negative half is as load-bearing: `def` bodies and the `TYPE_CHECKING`
    body stay exempt — that is how `source_identity` and `quota` deliberately
    break their cycles, and the shipped tree is CLEAN on that reading (#5086
    review P3, cycle 7).
    """
    module = tmp_path / "blocks.py"
    module.write_text(
        "from __future__ import annotations\n"
        "class C:\n"
        "    from . import from_class_body\n"
        "for _i in range(1):\n"
        "    from . import from_for_body\n"
        "while False:\n"
        "    from . import from_while_body\n"
        "match 1:\n"
        "    case 1:\n"
        "        from . import from_match_case\n"
        "if TYPE_CHECKING:\n"
        "    from . import exempt_from_guard_body\n"
        "else:\n"
        "    from . import from_guard_else\n"
        "def lazy():\n"
        "    from . import exempt_from_function\n",
        encoding="utf-8",
    )
    imports = smc._module_level_internal_imports(module)
    assert imports == [
        ".from_class_body",
        ".from_for_body",
        ".from_guard_else",
        ".from_match_case",
        ".from_while_body",
    ], imports

    clean = tmp_path / "clean_blocks.py"
    clean.write_text(
        "from __future__ import annotations\n"
        "if TYPE_CHECKING:\n"
        "    from . import entities\n"
        "class C:\n"
        "    def method(self):\n"
        "        from tortoise import projection\n"
        "for _i in range(1):\n"
        "    def inner():\n"
        "        from . import redact\n",
        encoding="utf-8",
    )
    assert smc._module_level_internal_imports(clean) == []


def test_an_unreadable_tracked_file_is_a_state_error_not_a_narrower_count(
    monkeypatch,
) -> None:
    """Fails if a tracked file that cannot be READ silently shrinks the count.

    Reachable: a tracked file deleted from the working tree, or one blocked by
    permissions. Dropping it narrows the population, so §5's figure is then
    compared against a smaller tree — a *false red* ("the tree has 34 lines")
    against a correct document, with the cause invisible. A measurement input
    that cannot be read is the state error this tool already defines for the
    ancestry probe, so it must exit 2 instead (#5086 review P3, cycle 5).
    """
    target = _tracked_files_under(_TRACKED_DIR)[0]
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)
    with pytest.raises(SystemExit) as excinfo:
        _label_hits()
    assert excinfo.value.code == 2, (
        f"an unreadable measurement input is a state error (2), never a quietly "
        f"narrower population; got {excinfo.value.code!r}"
    )


def test_a_tracked_non_text_file_under_tortoise_is_a_stated_state_error(
    monkeypatch,
) -> None:
    """Fails if a non-text tracked file is silently EXCLUDED from the population.

    Reachable: a `.pyc` or any binary checked in under `tortoise/`. It may carry
    the literal bytes `:Document`, so excluding it narrows the population the
    figure is stated in — the same false-CLEAN class as the `.py`-only walk,
    arriving by a different door. There are zero such files at this head (all
    287 tracked paths under `tortoise/` decode as UTF-8), so the arm cannot fire
    today; it exists so that adding one is a decision, not a silent subtraction.
    """
    target = _tracked_files_under(_TRACKED_DIR)[0]
    real_read_text = Path.read_text

    def _binary(self, *args, **kwargs):
        if self == target:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _binary)
    with pytest.raises(SystemExit) as excinfo:
        _label_hits()
    assert excinfo.value.code == 2, (
        f"a non-text tracked file must be a stated state error (2), not a silent "
        f"exclusion; got {excinfo.value.code!r}"
    )


def test_the_shipped_guard_refuses_with_the_STATE_ERROR_code_not_drift() -> None:
    """Fails if the #5128 refusal exits 1 — this tool's DRIFT code.

    Reachable: the Apple CLT `python3` (3.9.6) that #5128 was filed from. With
    `raise SystemExit(<message>)` CPython exits **1**, so `--check` on an old
    interpreter reports *the document and the tree disagree* about a document it
    never read — a wrong instruction, and the collision is invisible because the
    stderr text is still attributable. An old interpreter is the same class as a
    missing object: this checkout cannot answer the question, so it is 2.
    """
    source = (REPO / "tools" / "substrate_map_check.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    guards = [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and "version_info" in ast.unparse(node.test)
    ]
    assert len(guards) == 1, f"expected exactly one interpreter guard, found {len(guards)}"
    guard = guards[0]
    exits = [
        node
        for node in ast.walk(guard)
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
    ]
    assert len(exits) == 1, f"the guard must raise exactly once, found {len(exits)}"
    code = exits[0].exc.args[0]
    assert isinstance(code, ast.Constant) and code.value == 2, (
        "the interpreter guard must exit 2 (state error) — exiting 1 collides "
        "with this tool's `drifted` code; got "
        f"{ast.unparse(exits[0].exc) if exits else 'nothing'}"
    )


def test_the_document_label_prose_count_is_the_LINE_count() -> None:
    """Fails if §5's `:Document` figure is a FILE count wearing a line's name.

    Reachable — and it WAS the shipped state: §5 read *":Document occurs on **17**
    lines under `tortoise/` at `4f68a2aa7`"*, but 17 is `git grep -l`'s FILE count;
    `git grep -n` (`git grep -c` too — "the number of matching lines", per the
    git-grep manual) counts **55** LINES at exactly that commit. The number is
    load-bearing: it is the evidence §5 records for the decision NOT to
    regex-check the label, so it is the number a reader re-examining that
    decision quotes — and it was wrong by 3x.

    The figure is pinned to the TREE, not to `4f68a2aa7`, because that is what §5
    claims it is: population = every tracked file under `tortoise/`. It has since
    moved to the figure §5 states, in ten moves, one per workstream:
    `cache_eviction.py:956` (the #10976 census's note on why labels do not partition
    the node set), #8447's ingest door (`tortoise/ingest.py`, the
    `REFUSED_NOT_FOUND` enum docstring), #11729's runtime-label writers
    (`tortoise/hosted_backup.py` — a file the population had not previously reached,
    carrying no `:Document` mention at `4f68a2aa7`; its added mentions are the
    dump-and-restore prose about pre-D10 artifacts), #11682's own
    `tortoise/search_engine.py:3544` corpus-join comment (one line, an existing
    file; the block opens at `:3542` — re-measured at this head, because the
    `:2107`/`:2109` this sentence used to carry was true only at
    `d06c001ff9` and had drifted since, and so had the `:3414`/`:3413` pair a later
    re-measure left in one copy only; ⛔ and AGAIN at #14796's round 8 — +29 lines
    (22 for F1's two `SearchResult` fields and their `to_dict()` emit, then 7 for
    that round's comment corrections, all above this block) — `3512`→`3544`,
    `3510`→`3542` (+29 there, then +3 at `#15136`'s `search_engine.py` insert), re-cut in
    `docs/architecture/SUBSTRATE-REBUILD-MAP.md` §5 in the same commit, because
    this docstring is §5's hand-maintained second copy and the two must state the
    same addresses), #12015's edge-vector prose — three lines in
    that same `hosted_backup.py` bound plus one in `tortoise/cache_projection.py`
    (another file the population had not previously reached) — and **#11928**'s
    three lines in `tortoise/live.py:1390` and `:1400` and
    `tortoise/why.py:200` (`live.KIND_PROPERTIES`' scope note, `kind_expression`'s
    docstring, `_entity_label`'s record of the derived map) — the first move whose
    point is a WIDENING rather than a retirement — and **#12434**'s `:Document`
    retirement prose in `tortoise/mcp_server.py:4657`, the seventh, whose point IS
    a retirement — and **#12915**'s (`#4282` Phase 2, lane B) `record_decision`
    docstring at `tortoise/sdk.py:38395` and `_file_human_approval`'s `:38437`
    (the `:4382` address both copies carried is DELETED, as are `:36687,36718` in the document's copy and `:36676,36718` here,
    re-measured: `mcp_server.py:4549` is the `# prop named "error"` comment, the prose is at `:4657`;
    the two `:Document` docstring lines are `:38395` / `:38437` — ⛔ and these four
    addresses are re-derived BY CONTENT at `#15109`, not by adding a constant: this
    copy had been left at `:38311` / `:38353` and `:1371` / `:1381`, i.e. four lines
    and nineteen lines off, because a previous round added only `#15076`'s `+34` to
    the numbers the document carried and missed `#15136`'s `+4` `sdk.py` insert (and
    never re-derived the `live.py` pair at all).
    `test_the_move_lists_second_copy_cites_the_lines_that_carry_document` pins all
    four by content AND by address, so this copy can no longer rot silently while
    the document's copy stays graded), the eighth, whose `Args:` block for
    `artifact_id` names the retired label to state the D10 rule — and **#13447**'s
    `tortoise/derived_embedding.py:3`, the ninth: the seam module's opening paragraph
    spells the five labels it spans, which is prose naming the retired label to state a
    rule about it, in a file this population had not reached before (it lifts the FILE
    count too, like #10976 and #11729) — and **#14592**'s `tortoise/entity_reads.py`, the
    tenth: the REST read layer's `_RELATION_ENDPOINT_NAME` comment names the retired
    label to say why a bare `(:Document {id})` left behind by an interrupted
    `relabel_legacy_documents` must not answer a name from its stored `content`, in a
    file this population had not reached at all, so it lifts the FILE count too. Each move is the mechanism
    working: the census landed, this check reddened, and §5 was re-measured instead
    of the number being quietly widened or the guard loosened.

    ⛔ AND THE TWO `sdk.py` ADDRESSES MOVED AGAIN AT `#15158` (`8b19a3887b`), whose `sdk.py` `+88/−8`
    fold (hunks at `:31909` / `:31923` / `:31964`) sits above both of them. Re-derived BY CONTENT at
    that head — each fragment grepped in `tortoise/sdk.py` and the pin re-anchored on the line that
    carries it, never by adding a constant: `:38315`→`:38395`, `:38357`→`:38437`, and the document's
    copy re-cut in the same commit, because this docstring is §5's hand-maintained second copy and the
    two must state the same addresses. The `live.py` pair is UNMOVED by that fold (`:1390` / `:1400`),
    re-measured rather than assumed — a `+80` that reached them would have been an artefact of assuming
    every cite moved.

    ⛔ THE MOVE LIST IS A SECOND COPY OF §5's NARRATIVE. The three figure pins read
    the four FIGURES, and the address pin below reads the four addresses above — but
    nothing reads this narrative (measured before that pin existed: this docstring
    still said "four moves" while §5 and the tree said five, and 47 tests passed).
    It is updated by hand at the same time as §5, and that is the whole reason it is
    spelled out here with per-file arithmetic rather than summarised: a reader can
    check it against `git grep -c`, which is what caught the stale copy.

    §5's second number is pinned with it: the narrow `\\(\\w*:Document` pattern
    matching **eleven** lines now — the RST literals in `migrate_kinds.py` (the
    pre-D10 shape comment and `relabel_legacy_documents`'s docstring), that same
    `cache_eviction.py:956` comment, the ones in `hosted_backup.py` that name
    the pre-D10 node shape in double-backtick literals, three more that
    #12015 added to that same file naming `MATCH (n:Document)` as the relabel
    walk's scope (a Cypher scope the pattern catches by spelling, not a literal),
    and #14592's two — `entity_reads.py`'s note on a bare `(:Document {id})` left
    by an interrupted relabel and `hosted_api.py`'s on the `(:Document:Source)`
    shape that interrupt produces, both prose rather than RST literals —
    is what makes *"a guard would have needed a hand-maintained
    allowlist"* a measurement rather than an assertion, and it has moved with the
    line count. The pin is exact for the same reason the
    first one is: a narrow pattern that starts matching most of the prose is the day
    §5's exclusion argument stops being true, and the honest response is to re-measure
    it, never to widen the assertion. The narrow pattern is still the exception, so
    the argument stands at this head.

    Every statement of the three HEAD figures in §5's measurement sentence is
    read OUT OF THE DOC and compared to `_label_hits()`: `_LABEL_CLAIM` for the bold
    lines/files pair, `_QUOTED_GREP` for the same pair as quoted command output,
    `_NARROW_CLAIM` for the word — each searched inside §5 only and required to
    appear EXACTLY ONCE, so neither a decoy elsewhere in the document nor a second
    statement inside §5 can bind the pin. The sentence's OTHER number pair — "It was
    `55` across `17` when this was first measured at `4f68a2aa7`" — is deliberately
    NOT read by any of them: it is marked as-of a sha, which is this document's
    convention for a figure that must not move, and pinning it would mean
    re-measuring a past commit on every run (and failing in a shallow clone where
    that commit is absent). It was correct when written; a reader re-deriving it
    should run the measurement at the named commit. That anchoring is not theoretical: an
    unanchored `search` binds the first match ANYWHERE, so a decoy
    `still matches **six**` earlier in the doc satisfied the narrow pin while §5
    itself said **seven** (measured, before this pin existed), and `smc._section`
    binds the FIRST copy of its heading, so a duplicate heading above §5 could do
    the same — hence the heading-count assertion. The literal pin below is then the
    doc-independent backstop.
    """
    doc = _doc()
    heading = "## 5. The interface map — what changes hands"
    copies = doc.count(heading)
    assert copies, (
        "§5's heading `## 5. The interface map — what changes hands` is MISSING — "
        "these pins anchor to it, so restore it rather than falling back to a "
        "whole-document search"
    )
    assert copies == 1, (
        f"the document carries {copies} copies of §5's heading — `_section` binds "
        "the FIRST, so a duplicate heading above the real §5 would let these pins "
        "read a different section; keep one heading"
    )
    section = smc._section(doc, heading)
    assert section.strip(), (
        "§5's heading is present but §5 has NO BODY after it — these pins read "
        "that section, so restore its contents rather than re-stating the heading"
    )
    match = _LABEL_CLAIM.search(section)
    assert match, (
        "§5's `:Document` measurement sentence is gone or was reworded — re-measure "
        "it rather than dropping it; the no-regex-check decision rests on it"
    )
    assert len(_LABEL_CLAIM.findall(section)) == 1, (
        "§5 now states the line/file count MORE THAN ONCE inside the anchored section "
        "— `search` binds the first, so a second statement is drift this pin would "
        "silently read past; keep one statement, or pin each one"
    )
    # ── The paragraph, verbatim ───────────────────────────────────────────────
    # Everything about "one population, one reproducible command pair, nothing else" is
    # enforced by ONE anchored match on the sentence's canonical form (see
    # `_MEASUREMENT_TEMPLATE`): only the four figures are free, so no second population,
    # third command, dotted filename, differently-cased word or prose scope phrase can be
    # inserted without the match failing.
    paragraph = _measurement_paragraph().search(section)
    assert paragraph, (
        "§5's `⚠️ **The claim …**` line and the `:Document` measurement sentence it leads "
        "into are gone or were reworded — this pin reads them VERBATIM, with only the four "
        "figures free. Re-measure the tree, then update §5's paragraph and "
        "`_MEASUREMENT_TEMPLATE` together; do not paraphrase it, because a paraphrase is "
        "where a second population hides"
    )
    # The match must BEGIN a paragraph. A `search` can always be preceded by text, so the
    # literal alone pins the span only where it starts; a prefix on the same line as the
    # span's first character is outside it and would be unread — measured GREEN at the head
    # before this guard existed: `For `tests/`: ⚠️ **The claim "`:Document` is not minted" …`
    # with the figures left correct (43 passed), stating the `tortoise/` figure over a
    # population several times larger.
    before = section[: paragraph.start()]
    assert paragraph.start() == 0 or before.endswith("\n\n"), (
        "§5's `:Document` claim does not begin a paragraph — this pin matches it from "
        "`⚠️ **The claim` through the measurement sentence and requires that span to start "
        "a paragraph, so a second population or a scope phrase placed in front of it REDS "
        "instead of being skipped by `search`. Put the claim on its own paragraph, or "
        "extend the template and re-measure"
    )
    claimed_lines, claimed_files, quoted_lines, quoted_files = (
        int(group) for group in paragraph.groups()
    )
    lines, files, narrow = _label_hits()
    assert (claimed_lines, claimed_files) == (lines, files), (
        f"§5 claims {claimed_lines} lines across {claimed_files} files; the tree has "
        f"{lines} lines across {files} files — re-measure the claim (§5)"
    )
    assert (quoted_lines, quoted_files) == (lines, files), (
        f"§5's quoted `git grep` output claims {quoted_lines} lines / {quoted_files} files, "
        f"and the tree has {lines} / {files} — re-measure the quote (§5)"
    )
    quoted = _QUOTED_GREP.findall(section)
    assert quoted, (
        "§5 no longer quotes its `git grep` output in the pinned shape. The quote "
        "must read exactly, in §5's body: the line "
        "`git grep -n ':Document' -- tortoise/` → N lines, then on the next line "
        "`git grep -l ':Document' -- tortoise/` → N files. The arrow must be `→`, "
        "both commands must keep the `-- tortoise/` pathspec, and each stays on its "
        "own line — those are part of the pinned text, not formatting. Re-measure and "
        "restore it; do not drop the quote"
    )
    assert len(quoted) == 1, (
        f"§5 quotes its `git grep` output {len(quoted)} times inside the anchored "
        "section — this pin wants exactly one restatement, so a second cannot drift "
        "unnoticed; keep one, or pin each one"
    )
    assert tuple(int(n) for n in quoted[0]) == (lines, files), (
        f"§5's quoted `git grep` output says {quoted[0][0]} lines / {quoted[0][1]} "
        f"files; the tree has {lines} lines across {files} files — re-measure the "
        "quote too: it states the same measurement, and it used to be unpinned"
    )
    narrow_claim = _NARROW_CLAIM.search(section)
    assert narrow_claim, (
        "§5's narrow `\\(\\w*:Document` sentence is gone or was reworded — re-measure "
        "it rather than dropping it; the exclusion argument rests on it"
    )
    assert len(_NARROW_CLAIM.findall(section)) == 1, (
        "§5 now states the narrow count MORE THAN ONCE inside the anchored section — "
        "`search` binds the first, so a second statement is drift that this pin would "
        "silently read past; keep one statement, or pin each one"
    )
    word = narrow_claim.group(1).lower()
    # Pin the PATTERN the six is a count OF, IN THE SAME SPAN as the six: `section.count(...)
    # == 1` passed a document that ADDED a second, looser pattern to the same clause
    # (measured: `(`\\(\\w*:Document`, or as a bare `:Document`)` left 43 green), and
    # pinning the phrase and the pattern in SEPARATE searches still passed a decoy — an
    # earlier copy of the phrase bound the right pattern while the sentence carrying the
    # six named one matching zero lines (measured: 43 passed). One anchored span fixes
    # both: the phrase, the pattern and the bold word must come from the same sentence.
    #
    # This is also why the decoy family cannot come back through the count word: a decoy
    # rich enough to satisfy this span (`one narrow enough … still matches **N**`) is a
    # second `_NARROW_CLAIM`, and that arm already requires exactly one.
    clauses = _NARROW_CLAUSE.findall(section)
    assert clauses, (
        "§5's 'one narrow enough … `(pattern)` … still matches **word**' clause is gone "
        "or was reworded — re-measure it rather than dropping it; the six is the count "
        "FOR the pattern named in that clause"
    )
    assert len(clauses) == 1, (
        f"§5 states the 'one narrow enough … still matches **…**' clause {len(clauses)} "
        "times inside the anchored section — `findall` binds the FIRST, so an earlier "
        "copy could carry the pattern while the clause under the six names a different "
        "one; keep one clause, or pin each one"
    )
    stated_pattern, clause_word = clauses[0]
    assert (stated_pattern, clause_word.lower()) == (_NARROW_PATTERN, word), (
        "§5's narrow clause must name the pattern `"
        f"{_NARROW_PATTERN}` and the count word {word!r} in the SAME sentence; it "
        f"names {stated_pattern!r} / {clause_word!r} — the six is the count FOR THAT "
        "PATTERN, so anything else (a looser pattern, a second one alongside it, or a "
        "phrase copied from another sentence) states evidence for a measurement "
        "nothing takes"
    )
    assert word in _COUNT_WORDS, (
        f"§5 states the narrow count as {word!r}, which is not a count word this pin "
        f"can decode ({', '.join(_COUNT_WORDS)}); the tree measures {narrow} — state "
        "it as a word, or extend _COUNT_WORDS deliberately"
    )
    claimed_narrow = _COUNT_WORDS.index(word) + 1
    assert claimed_narrow == narrow, (
        f"§5 says the narrow `\\(\\w*:Document` pattern still matches "
        f"{claimed_narrow} lines; the tree measures {narrow} — re-measure the claim "
        "(§5), never widen the assertion"
    )
    assert narrow == 11, (
        f"the narrow `\\(\\w*:Document` pattern now matches {narrow} lines, not the 11 "
        "this pin was re-cut against by #14592 (nine at #12015: six at #11729, plus "
        "that workstream's three `MATCH (n:Document)` scope notes; plus #14592's two "
        "prose mentions, the bare `(:Document {id})` a interrupted relabel leaves in "
        "`entity_reads.py` and the `(:Document:Source)` shape `hosted_api.py` names) — "
        "the exclusion argument needs re-measuring (§5), never the assertion widening"
    )


#: The four `:Document` lines §5's move list names, as
#: `(file, line, fragment, statement)`.
#:
#: ⛔ RE-DERIVED AT `#15158` (`8b19a3887b`): that fold's `sdk.py` insert (+88/−8, hunks at `:31909` /
#: `:31923` / `:31964`) is above the two `sdk.py` addresses here and below none of them, so BOTH moved
#: +80 (`38315`→`38395`, `38357`→`38437`) while the `live.py` pair did not — that fold DOES edit
#: `tortoise/live.py` (`7`/`7`), but its hunks are at `:1451` / `:1495`, BELOW both cited lines, so
#: only the pair is unmoved; do not read "the pair is unmoved" as "the file was untouched").
#: Re-anchored by grepping each fragment, not by applying the constant — the uniform +80 is
#: the check, and the `:38395`/`:38437` pair is separated by ORDER (the fragment ` ``:Document`` node).`
#: occurs twice, `record_decision` first) because no per-row fragment can tell those two apart.
#:
#: The move-list docstring above is §5's hand-maintained SECOND COPY — its own words —
#: and, unlike the document's copy, no row graded it. That is how it shipped citing
#: `sdk.py:38311`/`:38353` (both `Args:` lines, four lines above the `:Document` ones)
#: and `live.py:1371,1381` (nineteen lines above), while `test_12184_shifted_cites`
#: was green over the document's then-correct `:38315`/`:38357`/`:1390`/`:1400` (`sdk.py` moved
#: +80 under the first two at `#15158` — see the block above). Pinned BY
#: CONTENT, the way that table grades the document's copy: the number is a claim about
#: a line, so what is checked is the line.
#:
#: `statement` is the phrase the docstring must carry for that ADDRESS, and it is a
#: separate column because a bare `f":{line}"` check cannot tell two mentions apart:
#: `:38395` and `:38437` each occur THREE times in that paragraph (the move-list sentence,
#: the "re-measured" recap, and the `#15158` re-derivation chain), so reverting the
#: move-list mention to `:38311` while leaving the recap intact kept the first version of
#: this pin GREEN. The statement
#: names the mention that belongs to the move, by its owner where the address is
#: abbreviated.
_MOVE_LIST_DOCUMENT_CITES: tuple[tuple[str, int, str, str], ...] = (
    ("tortoise/sdk.py", 38395, "``:Document`` node).", "`tortoise/sdk.py:38395`"),
    ("tortoise/sdk.py", 38437, "``:Document`` node).", "`_file_human_approval`'s `:38437`"),
    ("tortoise/live.py", 1390, "``:Document``/``:Source`` kind read through", "`tortoise/live.py:1390`"),
    ("tortoise/live.py", 1400, "for what a ``:Document``/", "`:1400`"),
)


def test_the_move_lists_second_copy_cites_the_lines_that_carry_document() -> None:
    """Fails if the move list above names a line that does not carry `:Document`.

    Reachable — and it WAS the shipped state at `#15109`: the move list cited
    `tortoise/sdk.py:38311` and `:38353`, which are the `Args:` lines of
    `record_decision` and `_file_human_approval` (the `:Document` lines are four
    below, at `:38315` and `:38357`), and `tortoise/live.py:1371,1381`, which are
    `return f"{alias}.{EPISTEMIC_ID_KEYS[0]}"` and a `#:` line of the same scope note
    that does not name the label (the two `:Document` lines are `:1390` and `:1400`).
    Every suite was green: the document's copy is graded by
    `test_12184_shifted_cites`, this file's copy by nothing, and this very docstring's
    own text says the two "must state the same addresses".

    The STATEMENT arm grades the mention, not just the number: a first cut asserted
    only `f":{line}" in docstring` and stayed GREEN when the move-list mention was
    reverted to `:38311`, because the recap below still carried `:38315` — the pair is
    named twice by design. A review measured that, and the arm below closes it.

    A reader re-examining the no-regex-check decision follows these pointers as the
    evidence for the population it counts, so a wrong one sends them to prose that
    does not mention the label at all — the `#14063` class, in the copy nobody read.
    Re-derive by CONTENT (grep the fragment, re-anchor on the line that carries it),
    never by adding a constant to the old number: that arithmetic is what produced
    the four-line miss (this copy took `#15076`'s `+34` but not `#15136`'s `+4`).
    """
    docstring = test_the_document_label_prose_count_is_the_LINE_count.__doc__ or ""
    assert "eighth" in docstring, (
        "§5's move-list docstring is gone or was rewritten — this pin reads it; "
        "re-state the move list rather than deleting it"
    )
    for path, line, fragment, statement in _MOVE_LIST_DOCUMENT_CITES:
        mentions = docstring.count(f":{line}")
        assert statement in docstring, (
            f"the move list no longer states {statement} for `{path}:{line}` — the "
            "ADDRESS the move belongs to must be named; a bare "
            f"`:{line}` check cannot see this, because the paragraph names that "
            f"number {mentions}x. Re-state the address rather than dropping it, or "
            "move this table in the same commit"
        )
        text = (REPO / path).read_text(encoding="utf-8").splitlines()
        assert line <= len(text), (
            f"the move list cites `{path}:{line}`, but that file has only "
            f"{len(text)} lines"
        )
        assert fragment in text[line - 1], (
            f"the move list cites `{path}:{line}` for {fragment!r}, but that line is "
            f"{text[line - 1].strip()[:90]!r} — re-measure the pointer by CONTENT and "
            "fix BOTH copies (§5 and this docstring), never add a constant to the "
            "old number"
        )


#: The prefixes a second population has been measured in FRONT of the pinned span while the
#: pin stayed green — two inside the sentence, one on the same line as its first character.
#: Each keeps the figures correct and adds nothing but a scope phrase, which is exactly what
#: a suffix match cannot see.
_MEASURED_PREFIXES = (
    # inside the sentence, before `:Document`
    (
        "and the reason is measured: `:Document` occurs on",
        "and the reason is measured: in `tests/`, `:Document` occurs on",
    ),
    # the same slot, spelled as a scope for the measurement itself
    (
        "and the reason is measured: `:Document` occurs on",
        "and the reason is measured over `tests/`: `:Document` occurs on",
    ),
    # in front of the span's first character, on the same line
    ("⚠️ **The claim", "For `tests/`: ⚠️ **The claim"),
    # a scope phrase on its own line above the span: the line anchor alone admits it, so
    # this is the case ONLY the paragraph boundary catches.
    ("\n\n⚠️ **The claim", "\n\nin `tests/`:\n⚠️ **The claim"),
)


@pytest.mark.parametrize("before_span,with_prefix", _MEASURED_PREFIXES)
def test_a_second_population_in_FRONT_of_the_pinned_span_is_read(
    monkeypatch, before_span: str, with_prefix: str
) -> None:
    """Fails if the pin can be satisfied by a SUFFIX of §5's claim paragraph.

    Reachable — this WAS the shipped state at `4323344f32`: `_MEASUREMENT_TEMPLATE` began at
    `:Document`, so a population named in front of it (`… measured over `tests/`: `:Document`
    occurs on the bold figure …`) satisfied the pin and left 43 passed while the sentence stated
    the `tortoise/` figure over `tests/` — the false PASS the verbatim template was cut to
    stop, reached from the other side of the span. Each prefix below was measured GREEN there
    and RED at this head.
    """
    doc = _doc()
    assert doc.count(before_span) == 1, "the shipped paragraph no longer contains this span"
    mutated = doc.replace(before_span, with_prefix)
    monkeypatch.setattr(sys.modules[__name__], "_doc", lambda: mutated)
    with pytest.raises(AssertionError, match=r"does not begin a paragraph|gone or were reworded"):
        test_the_document_label_prose_count_is_the_LINE_count()


#: A `cache_eviction.py:<n>` pointer, and the window after it searched for the commit a
#: HISTORICAL pointer names. The distinction is the one a reader makes: a citation that
#: says where the prose is NOW is a claim about this head and is checked against the tree;
#: a citation that names the commit it was true at points at HISTORY and is deliberately
#: not checked (that is the convention docs and `git blame` readers already use — the
#: remedy for a citation that must not move is to pin it to a sha, not to update it
#: forever). §5 keeps the strict rule (see the pin below): only this file's docstrings,
#: which legitimately RECITE the moves, get the exemption.
_CACHE_EVICTION_POINTER = re.compile(r"cache_eviction\.py:(\d+)")
_HISTORICAL_WINDOW = 60
_COMMIT_AFTER_POINTER = re.compile(r"\bat\s+`[0-9a-f]{7,40}`")


def _current_citations(text: str, *, allow_historical: bool = True) -> set[int]:
    """The `cache_eviction.py:<n>` line numbers *text* cites as claims about THIS head.

    Fails-closed the way the pin does: a pointer is only excused as historical when a
    commit sha follows it within `_HISTORICAL_WINDOW` characters, so adding prose cannot
    silently exempt a pointer unless it also names the commit the pointer was true at.
    """
    cited: set[int] = set()
    for match in _CACHE_EVICTION_POINTER.finditer(text):
        if allow_historical:
            tail = text[match.end():match.end() + _HISTORICAL_WINDOW]
            if _COMMIT_AFTER_POINTER.search(tail):
                continue
        cited.add(int(match.group(1)))
    return cited


def _docstrings_in_this_file() -> list[str]:
    """Every docstring in this module, so a pin can read the file's own citations."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    found = [ast.get_docstring(tree) or ""]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(ast.get_docstring(node) or "")
    return found


def _prose_citations() -> dict[str, set[int]]:
    """The current-head `cache_eviction.py:<n>` pointers, per population that carries one.

    TWO populations, because ONE measurement was stated twice and the two halves drifted:
    §5 (already pinned) and this file's own docstrings (NOT pinned, which is how the
    shipped state happened — `8b4297afa2c8` moved the `:Document` line 870 → 894 and
    re-measured only the markdown). The defect is not the number: it is that a pointer
    nobody re-reads is decoration, so the population that can carry one is pinned too.
    """
    return {
        "§5": _current_citations(_doc(), allow_historical=False),
        "this file's docstrings": set().union(
            *(_current_citations(text) for text in _docstrings_in_this_file())),
    }


def test_the_docstring_pointer_pins_both_halves_of_the_one_measurement() -> None:
    """Fails if this file's own `cache_eviction.py:<n>` pointer drifts off its prose.

    Reachable — and it WAS the shipped state at `8b4297afa2c8`: that commit added 24 net
    lines above the `:Document` comment in `tortoise/cache_eviction.py` and re-measured
    only `docs/architecture/SUBSTRATE-REBUILD-MAP.md` (870 → 894), leaving the same
    number in the two docstrings here. A reader following this file's pointer landed on
    `tortoise/graph_key_restore.py` prose — verbatim the failure the sibling pin records
    ("§5 cited `cache_eviction.py:611` — correct at `52c15ebca` — and it lands on `)`"),
    open again by a different door because that pin reads `_doc()` and never this file.

    The historical pointers this file recites (each followed by the commit it was true
    at) are deliberately out of scope: they are claims about a past head, and the pin
    asserts the CURRENT ones land on the prose they name.
    """
    source_lines = (REPO / "tortoise" / "cache_eviction.py").read_text(
        encoding="utf-8"
    ).splitlines()
    for where, cited in _prose_citations().items():
        assert cited, (
            f"{where} carries no `cache_eviction.py:<line>` pointer any more — re-state "
            "the evidence pointer rather than dropping it silently"
        )
        for line_no in sorted(cited):
            assert 1 <= line_no <= len(source_lines), (
                f"{where} cites `cache_eviction.py:{line_no}`, but the file has only "
                f"{len(source_lines)} lines"
            )
            assert ":Document" in source_lines[line_no - 1], (
                f"{where} cites `cache_eviction.py:{line_no}` as the `:Document` prose "
                f"line, but that line is {source_lines[line_no - 1]!r} — the pointer "
                f"drifted when lines moved above it; re-measure EVERY place that states "
                f"the pointer (both halves of one measurement), never widen this "
                f"assertion. A pointer that must not move for historical reasons names "
                f"the commit it was true at."
            )


def test_a_historical_pointer_is_excused_only_by_the_commit_it_was_true_at() -> None:
    """Fails if the pointer pin's historical exemption can be claimed by prose alone.

    Reachable: the exemption is what keeps this file's recitation of `611 → 874 → 894`
    from reddening the pin above. If it were a bare `if "at " in text`-style test (or a
    window wide enough to reach an unrelated sha two sentences away), a CURRENT pointer
    could be exempted — and the pin would read as coverage while checking nothing, the
    `:Document`-pointer class that has now drifted twice in this file.
    """
    assert _current_citations("`cache_eviction.py:611`, which was correct at `52c15ebca`") == set()
    assert _current_citations("`cache_eviction.py:894` is the `:Document` line") == {894}
    assert _current_citations("`cache_eviction.py:894` is it", allow_historical=False) == {
        894
    }, "§5 keeps the strict rule: no exemption is available in the document"
    assert _current_citations("`cache_eviction.py:894` (see `52c15ebca`)") == {894}, (
        "a sha that does NOT follow the pointer as `at <sha>` must not excuse it — the "
        "exemption is the commit the pointer was true at, not any sha on the line"
    )


def test_every_cited_line_in_this_section_still_carries_the_prose_it_describes() -> None:
    """Fails if a `cache_eviction.py:<n>` pointer drifts off the line it names.

    Reachable — and it WAS the shipped state: §5 (and this file's docstring) cited
    `cache_eviction.py:611`, which was correct at `52c15ebca` and then became a bare
    `)` when `6e96734e3` ("`__all__` names every public symbol…") added five entries
    to `__all__` ABOVE the comment. The line COUNT was re-measured in that paragraph;
    the pointer was not. A reader re-examining the no-regex-check decision follows
    that pointer as the evidence — and lands on `)`.

    The count pin above cannot catch this: it pins the two counts, not where the
    number came from. This is the same silent-staleness class the PR closed for
    `Pinned by tests/…` citations with
    `test_every_pin_reference_in_ci_selection_names_a_test_that_exists`: a citation
    that names something is checked against the thing it names, or it is decoration.

    A line pointer is a moving target by design, and that is the point — when the
    prose moves, this reds and §5 is re-measured rather than read past.
    """
    doc = _doc()
    cited = sorted(_current_citations(doc, allow_historical=False))
    assert cited, (
        "§5's `cache_eviction.py:<line>` citation is gone — re-state the evidence "
        "pointer rather than dropping it silently"
    )
    source_lines = (REPO / "tortoise" / "cache_eviction.py").read_text(
        encoding="utf-8"
    ).splitlines()
    for line_no in cited:
        assert 1 <= line_no <= len(source_lines), (
            f"§5 cites `cache_eviction.py:{line_no}`, but the file has only "
            f"{len(source_lines)} lines"
        )
        assert ":Document" in source_lines[line_no - 1], (
            f"§5 cites `cache_eviction.py:{line_no}` as the `:Document` prose line, "
            f"but that line is {source_lines[line_no - 1]!r} — the pointer drifted "
            f"when lines moved above it; re-measure the pointer (§5), never widen "
            f"this assertion"
        )


#: §5 introduces some of its evidence with the SYMBOL the line declares:
#: `` `_DOC_RETIRED_KEYS` (`projection/entities.py:2288`) ``. Those pointers rot the
#: same way the `:Document` ones did — and one already had: §5 cited
#: `projection/entities.py:1584` for `_DOC_RETIRED_KEYS`, which was right when the
#: map was cut at `438a8924d1` and is at **2288** at this head, so the citation
#: pointed at an unrelated comment about `_ingestedAtStored`. No pin noticed, because
#: the guard above reads only `cache_eviction.py` citations.
_SYMBOL_POINTER = re.compile(r"`([A-Za-z_][\w.]*)`\s*\(\s*`([\w./-]+\.py):(\d+(?:,\d+)*)`")


def test_every_symbol_citation_in_section5_lands_on_the_symbol_it_names() -> None:
    """Fails if a `` `SYMBOL` (`file:line`) `` citation in §5 points elsewhere.

    Reachable — and it WAS the shipped state: §5's D10 evidence cited
    `projection/entities.py:1584` as `_DOC_RETIRED_KEYS`, whose declaration sat at
    1974 when this pin was written and 2288 at this head (it was 1584 when the map
    was cut; that module has grown since). The citation therefore sent a reader
    re-examining the retirement mechanism to a comment about `_ingestedAtStored` —
    the exact class of stale evidence pointer the `:Document` pin next door closes
    for one file, still open for the rest.

    The rule is the one the document states: a pointer introduced by a symbol must
    land on a line that carries that symbol. Symbols rather than line numbers are
    what the map's own `ENTRY RULE` tells a reader to re-derive, so this asserts the
    locatable claim and leaves the line free to move — as long as the pointer moves
    with it.
    """
    doc = _doc()
    section = smc._section(doc, "### The one interface that must not be broken")
    assert section, "§5's `one interface` subsection is gone — re-state the evidence"
    citations = _SYMBOL_POINTER.findall(section)
    assert len(citations) >= 2, (
        f"§5's evidence now carries {len(citations)} `SYMBOL` (`file:line`) "
        "citation(s); this pin was written against 2 (`_DOC_RETIRED_KEYS` and "
        "`relabel_legacy_documents`) — dropping one is a decision to state, not a "
        "silently narrower check"
    )
    for symbol, relpath, numbers in citations:
        path = REPO / relpath
        if not path.exists():
            path = REPO / "tortoise" / relpath
        assert path.exists(), (
            f"§5 cites `{symbol}` at `{relpath}:{numbers}`, but no such file is in "
            "this checkout"
        )
        source_lines = path.read_text(encoding="utf-8").splitlines()
        for number in numbers.split(","):
            line_no = int(number)
            assert 1 <= line_no <= len(source_lines), (
                f"§5 cites `{symbol}` at `{relpath}:{line_no}`, but {relpath} is "
                f"{len(source_lines)} lines long"
            )
            cited = source_lines[line_no - 1]
            assert symbol in cited, (
                f"§5 cites `{symbol}` at `{relpath}:{line_no}`, but that line is "
                f"{cited.strip()!r} — the pointer drifted when the file grew; "
                "re-measure it (§5), never widen this assertion"
            )


def test_the_summary_line_agrees_with_the_named_holes_section() -> None:
    """Fails if §1's headline count contradicts §8's, as it did when shipped.

    Reachable — and it WAS the shipped state: §1 said the map "describes … four
    named holes", then **one clause later** "no live hole of the two it names".
    The count and the phrase naming the count disagreed inside a sentence pair,
    while §8 (*"The issue body names two holes"*), D5 (*"The hole count went
    2 → 1"*) and the source (#5086's body: WS-B and WS-D are the two workstreams
    no epic references) all say **two**. §1 is the section whose premise is
    *"Everything below that carries a state token was read, not remembered"*, so
    a self-contradicting number there is the one place it cannot be tolerated.

    The check is a CONSISTENCY one (the two sections must agree) rather than a
    pin on `two`: a re-cut at a new `measured_at_commit` may legitimately change
    the count, and when it does both sections must move together.
    """
    doc = _doc()
    summary = re.search(r"(\w+)\s+named holes", smc._section(doc, "## 1."))
    named = re.search(r"names (\w+) holes", smc._section(doc, "## 8."))
    assert summary and named, (summary, named)
    for word in (summary.group(1), named.group(1)):
        assert word in _COUNT_WORDS, f"unparsed hole count {word!r} — the wording moved"
    assert summary.group(1) == named.group(1), (
        f"§1 says {summary.group(1)!r} named holes; §8 says the body names "
        f"{named.group(1)!r} — the two must agree (§8/D5 are the measurement)"
    )


def test_cli_exit_codes() -> None:
    """0 clean · 1 drifted · 2 usage/state — and no arm collapses into another.

    Reachable: the clean arm on the shipped tree, the usage arm on an unknown
    flag, and (in a `fetch-depth: 1` checkout, which is what CI gives the `test`
    job, or on a partial clone whose probe trips the bound) the state arm with 2
    in place of 0. Asserting `0` unconditionally here is what redded this file in
    CI: the clone cannot answer the ancestry question. The drift arm is covered
    by the negative controls above.

    `_ancestry_is_verifiable_here()` is bounded with the tool's own bound, so the
    expectation and the tool cannot disagree about which arm this is; the
    unverified assertion accepts either unverified wording because all carry the
    same token (#5086 review P2, cycle 6; the shallow status-1 arm joined them in
    #10356).
    """
    tool = REPO / "tools" / "substrate_map_check.py"
    clean = subprocess.run(
        [sys.executable, str(tool), "--check"], capture_output=True, text=True
    )
    expected = 0 if _ancestry_is_verifiable_here() else 2
    assert clean.returncode == expected, clean.stdout + clean.stderr
    if expected == 2:
        assert "UNVERIFIED" in clean.stdout, clean.stdout
        assert "cannot be verified here" in clean.stdout, clean.stdout
    usage = subprocess.run(
        [sys.executable, str(tool), "--nonsense"], capture_output=True, text=True
    )
    assert usage.returncode == 2, usage.stdout + usage.stderr

    manifest = subprocess.run(
        [sys.executable, str(tool), "--json"], capture_output=True, text=True
    )
    assert manifest.returncode == expected, manifest.stdout + manifest.stderr
    payload = json.loads(manifest.stdout)
    assert payload["verdict"] == ("CLEAN" if expected == 0 else "UNVERIFIED"), payload
    assert payload["document"] == "docs/architecture/SUBSTRATE-REBUILD-MAP.md"
