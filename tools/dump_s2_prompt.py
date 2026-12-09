"""Dump the rendered S2 prompt to a readable .md, with a size audit (#14936).

WHY
---
The owner asked to read the 38,590-character S2 prompt and doubted it needs to be
that long. A 38 k prompt is a claim that needs a breakdown: which region costs how
much, what is repeated, and what the model is actually being asked to do in one shot.

This writes two files next to each other:
  <out>.md      — the prompt itself, with region markers inserted so it can be read
  <out>.audit.md — the byte/token share per region, plus duplicates found
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))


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
    marked: list[str] = [
        f"<!-- S2 prompt as rendered on this host · {total:,} chars · "
        f"{len(prompt.split()):,} words · core_only={bool(args.core_only)} -->",
        "",
    ]
    for name, a, b in regions:
        pct = 100 * size_of(a, b) / total if total else 0
        marked.append(f"<!-- ─── REGION: {name} — {size_of(a, b):,} chars ({pct:.0f}%) ─── -->")
        marked.append("")
        marked.extend(lines[a:b])
        marked.append("")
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
