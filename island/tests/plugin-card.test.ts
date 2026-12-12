import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { briefingCard, pluginCard } from '../src/plugin-card.ts';
import { replyDuration } from '../src/reply-state.ts';

const event = { topic: 'ui.card', plugin_id: 'smart_clipboard', payload: {
  title: 'Clipboard · Color', body: '#FF0000 · rgb(255, 0, 0)', ttl_s: 6,
  actions: [{ id: 'run', label: 'Copy result', payload: { token: 'opaque', copy: true } }],
} };

test('plugin capsule cards retain chips, explicit expiry and validated swatches', () => {
  const card = pluginCard(event)!;
  assert.equal(card.owner, 'smart_clipboard');
  assert.equal(card.swatch, '#FF0000');
  assert.equal(card.ttlMs, 6000);
  assert.deepEqual(card.actions[0].payload, { token: 'opaque', copy: true });
  assert.equal(replyDuration({ text: card.text, kind: 'reminder', ttlMs: card.ttlMs }), 6000);
});

test('untrusted plugin metadata cannot become markup, swatches or action paths', () => {
  assert.equal(pluginCard({ ...event, plugin_id: '../escape' }), null);
  assert.equal(pluginCard({ ...event, payload: { ...event.payload, body: 'x'.repeat(4001) } }), null);
  const card = pluginCard({ ...event, payload: { ...event.payload, body: 'url(https://example.com)',
    actions: [{ id: '../escape', label: 'Open' }] } })!;
  assert.equal(card.swatch, undefined);
  assert.deepEqual(card.actions, []);
  assert.equal(pluginCard({ ...event, plugin_id: 'another' })?.swatch, undefined);
});

test('clipboard math cards retain verification without letting other plugins claim it', () => {
  const computation = { verification: { status: 'unverified', reason: 'Ambiguous denominator' }, latex: '', clarification: true };
  const value = { ...event, payload: { ...event.payload, title: 'Clipboard · Math', computation } };
  assert.deepEqual(pluginCard(value)?.computation, computation);
  assert.equal(pluginCard({ ...value, plugin_id: 'another' })?.computation, undefined);
  assert.equal(pluginCard({ ...value, payload: { ...value.payload, computation: { ...computation,
    verification: { ...computation.verification, status: 'trusted' } } } })?.computation, undefined);
});

test('study and clipboard science cards retain results and calendar choices', () => {
  const computation = { verification: { status: 'verified', reason: 'Substitution check' }, latex: '4', clarification: false };
  const study = { ...event, plugin_id: 'study', payload: { ...event.payload, title: 'Worked solution', computation } };
  assert.deepEqual(pluginCard(study)?.computation, computation);
  for (const title of ['Units', 'Chem Formula', 'Chem Reaction', 'Lab Table']) {
    assert.deepEqual(pluginCard({ ...event, payload: { ...event.payload, title: `Clipboard · ${title}`, computation } })?.computation, computation);
  }
  const review = { ...study, payload: { ...study.payload, title: 'Add study block?', actions: [
    { id: 'confirm', label: 'Add to calendar', payload: { token: 'review-token' } },
  ] } };
  assert.deepEqual(pluginCard(review)?.actions, review.payload.actions);
});

test('briefing cards retain literal six-line content and scoped buttons for the expanded view', () => {
  const value = { ...event, plugin_id: 'briefings', payload: { ...event.payload, title: 'Morning brief',
    body: ['Good morning.', 'Physics at 10:00.', 'Lab report tomorrow.', '2 todos.', '45 focus minutes.', 'Battery 39%.'].join('\n'),
    actions: [{ id: 'snooze', label: 'Snooze 30 min', payload: { card_id: 'current-offer' } }] } };
  const card = briefingCard(value)!;
  assert.equal(card.text.split('\n').length, 6);
  assert.deepEqual(card.actions[0].payload, { card_id: 'current-offer' });
  assert.equal(briefingCard(event), null);
  assert.equal(briefingCard({ ...value, payload: { ...value.payload, body: 'line\n'.repeat(7) } }), null);
  assert.equal(briefingCard({ ...value, plugin_id: '../briefings' }), null);
});

test('the protocol completion cue stays one line and does not stand in for scene approval', () => {
  const done = { topic: 'ui.card', plugin_id: 'scenes', payload: {
    title: 'FRIDAY', body: 'Desk Start protocol complete.', ttl_s: 5, protocol_complete: true,
  } };
  const card = pluginCard(done)!;
  assert.equal(card.protocolComplete, true);
  assert.equal(card.ttlMs, 5000);
  assert.deepEqual(card.actions, []);
  assert.equal(pluginCard({ ...done, plugin_id: 'briefings' })?.protocolComplete, false);
  assert.equal(pluginCard({ ...done, payload: { ...done.payload, actions: [{ id: 'answer', label: 'Yes' }] } })?.protocolComplete, false);
});
