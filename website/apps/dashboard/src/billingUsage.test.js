// billingUsage.test.js — #17106. Execution tests for the Billing usage card's
// plan-dimension derivations (ingest tokens, storage, accelerated recall).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  GB_BYTES,
  MB_BYTES,
  fmtMb,
  fmtStorage,
  fmtTokens,
  ingestUsage,
  recallNudge,
  recallUsage,
  storageUsage,
  usageLevel,
} from './billingUsage.js'

test('#17106: decimal SI storage formatting (1 GB = 1,000 MB = 1,000,000,000 bytes)', () => {
  assert.equal(GB_BYTES / MB_BYTES, 1000)
  assert.equal(fmtStorage(GB_BYTES), '1 GB')
  assert.equal(fmtStorage(250_000_000), '250 MB')
  assert.equal(fmtStorage(1_250_000_000), '1.25 GB')
  assert.equal(fmtStorage(1_500_000_000), '1.5 GB')
  assert.equal(fmtStorage(7_500_000_000), '7.5 GB')
  assert.equal(fmtStorage(0), '0 B')
  assert.equal(fmtStorage(null), '—')
})

test('#17106: token shorthand matches the plan grid', () => {
  assert.equal(fmtTokens(0), '0')
  assert.equal(fmtTokens(500_000), '500k')
  assert.equal(fmtTokens(2_500_000), '2.5M')
  assert.equal(fmtTokens(3_500_000), '3.5M')
  assert.equal(fmtTokens(20_000_000), '20M')
  assert.equal(fmtTokens(1_200_000), '1.2M')
})

test('#17106: Free tier — 500k starter, Shared recall, null storage never rendered as 0', () => {
  const team = {
    tier: 'free',
    ingest_tokens_used: 0,
    ingest_tokens_limit: 500_000,
    ingest_tokens_period: 'starter',
    postgres_storage_bytes_used: null,
    max_postgres_storage_bytes: 250_000_000,
    graph_storage_mb_used: null,
    max_graph_storage_mb: 0,
  }
  assert.equal(ingestUsage(team).text, '0 / 500k starter')
  const storage = storageUsage(team)
  assert.equal(storage.text, '—')
  assert.match(storage.caption, /250 MB included/)
  const recall = recallUsage(team)
  assert.equal(recall.shared, true)
  assert.equal(recall.text, 'Shared')
})

test('#17106: paid tier shows measured ingest/storage/recall and null stays honest', () => {
  const measured = {
    tier: 'pro',
    ingest_tokens_used: 1_200_000,
    ingest_tokens_limit: 3_500_000,
    ingest_tokens_period: '2026-12',
    postgres_storage_bytes_used: 500_000_000,
    max_postgres_storage_bytes: 1_250_000_000,
    graph_storage_mb_used: 40,
    max_graph_storage_mb: 100,
  }
  assert.equal(ingestUsage(measured).text, '1.2M / 3.5M · 2026-12')
  assert.equal(storageUsage(measured).text, '500 MB / 1.25 GB')
  assert.equal(recallUsage(measured).text, '40 MB / 100 MB')
  assert.equal(recallNudge(measured), null)

  const unreadable = {
    tier: 'pro',
    ingest_tokens_used: null,
    ingest_tokens_limit: 3_500_000,
    ingest_tokens_period: '2026-12',
    postgres_storage_bytes_used: null,
    max_postgres_storage_bytes: 1_250_000_000,
    graph_storage_mb_used: null,
    max_graph_storage_mb: 100,
  }
  assert.equal(ingestUsage(unreadable).text, '— / 3.5M')
  assert.equal(storageUsage(unreadable).text, '—')
  assert.match(storageUsage(unreadable).caption, /1.25 GB included/)
  assert.equal(recallUsage(unreadable).text, '— / 100 MB')
})

test('#17106: usage levels are graduated (<80 ok, >=80 near, 100 at_limit)', () => {
  assert.equal(usageLevel(79, 100).level, 'ok')
  assert.equal(usageLevel(80, 100).level, 'near')
  assert.equal(usageLevel(100, 100).level, 'at_limit')
  const near = { tier: 'solo', graph_storage_mb_used: 60, max_graph_storage_mb: 75 }
  assert.match(recallNudge(near), /near your accelerated recall allowance/i)
  const at = { tier: 'solo', graph_storage_mb_used: 75, max_graph_storage_mb: 75 }
  const atHint = recallNudge(at)
  assert.match(atHint, /reached your accelerated recall allowance/i)
  assert.match(atHint, /support@premiselabs\.co/i)
  assert.equal(fmtMb(12.34), '12.3')
})
