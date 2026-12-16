"""Behavioural coverage for the public-repo confidentiality guard (#15919).

One rule decides every case here: **this repository is public, so a document that
discloses company strategy, competitive intelligence, GTM plays or unit economics must
not be committed to it** (`CONTRIBUTING.md` -> "May this be committed to a public
repo?"). `tools/public_repo_hygiene.py` is the mechanism, and these tests grade what it
does rather than how it is built: each case drives the CLI/module entry point and reads
the exit code and the printed block.

Coarse-grained on purpose (`AGENTS.md` -> "Tests prove the product works, at the coarsest
sensible grain"). One test per behaviour:

* refuses a private location and a private frontmatter declaration, with advice;
* publishes ordinary technical documentation, fixture corpora, and explicit overrides;
* refuses a file whose overrides contradict its own private declaration;
* asks the semantic layer (Layer 1.5) only about the candidate set it is scoped to, blocks
  exactly one of its three labels, and fails OPEN on every way the call can fail;
* is clean on the real tree.

The failure that matters for this guard is not a wrong exit code — it is a gate that reads
as protection while protecting nothing (fails open by accident, or refuses nothing). So the
"allows" arms are as load-bearing as the "blocks" arms: a guard that blocks honest work gets
`--no-verify`'d and then protects nothing either.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tools import public_repo_hygiene as guard  # noqa: E402

PRIVATE_DOC = """---
title: "Pricing strategy"
---

# Pricing strategy

Our margin multiple and the comparable we anchored the launch price to.
"""

PUBLIC_DOC = """# Hybrid retrieval

How the RRF fusion between the dense and sparse legs is ranked, and why the
candidate budget is per-leg rather than shared.
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A throwaway checkout: the guard reads files relative to `--root`."""
    return tmp_path


def _write(root: Path, relpath: str, content: str) -> str:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return relpath


def _write_bytes(root: Path, relpath: str, content: bytes) -> str:
    """Write raw bytes — how a NON-UTF-8 file (UTF-16 from a Windows editor) arrives."""
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return relpath


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = guard.main(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _refusal_for(out: str, path: str) -> str:
    """The refusal block for one path — its WHY, without the AX boilerplate every block shares."""
    return out.split(f"── {path}\n", 1)[1].split("── ", 1)[0]


# ── the two things a regex can know: location and a private declaration ──────


def test_a_private_location_or_declaration_is_refused_with_advice(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every refusal explains WHY, WHERE it belongs, and HOW to override.

    The three parts are one behaviour, not three: a refusal that names only the rule is a
    refusal an agent routes around (rename the file, move it a directory over). The
    destination is asserted as the SAME path under the private repo, because that is what
    makes it actionable — and the override hints are asserted because the alternative to a
    documented override is a `--no-verify`."""
    refused = [
        _write(repo, "product/strategy/launch.md", "# Launch sequencing\n"),
        _write(repo, "product/competition/rival.md", "# Rival profile\n"),
        _write(repo, "docs/finance/runway.md", "# Runway\n"),
        _write(repo, "notes/true-cost-basis.md", "# What a write costs us\n"),
        _write(repo, "docs/notes/private.md", "---\naudience: private\n---\n\n# Notes\n"),
        _write(repo, "docs/notes/nda.md", "---\nconfidential: true\n---\n\n# NDA\n"),
        _write(repo, "docs/notes/gtm.md", "---\ntype: gtm\n---\n\n# Motion\n"),
        _write(repo, "docs/notes/commercial.md", "---\ntype: commercial\n---\n\n# Terms\n"),
        # One leading blank line hid the block from the parser and the file was ALLOWED
        # before #15921 review — the same silent bypass a BOM was, one character class over.
        _write(repo, "docs/notes/blank-first.md", "\n---\naudience: private\n---\n\n# Notes\n"),
        # An inline YAML comment is ordinary YAML; leaving it in the scalar made the
        # comparison miss and the file was ALLOWED before #15921 review.
        _write(repo, "docs/notes/commented.md", "---\nconfidential: true  # NDA terms\n---\n"),
        _write(repo, "docs/notes/commented-type.md", "---\ntype: strategy # commercial\n---\n"),
        # A DIRECTORY named for the class is the same private location as a file, and the
        # trailing `*` of the file rule does not cross a separator (measured: allowed).
        _write(repo, "docs/misc/cost-basis/q3.md", "# Q3 cost basis\n"),
        _write(repo, "docs/misc/unit-economics/q3.md", "# Q3 unit economics\n"),
        # Ordinary YAML spellings of the SAME declaration, every one of them ALLOWED before
        # #15921 review: a quoted key, a typed scalar, and a block scalar whose value this
        # parser does not read (refused rather than ignored — the fail-closed direction).
        _write(repo, "docs/notes/quoted-key.md", '---\n"audience": private\n---\n'),
        _write(repo, "docs/notes/quoted-key-sq.md", "---\n'confidential': true\n---\n"),
        _write(repo, "docs/notes/tagged.md", "---\naudience: !!str private\n---\n"),
        _write(repo, "docs/notes/block-scalar.md", "---\naudience: >\n  private\n---\n"),
        # The value on its OWN indented line — `yaml.safe_load` reads these as the
        # declaration they are, and the parser skipped them as "an empty value".
        _write(repo, "docs/notes/indented-value.md", "---\naudience:\n  private\n---\n"),
        _write(repo, "docs/notes/indented-bool.md", "---\nconfidential:\n  true\n---\n"),
        # A flow mapping has no `key:` line at all, so every declaration inside it is
        # invisible to this parser — unreadable rather than skipped.
        _write(repo, "docs/notes/flow.md", "---\n{confidential: true}\n---\n"),
    ]

    code, out, _ = _run(capsys, "--root", str(repo), *refused)

    assert code == 1, out
    assert "⛔ public-repo hygiene" in out
    for path in refused:
        assert f"── {path}" in out, path
        # WHERE TO PUT IT INSTEAD — the private repo mirrors this one's layout.
        assert f"premise-labs/{path}" in out, path
    # HOW TO OVERRIDE — both forms, named in the file the author is editing.
    assert "audience: public" in out
    assert f"# {guard.OVERRIDE_MARKER}" in out
    # WHY — the rule that fired, by the class of document it protects.
    assert "company strategy" in out
    assert "competitive intelligence" in out


