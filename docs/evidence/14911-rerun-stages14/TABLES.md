## Tallies

- **before:baseline-committed:** PASS 14, FAIL 20, UNMEASURED 8 (of 42)
- **before:before:** PASS 14, FAIL 19, UNMEASURED 9 (of 42)
- **after:after-run1:** PASS 17, FAIL 17, UNMEASURED 8 (of 42)
- **after:after-run2:** PASS 16, FAIL 18, UNMEASURED 8 (of 42)

## Stability — the same code, run twice

**BEFORE arm** — rows whose VALUE or VERDICT differs between two runs of the same code.

| ref | tier | profile | metric | before:baseline-committed | before:before |
|---|---|---|---|---|---|
| 8 | T-same-name-different-parent | product-strategy | `over_merge_count` | 0 | 0 |
| 14 | T-mitigation | core | `mitigation_lands` | 0 | 1.000 |
| 17 | T-evidence-ordering | core | `ep_order_correct` | 1.000 | 0 |
| 17 | T-evidence-ordering | product-strategy | `ep_order_correct` | 0 | 1.000 |
| 19 | (all tiers) | (all) | `relation_precision` | 0.200 | 0.136 |
| 23a | (all tiers) | (all) | `cost_usd` | 0.041 | 0.040 |
| 23b | (all tiers) | (all) | `tokens` | 814834 | 814053 |

**4 of 42 rows flip their VERDICT.**

**AFTER arm** — rows whose VALUE or VERDICT differs between two runs of the same code.

| ref | tier | profile | metric | after:after-run1 | after:after-run2 |
|---|---|---|---|---|---|
| 14 | T-mitigation | core | `mitigation_lands` | 1.000 | 0 |
| 14 | T-mitigation | product-strategy | `mitigation_lands` | 1.000 | 0 |
| 17 | T-evidence-ordering | product-strategy | `ep_order_correct` | 0 | 1.000 |
| 19 | (all tiers) | (all) | `relation_precision` | 0.269 | 0.273 |
| 23a | (all tiers) | (all) | `cost_usd` | 0.041 | 0.039 |
| 23b | (all tiers) | (all) | `tokens` | 820644 | 814786 |

**3 of 42 rows flip their VERDICT.**

## The 42 pre-registered rows (the bar did not move)

`moved` = the AFTER samples are disjoint from the BEFORE samples.

