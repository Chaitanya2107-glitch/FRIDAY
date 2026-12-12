import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { readWrapped } from '../src/wrapped-card.ts';

test('Wrapped validates real totals, a bounded app ranking, and optional metadata', () => {
  const report = { month: '2026-12', metrics: { focus_hours: 3.5, longest_focus_minutes: 40, best_active_streak: 3,
    best_focus_streak: 2, active_days: 4, late_nights: 1, assignments: 2, exams: 1, focus_sessions: 4,
    jokes: 1, bets_won: 1, bets_lost: 0, body_doubles: 2, bond_tier_ups: 0, apps_first_launched: 1 },
    apps: [{ name: 'code', seconds: 7200 }], favourite_app: 'code', favourite_song: 'Rain Song',
    busiest_day: '2026-12-08', busiest_seconds: 11000, take: 'You made room for focus.' };
  assert.deepEqual(readWrapped(report), report);
  assert.equal(readWrapped({ ...report, month: '../december' }), undefined);
  assert.equal(readWrapped({ ...report, metrics: { ...report.metrics, jokes: NaN } }), undefined);
  assert.equal(readWrapped({ ...report, apps: [{ name: 'code', seconds: -1 }] }), undefined);
});