def test_ordinary_technical_docs_and_fixture_corpora_are_published(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The guard publishes what the repo exists to publish, plus its own fixture corpora.

    A guard that reds on ordinary architecture docs is worse than none (it gets disabled),
    and a fixture corpus is test data BY CONSTRUCTION: `engineering/experiments/**` holds a
    synthetic `D9-unit-economics.md` written by an invented CFO, which collides with a
    private-document CLASS while disclosing nothing.

    ⚠️ The exemption is the PATH rules only: a fixture may be a strategy document (that is
    what a fixture is), but a file that DECLARES an audience is stating a fact about
    itself, so the frontmatter rules still apply inside a fixture tree — and say so with
    one `audience: public` line, as `test_an_explicit_override_...` pins."""
    allowed = [
        _write(repo, "docs/architecture/STORAGE.md", PUBLIC_DOC),
        _write(repo, "docs/research/2026-09-09-competitor-memory-architecture.md", PUBLIC_DOC),
        _write(repo, "tests/fixtures/cost-basis-sample.md", "# A test fixture\n"),
        _write(repo, "tests/fixtures/unit-economics-sample.md", "# Another fixture\n"),
        _write(repo, "engineering/experiments/E017/documents/D9-unit-economics.md", "# Q3\n"),
        _write(repo, "product/pricing.json", '{"tiers": []}\n'),
    ]

    code, out, err = _run(capsys, "--root", str(repo), *allowed)

    assert code == 0, out + err
    assert "OK" in out


def test_an_explicit_override_publishes_and_never_beats_a_private_declaration(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Overrides work, they need a REASON, and they lose to an explicit private claim.

    An override is a declaration the next reviewer can check, so:
      * `audience: public` in frontmatter  → publishes (the documented markdown form);
      * `# public-repo-ok: <reason>`       → publishes (the code/config form), through the
        comment punctuation a file would actually carry;
      * a marker with an EMPTY reason      → refused: it records a decision nobody made;
      * `audience: public` + `confidential: true` → refused, because publishing is the
        failure a later commit cannot undo."""
    allowed = [
        _write(repo, "docs/drafts/strategy-ish.md", "---\ntype: strategy\naudience: public\n---\n"),
        _write(repo, "docs/notes/marked.md", "# public-repo-ok: mechanism-named survey, no\n"),
        _write(repo, "docs/notes/html-marked.md", "<!-- # public-repo-ok: synthetic fixture -->\n"),
        _write(
            repo,
            "docs/gtm/marked-code.ts",
            "// public-repo-ok: published SDK example\nexport {};\n",
        ),
        # A BINARY at a blocked path, with the marker in its first bytes. `render()` prints
        # `# public-repo-ok:` as the universal escape, and the strict-text-only scan made it
        # unreachable for the one file class that cannot carry frontmatter (#15921 review).
        _write_bytes(
            repo,
            "docs/benchmarks/marked-cost-basis-chart.png",
            b"# public-repo-ok: published benchmark chart\n\x89PNG\x00\x00",
        ),
        # An unrelated key with an indented value must not be read as a declaration: the
        # unreadable-value rule is for GUARD keys, or every `title:` block would refuse.
        _write(
            repo,
            "docs/architecture/blocked-title.md",
            "---\ntitle:\n  A wrapped title\naudience: public\n---\n",
        ),
    ]
    refused = [
        # An empty reason is not an override: the file is graded as if the marker were absent.
        _write(repo, "docs/notes/no-reason.md", "---\ntype: strategy\n---\n# public-repo-ok:\n"),
        # The frontmatter rules reach into a fixture tree; the fixture exemption is PATH-only.
        _write(repo, "tests/fixtures/strategy-fixture.md", "---\ntype: strategy\n---\n# Fixture\n"),
        _write(
            repo,
            "docs/notes/contradiction.md",
            "---\naudience: public\nconfidential: true\n---\n\n# Contradiction\n",
        ),
        # The private declaration also beats a marker, not only the frontmatter override.
        _write(
            repo,
            "docs/notes/declared-private.md",
            "---\naudience: private\n---\n# public-repo-ok: someone tried it\n",
        ),
        # An anchor's plain scalar followed by ANOTHER key with a nested line: only the
        # CONTIGUOUS continuation belongs to the anchor, so `&a confidential` stays a hard
        # declaration and the alias key cannot be downgraded to a marker-liftable UNKNOWN
        # (#16309 review).
        _write(
            repo,
            "docs/notes/anchor-scalar-sibling-key.md",
            "---\nx: &a confidential\nnotes:\n  tags: [docs]\n*a: true\n---\n"
            "# public-repo-ok: harmless\n",
        ),
        # A TAB-indented declaration is a hard private declaration, not a marker-liftable
        # UNKNOWN: `origin/main` refused it hard (#16309 review).
        _write(
            repo,
            "docs/notes/tab-indented-declaration.md",
            "---\n\tconfidential: true\n---\n# public-repo-ok: harmless\n",
        ),
        # A binary named for a private class with NO marker: the path rule still applies.
        _write_bytes(
            repo,
            "docs/benchmarks/cost-basis-chart.png",
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
        ),
    ]

    code_allowed, out_allowed, _ = _run(capsys, "--root", str(repo), *allowed)
    assert code_allowed == 0, out_allowed

    code_refused, out_refused, _ = _run(capsys, "--root", str(repo), *refused)
    assert code_refused == 1, out_refused
    assert out_refused.count("── ") == len(refused)
    assert "confidential: true" in out_refused


def test_a_value_on_the_following_indented_line_is_read(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A declaration written on the line BELOW its key is still a declaration.

    `yaml.safe_load` reads `confidential:\n  true` as `True`, and the parser read every
    indented line as "not a key" — so the value parsed to `""` and the
    private-declaration arm never fired while the document published. The same applies to
    the three other ways the value lands on that line: a comment-only inline value, a
    comment line between, and a bare tag (`audience: !!str`).

    Reading it makes it a REAL declaration, so the marker arm cannot lift it (#15929
    review: `confidential:\n  true` plus a stale `public-repo-ok` published, while the
    inline twin `confidential: true` plus the same marker was refused). What the parser
    still cannot reduce — a nested mapping, a sequence, a multi-line folded block, a flow
    collection — is refused as unreadable rather than read as "no declaration", and the
    flow sentinel is not spoofable from the document's own key namespace."""
    # Read as the declaration it is: refused, and named as a private declaration (so no
    # marker lifts it — the `declared-private` sibling above pins that half).
    declared = [
        _write(repo, "docs/notes/indented-value.md", "---\naudience:\n  private\n---\n"),
        _write(repo, "docs/notes/indented-bool.md", "---\nconfidential:\n  true\n---\n"),
        _write(
            repo,
            "docs/notes/indented-trailing-comment.md",
            "---\nconfidential:  # do not publish\n  true\n---\n",
        ),
        _write(
            repo, "docs/notes/indented-comment-line.md", "---\naudience:\n# note\n  private\n---\n"
        ),
        _write(repo, "docs/notes/indented-tag.md", "---\naudience: !!str\n  private\n---\n"),
        _write(repo, "docs/notes/indented-block-scalar.md", "---\naudience: >\n  private\n---\n"),
        _write(
            repo,
            "docs/notes/indented-declared-private.md",
            "---\nconfidential:\n  true\n---\n# public-repo-ok: stale template marker\n",
        ),
        # The WHOLE block indented: valid YAML for the same mapping, and every line was
        # skipped as "the block below a key" (#15929 review).
        _write(repo, "docs/notes/indented-root.md", "---\n  audience: private\n---\n"),
        # A declaration in a form the parser cannot read, beside an `audience: public` in the
        # same file: PRECEDENCE says the private side wins, so this must not publish just
        # because the readable half says public (#15929 review).
        _write(
            repo,
            "docs/notes/flow-private-with-public.md",
            "---\naudience: public\n{confidential: true}\n---\n",
        ),
    ]
    # A block the parser cannot reduce stays REFUSED — and a flow collection cannot be
    # cleared by a key the document invents in the sentinel's old namespace.
    unreadable = [
        _write(repo, "docs/notes/indented-mapping.md", "---\naudience:\n  owner: x\n---\n"),
        _write(repo, "docs/notes/indented-sequence.md", "---\ntype:\n  - strategy\n---\n"),
        _write(
            repo,
            "docs/notes/indented-multiline.md",
            "---\naudience: >\n  a folded paragraph\n  of prose\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-spoof.md",
            "---\n{confidential: true}\n__flow_mapping__:\n---\n",
        ),
    ]
    # Honest writing keeps publishing: the same declaration in its OTHER spelling, a
    # nested mapping under a key this guard does not read, and a plain key that happens to
    # be spelled like a former sentinel.
    published = [
        _write(repo, "docs/notes/indented-public.md", "---\naudience:\n  public\n---\n"),
        _write(
            repo,
            "docs/notes/indented-nonguard.md",
            "---\ntitle:\n  A wrapped title\nmetadata:\n  owner: x\naudience: public\n---\n",
        ),
        _write(repo, "docs/notes/former-sentinel.md", "---\n__flow_mapping__: x\n---\n"),
        # A flow collection that names NONE of the keys this guard reads is not a privacy
        # declaration, so refusing it would block honest work for nothing.
        # A standalone flow collection naming no guard key: valid YAML, declares nothing
        # about privacy. (The previous fixture put it AFTER `audience: public` at the same
        # level, which is not valid YAML — it exercised the regex against a document an
        # author could not write.)
        _write(repo, "docs/notes/innocent-flow.md", "---\n{tags: [docs, public]}\n---\n"),
        _write(repo, "docs/notes/indented-root-public.md", "---\n  audience: public\n---\n"),
    ]

    code, out, _ = _run(capsys, "--root", str(repo), *declared)
    assert code == 1, out
    for path in declared:
        assert f"── {path}" in out, path
    code, out, _ = _run(capsys, "--root", str(repo), *unreadable)
    assert code == 1, out
    for path in unreadable:
        assert f"── {path}" in out, path

    code, out, err = _run(capsys, "--root", str(repo), *published)
    assert code == 0, out + err


def test_a_flow_or_json_frontmatter_cannot_hide_a_declaration(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A flow collection that NAMES a guard key is refused — even though we cannot read it.

    JSON frontmatter (`{ "audience": "private", ... }`) is an ordinary Jekyll/Hugo form, and
    the arm used to be line-local and bare-word: the key is usually on ANOTHER line and
    always QUOTED there, so `---\n{\n  "audience": "private"\n}\n---` published. Measured
    at #15929 review: four valid spellings — single-line, multi-line, quoted, and a flow
    sequence — all exited 0 while `yaml.safe_load` read a private declaration. The same held
    for a tag-prefixed node (`!!map {…}`), for a key written with a YAML escape
    (`{"\u0063onfidential": true}`), and for an indented one.

    It is refused as an UNKNOWN, not as a violation: the marker lifts it (that is the
    documented "the override beats an UNKNOWN"), and it is checked BEFORE `audience: public`
    so a readable public claim cannot outbid an unreadable declaration. Both directions are
    graded here, and so is the false positive the scan must not have: a flow collection whose
    VALUES merely mention a guard key declares nothing.
    """
    unreadable = [
        _write(repo, "docs/notes/flow-bare.md", "---\n{confidential: true}\n---\n"),
        _write(repo, "docs/notes/flow-json.md", '---\n{"confidential": true}\n---\n'),
        _write(
            repo,
            "docs/notes/flow-json-multiline.md",
            '---\n{\n  "title": "Pricing",\n  "audience": "private"\n}\n---\n',
        ),
        _write(repo, "docs/notes/flow-multiline.md", "---\n{\n  confidential: true\n}\n---\n"),
        _write(repo, "docs/notes/flow-sequence.md", "---\n[confidential: true]\n---\n"),
        _write(repo, "docs/notes/flow-tagged.md", "---\n!!map {confidential: true}\n---\n"),
        _write(repo, "docs/notes/flow-escaped.md", '---\n{"\\u0063onfidential": true}\n---\n'),
        _write(repo, "docs/notes/flow-indented.md", "---\n  {confidential: true}\n---\n"),
        # A COMMENT inside the collection is ordinary YAML, and `_flow_depth` already ends a
        # line at `#`; the key scan must do the same (#15929 review).
        _write(
            repo,
            "docs/notes/flow-comment.md",
            '---\n{\n  # generated: do not edit\n  "confidential": true\n}\n---\n',
        ),
        # A `#` is a comment only at the start of a line or after whitespace. Stripping
        # every `#` ate the comma after a URL fragment and the declaration behind it —
        # a fail-open this PR introduced and a review caught (#15929 review).
        _write(
            repo,
            "docs/notes/flow-url-fragment.md",
            "---\n{\n  canonical: https://example.com/page/#intro,\n"
            '  "confidential": true\n}\n---\n',
        ),
        _write(repo, "docs/notes/flow-hash-key.md", '---\n{"a#b": 1, "confidential": true}\n---\n'),
        # A `#` inside a QUOTED KEY is protected content, not a comment: the two-pass version
        # unquoted first, lost that protection, and ate the comma before the declaration.
        _write(
            repo,
            "docs/notes/flow-hash-in-key.md",
            '---\n{"Note #1": "x", "confidential": true}\n---\n',
        ),
        # An ANCHOR before the key is still the key.
        _write(repo, "docs/notes/flow-anchor-key.md", "---\n{&x confidential: true}\n---\n"),
        # …inside a QUOTED key too: the node property keeps scalar position, and reading only
        # the previous character published all three (#15929 review, P0).
        _write(repo, "docs/notes/flow-anchor-quoted.md", '---\n{&a "confidential": true}\n---\n'),
        _write(repo, "docs/notes/flow-tag-quoted.md", '---\n{!!str "confidential": true}\n---\n'),
        _write(repo, "docs/notes/flow-explicit-quoted.md", '---\n{? "confidential": true}\n---\n'),
        # A flow spelling of the PUBLIC declaration is still a form we cannot read: refused
        # with the escape that works, rather than silently trusted on a form we do not parse.
        _write(
            repo, "docs/notes/flow-public.md", '---\n{"audience": "public", "type": "post"}\n---\n'
        ),
        # Precedence: a readable public claim cannot outbid an unreadable declaration.
        _write(
            repo,
            "docs/notes/flow-outbidden.md",
            "---\naudience: public\n{confidential: true}\n---\n",
        ),
        # An ESCAPED QUOTE inside a double-quoted value. Counted as the end of the quote, it
        # made the `}` in the value close the collection, and every line after it was skipped
        # as "indented, therefore not a key" — the declaration was invisible (P0 at #15929
        # review).
        _write(
            repo,
            "docs/notes/flow-escaped-quote.md",
            '---\n{"title": "a \\" } b",\n "confidential": true}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-escaped-quote-audience.md",
            '---\n{"title": "a \\" ] b",\n "audience": private}\n---\n',
        ),
        # A NODE PREFIX between the delimiter and the key names how the node is written.
        _write(repo, "docs/notes/flow-key-prefix-q.md", "---\n{? confidential: true}\n---\n"),
        _write(repo, "docs/notes/flow-key-prefix-tag.md", "---\n{!!str confidential: true}\n---\n"),
        # …and the YAML 8-digit escape, which is the same key as the 4-digit one.
        _write(
            repo,
            "docs/notes/flow-escaped-wide.md",
            '---\n{"\\U00000063onfidential": true}\n---\n',
        ),
        # The BLOCK spellings of the same node properties: an anchor or tag on the KEY, an
        # anchor on the VALUE, and an explicit `?` key — all `{'confidential': True}` to yaml,
        # and all published before #15929 review.
        _write(repo, "docs/notes/block-explicit-key.md", "---\n? confidential\n: true\n---\n"),
        # An ALIAS resolves to a value this parser cannot see: `yaml.safe_load` reads these as
        # `{'confidential': True}` / `{'audience': 'private'}` while the literal `*v` is no
        # declaration at all — the last member of the node-property family (#15929 review).
        _write(
            repo, "docs/notes/alias-confidential.md", "---\na: &v true\nconfidential: *v\n---\n"
        ),
        _write(repo, "docs/notes/alias-audience.md", "---\np: &p private\naudience: *p\n---\n"),
        # The VALID spelling of the same precedence question: an unreadable declaration
        # and a readable public claim in one document (the flow fixture above cannot be
        # spelled this way in valid YAML, so both shapes are pinned).
        _write(
            repo,
            "docs/notes/block-outbidden.md",
            "---\nconfidential: >\n  private\n  material\naudience: public\n---\n",
        ),
    ]
    # Published: a collection naming NO guard key, a value that merely mentions one, and the
    # two escapes doing their documented job on an unknown form.
    published = [
        _write(repo, "docs/notes/flow-tags.md", "---\n{tags: [docs, public]}\n---\n"),
        # …and the OVER-BLOCK direction: a quoted key that merely contains a guard key's
        # spelling (`x, type`) declares nothing about privacy.
        _write(repo, "docs/notes/flow-lookalike-key.md", '---\n{"x, type": "y"}\n---\n'),
        # …and a QUOTED `*v` is the plain string `*v`, not a YAML alias (the alias arm must
        # read the RAW value, not the already-unquoted scalar).
        _write(repo, "docs/notes/quoted-star.md", '---\nconfidential: "*v"\n---\n'),
        # …including on the line BELOW the key: a quoted `"*v"` there is a plain string, and
        # the alias test must read the raw line, not the parsed scalar.
        _write(repo, "docs/notes/block-quoted-star.md", '---\nconfidential:\n  "*v"\n---\n'),
        _write(
            repo,
            "docs/notes/flow-note.md",
            '---\n{note: "see, audience: private above"}\n---\n',
        ),
        # …and an escaped quote in a value is just a value: no guard key here, so no finding.
        _write(
            repo,
            "docs/notes/flow-escaped-value-only.md",
            '---\n{"title": "a \\" } b"}\n---\n',
        ),
        # An alias of a key this guard does not read declares nothing about privacy.
        _write(repo, "docs/notes/alias-title.md", "---\na: &v true\ntitle: *v\n---\n"),
        _write(
            repo,
            "docs/notes/flow-marked.md",
            "---\n{confidential: true}\n---\n# public-repo-ok: hugo json frontmatter, public\n",
        ),
        _write(
            repo,
            "docs/notes/flow-declared-public-marked.md",
            '---\n{"audience": "public", "type": "post"}\n---\n'
            "# public-repo-ok: hugo json frontmatter, public site post\n",
        ),
    ]
    # …while the marker still cannot lift an INLINE private declaration, whose refusal does
    # not offer an escape it cannot honour.
    hard = [
        _write(
            repo,
            "docs/notes/inline-private-marked.md",
            "---\nconfidential: true\n---\n# public-repo-ok: stale template marker\n",
        ),
        # A node PROPERTY on the key or the value is still `{'confidential': True}` to yaml,
        # so these are real declarations — refused outright, not as an unknown form.
        _write(repo, "docs/notes/block-key-anchor.md", "---\n&a confidential: true\n---\n"),
        _write(repo, "docs/notes/block-key-tag.md", "---\n!!str confidential: true\n---\n"),
        _write(repo, "docs/notes/block-value-anchor.md", "---\nconfidential: &x true\n---\n"),
    ]
    code, out, _ = _run(capsys, "--root", str(repo), *unreadable)
    assert code == 1, out
    for path in unreadable:
        assert f"── {path}" in out, path
        # The escape this finding CAN honour is offered, and it is the one that works: a
        # readable `audience: public` cannot answer a form this parser does not read (step
        # 2b runs before that arm), so its recipe must not be printed as a remedy.
        block = _refusal_for(out, path)
        assert guard.OVERRIDE_MARKER in block, path
        # The recipe's own first line, not its prose: the marker-only arm must not print
        # an escape it cannot honour.
        assert "        markdown -> add" not in block, path

    code, out, err = _run(capsys, "--root", str(repo), *published)
    assert code == 0, out + err

    code, out, _ = _run(capsys, "--root", str(repo), *hard)
    assert code == 1, out
    assert "── docs/notes/inline-private-marked.md" in out
    assert guard.OVERRIDE_MARKER not in _refusal_for(out, "docs/notes/inline-private-marked.md")


def test_the_remaining_valid_yaml_private_spellings_are_refused(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every valid YAML spelling of a private declaration must be refused (#15936).

    Each case is a document whose frontmatter says it is private to a real YAML parser
    (`yaml.safe_load` sees `confidential: true`) while the subset parser saw nothing and
    published it to the public repo. The honest controls pin the other direction: a merge
    key whose anchor carries no guard key still publishes, so the arm refuses declarations
    rather than every YAML feature it does not fully parse."""
    refused = [
        _write(repo, "docs/notes/block-escaped-key.md", '---\n"\\u0063onfidential": true\n---\n'),
        # A TAB in the leading whitespace is invalid YAML indentation, and skipping the
        # line published a declaration that `origin/main` read and refused (#16309 review).
        _write(repo, "docs/notes/tab-indented-key.md", "---\n\tconfidential: true\n---\n"),
        # A node-property anchor whose node is on its OWN line owns same-indent
        # continuation lines (`x:` then `  &a confidential` then `  extra`); the alias key
        # is `confidential extra`, so `*a: false` does not overwrite the declaration.
        _write(
            repo,
            "docs/notes/own-line-anchor-continued-scalar.md",
            "---\nconfidential: true\nx:\n  &a confidential\n  extra\n*a: false\n---\n",
        ),
        # A SPACE before a flow mapping colon does not make the quoted key a plain scalar:
        # the quoted VALUE opens as a flow scalar and its `}` must not close the collection.
        _write(
            repo,
            "docs/notes/flow-space-before-colon-quoted-value.md",
            '---\n{"x" :"a } b",\n "confidential": true}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-hash-after-brace.md",
            '---\n{# comment\n  "confidential": true\n}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-hash-after-bracket.md",
            "---\n[# comment\n  confidential: true\n]\n---\n",
        ),
        # The `}` inside a comment must not close the flow collection — this is the case
        # that discriminates `_flow_depth`'s comment arm (without it line 2 is skipped).
        _write(
            repo,
            "docs/notes/flow-hash-closing-brace-in-comment.md",
            "---\n{tags: x,# comment }\n  confidential: true}\n---\n",
        ),
        # A comment after a VALUE (whitespace-preceded `#`) is a comment too.
        _write(
            repo,
            "docs/notes/flow-hash-after-value.md",
            "---\n{a: 1 # }\n, confidential: true\n}\n---\n",
        ),
        # A flow comment immediately after a CLOSING delimiter also runs to EOL.
        _write(
            repo,
            "docs/notes/flow-hash-after-close.md",
            "---\n{a: [1]# }\n, confidential: true}\n---\n",
        ),
        # A multi-line quoted flow VALUE: the quote state must carry across lines, or the
        # `}` in the continuation closes the collection and hides the key (#15936 review).
        _write(
            repo,
            "docs/notes/flow-multiline-quoted-value.md",
            '---\n{note: "x\n  }",\n  confidential: true}\n---\n',
        ),
        # A quoted flow KEY under an explicit/node-property context: the quote still opens.
        _write(
            repo,
            "docs/notes/flow-quoted-key-explicit.md",
            '---\n{? "x}": 1,\nconfidential: true}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-quoted-key-tagged.md",
            '---\n{!!str "x}": 1,\nconfidential: true}\n---\n',
        ),
        # A quoted flow key joined by a YAML escaped line break is still `confidential`.
        _write(
            repo,
            "docs/notes/flow-quoted-key-escaped-linebreak.md",
            '---\n{? "conf\\\n  idential": true}\n---\n',
        ),
        _write(repo, "docs/notes/flow-explicit-nospace.md", "---\n{?confidential: true}\n---\n"),
        _write(
            repo, "docs/notes/block-indent-indicator.md", "---\nconfidential: |2\n   true\n---\n"
        ),
        _write(
            repo,
            "docs/notes/merge-key.md",
            "---\nbase: &b\n  confidential: true\n<<: *b\n---\n",
        ),
        # A merge SEQUENCE may mix an alias with an inline mapping; every entry merges.
        _write(
            repo,
            "docs/notes/merge-key-sequence-mixed.md",
            "---\nbase: &b\n  tags: [docs]\n<<: [*b, {confidential: true}]\n---\n",
        ),
        # A merge anchor that is a BLOCK SEQUENCE of mappings lifts its items' keys to the
        # top level too — both a one-key item and a multi-key item (#15936 review).
        _write(
            repo,
            "docs/notes/merge-key-block-sequence.md",
            "---\nbase: &b\n  - confidential: true\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-key-block-sequence-multikey.md",
            "---\nbase: &b\n  - tags: [docs]\n    confidential: true\n<<: *b\n---\n",
        ),
        # An INDENTLESS block sequence under the anchor (`-` at the key's own column).
        _write(
            repo,
            "docs/notes/merge-key-indentless-sequence.md",
            "---\nbase: &b\n- confidential: true\n<<: *b\n---\n",
        ),
        # Duplicate `<<:` merge keys are last-wins in YAML; first-wins published this.
        _write(
            repo,
            "docs/notes/merge-duplicate-last-wins.md",
            "---\na: &a\n  confidential: false\nb: &b\n  confidential: true\n<<: *a\n<<: *b\n---\n",
        ),
        # A merge SEQUENCE is the reverse: earlier entries override later ones.
        _write(
            repo,
            "docs/notes/merge-sequence-first-wins.md",
            "---\na: &a\n  confidential: true\nb: &b\n  confidential: false\n<<: [*a, *b]\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-block-sequence-first-wins.md",
            "---\nbase: &b\n  - confidential: true\n  - confidential: false\n<<: *b\n---\n",
        ),
        # An INDENTLESS block sequence is a mapping value at the key's own column.
        _write(
            repo,
            "docs/notes/merge-indentless-sequence.md",
            "---\nbase: &b\n- confidential: true\n<<: *b\n---\n",
        ),
        # A `#` straight after the flow explicit-key `?` is a comment.
        _write(repo, "docs/notes/flow-question-hash.md", "---\n{?#\n confidential: true}\n---\n"),
        # A DECORATED `---` line is a document start, not the end of the block.
        _write(
            repo,
            "docs/notes/decorated-doc-marker-in-block.md",
            "---\n--- &r\nconfidential: true\n---\n",
        ),
        # A block scalar's content is text, not YAML: no anchors live inside it, and an
        # anchor whose node IS a block scalar is not reducible.
        _write(
            repo,
            "docs/notes/anchor-block-scalar.md",
            "---\nx: &a |-\n  confidential\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-scalar.md",
            "---\nnotes: |\n  fake: &a public\nx: &a confidential\n*a: true\n---\n",
        ),
        # A duplicate anchor name: the alias resolves to the MOST RECENT node.
        _write(
            repo,
            "docs/notes/anchor-duplicate-last-wins.md",
            "---\nx: &a public\ny: &a confidential\n*a: true\n---\n",
        ),
        # A block-scalar header whose KEY contains a colon still hides its content.
        _write(
            repo,
            "docs/notes/anchor-colon-key-scalar.md",
            '---\nz: &a confidential\n"k: v": |\n  fake: &a public\n*a: true\n---\n',
        ),
        # An apostrophe inside a PLAIN block key is not a quote span.
        _write(
            repo,
            "docs/notes/anchor-apostrophe-key-scalar.md",
            "---\nx: &a confidential\nit's: |\n  fake: &a public\n*a: true\n---\n",
        ),
        # An alias/merge resolves to the most recent anchor BEFORE it, not a later one.
        _write(
            repo,
            "docs/notes/anchor-alias-before-later-duplicate.md",
            "---\nx: &a confidential\n*a: true\ny: &a public\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-before-later-duplicate.md",
            "---\nbase: &b\n  confidential: true\n<<: *b\nother: &b\n  tags: [docs]\n---\n",
        ),
        # A merge sequence item that is a bare alias (`- *c`) still merges.
        _write(
            repo,
            "docs/notes/merge-block-sequence-alias.md",
            "---\ninner: &c\n  confidential: true\nouter: &d\n  - *c\n<<: *d\n---\n",
        ),
        # The YAML merge TAG, not just the literal `<<` key, is a merge key.
        _write(
            repo,
            "docs/notes/merge-tag-short.md",
            "---\nbase: &b\n  confidential: true\n!!merge x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-uri.md",
            "---\nbase: &b\n  confidential: true\n!<tag:yaml.org,2002:merge> x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-handle.md",
            "%TAG !m! tag:yaml.org,2002:\n---\nbase: &b\n  confidential: true\n!m!merge x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-primary-handle.md",
            "%TAG ! tag:yaml.org,2002:\n---\nbase: &b\n  confidential: true\n!merge x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-uri-escaped.md",
            "---\nbase: &b\n  confidential: true\n!<tag:yaml.org,2002:merg%65> x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-handle-split-prefix.md",
            "%TAG !m! tag:yaml.org,2002:merg\n---\nbase: &b\n  confidential: true\n"
            "!m!e x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-handle-inside-anchor.md",
            "%TAG !m! tag:yaml.org,2002:\n---\nbase: &b\n  confidential: true\n"
            "outer: &o\n  !m!merge x: *b\n<<: *o\n---\n",
        ),
        _write(
            repo,
            "docs/notes/tag-uri-key.md",
            "---\n!<tag:yaml.org,2002:str> confidential: true\n---\n",
        ),
        # A quote character directly after a CLOSED quoted scalar is a comment boundary.
        _write(
            repo,
            "docs/notes/flow-quote-after-closed-quote.md",
            '---\n{"x": "y"# }\n, confidential: true}\n---\n',
        ),
        # Single-quoted flow scalars double `''` is a literal quote, not a terminator.
        _write(
            repo,
            "docs/notes/flow-single-quote-doubled.md",
            "---\n{note: 'it''s}'\n, confidential: true}\n---\n",
        ),
        # A merge key inside an anchored FLOW mapping (`&b {<<: *c}`) still merges.
        _write(
            repo,
            "docs/notes/flow-merge-anchor.md",
            "---\nc: &c\n  confidential: true\nb: &b {<<: *c}\n!!merge confidential: *b\n---\n",
        ),
        # The merge key inside the flow may carry `?` / node properties, or a merge value
        # that is a nested sequence (`[{...}, *c]`) whose later alias must still resolve.
        _write(
            repo,
            "docs/notes/flow-merge-explicit-key.md",
            "---\nc: &c\n  confidential: true\nb: &b {? <<: *c}\n!!merge confidential: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-merge-nested-sequence.md",
            "---\nc: &c\n  confidential: true\nb: &b {<<: [{tags: x}, *c]}\n!!merge confidential: *b\n---\n",
        ),
        # A `#` after a plain-scalar colon (`a:#x`) is NOT a comment separator.
        _write(
            repo,
            "docs/notes/flow-colon-hash-plain-key.md",
            "---\n{a:#x, confidential: true\n}\n---\n",
        ),
        # A merge-tagged key whose KEY contains a quoted colon still splits at its separator.
        _write(
            repo,
            "docs/notes/flow-merge-tagged-quoted-key.md",
            '---\nc: &c {confidential: true}\nb: &b {!!merge "x: y": *c}\n'
            "!!merge confidential: *b\n---\n",
        ),
        # A multi-line anchored flow sequence cannot be dropped as an unfinished scalar.
        _write(
            repo,
            "docs/notes/anchor-multiline-flow-sequence.md",
            "---\nc: &c {confidential: true}\nb: &b [\n  *c,\n  {tags: [x]}\n]\n"
            "!!merge confidential: *b\n---\n",
        ),
        # `!<` inside a plain scalar is not a verbatim tag opener swallowing entries.
        _write(
            repo,
            "docs/notes/flow-plain-scalar-bang-tag.md",
            "---\nc: &c {confidential: true}\nb: &b {note: x!<y, <<: *c, other: z>}\n"
            "!!merge confidential: *b\n---\n",
        ),
        # A block-sequence alias item with a trailing comment still resolves.
        _write(
            repo,
            "docs/notes/merge-block-sequence-alias-comment.md",
            "---\nc: &c\n  confidential: true\nb: &b\n  - *c # comment\n!!merge confidential: *b\n---\n",
        ),
        # An apostrophe in a plain flow scalar does not swallow the following merge entry.
        _write(
            repo,
            "docs/notes/flow-merge-plain-apostrophe.md",
            "---\nc: &c\n  confidential: true\nb: &b {note: it's fine, <<: *c}\n<<: *b\n---\n",
        ),
        # Aliases in comments / nested non-merge keys must not be applied as merged nodes.
        _write(
            repo,
            "docs/notes/flow-merge-alias-in-comment.md",
            "---\na: &a\n  confidential: true\nb: &b\n  confidential: false\n"
            "c: &c\n  {<<: *a # ref *b\n  }\n<<: *c\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-merge-alias-in-nested-key.md",
            "---\nc: &c {confidential: false}\na: &a {confidential: true}\n"
            "b: &b {<<: *a, <<: {z: *c}}\n<<: *b\n---\n",
        ),
        # A blank/comment line after a bare alias item still resolves that item.
        _write(
            repo,
            "docs/notes/merge-block-sequence-alias-blank.md",
            "---\nc: &c\n  confidential: true\nd: &d\n  - *c\n\n<<: *d\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-block-sequence-alias-comment-line.md",
            "---\nc: &c\n  confidential: true\nd: &d\n  - *c\n  # note\n<<: *d\n---\n",
        ),
        # Duplicate merge keys in a flow mapping are LAST-key-wins (unlike sequence order).
        _write(
            repo,
            "docs/notes/flow-merge-duplicate-keys.md",
            "---\na: &a\n  confidential: false\nb: &b\n  confidential: true\n"
            "<<: {<<: *a, <<: *b}\n---\n",
        ),
        # Nested merge fallback must also respect the merge's position in the root block.
        _write(
            repo,
            "docs/notes/merge-nested-before-later-duplicate.md",
            "---\nbase: &b\n  confidential: true\n<<: {<<: *b}\nother: &b\n  tags: [docs]\n---\n",
        ),
        _write(repo, "docs/notes/alias-key.md", "---\nx: &a confidential\n*a: true\n---\n"),
        # A PLAIN scalar anchor that CONTINUES on the next line: yaml folds it into
        # `confidential extra`, so `*a: false` does NOT overwrite `confidential: true`.
        # Reading the node as the bare first line resolved the alias key to `confidential`
        # and its `false` overwrote the declaration (#16309 review).
        _write(
            repo,
            "docs/notes/alias-key-continued-plain-scalar.md",
            "---\nconfidential: true\nx: &a confidential\n  extra\n*a: false\n---\n",
        ),
        # The escape-decoded twin of the alias key, and of a quoted block VALUE.
        _write(
            repo,
            "docs/notes/alias-key-escaped.md",
            '---\nx: &a "conf\\u0069dential"\n*a: true\n---\n',
        ),
        _write(
            repo,
            "docs/notes/quoted-value-escaped.md",
            '---\naudience: "priv\\u0061te"\n---\n',
        ),
        # The escaped line CONTINUATION twin of a double-quoted value, and the
        # ALIAS-as-KEY anchor written across a line break (#15936 review).
        _write(
            repo,
            "docs/notes/quoted-value-continued.md",
            '---\naudience: "priv\\\n  ate"\n---\n',
        ),
        _write(
            repo,
            "docs/notes/quoted-block-value-column0-continued.md",
            '---\naudience:\n  "priv\\\nate"\n---\n',
        ),
        # A SINGLE-quoted scalar continued on the next line folds to one scalar too.
        _write(
            repo,
            "docs/notes/single-quoted-value-continued.md",
            "---\naudience: '\n  private'\n---\n",
        ),
        # A document-start fence may carry a comment, a node property, a flow mapping or the
        # root mapping on its own line, and comments may precede it (#15936 review).
        _write(repo, "docs/notes/fence-comment.md", "--- # header\nconfidential: true\n---\n"),
        _write(repo, "docs/notes/fence-anchor.md", "--- &b\nconfidential: true\n---\n"),
        _write(repo, "docs/notes/fence-flow.md", "--- {audience: private}\n---\n"),
        _write(
            repo, "docs/notes/fence-leading-comment.md", "# header\n---\nconfidential: true\n---\n"
        ),
        # A merge value carrying a NODE PROPERTY (tag/anchor) is the same merge key.
        _write(
            repo,
            "docs/notes/merge-node-property.md",
            "---\n<<: !!map {confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tagged-sequence.md",
            "---\nbase: &b\n  tags: [docs]\n<<: !!seq [*b, {audience: private}]\n---\n",
        ),
        # An ALIAS used as a KEY inside a flow collection is the flow twin of `*a: true`.
        _write(repo, "docs/notes/flow-alias-key.md", "---\n{x: &a confidential, *a: true}\n---\n"),
        # A document marker inside a block scalar is CONTENT — only column 0 ends the block.
        _write(
            repo,
            "docs/notes/indented-fence-in-block.md",
            "---\ntitle: |\n  a\n  ---\nconfidential: true\n---\n",
        ),
        # A uniformly-indented block whose `---` KEY is at column 2 is a plain scalar, not
        # a document marker, after common-indent normalisation (#15936 review).
        _write(
            repo,
            "docs/notes/indented-fence-key.md",
            "---\n  ---\n  confidential: true\n---\n",
        ),
        # A DECORATED fence (`--- &r`, `--- !!map`) is column-0 rest, not content: it must
        # not defeat the common-indent normalisation of the block below it (#15936 review).
        _write(
            repo,
            "docs/notes/decorated-fence-indented-anchor.md",
            "--- &r\n  confidential: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/decorated-fence-indented-tag.md",
            "--- !!map\n  audience: private\n---\n",
        ),
        # A multi-line QUOTED scalar is text, not mapping lines: a fake `&a` inside it must
        # not shadow the real anchor a merge key resolves (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-fake-in-quoted-scalar.md",
            '---\na: &a\n  confidential: true\nnotes:\n  "line one\n'
            '  fake: &a {tags: [docs]}\n  end"\n<<: *a\n---\n',
        ),
        # A single-quoted key with `''` doubling and an inner colon is one key, not a split
        # at the inner colon — its block-scalar content must stay hidden (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-quote-doubling-key.md",
            "---\na: &a\n  confidential: true\n'it''s: x': |\n"
            "  fake: &a {tags: [docs]}\n<<: *a\n---\n",
        ),
        # A quote INSIDE a plain scalar neither opens a quoted span nor makes a `#` after a
        # colon a comment: both treat the guard key that follows as text (#15936 review).
        _write(
            repo,
            "docs/notes/flow-hash-after-plain-quote.md",
            '---\n{\nx: foo"bar":#b,\nconfidential: true\n}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-colon-in-plain-quote.md",
            '---\n{\na: foo:"bar\n, confidential: true\n, b: x"y\n}\n---\n',
        ),
        # A scalar span opened on a sequence item or a standalone block-scalar header is
        # still TEXT: a fake anchor inside it must not shadow the real `&a` (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-fake-in-seq-block-scalar.md",
            "---\nx: &a confidential\nbase:\n  - |\n    fake: &a public\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-next-line-scalar.md",
            "---\nreal: &a\n  confidential: true\nnotes:\n  |\n    fake: &a\n"
            "      tags: [x]\n<<: *a\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-seq-quoted.md",
            '---\nx: &a confidential\nbase:\n  - "text\n    fake: &a public"\n*a: true\n---\n',
        ),
        # An INDENTLESS merge sequence and a tag-only line before a sequence item are still
        # the merged mapping (#15936 review).
        _write(
            repo,
            "docs/notes/merge-indentless-sequence-direct.md",
            "---\n<<:\n- confidential: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-only-sequence.md",
            "---\nbase: &b\n  !!seq\n  - confidential: true\n<<: *b\n---\n",
        ),
        # A standalone node-property line is not a structural line: the indented block below
        # it is still the document's root mapping (#15936 review).
        _write(
            repo,
            "docs/notes/node-property-line-indented-root.md",
            "---\n!!map\n  confidential: true\n---\n",
        ),
        # A trailing COMMENT on a block-scalar header is ordinary YAML (#15936 review).
        _write(
            repo,
            "docs/notes/block-scalar-commented-header.md",
            "---\nconfidential: | # note\n  true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-commented-scalar.md",
            "---\nreal: &a confidential\nnotes: | # c\n  fake: &a {tags: [docs]}\n*a: true\n---\n",
        ),
        # A mapping nested in a merged node's flow sequence carries its merge key.
        _write(
            repo,
            "docs/notes/merge-flow-sequence-mapping.md",
            "---\nc: &c\n  confidential: true\nb: &b\n  [{<<: *c}]\n<<: *b\n---\n",
        ),
        # An INDENTED merge block sequence is the merge value too.
        _write(
            repo,
            "docs/notes/merge-indented-block-sequence.md",
            "---\n<<:\n  - confidential: true\n---\n",
        ),
        # A flow-sequence merge node written on the FOLLOWING lines is merged as well.
        _write(
            repo,
            "docs/notes/merge-indented-flow-sequence.md",
            "---\nc: &c\n  confidential: true\n<<:\n  [*c]\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-anchor-nextline-flow-sequence.md",
            "---\nc: &c\n  confidential: true\nb: &b\n  [*c]\n<<: *b\n---\n",
        ),
        # A `%TAG !!` override remaps the secondary handle, so `!!e` is the merge tag.
        _write(
            repo,
            "docs/notes/tag-override-merge.md",
            "%TAG !! tag:yaml.org,2002:merg\n---\nbase: &b\n  confidential: true\n!!e x: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/tag-override-merge-flow.md",
            "%TAG !! tag:yaml.org,2002:merg\n---\nc: &c\n  confidential: true\n"
            "b: &b {!!e x: *c}\n<<: *b\n---\n",
        ),
        # A comment before or between flow entries must not hide the merge key (#15936
        # review).
        _write(
            repo,
            "docs/notes/merge-flow-comment-before-key.md",
            "---\nc: &c\n  confidential: true\nb: &b {# comment\n  <<: *c}\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-flow-comment-after-comma.md",
            "---\nc: &c\n  confidential: true\nb: &b {tags: y, # tail\n  <<: *c}\n<<: *b\n---\n",
        ),
        # An anchor before a MAPPING ENTRY binds the KEY scalar `*k: true` writes.
        _write(
            repo,
            "docs/notes/anchor-on-key.md",
            "---\n&k confidential: false\n*k: true\n---\n",
        ),
        # The bare non-specific `!` tag on a `<<` key (quoted or not) still resolves to the
        # YAML merge key, and `%TAG !` does not remap the bare `!` (#15936 review).
        _write(
            repo,
            "docs/notes/merge-nonspecific-tag-flow.md",
            "---\nc: &c\n  confidential: true\n<<: {! <<: *c}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-nonspecific-tag-quoted-key.md",
            '---\nc: &c\n  confidential: true\n! "<<": *c\n---\n',
        ),
        _write(
            repo,
            "docs/notes/merge-primary-tag-override.md",
            "%TAG ! tag:yaml.org,2002:str\n---\nc: &c\n  confidential: true\n! <<: *c\n---\n",
        ),
        # An anchored block-scalar header with a trailing comment, and a comment between a
        # quoted flow key and its explicit-key colon (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-block-scalar-commented-header.md",
            "---\nx: &a |- # c\n  confidential\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-quoted-key-comment-before-colon.md",
            '---\n{? "confidential" # c\n: true}\n---\n',
        ),
        # A decorated document-start marker with INLINE root content, a single-quoted `''`
        # inside a flow comment scan, a flow separator followed by a flow indicator, and an
        # anchored merge-tagged key (#15936 review).
        _write(
            repo,
            "docs/notes/decorated-marker-inline-root.md",
            "---\n--- {audience: private}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-single-quote-doubling-comment.md",
            "---\nc: &c\n  confidential: true\nb: &b {note: 'it''s #x', <<: *c}\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-colon-flow-indicator.md",
            "---\nc: &c\n  confidential: true\nb: &b {<<:[*c]}\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-tag-anchored-key.md",
            "---\nc: &c\n  confidential: true\n!!merge &x: *c\n---\n",
        ),
        # Duplicate anchor on a sequence-item sibling key; a verbatim tag URI with flow
        # indicators; multi-line flow scalar masking; block-scalar indicator-then-chomping
        # order; a block alias on the next line; explicit key over merge; anchored flow
        # sequence merge precedence; flow bare `!` on a quoted merge key (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-duplicate-in-seq-item.md",
            "---\nx: &a public\nitems:\n  - key: value\n    secret: &a confidential\n"
            "*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-tag-uri-bracket.md",
            "---\n{!<tag:x]y> a: 1,\n confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-multiline-flow-scalar.md",
            "---\nx: &a confidential\nnotes: {k: text\n  &a public}\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/block-scalar-indicator-then-chomping.md",
            "---\nx: &a |2-\n  confidential\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/block-alias-next-line.md",
            "---\nx: &v true\nconfidential:\n  *v\n---\n",
        ),
        _write(
            repo,
            "docs/notes/explicit-key-beats-merge.md",
            "---\nconfidential: true\nbase: &b\n  confidential: false\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-sequence-anchor-precedence.md",
            "---\na: &a\n  confidential: true\nb: &b\n  confidential: false\n"
            "c: &c [*a, *b]\n<<: *c\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-bang-quoted-merge-key.md",
            '---\nc: &c\n  confidential: true\nb: &b {! "<<": *c}\n<<: *b\n---\n',
        ),
        # A tag URI (or a plain scalar `!<`) with a quote / flow indicator, a seq-item
        # block-scalar sibling anchor, an anchor inside a flow collection, a Unicode-space
        # first line, a no-space JSON flow, and an empty block-scalar header (#15936 review).
        _write(
            repo,
            "docs/notes/flow-tag-uri-quote.md",
            "---\n{!<tag:x'y> a: 1, confidential: true, z: it's}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-plain-bang-bracket.md",
            "---\n{a: x!<y,b:[d>e],\n confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-duplicate-in-seq-item-block-scalar.md",
            "---\nx: &a public\nitems:\n  - key: |\n      text\n"
            "    secret: &a confidential\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-duplicate-in-flow-collection.md",
            "---\nx: &a public\nnotes: {secret: &a confidential}\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/nbsp-first-line-floor.md",
            "---\n  \xa0x: 1\n  confidential: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-json-nospace.md",
            '---\n{"confidential":true}\n---\n',
        ),
        _write(repo, "docs/notes/empty-block-scalar-header.md", "---\nconfidential: |\n---\n"),
        # A standalone node-property line before a block-scalar header still belongs to the
        # outer key, so the scalar's content is masked (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-fake-after-standalone-property.md",
            "---\nreal: &b\n  confidential: true\nnotes:\n  &x\n  |2\n  fake: &b {}\n<<: *b\n---\n",
        ),
        # An anchor token must not swallow the entry delimiter, a shorthand tag URI may hold
        # a flow indicator, and an inner flow anchor behind a node property or outer anchor
        # still counts as a later duplicate (#15936 review).
        _write(
            repo,
            "docs/notes/flow-anchor-empty-value.md",
            "---\n{k: &x, confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-shorthand-tag-bracket.md",
            "---\n{!x]y b: 1,\n confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-anchored-verbatim-tag-bracket.md",
            "---\n{&a !<tag:x]y> b: 1,\n confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-duplicate-in-tagged-flow-collection.md",
            "---\nx: &a public\nnotes: !!map {secret: &a confidential}\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-duplicate-in-outer-anchored-flow-collection.md",
            "---\nx: &a public\nnotes: &b {secret: &a confidential}\n*a: true\n---\n",
        ),
        # A quoted scalar's `&a` text is not an anchor; a next-line flow collection's anchor
        # resolves to the exact scalar; a sequence-item node anchor is collected (#15936
        # review).
        _write(
            repo,
            "docs/notes/anchor-fake-in-quoted-flow-scalar.md",
            '---\nnotes: {x: &a confidential, "y": "prefix: &a public"}\n*a: true\n---\n',
        ),
        _write(
            repo,
            "docs/notes/anchor-next-line-flow-collection.md",
            "---\nnotes:\n  {secret: &a confidential}\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-seq-item-node.md",
            "---\nx: &a public\nitems:\n  - &a confidential\n*a: true\n---\n",
        ),
        # A flow anchor on a mapping KEY binds the key scalar; a stale indent from a deeper
        # sibling does not unmask a block/plain scalar; a key anchor after a tag or a
        # sequence indicator is collected; a nested-mapping alias in a flow merge is not
        # merged (#15936 review).
        _write(
            repo,
            "docs/notes/flow-anchor-on-mapping-key.md",
            "---\nbase: {&a confidential: false}\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-anchor-on-tagged-mapping-key.md",
            "---\nbase: {&a !!str confidential: false}\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-after-deeper-sibling-block-scalar.md",
            "---\nsecret: &a confidential\nouter:\n  inner:\n      deep: 1\n"
            "  notes: &x\n    |\n    fake: &a public\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-after-deeper-sibling-plain.md",
            "---\nsecret: &a confidential\nouter:\n  inner:\n      deep: 1\n"
            "  notes: &x\n    some text\n    &a public\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-key-after-tag.md",
            "---\ndecoy: &k public\n!!str &k confidential: false\n*k: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-key-in-seq-item.md",
            "---\ndecoy: &k public\nbase:\n  - &k confidential: false\n*k: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-merge-nested-mapping-alias.md",
            "---\nc: &c\n  confidential: false\na: &a\n  confidential: true\n"
            "b: &b {<<: *a, <<: {z: *c}}\n<<: *b\n---\n",
        ),
        # A colon without whitespace is plain-scalar text, not a mapping separator — the
        # quoted-value continuation state must not swallow the keys below it (#15936
        # review).
        _write(
            repo,
            "docs/notes/plain-colon-quote-key.md",
            '---\na:"b: c\nconfidential: true\n---\n',
        ),
        # A plain multi-line scalar is text: a fake anchor inside it shadows nothing.
        _write(
            repo,
            "docs/notes/anchor-fake-in-plain-scalar.md",
            "---\nx: &a confidential\nnotes: some text\n  &a public\n*a: true\n---\n",
        ),
        # A leading BOM on the block body, a Unicode-whitespace "indent", and an indented
        # root flow collection at column 0 all still say the same declaration (#15936
        # review).
        _write(
            repo,
            "docs/notes/bom-in-block-body.md",
            "---\n\ufeffconfidential: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/nbsp-fake-indent.md",
            "---\nb: &b\n  confidential: true\n\xa0l: true\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/indented-root-flow-col0.md",
            "---\n {confidential: true\n}\n---\n",
        ),
        # A decorated doc-start line inside the block is framing, not a content line: the
        # indented declaration below it still normalises and refuses (#15936 review).
        _write(
            repo,
            "docs/notes/decorated-marker-in-block-indented.md",
            "---\n--- &r\n  confidential: true\n---\n",
        ),
        # A block scalar whose `|` is on its OWN indented line masks its content relative to
        # the owning key, and nested sequence indicators open their spans too (#15936
        # review).
        _write(
            repo,
            "docs/notes/anchor-fake-in-own-line-block-scalar.md",
            "---\nreal: &x\n  confidential: true\nnotes:\n  |\n  fake: &x {}\n<<: *x\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-nested-seq-block-scalar.md",
            "---\nreal: &x\n  confidential: true\nnotes:\n  - - |\n"
            "      fake: &x {tags: [docs]}\n<<: *x\n---\n",
        ),
        # A plain multi-line scalar on a next-line value or a sequence item is text too.
        _write(
            repo,
            "docs/notes/anchor-fake-in-next-line-plain.md",
            "---\nreal: &x\n  confidential: true\nnotes:\n  some text\n  &x {}\n<<: *x\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-in-seq-plain.md",
            "---\nreal: &x\n  confidential: true\nnotes:\n  - some text\n    &x {}\n<<: *x\n---\n",
        ),
        _write(repo, "docs/notes/yaml-directive.md", "%YAML 1.1\n---\nconfidential: true\n---\n"),
        _write(
            repo,
            "docs/notes/yaml-directive-comment.md",
            "%YAML 1.1\n# internal notes\n---\nconfidential: true\n---\n",
        ),
        _write(repo, "docs/notes/bare-tag-key.md", "---\n! confidential: true\n---\n"),
        _write(repo, "docs/notes/y-boolean.md", "---\nconfidential: y\n---\n"),
        # An anchored inline FLOW SEQUENCE is a merge value too.
        _write(
            repo,
            "docs/notes/merge-anchored-flow-sequence.md",
            "---\nc: &c\n  confidential: true\nb: &b [*c]\n<<: *b\n---\n",
        ),
        # A comma inside a `!<tag:…>` URI is not an entry separator in a flow mapping.
        _write(
            repo,
            "docs/notes/flow-merge-tag-uri-comma.md",
            "---\nc: &c\n  confidential: true\n"
            "b: &b {!<tag:yaml.org,2002:merge> x: *c}\n!!merge confidential: *b\n---\n",
        ),
        # A flow merge SEQUENCE gives the earlier entry precedence (like the block twin).
        _write(
            repo,
            "docs/notes/flow-merge-sequence-precedence.md",
            "---\na: &a\n  confidential: true\nb: &b\n  confidential: false\n"
            "c: &c {<<: [*a, *b]}\n!!merge confidential: *c\n---\n",
        ),
        # A block merge sequence mixing an alias item with a mapping item: earlier wins.
        _write(
            repo,
            "docs/notes/merge-block-sequence-mixed-items.md",
            "---\nc: &c\n  confidential: true\nb: &b\n  - *c\n  - confidential: false\n"
            "!!merge confidential: *b\n---\n",
        ),
        # A `#` comment straight after a value separator (`{"a":# }`) is a comment.
        _write(
            repo,
            "docs/notes/flow-comment-after-colon.md",
            '---\n{"a":# }\n 1, "confidential": true}\n---\n',
        ),
        _write_bytes(repo, "docs/notes/nul-in-head.md", b"---\nconfidential: true\n---\n\x00"),
        # A head truncated mid-UTF-8 character, or carrying an invalid byte, still decodes
        # leniently — neither may turn the content arms off (#15936 review).
        _write_bytes(
            repo,
            "docs/notes/nul-truncated-utf8.md",
            b"---\nconfidential: true\n---\n\x00" + b"x" * 70 + b"\xe2\x82",
        ),
        _write_bytes(
            repo, "docs/notes/nul-before-bad-byte.md", b"---\nconfidential: true\n---\n\x00\xff"
        ),
        # A NUL before a BOM (or a doubled BOM) still leaves U+FEFF at the head.
        _write_bytes(
            repo, "docs/notes/nul-then-bom.md", b"\x00\xef\xbb\xbf---\nconfidential: true\n---\n"
        ),
        # YAML's escaped line break inside a double-quoted key (flow and block forms).
        _write(
            repo,
            "docs/notes/flow-key-continued.md",
            '---\n{? "confi\\\n  dential"\n: true}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/block-key-continued.md",
            '---\n"confi\\\ndential": true\n---\n',
        ),
        # A directive is `%…` at line start — case-insensitive names and reserved ones too.
        _write(
            repo, "docs/notes/directive-lowercase.md", "%yaml 1.1\n---\nconfidential: true\n---\n"
        ),
        _write(
            repo, "docs/notes/directive-reserved.md", "%FOO bar\n---\nconfidential: true\n---\n"
        ),
        # A `!`/`&` inside a plain scalar is text, not a node property: it must not hide a
        # quoted guard key after it or a `}` inside the quoted value (#16309 review).
        _write(
            repo,
            "docs/notes/flow-plain-bang-before-quoted-key.md",
            '---\n{note: a!b, "confidential": true}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-plain-amp-before-quoted-key.md",
            '---\n{note: a&b, "audience": private}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-plain-bang-before-quoted-value-brace.md",
            '---\n{note: a!b, "x } y": 1,\n confidential: true}\n---\n',
        ),
        # A comment-only value (`base: # c`) opens no plain scalar, so the block scalar
        # below it masks its content and a fake anchor inside cannot shadow the real one.
        _write(
            repo,
            "docs/notes/anchor-fake-after-comment-before-block-scalar.md",
            "---\nx: &a confidential\nbase: # c\n  - |\n    fake: &a public\n*a: true\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-fake-after-comment-before-block-scalar-merge.md",
            "---\nreal: &b\n  confidential: true\nnotes: # c\n  |\n"
            "  fake: &b {}\n<<: *b\n---\n",
        ),
        # A cyclic merge/alias graph fails closed instead of raising RecursionError.
        _write(
            repo, "docs/notes/cyclic-flow-merge-anchor.md", "---\na: &a [*a]\n<<: *a\n---\n"
        ),
        _write(
            repo,
            "docs/notes/cyclic-block-merge-anchor.md",
            "---\na: &a\n  - *a\n<<: *a\n---\n",
        ),
        # A `#` inside a plain scalar (`http://x#y`) is text, not a comment: the anchor
        # after it is still collected, so the later duplicate `&d confidential` wins.
        _write(
            repo,
            "docs/notes/flow-hash-in-plain-scalar-anchor.md",
            "---\nx: &d public\nxref: {url: http://x#y, secret: &d confidential}\n"
            "*d: true\n---\n",
        ),
        # A sequence-item dash on its own line sets the owning column for the next-line
        # block-scalar header, so a sibling item's real anchor at that indent is read.
        _write(
            repo,
            "docs/notes/anchor-after-bare-dash-block-scalar.md",
            "---\nx: &a public\nroot:\n  notes:\n    -\n      |\n      fake text\n"
            "    - key: &a confidential\n*a: true\n---\n",
        ),
        # A `#` comment after a closed quoted value, or commented-out text after a comma,
        # is a comment — a fake anchor in it cannot override the real one.
        _write(
            repo,
            "docs/notes/flow-comment-after-quote-anchor.md",
            '---\nnote: {secret: &a confidential, x: "y"# , &a public\n}\n*a: true\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-comment-before-quoted-key-anchor.md",
            '---\nnote: {secret: &a confidential, # c\n  "x, &a public": 1}\n*a: true\n---\n',
        ),
        # A nested `- -` sequence item's owning column is the LAST indicator, so a sibling
        # item's block scalar masks its own content instead of swallowing the sibling anchor.
        _write(
            repo,
            "docs/notes/anchor-after-nested-seq-block-scalar.md",
            "---\nx: &a confidential\nitems:\n  - - plain\n    - |-\n      fake: &a public\n"
            "*a: true\n---\n",
        ),
        # Pathological flow nesting fails closed instead of raising RecursionError.
        _write(repo, "docs/notes/deep-flow-nesting.md", "---\n" + "{" * 1200 + "}" * 1200 + "\n---\n"),
        _write(
            repo,
            "docs/notes/deep-merge-map-nesting.md",
            "---\n<<: " + "{<<: " * 350 + "{z: 1}" + "}" * 350 + "\n---\n",
        ),
        _write(
            repo,
            "docs/notes/deep-merge-list-nesting.md",
            "---\n<<: " + "[" * 1200 + "]" * 1200 + "\n---\n",
        ),
        # Dense whitespace-free flow frontmatter (minified JSON) must stay linear — the same
        # declaration at the end of a 1000-key object is still read (#16309 review).
        _write(
            repo,
            "docs/notes/dense-minified-json.md",
            "---\n{"
            + ",".join(f'"k{i}":"v{i}"' for i in range(1000))
            + ',"confidential":true}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/plain-scalar-bang-dense.md",
            '---\n{note: ' + '"a!' * 2000 + ", confidential: true}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/plain-scalar-gt-bang-dense.md",
            "---\n{" + "x>!" * 2000 + ", confidential: true}\n---\n",
        ),
        # Repeated node-property tokens must not turn the scan quadratic or hide the key.
        _write(
            repo,
            "docs/notes/flow-node-property-dense.md",
            "---\n{" + "!x " * 2000 + "confidential: true}\n---\n",
        ),
    ]
    allowed = [
        _write(
            repo,
            "docs/notes/merge-public-anchor.md",
            "---\nbase: &b\n  tags: [docs]\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-public-block-sequence.md",
            "---\nbase: &b\n  - tags: [docs]\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-public-indentless-sequence.md",
            "---\nbase: &b\n- tags: [docs]\n<<: *b\n---\n",
        ),
        _write(repo, "docs/notes/fence-comment-public.md", "--- # header\ntags: [docs]\n---\n"),
        _write(
            repo, "docs/notes/fence-leading-comment-public.md", "# header\n---\ntags: [docs]\n---\n"
        ),
        # An anchor defined at the document's own level stays resolvable from a nested merge.
        _write(
            repo,
            "docs/notes/merge-nested-anchor-public.md",
            "---\nbase: &b\n  tags: [docs]\nother: &c\n  <<: *b\n<<: *c\n---\n",
        ),
        # Duplicate merge keys where the LAST one says false: an honest document publishes.
        _write(
            repo,
            "docs/notes/merge-duplicate-last-false.md",
            "---\na: &a\n  confidential: true\nb: &b\n  confidential: false\n<<: *a\n<<: *b\n---\n",
        ),
        # A merge sequence where the EARLIER entry says false publishes.
        _write(
            repo,
            "docs/notes/merge-sequence-first-false.md",
            "---\na: &a\n  confidential: false\nb: &b\n  confidential: true\n<<: [*a, *b]\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-indentless-public.md",
            "---\nbase: &b\n- tags: [docs]\n<<: *b\n---\n",
        ),
        # A `!`/`&` inside a plain scalar is honest text when no guard key follows.
        _write(
            repo,
            "docs/notes/flow-plain-bang-public.md",
            '---\n{note: a!b, "title": hello}\n---\n',
        ),
        # Repeated merges against one anchor are indexed once per block, not rescanned.
        _write(
            repo,
            "docs/notes/merge-repeated-anchor-public.md",
            "---\na: &a\n  tags: [docs]\n" + "<<: *a\n" * 1000 + "---\n",
        ),
        # Many DISTINCT anchors each merged: the anchor index is built in one pass per
        # block, so this is linear in the block, not O(distinct anchors x lines) (#16309
        # review). No anchor carries a guard key, so the document still publishes.
        _write(
            repo,
            "docs/notes/merge-many-distinct-anchors-public.md",
            "---\n"
            + "".join(f"a{i}: &a{i}\n  tags: [docs]\n" for i in range(200))
            + "".join(f"<<: *a{i}\n" for i in range(200))
            + "---\n",
        ),
        # A `!`/`&` inside a quoted scalar is text, not a node property.
        _write(
            repo,
            "docs/notes/flow-quoted-bang-public.md",
            '---\n{note: "a, !tag"}\n---\n',
        ),
        _write(
            repo,
            "docs/notes/flow-quoted-anchor-public.md",
            '---\n{note: "a: &b"}\n---\n',
        ),
        # A next-line block scalar under a bare sequence dash masks only its own content.
        _write(
            repo,
            "docs/notes/anchor-after-bare-dash-block-scalar-public.md",
            "---\nitems:\n  -\n    |\n    text\n  - base: &a\n      tags: [docs]\n<<: *a\n---\n",
        ),
        _write(
            repo,
            "docs/notes/merge-block-sequence-alias-public.md",
            "---\ninner: &c\n  tags: [docs]\nouter: &d\n  - *c\n<<: *d\n---\n",
        ),
        _write(
            repo, "docs/notes/block-scalar-honest.md", "---\nnotes: |\n  fake: &a public\n---\n"
        ),
        _write(
            repo,
            "docs/notes/flow-merge-public.md",
            "---\nbase: &b\n  tags: [docs]\n{<<: *b}\n---\n",
        ),
        # A QUOTED `"<<"` is the plain string key `<<`, not a merge key, and a quoted
        # `"|2"` is a plain string, not a block-scalar header (#15936 review).
        _write(repo, "docs/notes/quoted-merge-key-honest.md", '---\n"<<": hello\n---\n'),
        _write(
            repo,
            "docs/notes/quoted-block-header-string.md",
            '---\nconfidential: "|2"\n---\n',
        ),
        # An indentless merge sequence whose items name no guard key still publishes.
        _write(
            repo,
            "docs/notes/merge-indentless-sequence-honest.md",
            "---\n<<:\n- tags: [docs]\n---\n",
        ),
        # Honest forms this parser must still publish: a wrapped quoted prose value (its
        # continuation is text, even at column 0), an indented merge sequence, an anchor on
        # its own line, a multi-line anchored flow mapping, and plain keys spelled like the
        # merge / tag forms (#15936 review).
        _write(
            repo,
            "docs/notes/multiline-quoted-title.md",
            '---\ntitle: "line one\n  line two"\n---\n',
        ),
        _write(
            repo,
            "docs/notes/multiline-quoted-column-zero.md",
            '---\ntitle: "a\nconfidential: true"\n---\n',
        ),
        _write(
            repo,
            "docs/notes/merge-indented-block-sequence-honest.md",
            "---\nbase: &b\n  tags: [docs]\n<<:\n  - *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-own-line-honest.md",
            "---\nbase:\n  &b\n  - tags: docs\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-flow-multiline-honest.md",
            "---\nbase: &b {\n  tags: [docs]\n}\n<<: *b\n---\n",
        ),
        _write(
            repo, "docs/notes/flow-plain-merge-looking-key.md", "---\n{<<:b, tags: [docs]}\n---\n"
        ),
        _write(
            repo,
            "docs/notes/tag-str-merge-looking-key.md",
            "---\nbase: &b\n  tags: [docs]\n!!str <<: x\n---\n",
        ),
        # A flow merge whose value is a LITERAL mapping is honest, and an anchor on its
        # own line before a mapping (or a flow node on the next line) resolves.
        _write(
            repo,
            "docs/notes/flow-merge-literal-mapping-honest.md",
            "---\n{<<: {tags: x}}\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-own-line-mapping-honest.md",
            "---\nbase:\n  &b\n  tags: [docs]\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/anchor-flow-on-next-line-honest.md",
            "---\nbase:\n  &b {tags: [docs]}\n<<: *b\n---\n",
        ),
        # Node properties in either order around an anchor, and a multi-line flow merge
        # value opened on the `<<:` line, still publish (#15936 review).
        _write(
            repo,
            "docs/notes/anchor-tag-property-honest.md",
            "---\nbase: !!map &b\n  tags: [docs]\n<<: *b\n---\n",
        ),
        _write(
            repo,
            "docs/notes/flow-merge-multiline-honest.md",
            "---\n<<: {\n  tags: x}\n---\n",
        ),
        # A tagged non-merge `<<` key in a flow mapping is a plain string key.
        _write(
            repo,
            "docs/notes/flow-tag-str-merge-looking-key.md",
            "---\n{!!str <<: hello}\n---\n",
        ),
        # A decorated document-start marker with honest inline root content publishes.
        _write(
            repo,
            "docs/notes/decorated-marker-inline-public.md",
            "---\n--- {tags: [docs]}\n---\n",
        ),
        # A wrapped quoted value that merely MENTIONS a guard key publishes, and a merge
        # value carrying a node property still resolves.
        _write(
            repo,
            "docs/notes/multiline-quoted-guard-word.md",
            '---\ntitle: "line one\nconfidential: true\n"\n---\n',
        ),
        _write(
            repo,
            "docs/notes/merge-node-property-honest.md",
            "---\n<<: !!map {tags: x}\n---\n",
        ),
    ]

    code, out, _ = _run(capsys, "--root", str(repo), *refused)
    assert code == 1, out
    for path in refused:
        assert f"── {path}" in out, path

    code, out, err = _run(capsys, "--root", str(repo), *allowed)
    assert code == 0, out + err


