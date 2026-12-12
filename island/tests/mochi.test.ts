import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { FRAME_MS, MOODS, Mochi, motionReduced, randomDelay, readBodyDouble, readInnerWeather, readMoment, readMood, readWorldAmbience } from '../src/mochi.ts';
import { PET_POSES, nextVariant, petMood, readGaze, readPet } from '../src/desk-pet.ts';

test('desk pet maps bounded wire states and isolates simulated gaze from display state', () => {
  const base = { id: 9, display: 'on', cursor_follow: true, demo_gaze: false, expires_at: null };
  for (const pose of PET_POSES) assert.equal(readPet({ ...base, pose })?.pose, pose);
  for (const invalid of [{ id: 0 }, { display: 'private title' }, { pose: 'speak' },
    { expires_at: Infinity }, { demo_gaze: 'on' }]) assert.equal(readPet({ ...base, pose: 'nap', ...invalid }), undefined);
  assert.deepEqual(readGaze({ x: -.8, y: .5 }), { x: -.8, y: .5 });
  assert.equal(readGaze({ x: 200, y: 400 }), undefined);
  assert.equal(petMood('nap', 'happy', 'bright'), 'nap');
  assert.equal(petMood('idle', 'idle', 'bright'), 'bright');
  assert.equal(petMood('idle', 'sleepy'), 'tired');
});

test('all variant counts select uniformly from the other variants without retrying', () => {
  for (const count of [2, 3, 4]) {
    for (let previous = 0; previous < count; previous++) {
      const selections = Array.from({ length: count - 1 }, (_, i) =>
        nextVariant(count, previous, () => (i + .5) / (count - 1)));
      assert.deepEqual(selections, Array.from({ length: count }, (_, i) => i).filter(i => i !== previous));
    }
  }
  let variant = nextVariant(3, undefined, () => .8);
  for (let i = 0; i < 40; i++) {
    const following = nextVariant(3, variant, () => 0);
    assert.notEqual(following, variant);
    variant = following;
  }
});

test('tired desk pet blinks later and keeps its eyes closed longer', t => {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });
  t.mock.method(Math, 'random', () => 0);
  const orb = { dataset: {} as Record<string, string>, setAttribute() {}, style: { removeProperty() {} } };
  const mochi = new Mochi({ dataset: {} } as HTMLElement, orb as unknown as HTMLElement);
  mochi.setMood('idle', 'tired');
  mochi.comfort(false, false);
  t.mock.timers.tick(3000);
  assert.equal(orb.dataset.blink, undefined);
  t.mock.timers.tick(2000);
  assert.equal(orb.dataset.blink, 'true');
  t.mock.timers.tick(140);
  assert.equal(orb.dataset.blink, 'true');
  t.mock.timers.tick(100);
  assert.equal(orb.dataset.blink, undefined);
  mochi.close();
});

test('etiquette moments validate mode, identity, visibility and expiry before they reach the Island', () => {
  const frame = { kind: 'moment', transient: true, proposal_id: 42, level: 2, text: 'A quiet peek', expires_at: 10 };
  assert.deepEqual(readMoment(frame, 1_000), { proposal: 42, level: 2, text: 'A quiet peek', expires: 10_000 });
  assert.equal(readMoment({ ...frame, level: 1, text: '' }, 1_000)?.level, 1);
  assert.equal(readMoment({ ...frame, level: 3 }, 1_000)?.level, 3);
  assert.equal(readMoment({ ...frame, wagers: true, wager_offer: true }, 1_000)?.wagerOffer, true);
  assert.equal(readMoment({ ...frame, wagers: true }, 1_000)?.wager, true);
  assert.equal(readMoment({ ...frame, wager_offer: true }, 1_000)?.wagerOffer, undefined);
  assert.equal(readMoment({ ...frame, milestones: true, milestone_major: true }, 1_000)?.milestoneMajor, true);
  assert.equal(readMoment({ ...frame, milestone_major: true }, 1_000)?.milestoneMajor, undefined);
  for (const invalid of [{ level: 0 }, { level: 1 }, { transient: false }, { proposal_id: 0 }, { text: '' },
    { expires_at: Infinity }, { expires_at: 1 }, { expires_at: 400 }]) assert.equal(readMoment({ ...frame, ...invalid }, 1_000), undefined);
});

test('Body Double uses only bounded presentation fields from the local bridge', () => {
  const work = { phase: 'focus', task: 'Reading', progress: .4, sleepy: false };
  assert.deepEqual(readBodyDouble({ ...work, window: 'discard' }), work);
  assert.deepEqual(readBodyDouble({ phase: 'finished', progress: 2 }), { phase: 'finished' });
  assert.equal(readBodyDouble({ ...work, phase: 'break', sleepy: true })?.phase, 'break');
  for (const invalid of [{ task: '\nsecret' }, { task: '' }, { progress: NaN }, { progress: 1.5 },
    { progress: -1 }, { sleepy: 'true' }, { phase: 'working' }]) assert.equal(readBodyDouble({ ...work, ...invalid }), undefined);
});

