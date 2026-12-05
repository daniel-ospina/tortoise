import json, collections
rows=[r for r in json.load(open('.audit/rows.json')) if r['document'].lower().endswith(('.md','.rst','.txt'))]

CANONICAL_DOCS = {
 'docs/ONTOLOGY.md':'the approved types and predicates — issue canonical set #1',
 'docs/architecture/STORAGE-ARCHITECTURE.md':'the storage-architecture document — issue canonical set #2',
 'docs/product/canonical-mcp-tools.md':'the approved MCP tool roster — issue canonical set #3',
 'docs/product/canonical-sdk-methods.md':'the approved SDK method roster — issue canonical set #3',
 'docs/product/mcp-sdk-surface.md':'the roster, rendered — issue canonical set #3',
 'docs/product/beta-sdk-surface.md':'the public SDK contract — issue canonical set #4',
 'docs/product/bridge-table.md':'the roster bridge table — part of the tool roster',
 'docs/product/mcp-rename-table.md':'the roster rename map — part of the tool roster',
 'docs/INGEST_CONTRACT.md':'a public contract other things depend on — issue canonical set #4',
}
# per-FILE overrides: the assertion grades the PRODUCT (or the installer/serving
# behaviour), not the document's prose. These are scanner false positives: the
# scanner cannot tell "reads a doc" from "grades what wrote the doc".
BEHAVIOUR = {
 'tests/test_installer_agents_block_3429.py':'the installer WRITES the AGENTS.md block; the assertions grade the installer (idempotence, single block, foreign text preserved) — the document is the product output, not a doc pin',
 'tests/test_installer_preserves_foreign_skill_content.py':'grades the installer preserving foreign skill content — product output',
 'tests/test_served_skill_byte_parity.py':'grades byte parity between the repo copy and the served copy — product serving behaviour',
 'tests/test_capture_disclosure_template.py':'grades the rendered disclosure template — product output',
 'tests/test_ci_selection.py':'hands a document PATH to the CI selector and grades the selector\'s answer — the document is an input, not a subject',
 'tests/test_served_skills.py':'grades which skills are served — product behaviour',
 'tests/test_substrate_map.py':'traverses product code paths named in a skill doc — behaviour (verified by inspection: the asserts grade traversal results)',
}
# documents that are graded but whose canonical status is genuinely open
UNCERTAIN_DOCS = {
 'docs/retention-and-deletion.md':'is the retention promise a public contract (canonical) or an ordinary doc (pin)? The issue names "a public contract other things depend on" without defining the boundary.',
 'docs/durability-posture.md':'same question as retention-and-deletion: a promise to customers, but #4336 does not name posture docs in the canonical set.',
 'tests/eval/w2-960/transcript.txt':'a tracked test fixture: is asserting the fixture\'s own content a pin over an artifact, or part of the product\'s parsing contract?',
 'AGENTS.md':'agent-instruction artifact: not in the issue\'s canonical set, but it IS the fleet\'s behavioural contract — the issue does not say whether agent instructions count as "a public contract".',
 'MEMORY.md':'an agent-instruction artifact with its own stated hygiene contract (see test_memory_md_hygiene.py). Same open question as AGENTS.md.',
 'tortoise/onboarding/SKILL.md':'a SHIPPED product skill: its content is delivered to users, so is it a public contract (canonical) or ordinary prose (pin)? #4336 does not say.',
}

# Files already authorised for deletion by an OPEN issue. Per the brief these are NOT
# re-listed as findings: the deletion lane takes their verdict from those issues' own
# per-test tables, which are more specific than a per-file verdict here.
ALREADY = {
 'tests/test_10000_cache_projection_cite_pin.py':'#15351 / #15355 — DELETE whole',
 'tests/test_10191_record_move_doc_pin.py':'#15355 — DELETE whole (supersedes #15351 KEEP: its behaviour asserts are duplicated in test_record_projection.py and test_9836)',
 'tests/test_10554_remeasurement_claims.py':'#15355 — DELETE whole',
 'tests/test_11923_goal_measurement_doc_consistency.py':'#15355 — DELETE whole',
 'tests/test_12184_shifted_cites.py':'#15351 / #15355 — DELETE whole',
 'tests/test_blog_authoring_doc.py':'#15355 — DELETE whole',
 'tests/test_capstone_1976_report_claims.py':'#15355 — DELETE whole',
 'tests/test_csp_plan_doc_consistency.py':'#15355 — DELETE whole',
 'tests/test_evidence_8503_claims.py':'#15355 — DELETE whole',
 'tests/test_extractor_v4_citation_rot.py':'#15355 — DELETE whole',
 'tests/test_memory_md_hygiene.py':'#15355 — DELETE whole',
}