| ref | tier | profile | metric | bar | before | after | moved |
|---|---|---|---|---|---|---|---|
| 1 | T-easy | core | `relation_recall` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 1 | T-easy | product-strategy | `relation_recall` | >= 0.800 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 2 | T-easy | core | `entity_recall` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 2 | T-easy | product-strategy | `entity_recall` | >= 0.800 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 3 | T-cross-sentence | core | `relation_recall` | >= 0.600 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 3 | T-cross-sentence | product-strategy | `relation_recall` | >= 0.600 | 0 **FAIL**<br>0 **FAIL** | 1.000 **PASS**<br>1.000 **PASS** | **yes** |
| 4 | T-cross-paragraph | core | `relation_recall` | >= 0.400 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 4 | T-cross-paragraph | product-strategy | `relation_recall` | >= 0.400 | 0 **FAIL**<br>0 **FAIL** | 1.000 **PASS**<br>1.000 **PASS** | **yes** |
| 5 | T-cross-document | core | `reuse_ok` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 5 | T-cross-document | product-strategy | `reuse_ok` | >= 0.800 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 6 | T-cross-document | core | `relation_recall` | >= 0.400 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 6 | T-cross-document | product-strategy | `relation_recall` | >= 0.400 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 7 | T-alias | core | `alias_merge_accuracy` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 7 | T-alias | product-strategy | `alias_merge_accuracy` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 8 | T-same-name-different-parent | core | `over_merge_count` | == 0 | 0 **UNMEASURED**<br>0 **UNMEASURED** | 0 **UNMEASURED**<br>0 **UNMEASURED** | no |
| 8 | T-same-name-different-parent | product-strategy | `over_merge_count` | == 0 | 0 **PASS**<br>0 **UNMEASURED** | 0 **PASS**<br>0 **PASS** | no |
| 9 | T-portfolio-reuse | core | `reuse_ok` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 9 | T-portfolio-reuse | product-strategy | `reuse_ok` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 10 | T-nand | core | `nand_recall` | >= 0.700 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 10 | T-nand | product-strategy | `nand_recall` | >= 0.700 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 11 | T-nand | core | `nand_minus_cosine` | >= 0.200 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 11 | T-nand | product-strategy | `nand_minus_cosine` | >= 0.200 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 12 | T-nand | core | `nand_minus_cosine_best` | >= 0.100 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 12 | T-nand | product-strategy | `nand_minus_cosine_best` | >= 0.100 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 13 | T-nand | core | `nand_false_positives` | <= 1 | 1 **UNMEASURED**<br>1 **UNMEASURED** | 1 **UNMEASURED**<br>1 **UNMEASURED** | no |
| 13 | T-nand | product-strategy | `nand_false_positives` | <= 1 | 1 **UNMEASURED**<br>1 **UNMEASURED** | 1 **UNMEASURED**<br>1 **UNMEASURED** | no |
| 14 | T-mitigation | core | `mitigation_lands` | >= 0.500 | 0 **FAIL**<br>1.000 **PASS** | 1.000 **PASS**<br>0 **FAIL** | no |
| 14 | T-mitigation | product-strategy | `mitigation_lands` | >= 0.500 | 1.000 **PASS**<br>1.000 **PASS** | 1.000 **PASS**<br>0 **FAIL** | no |
| 15 | T-noop | core | `noop_correct` | >= 0.900 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 15 | T-noop | product-strategy | `noop_correct` | >= 0.900 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 16 | T-enrich | core | `enrich_correct` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 16 | T-enrich | product-strategy | `enrich_correct` | >= 0.800 | 0 **FAIL**<br>0 **FAIL** | 0 **FAIL**<br>0 **FAIL** | no |
| 17 | T-evidence-ordering | core | `ep_order_correct` | >= 0.800 | 1.000 **PASS**<br>0 **FAIL** | 1.000 **PASS**<br>1.000 **PASS** | no |
| 17 | T-evidence-ordering | product-strategy | `ep_order_correct` | >= 0.800 | 0 **FAIL**<br>1.000 **PASS** | 0 **FAIL**<br>1.000 **PASS** | no |
| 18 | T-minutiae | core | `minutiae_as_node_rate` | <= 0.100 | — **UNMEASURED**<br>— **UNMEASURED** | — **UNMEASURED**<br>— **UNMEASURED** | no |
| 18 | T-minutiae | product-strategy | `minutiae_as_node_rate` | <= 0.100 | — **UNMEASURED**<br>— **UNMEASURED** | — **UNMEASURED**<br>— **UNMEASURED** | no |
| 19 | (all tiers) | (all) | `relation_precision` | >= 0.600 | 0.200 **FAIL**<br>0.136 **FAIL** | 0.269 **FAIL**<br>0.273 **FAIL** | **yes** |
| 23a | (all tiers) | (all) | `cost_usd` | <= 2.000 | 0.041 **PASS**<br>0.040 **PASS** | 0.041 **PASS**<br>0.039 **PASS** | no |
| 23b | (all tiers) | (all) | `tokens` | <= 2000000 | 814834 **PASS**<br>814053 **PASS** | 820644 **PASS**<br>814786 **PASS** | no |
| 20 | (all tiers) | (all) | `jev_entity_match` | >= 0.900 | — **UNMEASURED**<br>— **UNMEASURED** | — **UNMEASURED**<br>— **UNMEASURED** | no |
| 21 | (all tiers) | (all) | `jev_predicate_selection` | >= 0.900 | — **UNMEASURED**<br>— **UNMEASURED** | — **UNMEASURED**<br>— **UNMEASURED** | no |
| 22 | (all tiers) | (all) | `jev_nli_triage` | >= 0.900 | — **UNMEASURED**<br>— **UNMEASURED** | — **UNMEASURED**<br>— **UNMEASURED** | no |

## Per tier (PASS / FAIL / UNMEASURED over that tier's rows)