test('inner weather validates live pose and glow parameters before applying them', () => {
  const behaviour = { idle_set: 'happy', glow_color: '#FFB347', brightness: .75, pulse_seconds: 3 };
  assert.deepEqual(readInnerWeather({ label: 'bright', behaviour }), { label: 'bright', ...behaviour });
  for (const patch of [{ idle_set: 'unknown' }, { glow_color: 'url(local)' }, { brightness: -1 },
    { brightness: NaN }, { pulse_seconds: 0 }, { pulse_seconds: Infinity }]) {
    assert.equal(readInnerWeather({ label: 'bright', behaviour: { ...behaviour, ...patch } }), undefined);
  }
});

test('world ambience keeps the sky and festival slot offline and animates only fresh weather', () => {
  const state = { sky_phase: 'sunset', weather_source: 'fresh', precipitation: 'rain', accessory: 'diya' };
  assert.deepEqual(readWorldAmbience(state), { phase: 'sunset', precipitation: 'rain', accessory: 'diya' });
  assert.deepEqual(readWorldAmbience({ ...state, weather_source: 'cached' }),
    { phase: 'sunset', precipitation: 'none', accessory: 'diya' });
  assert.deepEqual(readWorldAmbience({ ...state, precipitation: 'invalid', accessory: '<svg>' }),
    { phase: 'sunset', precipitation: 'none', accessory: null });
  assert.equal(readWorldAmbience({ ...state, sky_phase: 'moon' }), undefined);
  assert.equal(readWorldAmbience(null), undefined);
});

test('all eleven payloads accept the new contract, legacy expiry and bounded literal messages', () => {
  for (const mood of MOODS) {
    const state = readMood({ mood, until: 2000, sticky: false, message: '<b>' + '🌙'.repeat(70) }, 1000)!;
    assert.equal(state.mood, mood);
    assert.equal(Array.from(state.message).length, 60);
    assert.ok(state.message.startsWith('<b>'));
  }
  assert.equal(readMood({ mood: 'focused', until: null, sticky: true })?.until, null);
  assert.equal(readMood({ mood: 'happy', expires_at: 20 }, 1000)?.until, 20000);
  assert.equal(readMood({ mood: 'happy', until: 1 }, 2000)?.mood, 'idle');
  for (const value of [null, [], { mood: 'other' }, { mood: 'happy', until: NaN },
    { mood: 'happy', until: null }, { mood: 'focused', sticky: 'yes', until: null },
    { mood: 'focused', sticky: true, until: 30 }, { mood: 'happy', until: Infinity }]) assert.equal(readMood(value), null);
});

test('motion preferences are additive; idle timing and the frame cap stay in bounds', () => {
  assert.equal(motionReduced(false, false, false), false);
  assert.equal(motionReduced(true, false, false), true);
  assert.equal(motionReduced(false, true, false), true);
  assert.equal(motionReduced(undefined, false, true), true);
  assert.ok(1000 / FRAME_MS <= 30);
  assert.equal(randomDelay(3000, 6000, () => 0), 3000);
  assert.equal(randomDelay(20000, 60000, () => .999), 59960);
});

test('idle blinks, small behaviors, suspension and reduced motion use cancellable sparse timers', t => {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'] });
  t.mock.method(Math, 'random', () => 0);
  t.mock.method(performance, 'now', () => Date.now());
  const styles = new Map<string, string>();
  const samples: number[] = [];
  const surface = { dataset: {} };
  const orb = { dataset: {} as Record<string, string>, setAttribute() {}, style: {
    setProperty(key: string, value: string) { samples.push(Date.now()); styles.set(key, value); },
    removeProperty(key: string) { styles.delete(key); },
  } };
  const mochi = new Mochi(surface as unknown as HTMLElement, orb as unknown as HTMLElement);
  mochi.setMood('idle'); mochi.comfort(false, false);
  t.mock.timers.tick(2999); assert.equal(orb.dataset.blink, undefined);
  t.mock.timers.tick(1); assert.equal(orb.dataset.blink, 'true');
  t.mock.timers.tick(140); assert.equal(orb.dataset.blink, undefined);
  t.mock.timers.tick(16860); assert.equal(orb.dataset.behavior, 'look');
  t.mock.timers.tick(34); assert.ok(styles.has('--mochi-look'));
  mochi.comfort(false, true);
  assert.equal(orb.dataset.behavior, undefined);
  const count = samples.length;
  t.mock.timers.tick(60000); assert.equal(samples.length, count);
  mochi.comfort(true, false); mochi.setMood('alarmed');
  t.mock.timers.tick(1000); assert.equal(samples.length, count);
  mochi.comfort(false, false);
  for (let i = 0; i < 30; i++) t.mock.timers.tick(34);
  assert.equal(samples.length - count, 30);
  mochi.close();
  t.mock.timers.tick(1000); assert.equal(samples.length - count, 30);
  mochi.setMood('dozing');
  const slow = samples.length;
  for (let i = 0; i < 4; i++) t.mock.timers.tick(250);
  assert.equal(samples.length - slow, 8); // Four slow breathing samples, two variables each.
  mochi.close();
});
