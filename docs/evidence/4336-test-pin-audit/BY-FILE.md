# Counts by test file — for batching the deletion work

Total **256 rows** across **71 files**.

⚠️ **A snapshot — not the live population, and this file is the one a deletion lane batches from.**
The census now live on `main` is **245 rows over 67 files** (re-measured with the generator at
`origin/main`): the four modules carrying the 9 `ALREADY-AUTHORISED` rows —
`test_evidence_8503_claims.py` 5, `test_10554_remeasurement_claims.py` 2, `test_memory_md_hygiene.py`
1, `test_blog_authoring_doc.py` 1 — were deleted whole by PR #15355 on 2026-12-06, and 2 rows left
`test_ci_selection.py` with the doc-pin cases it removed. Before batching, apply both edits — a table
operation, not a rule of thumb:

1. **Drop those 4 file rows** (`test_evidence_8503_claims.py`, `test_10554_remeasurement_claims.py`,
   `test_memory_md_hygiene.py`, `test_blog_authoring_doc.py`) — 71 → 67 files.
2. **Decrement the retained `tests/test_ci_selection.py` row**, which stays in the table: the table
   below shows it at `rows 5`, `BEHAVIOUR 5`, every other verdict column `0` — so the 2 rows that
   left it were BEHAVIOUR rows, and both the `rows` count and the `BEHAVIOUR` column become **3**
   (5 → 3). Do not decrement a PIN/CANONICAL/UNCERTAIN/ALREADY-AUTH column: all four are already `0`
   for this file, so decrementing one would make the row's columns fail to sum to its `rows`.

See `README.md` → "Already authorised".