# ── Layer 1.5: the local semantic pass ───────────────────────────────────────


def _candidates(repo: Path) -> list[str]:
    """A changed-markdown set spanning every branch of the semantic candidate filter."""
    return [
        _write(repo, "docs/research/new-comparison.md", PUBLIC_DOC),
        _write(repo, "docs/research/declared-public.md", "---\naudience: public\n---\n# T\n"),
        _write(repo, "tests/fixtures/new-fixture.md", PUBLIC_DOC),
        _write(repo, "docs/research/not-markdown.py", "print('x')\n"),
    ]


def _configure_key(monkeypatch: pytest.MonkeyPatch, *, key: str | None) -> None:
    """Point the key resolution at a throwaway HOME, so the box's own store is not read."""
    monkeypatch.setenv("HOME", str(REPO / ".nonexistent-home"))
    for name in guard.SEMANTIC_KEY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    if key is not None:
        monkeypatch.setenv("TYPESAFE_API_KEY", key)


def _answer(label: str) -> dict:
    return {"answers": {"classify_doc0": {"type": "choice", "choice": label}}, "model": "jev"}


def test_the_semantic_layer_blocks_only_private_strategy_and_commercial(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The closed 3-way label decides the outcome, and only one label blocks.

    `uncertain` must PASS: the model has to have an honest answer that is not a coin flip,
    or it will guess `private` on an architecture doc and the layer becomes a tax. The
    payload is asserted at the transport boundary so the real request builder and the real
    answer parser are exercised — a fake on `semantic_verdict` would test nothing."""
    _configure_key(monkeypatch, key="k")

    seen: list[dict] = []

    def answer_with(label: str):
        """A transport that records the request and answers with ONE label."""

        def post(payload: dict, key: str, timeout: float) -> dict:
            seen.append(payload)
            return _answer(label)

        return post

    for label, expected in (
        ("private_strategy_or_commercial", 1),
        ("public_technical_doc", 0),
        ("uncertain", 0),
    ):
        monkeypatch.setattr(guard, "_post", answer_with(label))
        code, out, err = _run(capsys, "--root", str(repo), *_candidates(repo), "--semantic")
        assert code == expected, f"{label}: {out}{err}"

    # Only the plain new document was ever asked about: `audience: public` already answered
    # the question, a fixture corpus is not product documentation, and a `.py` file is not a
    # markdown document. One covered class, not four.
    asked = [json.dumps(payload) for payload in seen]
    assert len(asked) == 3, asked
    assert all("docs/research/new-comparison.md" in payload for payload in asked)

    # The blocking verdict carries the same AX block as Layer 1: why + destination + override.
    monkeypatch.setattr(guard, "_post", lambda p, k, t: _answer("private_strategy_or_commercial"))
    code, out, _ = _run(
        capsys, "--root", str(repo), "docs/research/new-comparison.md", "--semantic"
    )
    assert code == 1
    assert "semantic" in out
    assert "premise-labs/docs/research/new-comparison.md" in out
    assert "audience: public" in out


def test_the_semantic_layer_honours_the_override_it_prints(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal must not print a remedy that does not work on the layer that refused.

    The Layer 1.5 refusal prints the same block as Layer 1, including
    `# public-repo-ok: <reason>`. Measured before this was pinned: that marker cleared
    Layer 1 but was never consulted by the Layer 1.5 candidate filter, so an author who
    did exactly what the refusal asked was refused again with an identical message — the
    shape that teaches `--no-verify`, on a gate whose whole design is "the override is
    the point"."""
    _configure_key(monkeypatch, key="k")
    monkeypatch.setattr(guard, "_post", lambda p, k, t: _answer("private_strategy_or_commercial"))

    marked = _write(repo, "docs/research/marked.md", "# public-repo-ok: published survey\n\n# T\n")
    unmarked = _write(repo, "docs/research/unmarked.md", PUBLIC_DOC)

    code, out, _ = _run(capsys, "--root", str(repo), marked, "--semantic")
    assert code == 0, out

    code, out, _ = _run(capsys, "--root", str(repo), unmarked, "--semantic")
    assert code == 1, out
    assert "semantic" in out


def test_the_semantic_layer_fails_open_on_every_way_the_call_can_fail(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unconfigured, offline, timed out, erroring or unreadable → WARN and pass.

    Layer 1.5 is a local convenience over a network dependency, and it must never be the
    reason a push cannot happen: a fork without a key, an offline laptop and a slow endpoint
    are all ordinary. Each arm asserts the SAME two things — exit 0 (the deterministic layer
    passed) and exactly one warning line, so a silent skip cannot pass as a clean run."""
    _configure_key(monkeypatch, key=None)
    code, out, err = _run(capsys, "--root", str(repo), *_candidates(repo), "--semantic")
    assert code == 0, out
    assert len(err.strip().splitlines()) == 1, err
    assert "FAILING OPEN" in err

    _configure_key(monkeypatch, key="k")

    def raise_timeout(payload: dict, key: str, timeout: float) -> dict:
        raise TimeoutError("timed out")

    def raise_offline(payload: dict, key: str, timeout: float) -> dict:
        raise urllib.error.URLError("no route to host")

    def raise_http(payload: dict, key: str, timeout: float) -> dict:
        raise urllib.error.HTTPError(guard.SEMANTIC_ENDPOINT, 429, "slow down", {}, None)

    def raise_malformed(payload: dict, key: str, timeout: float) -> dict:
        # ⛔ NOT an OSError: `BadStatusLine`/`IncompleteRead`/`LineTooLong` inherit from
        # `http.client.HTTPException`, so leaving them out of the caught tuple lets a
        # truncated or proxied response escape as a traceback whose exit status is 1 —
        # the code this tool defines as "refused". Measured before it was caught: a
        # flaky endpoint blocked a push and read as a confidentiality verdict.
        raise http.client.BadStatusLine("malformed")

    unreadable = [
        lambda p, k, t: {},
        lambda p, k, t: {"answers": {}},
        lambda p, k, t: _answer("some_label_the_caller_never_offered"),
    ]
    for arm in (raise_timeout, raise_offline, raise_http, raise_malformed, *unreadable):
        monkeypatch.setattr(guard, "_post", arm)
        code, out, err = _run(capsys, "--root", str(repo), *_candidates(repo), "--semantic")
        assert code == 0, f"{arm}: {out}{err}"
        assert "FAILING OPEN" in err, f"{arm}: {err}"


def test_the_semantic_layer_is_refused_with_all(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--semantic --all` is a usage error, not a whole-repository billing event.

    Layer 1.5 classifies what a CHANGE adds. `--all` would be one billed call per tracked
    markdown document, so the pair is refused where it is asked for rather than left to a
    reader of the run's cost."""
    with pytest.raises(SystemExit) as caught:
        guard.main(["--root", str(repo), "--all", "--semantic"])
    assert caught.value.code == 2


# ── the real tree ────────────────────────────────────────────────────────────


def test_the_repository_itself_is_clean(capsys: pytest.CaptureFixture[str]) -> None:
    """`--all` on this checkout exits 0 — the arm CI runs.

    Not a tautology: it is the assertion that no tracked file trips a private rule, which is
    what makes the CI job's green meaningful and is the check that would have caught the 22
    files #15919 retired."""
    code, out, err = _run(capsys, "--all")
    assert code == 0, out + err
    assert "OK" in out


# ── the three target modes: what each one grades ────────────────────────────


def _git(root: Path, *args: str) -> str:
    """One git call in the throwaway repo, with an identity configured in it.

    `-c user.name/email` per invocation rather than a global config: the test must not
    depend on the box's git identity (CI has none) and must not touch the developer's.
    """
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t.t", *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return proc.stdout


def _git_repo(root: Path) -> None:
    """A throwaway git repo — the file-set derivation is git's answer, not ours."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _write(root, "docs/architecture/STORAGE.md", PUBLIC_DOC)
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")


def test_each_target_mode_grades_the_file_set_it_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--staged`, `--diff` and `--all` answer different questions, and each one is right.

    This is the mode that decides *what* is graded — the whole of both hooks — and it is
    the arm where a silent regression disables the prevention layer while the suite stays
    green. Three properties, in the order they matter:

    1. `--staged` grades what the commit is about to record;
    2. `--diff <base>` grades the HISTORY the push publishes, so a document added in one
       commit and deleted in the next is still refused — the deletion does not unpublish it
       (`CONTRIBUTING.md`), and a tree-shaped population cannot see it at all;
    3. `--all` grades the tree, which by then is clean — the two answers differ because
       they are different questions, not because one of them is broken.
    """
    repo = tmp_path / "scratch"
    _git_repo(repo)
    base = _git(repo, "rev-list", "--max-parents=0", "HEAD").strip()

    # `--all` (the CI command) exited 2 on a tracked SYMLINK that resolves to a directory —
    # a third "no object to grade" answer that had no remedy at all (#15929 review).
    _write(repo, "realdir/f.md", "# f\n")
    (repo / "linkdir").symlink_to("realdir", target_is_directory=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "a symlink to a directory")
    code, out, err = _run(capsys, "--root", str(repo), "--all")
    assert code == 0, out + err

    # 1. Staged: the file is in the index, not yet a commit.
    _write(repo, "product/strategy/launch.md", "# Sequencing\n")
    _git(repo, "add", ".")
    code, out, _ = _run(capsys, "--root", str(repo), "--staged")
    assert code == 1, out
    assert "product/strategy/launch.md" in out

    # 2. Committed, then DELETED in the same branch: still published by the push.
    _git(repo, "commit", "-qm", "add")
    _git(repo, "rm", "-q", "product/strategy/launch.md")
    _git(repo, "commit", "-qm", "remove")
    code, out, _ = _run(capsys, "--root", str(repo), "--diff", base)
    assert code == 1, out
    assert "product/strategy/launch.md" in out

    # 3. The tree itself is clean now — same repository, different question.
    code, out, _ = _run(capsys, "--root", str(repo), "--all")
    assert code == 0, out

    # 4. A branch that PREDATES a base which deleted a private path is not asked about it.
    # A two-dot diff would list main's deletions against this tree and refuse a push that
    # publishes none of them — measured on a clean checkout at the commit before #15919
    # merged: 22 refusals for files the lane never touched, with advice that would be wrong
    # to follow. The population is the branch's own divergence, i.e. the merge base.
    stale = tmp_path / "stale"
    _git_repo(stale)
    _write(stale, "product/competition/rival.md", "# Profile\n")
    _git(stale, "add", ".")
    _git(stale, "commit", "-qm", "profile")
    _git(stale, "checkout", "-q", "-b", "feature")
    _git(stale, "checkout", "-q", "main")
    _git(stale, "rm", "-q", "product/competition/rival.md")
    _git(stale, "commit", "-qm", "retire")
    _git(stale, "checkout", "-q", "feature")
    code, out, _ = _run(capsys, "--root", str(stale), "--diff", "main")
    assert code == 0, out
    # An EMPTY population, not a clean non-empty one: the branch publishes nothing.
    assert "0 file(s)" in out, out


def test_the_git_modes_grade_the_bytes_git_will_ship(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--staged` grades the INDEX and `--diff` grades HEAD — never the working tree.

    `test_each_target_mode_grades_the_file_set_it_claims` pins WHICH files each mode
    grades; this pins WHICH BYTES of them, and the second half is where the false PASS
    lived: the working tree is a THIRD state, so a private declaration in the index plus a
    scrubbed on-disk copy read as clean while the commit recorded the private blob
    (measured before this fix: `--staged` printed `OK — 1 file(s) checked` and exited 0).
    Same shape on pre-push, where HEAD is what leaves the machine.

    One behaviour across both wired modes, so one test — the assertion is "the bytes that
    ship decide", not "this mode has an `if`"."""
    repo = tmp_path / "scratch"
    _git_repo(repo)
    base = _git(repo, "rev-list", "--max-parents=0", "HEAD").strip()
    path = "docs/notes/private.md"

    # --staged: the declaration is in the INDEX; the disk copy no longer has it.
    _write(repo, path, "---\naudience: private\n---\n\n# Notes\n")
    _git(repo, "add", path)
    _write(repo, path, "# Notes\n")
    code, out, _ = _run(capsys, "--root", str(repo), "--staged")
    assert code == 1, out
    assert "audience: private" in out

    # --diff: the declaration is in HEAD (the commit records the INDEX, still private),
    # the working tree diverges again, so HEAD's bytes are what must be graded.
    _git(repo, "commit", "-qm", "private")
    assert "audience: private" in _git(repo, "show", f"HEAD:{path}")
    _write(repo, path, "# Notes\n")
    code, out, _ = _run(capsys, "--root", str(repo), "--diff", base)
    assert code == 1, out
    assert "audience: private" in out


def test_a_positional_path_is_normalised_before_it_is_graded(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The path an author NAMED is the path that gets graded, however it is spelled.

    The positional form is what the docs tell an author to run, and the shell/editor shapes
    it: tab-completion gives `./docs/…`, "copy path" gives an absolute one. The rules are
    anchored `^…$`, so a verbatim `./product/strategy/x.md` matched nothing and the tool
    reported it publishable — a false PASS in the tool whose purpose is to refuse (#15921
    review). An absolute path OUTSIDE the root cannot be graded at all, so it exits 2: "I
    did not check this" must never read as "this is clean"."""
    _write(repo, "product/strategy/x.md", "# Sequencing\n")

    for spelling in (
        "product/strategy/x.md",
        "./product/strategy/x.md",
        str(repo / "product/strategy/x.md"),
    ):
        code, out, _ = _run(capsys, "--root", str(repo), spelling)
        assert code == 1, f"{spelling}: {out}"
        assert "── product/strategy/x.md" in out, spelling

    # Outside the root: a usage error (2), not a pass.
    outside = _write(repo.parent, "elsewhere/notes.md", "# Notes\n")
    code, _, err = _run(capsys, "--root", str(repo), str(repo.parent / outside))
    assert code == 2, err

    # A DIRECTORY, an absent path and a Windows-spelled path are not files this run graded,
    # and reporting them as `checked` was a pass over nothing (#15929 review).
    (repo / "docs" / "notes").mkdir(parents=True, exist_ok=True)
    for positional in ("docs/notes", "docs/notes/", "docs/notes/nope.md", "docs\\notes\\x.md"):
        code, out, err = _run(capsys, "--root", str(repo), positional)
        assert code == 2, f"{positional}: {out}{err}"

    # …and neither may a MODE be silently dropped by a positional: `--all <path>` grades one
    # file and exits 0, which a caller reading only the exit code reads as "the tree is clean".
    for flag in ("--all", "--staged"):
        with pytest.raises(SystemExit) as caught:
            guard.main(["--root", str(repo), flag, "product/strategy/x.md"])
        assert caught.value.code == 2

    # `--diff` and positional paths are different target sets; silently letting the
    # positional branch win would grade the working tree with both flags ignored.
    with pytest.raises(SystemExit) as caught:
        guard.main(["--root", str(repo), "--diff", "HEAD", "product/strategy/x.md"])
    assert caught.value.code == 2


def test_diff_at_grades_the_ref_being_pushed_not_this_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--diff --at <sha>` grades the ref git is publishing, not this checkout's HEAD.

    git hands a pre-push hook the refs it is about to publish on stdin. Without `--at`, the
    hook graded `HEAD`, so `git push origin other-branch` from a checkout on a different
    branch published commits the local layer never looked at — a fail-open in the only
    check that can refuse before the object leaves the machine (#15921 review).

    Two answers from ONE repository: the pushed branch is refused, and this checkout (which
    is clean) still reports clean. A test that only asserted the refusal would pass for a
    guard that graded every commit it could reach."""
    repo = tmp_path / "scratch"
    _git_repo(repo)
    base = _git(repo, "rev-list", "--max-parents=0", "HEAD").strip()

    _git(repo, "checkout", "-q", "-b", "side")
    _write(repo, "product/strategy/launch.md", "# Sequencing\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "side")
    pushed = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "main")

    # This checkout is clean, so a HEAD-graded run says nothing about `side`.
    code, out, _ = _run(capsys, "--root", str(repo), "--diff", base)
    assert code == 0, out

    # The ref being pushed is graded, and it carries a private document.
    code, out, _ = _run(capsys, "--root", str(repo), "--diff", base, "--at", pushed)
    assert code == 1, out
    assert "product/strategy/launch.md" in out


def test_a_missing_merge_base_is_announced_and_bounded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A degraded base is SAID OUT LOUD and does not invent paths to refuse.

    `merge-base` also fails on a SHALLOW clone, and the old fallback set the base to `ref`,
    which made the range the whole visible history: on this repo's own shallow worktree that
    was 5,608 targets, 69 s, and 21 refusals for documents absent at the pushed commit —
    each advising an override on a file that is not in the tree, which is the shape that
    teaches `--no-verify` (#15921 review). With no merge base the add-then-delete arm cannot
    be answered at all, so it is not run and that is warned about rather than counted as
    clean."""
    repo = tmp_path / "scratch"
    _git_repo(repo)

    # A private document that main added and then deleted: absent at HEAD, so only the
    # add-then-delete arm can see it — and only when the range is trustworthy.
    _write(repo, "product/strategy/retired.md", "# Retired\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add a private doc")
    _git(repo, "rm", "-q", "product/strategy/retired.md")
    _git(repo, "commit", "-qm", "remove it")
    # …and one that main still carries at HEAD, so the degraded run has something real to
    # grade: it differs from the unrelated history AND exists at the pushed commit.
    _write(repo, "docs/gtm/current.md", "# Current motion\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add a still-present private doc")
    root = _git(repo, "rev-list", "--max-parents=0", "HEAD").strip()

    # An UNRELATED history: `merge-base` between main and this tip cannot exist.
    _git(repo, "checkout", "-q", "--orphan", "orphan")
    _git(repo, "rm", "-rq", "--cached", ".")
    _write(repo, "docs/orphan.md", "# Orphan\n")
    _git(repo, "add", "docs/orphan.md")
    _git(repo, "commit", "-qm", "orphan")
    unrelated = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "-f", "main")

    # The premise: on a trustworthy range (`root` is an ancestor) BOTH documents are
    # refused — the one the history added and deleted, and the one still in the tree.
    # Without this the degraded run below proves nothing.
    code, out, _ = _run(capsys, "--root", str(repo), "--diff", root)
    assert code == 1, out
    assert "product/strategy/retired.md" in out
    assert "docs/gtm/current.md" in out

    code, out, err = _run(capsys, "--root", str(repo), "--diff", unrelated)
    assert code == 1, out + err
    assert "cannot find a merge base" in err
    assert "unshallow" in err
    # Bounded to what the push actually publishes: the document that main deleted is not
    # refused (the old `base = ref` fallback refused it, and 21 like it on the real repo),
    # while the private document that DOES differ and still exists is still graded — the
    # bound is not a pass over nothing.
    assert "product/strategy/retired.md" not in out
    assert "docs/gtm/current.md" in out

    # …and with NOTHING refused, a degraded range is the THIRD state, not a pass: the arm
    # that could not be measured is not claimed clean (`--at` an earlier commit that does
    # not carry the still-present private document).
    earlier = _git(repo, "rev-parse", "HEAD~1").strip()
    code, out, err = _run(capsys, "--root", str(repo), "--diff", unrelated, "--at", earlier)
    assert code == 3, out + err
    assert "PARTIAL" in out
    assert "NOT measured" in out + err


def test_a_file_that_cannot_be_read_is_not_a_pass(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`None` from the reader means "does not exist", never "I could not read it".

    A `chmod 000` document that declares `confidential: true` graded clean — path rules
    only, no warning, exit 0 — because an `OSError` and an absent file took the same return
    value. "I did not check this" reading as "this is clean" is the class the positional
    `UsageError` closed on the other axis (#15929 review), so an unreadable file is exit 2:
    a third state, distinguishable from both a pass and a refusal."""
    if os.geteuid() == 0:  # root reads it anyway; the case needs a permission bit to bite
        pytest.skip("running as root: file permissions cannot make a file unreadable")
    unreadable = _write(repo, "docs/notes/unreadable.md", "---\nconfidential: true\n---\n")
    (repo / unreadable).chmod(0o000)
    try:
        code, out, err = _run(capsys, "--root", str(repo), unreadable)
    finally:
        (repo / unreadable).chmod(0o644)
    assert code == 2, out + err
    assert "OK" not in out

    # The PARENT DIRECTORY unreadable is the trigger whose answer differed between
    # interpreters: `Path.is_file()` does not swallow EACCES, so on 3.12 the probe raised an
    # uncaught PermissionError (exit 1 — "refused") and on 3.14 it returned False, which read
    # as "does not exist" and graded the file clean (#15929 review). The probe is now the
    # read itself, so both interpreters answer the same way.
    locked = _write(repo, "docs/locked/secret.md", "---\nconfidential: true\n---\n")
    (repo / "docs/locked").chmod(0o000)
    try:
        code, out, err = _run(capsys, "--root", str(repo), locked)
    finally:
        (repo / "docs/locked").chmod(0o755)
    assert code == 2, out + err
    assert "OK" not in out


def test_a_target_set_that_cannot_be_derived_is_an_error_not_a_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No git repository must not read as "nothing to check".

    An empty population is the shape of a false PASS: the check would report OK over the
    zero files it managed to enumerate. Exit 2 is a third state — "could not run" — and it
    is distinguishable from 0 (clean) and 1 (refused) on purpose."""
    code, _, err = _run(capsys, "--root", str(tmp_path), "--all")
    assert code == 2, err
    assert "cannot determine the file set" in err

    code, _, err = _run(capsys, "--root", str(tmp_path), "--diff", "no-such-ref")
    assert code == 2, err


# ── two encodings that must not be able to disarm the guard ─────────────────


def test_a_byte_order_mark_cannot_disarm_the_frontmatter_or_the_marker(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A BOM is an encoding artifact, so it must not turn a check off.

    Measured before this was pinned: a file whose first bytes are `EF BB BF` decoded its
    `---` as `\\ufeff---`, so `frontmatter()` returned `{}` and the override-marker scan
    never matched — the "a document that SAYS it is private" half was off for any file a
    Windows editor or a generator had touched, AND the two escapes the refusal block prints
    did not work on it either. Both directions are graded here, because a fix that only
    makes the refusal fire would leave the override broken.

    Every encoding in `_TEXT_BOMS` is graded for the same reason, and UTF-16/32 are the ones
    that bite twice: they are MOSTLY NUL bytes, so the binary heuristic classified them as
    unreadable and skipped every content arm — the then-file-head reader returned None. Measured before
    the BOM table: `\\ufeff---\\nconfidential: true\\n---` as `utf-16-le` and `utf-16-be`
    both passed `--all`/`--staged`/`--diff`, while the UTF-8-BOM twin was refused.
    `Out-File`/`>` in PowerShell 5.1 and Notepad's "Unicode" write exactly those bytes."""
    bom = "\ufeff"
    utf8_doc = f"{bom}---\nconfidential: true\n---\n"
    public_doc = f"{bom}---\naudience: public\n---\n"

    refused = [
        _write(repo, "docs/notes/bom-private.md", utf8_doc),
        _write_bytes(repo, "docs/notes/utf16le-private.md", utf8_doc.encode("utf-16-le")),
        _write_bytes(repo, "docs/notes/utf16be-private.md", utf8_doc.encode("utf-16-be")),
        _write_bytes(repo, "docs/notes/utf32le-private.md", utf8_doc.encode("utf-32-le")),
    ]
    code, out, _ = _run(capsys, "--root", str(repo), *refused)
    assert code == 1, out
    for path in refused:
        assert f"── {path}" in out, path
    assert out.count("confidential: true") >= len(refused)

    allowed = [
        _write(repo, "docs/notes/bom-public.md", public_doc),
        _write(repo, "docs/gtm/bom-marked.md", f"{bom}# public-repo-ok: published example\n"),
        # The override must survive the encoding too, or the refusal prints an escape
        # that does not work on the files it is aimed at.
        _write_bytes(repo, "docs/notes/utf16le-public.md", public_doc.encode("utf-16-le")),
    ]
    code, out, _ = _run(capsys, "--root", str(repo), *allowed)
    assert code == 0, out


def test_a_path_rule_names_a_directory_and_directories_have_no_case(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`product/Strategy/` is the same directory on the fleet's macOS boxes.

    A case-sensitive rule made the verdict depend on the spelling stored in the index
    rather than on which directory the file is in — and a capitalised directory is a normal
    thing for an agent to write."""
    refused = [
        _write(repo, "product/Strategy/launch.md", "# Sequencing\n"),
        _write(repo, "docs/Sales/playbook.md", "# Playbook\n"),
        _write(repo, "Docs/gtm/motion.md", "# Motion\n"),
    ]
    code, out, _ = _run(capsys, "--root", str(repo), *refused)
    assert code == 1, out
    assert out.count("── ") == len(refused)


def test_a_fixture_corpus_exemption_folds_case_like_the_rules_do(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exemption and the rules must agree about case, or one of them is wrong.

    The rules are case-insensitive because on the fleet's macOS boxes `product/Strategy/`
    IS `product/strategy/`. An exact-match prefix test for the fixture corpus broke the
    other direction of the same fact: `engineering/Experiments/D9-UNIT-ECONOMICS.md` was
    refused (a legitimate synthetic fixture, over-blocked) while the lowercase spelling is
    exempt — i.e. the verdict depended on spelling."""
    allowed = _write(repo, "engineering/Experiments/E017/D9-UNIT-ECONOMICS.md", "# Q3\n")
    code, out, _ = _run(capsys, "--root", str(repo), allowed)
    assert code == 0, out

    refused = _write(repo, "Product/Strategy/launch.md", "# Sequencing\n")
    code, out, _ = _run(capsys, "--root", str(repo), refused)
    assert code == 1, out