def cls(r):
    f, d = r['file'], r['document']
    if f in ALREADY: return 'ALREADY-AUTHORISED', ALREADY[f]
    if f in BEHAVIOUR: return 'BEHAVIOUR', BEHAVIOUR[f]
    if d in CANONICAL_DOCS: return 'CANONICAL', CANONICAL_DOCS[d]
    if d in UNCERTAIN_DOCS: return 'UNCERTAIN', UNCERTAIN_DOCS[d]
    return 'PIN', None

def why(r, label, base):
    f, d = r['file'], r['document']
    if label in ('BEHAVIOUR','ALREADY-AUTHORISED'): return base
    if label == 'CANONICAL':
        s = base
        if 'CHANGELOG' in d: return 'UNREACHABLE'
        return s + ' — the test is not the gate; gate the PERMISSION (an approval token), keep the test'
    if label == 'UNCERTAIN': return base
    if d.endswith('-CHANGELOG.md') or '/CHANGELOG' in d:
        return '#4336 excludes changelogs explicitly — "a changelog exists to change"; the pin enforces stale history'
    if d.startswith(('docs/evidence/','docs/epics/','docs/plans/','docs/research/','docs/benchmarks/')):
        return 'recorded evidence/plan/decision artifact: #4336 excludes recorded decision documents — locking one enforces a stale snapshot of reasoning'
    if d.startswith(('docs/runbook/','docs/ops/','docs/infra-runbook')):
        return 'runbook/ops prose an agent may edit freely; the pin reds on wording, not behaviour'
    if d in ('README.md','CLAUDE.md'): return 'ordinary prose an agent may edit freely; the pin reds on wording'
    if d == 'docs/00_index.md': return 'the docs index: a registration test — the artefact-about-the-product treadmill #15350 deleted the family of'
    if d.startswith('docs/architecture/'): return 'recorded architecture/decision document — #4336 excludes these explicitly ("locking each is VERY annoying", and the pin enforces a stale snapshot)'
    if d.startswith('website/'): return 'website prose; an agent may edit freely, the pin only freezes wording'
    if d.startswith('docs/ax/') or d.startswith('docs/product/'): return 'product/ax prose not in the canonical set; the pin freezes wording'
    return 'ordinary document prose an agent may edit freely — no owner permission is required, so the pin is the wrong instrument (#4336)'

out=[]
for r in sorted(rows, key=lambda r:(r['document'], r['file'], r['line'])):
    label, base = cls(r)
    if base == 'UNREACHABLE': continue
    out.append((r,label,why(r,label,base)))

c=collections.Counter(l for _,l,_ in out)
print('COUNTS', dict(c), 'TOTAL', len(out))
byf=collections.Counter(r['file'] for r,_,_ in out)
lines=["| file:line | asserts | artifact | verdict | why |","|---|---|---|---|---|"]
for r,label,w in out:
    lines.append(f"| `{r['file']}:{r['line']}` | `{r['asserts']}` | `{r['document']}` | **{label}** | {w} |")
perfile=collections.defaultdict(collections.Counter)
for r,label,w in out: perfile[r['file']][label]+=1
pl=["| test file | rows | PIN | CANONICAL | UNCERTAIN | BEHAVIOUR | ALREADY-AUTH |","|---|---:|---:|---:|---:|---:|---:|"]
for f in sorted(perfile, key=lambda x:-sum(perfile[x].values())):
    c=perfile[f]
    pl.append(f"| `{f}` | {sum(c.values())} | {c['PIN']} | {c['CANONICAL']} | {c['UNCERTAIN']} | {c['BEHAVIOUR']} | {c['ALREADY-AUTHORISED']} |")
open('docs/evidence/4336-test-pin-audit/BY-FILE.md','w').write(
 "# Counts by test file — for batching the deletion work\n\n"
 f"Total **{len(out)} rows** across **{len(perfile)} files**.\n\n" + "\n".join(pl) + "\n")
open('docs/evidence/4336-test-pin-audit/ROWS.md','w').write(
 "# Every classified row — one line per hit\n\n"
 f"Generated by `uv run python tools/audit_doc_pins.py --json` + the classification table in\n"
 f"`README.md`. Counts: {dict(c)} — **{len(out)} rows**, {len(byf)} files.\n\n" + "\n".join(lines) + "\n")
print(open('docs/evidence/4336-test-pin-audit/ROWS.md').read()[:1500])
