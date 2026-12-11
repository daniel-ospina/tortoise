"""Dump the rendered S2 prompt to a readable .md, with a size audit (#14936).

WHY
---
The owner asked to read the 38,590-character S2 prompt and doubted it needs to be
that long. A 38 k prompt is a claim that needs a breakdown: which region costs how
much, what is repeated, and what the model is actually being asked to do in one shot.

This writes two files next to each other:
  <out>.md      — the prompt itself, with region markers inserted so it can be read
  <out>.audit.md — the byte/token share per region, plus duplicates found

WHY THE TRANSCRIPT IS FENCED (#15722)
-------------------------------------
The prompt is a VERBATIM transcript, not a document. Dumped bare, its own markdown
became the document's markdown, so the repo's linter read the prompt's `*` bullets as
this file's list style (MD004), its blank lines as double blanks (MD012), and its
lists as lists missing surrounding blanks (MD032) — 26 findings (MD004 x8, MD012 x6,
MD032 x12, measured on 7b1d2983c5 with markdownlint-cli2@0.23.3), none of them about
anything a human wrote. (The issue's per-rule split undercounts this file; the 38 total
is right. Re-measure rather than quoting a summary.) Fencing the transcript is also the honest representation:
the reader is looking AT the prompt, not at prose that happens to be shaped like it.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level 3.11+-only import would
# fail first (D9 shape). Must be the FIRST statement after the docstring and `__future__`, and
# `tests/test_entry_point_python_guard.py` derives its corpus from `tools/*.py`, so a new tool
# without this guard reds a test in `main` the moment it is staged. This tool landed (#14936/#15666)
# without it and has been reddening `test (b)` since.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/dump_s2_prompt.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/dump_s2_prompt.py`"
    )

import argparse
import re
from collections import Counter
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))


def fence_for(body: str) -> str:
    """A fence that `body` cannot terminate early.

    A prompt transcript may itself contain backtick runs (it talks about markdown,
    JSON and code). A 3-backtick fence around a body holding a ``` `` ``` region
    would close at that line and spill the rest of the prompt back into the
    document as prose — the very defect this fence exists to prevent. So the fence
    is always one backtick longer than the longest run in the body.
    """
    longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
    return "`" * max(3, longest + 1)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True, help="path WITHOUT extension")
    ap.add_argument("--core-only", action="store_true", help="render the classify-later variant")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    master = v2.build_master_list()
    prompt = v2.render_s2_prompt(master, core_only=True if args.core_only else None)

    out = args.out
    out.parent.mkdir(parents=True, exist_ok=True)

    # ---- region split: the template's own section headings, in render order
    lines = prompt.splitlines()
    regions: list[tuple[str, int, int]] = []
    cur_name = "(preamble)"
    cur_start = 0
    for i, line in enumerate(lines):
        is_heading = (
            line.isupper()
            and len(line.strip()) > 3
            and not line.strip().startswith(("-", "{", '"'))
        )
        if is_heading and i > cur_start:
            regions.append((cur_name, cur_start, i))
            cur_name = line.strip()[:70]
            cur_start = i
    regions.append((cur_name, cur_start, len(lines)))

    def size_of(a: int, b: int) -> int:
        return len("\n".join(lines[a:b]))

    total = len(prompt)

    # ---- write the prompt with region markers, so it can be read in context
    # The transcript AND its region markers go inside ONE fenced block: the
    # markers annotate regions of the prompt, so they belong beside the text they
    # describe, and inside a fence they are literal text rather than HTML comments
    # a reader has to hunt for. See the module docstring (WHY THE TRANSCRIPT IS
    # FENCED) for why nothing here is emitted as document structure.
    marked: list[str] = [
        f"<!-- S2 prompt as rendered on this host · {total:,} chars · "
        f"{len(prompt.split()):,} words · core_only={bool(args.core_only)} -->",
        "",
    ]
    body: list[str] = []
    for name, a, b in regions:
        pct = 100 * size_of(a, b) / total if total else 0
        body.append(f"<!-- ─── REGION: {name} — {size_of(a, b):,} chars ({pct:.0f}%) ─── -->")
        body.append("")
        body.extend(lines[a:b])
        body.append("")
    fence = fence_for(prompt)
    marked += [f"{fence}text", *body, fence]
    out.with_suffix(".md").write_text("\n".join(marked) + "\n")

    # ---- the audit
    words = Counter(w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\-]{2,}", prompt))
    repeated = [w for w, n in words.most_common(40) if n >= 25]
    audit = [
        f"# S2 prompt audit — {total:,} chars, {len(prompt.split()):,} words",
        "",
        "## Share per region (largest first)",
        "",
        "| region | chars | share |",
        "|---|---|---|",
    ]
    for name, a, b in sorted(regions, key=lambda r: -size_of(r[1], r[2])):
        pct = 100 * size_of(a, b) / total if total else 0
        audit.append(f"| `{name}` | {size_of(a, b):,} | {pct:.1f}% |")
    audit += [
        "",
        "## How many kinds are offered, and at what cost",
        "",
        f"- pack kinds: **{len(master.get('pack_kinds') or {})}**",
        f"- core point kinds: **{len(master.get('points') or {})}** "
        f"({', '.join((master.get('points') or {}).keys()) or 'none'})",
        f"- object/subject/event/chains groups: "
        f"{len(master.get('objects') or {})} / {len(master.get('subjects') or {})} / "
        f"{len(master.get('events') or {})} / {len(master.get('chains') or {})}",
        "",
        "## Words appearing 25+ times (repetition that may be compressible)",
        "",
        ", ".join(f"`{w}`×{words[w]}" for w in repeated[:30]) or "(none)",
        "",
        "## Read this with",
        "",
        "The question this prompt asks in ONE call: find entities, find events, find points,",
        "assign each a kind from the list above, attach subject/object/event slots, write a",
        "verbatim quote per point, decide lifecycle, and emit a fixed JSON contract. The kind",
        "experiment (#14936, `kind_menu_experiment.py`) measured that asking ONLY the kind",
        "question scores 9/17 while this bundled prompt scores 0/11 on the same rows — so the",
        "audit question is not only 'is it long' but 'how many tasks are in it'.",
    ]
    out.with_name(out.name + ".audit.md").write_text("\n".join(audit) + "\n")

    print(f"prompt : {out.with_suffix('.md')}")
    print(f"audit  : {out.with_name(out.name + '.audit.md')}")
    print(f"chars  : {total:,} | regions: {len(regions)} | pack kinds: {len(master.get('pack_kinds') or {})}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
