import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { Conversation, readReply } from '../src/conversation.ts';

test('private turn never enters transcript and closes without affecting prior history', () => {
  const state = new Conversation();
  state.accept('hello', { ok: true, text: 'Hi' });
  state.accept('private prompt', { ok: true, text: 'Private text', private: true, awaiting_reply: true });
  assert.equal(state.turns.length, 2);
  assert(!JSON.stringify(state.turns).includes('private'));
  assert.equal(state.privateReply, 'Private text');
  state.event('Reminder');
  assert.equal(state.privateReply, 'Private text'); assert.equal(state.awaiting, true);
  state.close(); assert.equal(state.privateReply, '');
});

test('reply metadata survives validation and does not invent approval actions', () => {
  const reply = readReply({ ok: false, text: 'Which date?', awaiting_reply: true, private: true,
    keyboard_token: 'token', automation_job: 'job', action_success: false });
  assert.equal(reply.awaiting_reply, true); assert.equal(reply.keyboard_token, 'token');
  assert.equal(reply.private, true); assert.equal(reply.action_success, false);
  assert.throws(() => readReply({ ok: 'false', text: 'wrong' }));
});

test('Odds distribution stays with the ephemeral private reply', () => {
  const distribution = { probability: .65, after: .30, beyond: .05, p10: 'Tue 11:00', p50: 'Tue 17:00',
    p90: 'Wed 13:00', expected: null, horizon: 'Fri 16:00', basis: 'Two work hours', samples: 5000,
    scenarios: [{ label: 'Start in 2h', probability: .4, delta: -.25 }] };
  const frame = { ok: true, text: 'About 65%', private: true, model: 'odds', odds: distribution };
  const reply = readReply(frame);
  assert.deepEqual(reply.odds, distribution);
  assert.equal(readReply({ ...frame, private: false }).odds, undefined);
  assert.equal(readReply({ ...frame, odds: { ...distribution, beyond: .9 } }).odds, undefined);
  assert.equal(readReply({ ...frame, odds: { ...distribution, p90: 10 } }).odds, undefined);
  const state = new Conversation(); state.accept('odds report', reply);
  assert.deepEqual(state.privateOdds, distribution);
  assert.deepEqual(state.turns, []);
  state.close(); assert.equal(state.privateOdds, undefined);
});

test('activity history remains private and a wipe acknowledgement clears its live card', () => {
  const segment = { start: 1, end: 51, category: 'coding', app: 'code.exe', title: '<private project>',
    file: 'C:\\project\\app.py', media_title: '', media_artist: '', idle: false, screen: 'on' };
  const timeline = { start: 1, end: 90, segments: [segment], logging_enabled: true,
    summary: { longest_focus_seconds: 50, switches: 0, first_activity: 1, last_activity: 51 } };
  const frame = { kind: 'activity_timeline', ok: true, text: 'Activity timeline', private: true, activity_timeline: timeline };
  const state = new Conversation();
  state.event('Existing follow-up?', true);
  state.accept('reconstruct yesterday', readReply(frame));
  assert.deepEqual(state.privateTimeline, timeline);
  assert.equal(state.awaiting, true);
  assert.deepEqual(state.turns, [{ role: 'assistant', content: 'Existing follow-up?' }]);
  assert.equal(readReply({ ...frame, private: false }).activity_timeline, undefined);
  assert.throws(() => readReply({ ...frame, activity_timeline: { ...timeline, segments: [segment, segment] } }));
  state.accept('wipe-range yesterday', readReply({ kind: 'activity_wiped', private: true, text: 'Wiped', ok: true }));
  assert.equal(state.privateTimeline, undefined);
  assert.equal(state.turns.length, 1);
  state.accept('reconstruct yesterday', readReply(frame));
  state.invalidateTimeline([90, 100]);
  assert.deepEqual(state.privateTimeline, timeline);
  state.invalidateTimeline([10, 30]);
  assert.equal(state.privateTimeline, undefined);
  assert.equal(state.timelineRevision, 2);
  state.accept('reconstruct yesterday', readReply(frame));
  state.close();
  assert.equal(state.privateTimeline, undefined);
  assert.equal(state.privateReply, '');
  assert.equal(readReply({ kind: 'activity_logging', private: true, text: 'Paused', ok: true, logging_enabled: false }).logging_enabled, false);
});

test('calculation replies retain bounded LaTeX and verification in the live transcript', () => {
  const frame = { ok: true, text: 'x in {3}', model: 'computation_engine',
    computation: { verification: { status: 'verified', reason: 'Substitution' }, latex: 'x = 3', speech: 'x equals three' } };
  const parsed = readReply(frame);
  assert.deepEqual(parsed.computation, { verification: frame.computation.verification, latex: 'x = 3', clarification: false });
  const state = new Conversation(); state.accept('solve 2x=6', parsed);
  assert.equal(state.turns.at(-1)?.computation?.verification.status, 'verified');
  assert.equal(readReply({ ...frame, model: 'generic' }).computation, undefined);
  assert.equal(readReply({ ...frame, computation: { ...frame.computation, latex: 'x'.repeat(8001) } }).computation, undefined);
});

test('history and new replies retain only three recent exchanges', () => {
  const state = new Conversation();
  const items = Array.from({ length: 12 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', content: `turn ${i}` }));
  state.history(items);
  assert.deepEqual(state.turns, items.slice(-6));
  state.accept('new question', { ok: true, text: 'New answer' });
  assert.equal(state.turns.length, 6);
  assert.equal(state.turns[0].content, 'turn 8');
  for (let i = 0; i < 5; i++) state.event(`Event ${i}`);
  assert.equal(state.turns.length, 3);
  assert.equal(state.turns[0].content, 'Event 2');
});