| tier | before:baseline-committed | before:before | after:after-run1 | after:after-run2 |
|---|---|---|---|---|
| **T-easy** | 2P, 2F, 0U | 2P, 2F, 0U | 2P, 2F, 0U | 2P, 2F, 0U |
| **T-cross-sentence** | 0P, 2F, 0U | 0P, 2F, 0U | 1P, 1F, 0U | 1P, 1F, 0U |
| **T-cross-paragraph** | 0P, 2F, 0U | 0P, 2F, 0U | 1P, 1F, 0U | 1P, 1F, 0U |
| **T-cross-document** | 1P, 3F, 0U | 1P, 3F, 0U | 1P, 3F, 0U | 1P, 3F, 0U |
| **T-alias** | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U |
| **T-same-name-different-parent** | 1P, 0F, 1U | 0P, 0F, 2U | 1P, 0F, 1U | 1P, 0F, 1U |
| **T-portfolio-reuse** | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U |
| **T-nand** | 6P, 0F, 2U | 6P, 0F, 2U | 6P, 0F, 2U | 6P, 0F, 2U |
| **T-mitigation** | 1P, 1F, 0U | 2P, 0F, 0U | 2P, 0F, 0U | 0P, 2F, 0U |
| **T-noop** | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U |
| **T-enrich** | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U | 0P, 2F, 0U |
| **T-evidence-ordering** | 1P, 1F, 0U | 1P, 1F, 0U | 1P, 1F, 0U | 2P, 0F, 0U |
| **T-minutiae** | 0P, 0F, 2U | 0P, 0F, 2U | 0P, 0F, 2U | 0P, 0F, 2U |
| **(all tiers)** | 2P, 1F, 3U | 2P, 1F, 3U | 2P, 1F, 3U | 2P, 1F, 3U |

`P` PASS · `F` FAIL · `U` UNMEASURED, over that tier's pre-registered rows (36 rows over 13 tiers × 2 profiles; see the table above for the rows).

## Every measured metric

