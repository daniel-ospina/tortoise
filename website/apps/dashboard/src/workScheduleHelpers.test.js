import assert from 'node:assert/strict'
import test from 'node:test'

import {
  barGeometryForSchedule,
  computeTimelineBounds,
  formatShortDate,
  parseIsoDayMs,
  toDateInputValue,
} from './sense-making-ui/workScheduleHelpers.js'

test('parseIsoDayMs and toDateInputValue share strict UTC ISO-8601 grammar', () => {
  // Invalid separators and offsets are rejected consistently
  assert.equal(parseIsoDayMs('2027-01-01X12:00'), null)
  assert.equal(toDateInputValue('2027-01-01X12:00'), '')
  assert.equal(parseIsoDayMs('2027-01-01T12:00+00:99'), null)
  assert.equal(toDateInputValue('2027-01-01T12:00+00:99'), '')
  assert.equal(parseIsoDayMs('2027-01-01T24:00:00Z'), null)
  assert.equal(parseIsoDayMs('2027-02-29'), null)
  assert.equal(toDateInputValue('2027-02-29'), '')

  // Valid leap day and year 0001 stay exact without Date.UTC 0-99 remapping
  const leapMs = parseIsoDayMs('2028-02-29', { isEnd: false })
  assert.equal(leapMs, Date.UTC(2028, 1, 29, 0, 0, 0, 0))
  assert.equal(toDateInputValue('2028-02-29'), '2028-02-29')

  const yearOneMs = parseIsoDayMs('0001-01-01', { isEnd: false })
  assert.ok(Number.isFinite(yearOneMs))
  const yearOneDate = new Date(yearOneMs)
  assert.equal(yearOneDate.getUTCFullYear(), 1)
  assert.equal(yearOneDate.getUTCMonth(), 0)
  assert.equal(yearOneDate.getUTCDate(), 1)
  assert.equal(toDateInputValue('0001-01-01'), '0001-01-01')
  assert.equal(formatShortDate('0001-01-01'), 'Jan 1')

  // Naive timestamps are interpreted as UTC regardless of host timezone
  const naiveMs = parseIsoDayMs('2027-01-01T23:30:00', { isEnd: false })
  assert.equal(naiveMs, Date.UTC(2027, 0, 1, 23, 30, 0, 0))
  assert.equal(toDateInputValue('2027-01-01T23:30:00'), '2027-01-01')
  assert.equal(formatShortDate('2027-01-01T23:30:00'), 'Jan 1')

  // Explicit offsets normalize cleanly to UTC
  const offsetMs = parseIsoDayMs('2027-01-01T23:30:00-07:00', { isEnd: false })
  assert.equal(offsetMs, Date.UTC(2027, 0, 2, 6, 30, 0, 0))
  assert.equal(toDateInputValue('2027-01-01T23:30:00-07:00'), '2027-01-02')
  assert.equal(formatShortDate('2027-01-01T23:30:00-07:00'), 'Jan 2')

  // Date-only end bound covers end of UTC day
  assert.equal(
    parseIsoDayMs('2027-01-15', { isEnd: true }),
    Date.UTC(2027, 0, 15, 23, 59, 59, 999),
  )
})

test('barGeometryForSchedule and computeTimelineBounds reject invalid widths and inverted windows', () => {
  const startMs = Date.UTC(2027, 0, 1)
  const endMs = Date.UTC(2027, 2, 31)
  const valid = { valid_from: '2027-01-10', valid_to: '2027-01-11' }

  // Nonpositive / non-finite track widths return null (never NaN/Infinity)
  assert.equal(barGeometryForSchedule(valid, startMs, endMs, 0), null)
  assert.equal(barGeometryForSchedule(valid, startMs, endMs, -10), null)
  assert.equal(barGeometryForSchedule(valid, startMs, endMs, Number.NaN), null)
  assert.equal(barGeometryForSchedule(valid, endMs, startMs, 720), null)

  // Inverted windows return null and are ignored by bounds calculation
  assert.equal(
    barGeometryForSchedule({ valid_from: '2027-03-10', valid_to: '2027-03-01' }, startMs, endMs, 720),
    null,
  )
  const nowMs = Date.UTC(2027, 0, 15)
  const bounds = computeTimelineBounds(
    [{ schedule: { valid_from: '2027-05-10', valid_to: '2027-04-01' } }],
    [],
    nowMs,
  )
  assert.equal(bounds.startMs, nowMs - 7 * 24 * 60 * 60 * 1000)
  assert.equal(bounds.endMs, nowMs + 28 * 24 * 60 * 60 * 1000)

  // Narrow track clamps minimum bar width to available trackWidth
  const narrow = barGeometryForSchedule(valid, startMs, endMs, 8)
  assert.ok(narrow)
  assert.ok(Number.isFinite(narrow.leftPct) && Number.isFinite(narrow.widthPct))
  assert.equal(narrow.width, 8)
  assert.equal(narrow.widthPct, 100)
  assert.ok(narrow.xStart >= 0 && narrow.xEnd <= 8)
})