| test file | rows | PIN | CANONICAL | UNCERTAIN | BEHAVIOUR | ALREADY-AUTH |
|---|---:|---:|---:|---:|---:|---:|
| `tests/test_s3_prior_ablation.py` | 29 | 29 | 0 | 0 | 0 | 0 |
| `tests/test_curation_11469.py` | 18 | 18 | 0 | 0 | 0 | 0 |
| `tests/test_ax_write_eval.py` | 16 | 16 | 0 | 0 | 0 | 0 |
| `tests/test_s4_reeemit_tax.py` | 16 | 16 | 0 | 0 | 0 | 0 |
| `tests/test_7949_capstone_measure.py` | 11 | 11 | 0 | 0 | 0 | 0 |
| `tests/test_bridge_table.py` | 11 | 0 | 11 | 0 | 0 | 0 |
| `tests/test_record_backup.py` | 9 | 9 | 0 | 0 | 0 | 0 |
| `tests/test_14691_structure_evidence.py` | 8 | 8 | 0 | 0 | 0 | 0 |
| `tests/test_ci_runner_x64_install.py` | 8 | 8 | 0 | 0 | 0 | 0 |
| `tests/test_ship_test_onboarding.py` | 8 | 8 | 0 | 0 | 0 | 0 |
| `tests/test_ingest_conformance.py` | 7 | 0 | 7 | 0 | 0 | 0 |
| `tests/test_tier_naming.py` | 6 | 0 | 6 | 0 | 0 | 0 |
| `tests/test_ci_selection.py` | 5 | 0 | 0 | 0 | 5 | 0 |
| `tests/test_evidence_8503_claims.py` | 5 | 0 | 0 | 0 | 0 | 5 |
| `tests/test_extractor_cost_measure.py` | 5 | 5 | 0 | 0 | 0 | 0 |
| `tests/test_mcp_bridge.py` | 5 | 0 | 2 | 3 | 0 | 0 |
| `tests/test_state_value_verbatim_10360.py` | 5 | 5 | 0 | 0 | 0 | 0 |
| `tests/test_window_quality_m2.py` | 5 | 5 | 0 | 0 | 0 | 0 |
| `tests/test_11739_composed_gate_probe.py` | 4 | 4 | 0 | 0 | 0 | 0 |
| `tests/test_15170_record_tenant_count.py` | 3 | 3 | 0 | 0 | 0 | 0 |
| `tests/test_2350_validity_precision.py` | 3 | 0 | 3 | 0 | 0 | 0 |
| `tests/test_capture_consent.py` | 3 | 3 | 0 | 0 | 0 | 0 |
| `tests/test_deploy_workflow.py` | 3 | 2 | 1 | 0 | 0 | 0 |
| `tests/test_pack_registry_gaps.py` | 3 | 0 | 0 | 3 | 0 | 0 |
| `tests/test_selfhost.py` | 3 | 3 | 0 | 0 | 0 | 0 |
| `tests/test_taxonomy.py` | 3 | 3 | 0 | 0 | 0 | 0 |
| `tests/test_10554_remeasurement_claims.py` | 2 | 0 | 0 | 0 | 0 | 2 |
| `tests/test_consent_key_fingerprint_10488.py` | 2 | 2 | 0 | 0 | 0 | 0 |
| `tests/test_doc_affiliation_frontmatter.py` | 2 | 1 | 1 | 0 | 0 | 0 |
| `tests/test_issue_process_lint.py` | 2 | 2 | 0 | 0 | 0 | 0 |
| `tests/test_longmem_rerank.py` | 2 | 2 | 0 | 0 | 0 | 0 |
| `tests/test_m3_fts_leg_recall_12298.py` | 2 | 2 | 0 | 0 | 0 | 0 |
| `tests/test_platform_seams.py` | 2 | 2 | 0 | 0 | 0 | 0 |
| `tests/test_runtime_urls_are_canonical.py` | 2 | 0 | 0 | 2 | 0 | 0 |
| `tests/test_test_lane_tool.py` | 2 | 0 | 0 | 2 | 0 | 0 |
| `tests/test_11739_quote_population_probe.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_13998_capacity_notice.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_14371_offline_embed_json.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_14592_operating_model_evidence.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_8447_truncation_marker.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_8474_ontology_record.py` | 1 | 0 | 1 | 0 | 0 | 0 |
| `tests/test_archive.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_attest_census.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_b7_runbook_ok_semantics_8135.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_batch_integration_doctrine.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_blog_authoring_doc.py` | 1 | 0 | 0 | 0 | 0 | 1 |
| `tests/test_capacity_page.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_ci_check_repair.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_ci_import_closure.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_claim_dense_leg_13732.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_client_status_vocabulary.py` | 1 | 0 | 0 | 1 | 0 | 0 |
| `tests/test_cohort_cost_cap.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_consent_key_runbook_10488.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_e1_e2_measurement.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_embedded_durability_claim.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_expansion_fusion_14344.py` | 1 | 0 | 0 | 0 | 1 | 0 |
| `tests/test_extractor_v2.py` | 1 | 0 | 0 | 1 | 0 | 0 |
| `tests/test_extractor_v4_failure_policy.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_fly_secret_drift.py` | 1 | 0 | 1 | 0 | 0 | 0 |
| `tests/test_graph_diagnostics.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_health_build_identity_10447.py` | 1 | 0 | 1 | 0 | 0 | 0 |
| `tests/test_mcp_selfcheck.py` | 1 | 0 | 0 | 0 | 1 | 0 |
| `tests/test_memory_md_hygiene.py` | 1 | 0 | 0 | 0 | 0 | 1 |
| `tests/test_oauth_consent_bff_routes.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_onboarding_variants.py` | 1 | 0 | 0 | 1 | 0 | 0 |
| `tests/test_paired_expansion_ab_2518.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_queue_window_observe.py` | 1 | 1 | 0 | 0 | 0 | 0 |
| `tests/test_rebuild_config_preservation.py` | 1 | 0 | 1 | 0 | 0 | 0 |
| `tests/test_retention_promise.py` | 1 | 0 | 1 | 0 | 0 | 0 |
| `tests/test_surface_manifest.py` | 1 | 0 | 1 | 0 | 0 | 0 |
| `tests/test_website_static.py` | 1 | 0 | 0 | 1 | 0 | 0 |