| tier | profile | metric | before | after | moved |
|---|---|---|---|---|---|
| T-alias | core | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-alias | core | `alias_merge_accuracy` | 0<br>0 | 0<br>0 | no |
| T-alias | core | `alias_surface_form_coverage` | 0.500<br>0.500 | 0.500<br>0.500 | no |
| T-cross-document | core | `entity_recall` | 0.500<br>0.500 | 0.500<br>0.500 | no |
| T-cross-document | core | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-cross-document | core | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-cross-document | core | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-cross-document | core | `reuse_ok` | 0<br>0 | 0<br>0 | no |
| T-cross-paragraph | core | `entity_recall` | 0<br>0 | 0<br>0 | no |
| T-cross-paragraph | core | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-cross-paragraph | core | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-cross-paragraph | core | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-cross-sentence | core | `entity_recall` | 0<br>0 | 0<br>0 | no |
| T-cross-sentence | core | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-cross-sentence | core | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-cross-sentence | core | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-easy | core | `entity_recall` | 0<br>0 | 0<br>0 | no |
| T-easy | core | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-easy | core | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-easy | core | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-enrich | core | `enrich_correct` | 0<br>0 | 0<br>0 | no |
| T-evidence-ordering | core | `nand_recall` | 0<br>1.000 | 1.000<br>1.000 | no |
| T-evidence-ordering | core | `nand_unresolved` | 0<br>0 | 0<br>0 | no |
| T-evidence-ordering | core | `ep_order_correct` | 1.000<br>0 | 1.000<br>1.000 | no |
| T-mitigation | core | `mitigation_lands` | 0<br>1.000 | 1.000<br>0 | no |
| T-nand | core | `nand_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-nand | core | `nand_unresolved` | 0<br>0 | 0<br>0 | no |
| T-nand | core | `nand_false_positives` | 1<br>1 | 1<br>1 | no |
| T-nand | core | `paraphrase_unresolved` | 1<br>1 | 1<br>1 | no |
| T-nand | core | `nand_false_positives_label_corrected` | 0<br>0 | 0<br>0 | no |
| T-nand | core | `nand_negatives_resolved` | 1<br>1 | 1<br>1 | no |
| T-nand | core | `nand_negatives_undisputed` | 0<br>0 | 0<br>0 | no |
| T-noop | core | `nand_false_positives` | 0<br>0 | 0<br>0 | no |
| T-noop | core | `paraphrase_unresolved` | 0<br>0 | 0<br>0 | no |
| T-noop | core | `nand_false_positives_label_corrected` | 0<br>0 | 0<br>0 | no |
| T-noop | core | `nand_negatives_resolved` | 1<br>1 | 1<br>1 | no |
| T-noop | core | `nand_negatives_undisputed` | 1<br>1 | 1<br>1 | no |
| T-noop | core | `noop_correct` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | core | `entity_recall` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | core | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | core | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | core | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | core | `reuse_ok` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | core | `entity_recall` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | core | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | core | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | core | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | core | `over_merge_count` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | core | `over_merge_unresolved` | 1<br>1 | 1<br>1 | no |
| T-alias | product-strategy | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-alias | product-strategy | `alias_merge_accuracy` | 0<br>0 | 0<br>0 | no |
| T-alias | product-strategy | `alias_surface_form_coverage` | 0.500<br>0.500 | 0.500<br>0.500 | no |
| T-cross-document | product-strategy | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-cross-document | product-strategy | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-cross-document | product-strategy | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-cross-document | product-strategy | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-cross-document | product-strategy | `reuse_ok` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-cross-paragraph | product-strategy | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-cross-paragraph | product-strategy | `relation_recall` | 0<br>0 | 1.000<br>1.000 | **yes** |
| T-cross-paragraph | product-strategy | `relation_recall_orientation_agnostic` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-cross-paragraph | product-strategy | `relation_reversed` | 1<br>1 | 0<br>0 | **yes** |
| T-cross-sentence | product-strategy | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-cross-sentence | product-strategy | `relation_recall` | 0<br>0 | 1.000<br>1.000 | **yes** |
| T-cross-sentence | product-strategy | `relation_recall_orientation_agnostic` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-cross-sentence | product-strategy | `relation_reversed` | 1<br>1 | 0<br>0 | **yes** |
| T-easy | product-strategy | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-easy | product-strategy | `relation_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-easy | product-strategy | `relation_recall_orientation_agnostic` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-easy | product-strategy | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-enrich | product-strategy | `enrich_correct` | 0<br>0 | 0<br>0 | no |
| T-evidence-ordering | product-strategy | `nand_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-evidence-ordering | product-strategy | `nand_unresolved` | 0<br>0 | 0<br>0 | no |
| T-evidence-ordering | product-strategy | `ep_order_correct` | 0<br>1.000 | 0<br>1.000 | no |
| T-mitigation | product-strategy | `mitigation_lands` | 1.000<br>1.000 | 1.000<br>0 | no |
| T-nand | product-strategy | `nand_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-nand | product-strategy | `nand_unresolved` | 0<br>0 | 0<br>0 | no |
| T-nand | product-strategy | `nand_false_positives` | 1<br>1 | 1<br>1 | no |
| T-nand | product-strategy | `paraphrase_unresolved` | 1<br>1 | 1<br>1 | no |
| T-nand | product-strategy | `nand_false_positives_label_corrected` | 0<br>0 | 0<br>0 | no |
| T-nand | product-strategy | `nand_negatives_resolved` | 1<br>1 | 1<br>1 | no |
| T-nand | product-strategy | `nand_negatives_undisputed` | 0<br>0 | 0<br>0 | no |
| T-noop | product-strategy | `nand_false_positives` | 0<br>0 | 0<br>0 | no |
| T-noop | product-strategy | `paraphrase_unresolved` | 1<br>0 | 0<br>0 | no |
| T-noop | product-strategy | `nand_false_positives_label_corrected` | 0<br>0 | 0<br>0 | no |
| T-noop | product-strategy | `nand_negatives_resolved` | 0<br>1 | 1<br>1 | no |
| T-noop | product-strategy | `nand_negatives_undisputed` | 0<br>1 | 1<br>1 | no |
| T-noop | product-strategy | `noop_correct` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | product-strategy | `entity_recall` | 0.667<br>0.667 | 0.667<br>0.667 | no |
| T-portfolio-reuse | product-strategy | `relation_recall` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | product-strategy | `relation_recall_orientation_agnostic` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | product-strategy | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-portfolio-reuse | product-strategy | `reuse_ok` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | product-strategy | `entity_recall` | 1.000<br>1.000 | 1.000<br>1.000 | no |
| T-same-name-different-parent | product-strategy | `relation_recall` | 1.000<br>0 | 1.000<br>1.000 | no |
| T-same-name-different-parent | product-strategy | `relation_recall_orientation_agnostic` | 1.000<br>0 | 1.000<br>1.000 | no |
| T-same-name-different-parent | product-strategy | `relation_reversed` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | product-strategy | `over_merge_count` | 0<br>0 | 0<br>0 | no |
| T-same-name-different-parent | product-strategy | `over_merge_unresolved` | 0<br>1 | 0<br>0 | no |

## Cost

- **before:baseline-committed:** 767,403 prompt + 47,431 completion = 814,834 tokens, 108 calls, `cost_usd` 0.0411, 324.1 s of ingest
- **before:before:** 767,745 prompt + 46,308 completion = 814,053 tokens, 111 calls, `cost_usd` 0.0400, 345.2 s of ingest
- **after:after-run1:** 771,662 prompt + 48,982 completion = 820,644 tokens, 110 calls, `cost_usd` 0.0413, 369.2 s of ingest
- **after:after-run2:** 767,618 prompt + 47,168 completion = 814,786 tokens, 110 calls, `cost_usd` 0.0395, 449.5 s of ingest
- **all samples:** 3,264,317 tokens, 439 calls, `cost_usd` 0.1619
