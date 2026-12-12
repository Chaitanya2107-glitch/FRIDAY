/** Quiet SVG poses. Timers run only during a reaction or an idle micro-behavior. */
import motion from './desk-pet.json' with { type: 'json' };
import { nextVariant, type PetMood } from './desk-pet.ts';

export const MOODS = ['idle', 'happy', 'curious', 'worried', 'alarmed', 'sleepy', 'dozing',
  'focused', 'alert', 'celebrating', 'waving'] as const;
export type Mood = typeof MOODS[number];
export interface MoodState { mood: Mood; message: string; until: number | null; sticky: boolean }
export interface InnerWeatherVisuals { label: string; idle_set: Mood; glow_color: string; brightness: number; pulse_seconds: number }
const SKY_PHASES = ['dawn', 'day', 'sunset', 'night'] as const;
const PRECIPITATION = ['none', 'rain', 'snow'] as const;
const ACCESSORIES = ['diya', 'party_hat', 'scarf', 'sunglasses'] as const;
interface WorldAmbience {
  phase: typeof SKY_PHASES[number];
  precipitation: typeof PRECIPITATION[number];
  accessory: typeof ACCESSORIES[number] | null;
}
export interface IslandMoment { proposal: number; level: 1 | 2 | 3; text: string; expires: number; wager?: true; wagerOffer?: true; milestoneMajor?: true }
export type MomentFeedback = 'shown' | 'accepted' | 'dismissed' | 'snoozed';
export type BodyDouble = { phase: 'waiting' | 'focus' | 'break'; task: string; progress: number; sleepy: boolean }
  | { phase: 'finished' };
export const FRAME_MS = 34; // At most 30 samples per second, even on 144 Hz displays.
export const randomDelay = (low: number, high: number, random = Math.random) => low + random() * (high - low);
export const motionReduced = (setting: boolean | undefined, windows: boolean, media: boolean) => !!setting || windows || media;

export function readWorldAmbience(value: unknown): WorldAmbience | undefined {
  if (!value || typeof value !== 'object') return;
  const row = value as Record<string, unknown>;
  const phase = SKY_PHASES.find(item => item === row.sky_phase);
  if (!phase) return;
  return { phase,
    precipitation: row.weather_source === 'fresh' ? PRECIPITATION.find(item => item === row.precipitation) ?? 'none' : 'none',
    accessory: ACCESSORIES.find(item => item === row.accessory) ?? null };
}

export function readBodyDouble(value: unknown): BodyDouble | undefined {
  if (!value || typeof value !== 'object') return;
  const { phase, task, progress, sleepy } = value as Record<string, unknown>;
  if (phase === 'finished') return { phase };
  if ((phase !== 'waiting' && phase !== 'focus' && phase !== 'break') || typeof task !== 'string'
      || !task.trim() || task.length > 48 || /[\u0000-\u001f]/.test(task)
      || typeof progress !== 'number' || !Number.isFinite(progress) || progress < 0 || progress > 1
      || typeof sleepy !== 'boolean') return;
  return { phase, task, progress, sleepy };
}

export function readMoment(value: unknown, now = Date.now()): IslandMoment | undefined {
  if (!value || typeof value !== 'object') return;
  const { kind, transient, proposal_id, level, text, expires_at, wagers, wager_offer, milestones, milestone_major } = value as Record<string, unknown>;
  if (kind !== 'moment' || transient !== true || typeof proposal_id !== 'number' || !Number.isSafeInteger(proposal_id) || proposal_id <= 0
      || (level !== 1 && level !== 2 && level !== 3) || typeof text !== 'string' || text.length > 8000
      || (level === 1 ? text !== '' : !text.trim()) || typeof expires_at !== 'number' || !Number.isFinite(expires_at)) return;
  const expires = expires_at * 1000;
  if (expires <= now || expires - now > 300_000) return;
  const moment: IslandMoment = { proposal: proposal_id, level, text, expires };
  if (wagers === true && level !== 1) {
    moment.wager = true;
    if (wager_offer === true) moment.wagerOffer = true;
  }
  if (milestones === true && milestone_major === true && level !== 1) moment.milestoneMajor = true;
  return moment;
}

export function readInnerWeather(value: unknown): InnerWeatherVisuals | undefined {
  if (!value || typeof value !== 'object') return;
  const row = value as Record<string, unknown>;
  if (typeof row.label !== 'string' || !/^[a-z][a-z0-9_.-]{0,63}$/.test(row.label)
      || !row.behaviour || typeof row.behaviour !== 'object') return;
  const { idle_set, glow_color, brightness, pulse_seconds } = row.behaviour as Record<string, unknown>;
  if (!MOODS.includes(idle_set as Mood) || typeof glow_color !== 'string' || !/^#[\da-f]{6}$/i.test(glow_color)
      || typeof brightness !== 'number' || !Number.isFinite(brightness) || brightness < 0 || brightness > 1
      || typeof pulse_seconds !== 'number' || !Number.isFinite(pulse_seconds) || pulse_seconds <= 0) return;
  return { label: row.label, idle_set: idle_set as Mood, glow_color, brightness, pulse_seconds };
}

export function readMood(value: unknown, now = Date.now()): MoodState | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const row = value as Record<string, unknown>;
  if (!MOODS.includes(row.mood as Mood) || (row.message !== undefined && typeof row.message !== 'string')
      || (row.sticky !== undefined && typeof row.sticky !== 'boolean')) return null;
  const sticky = row.sticky === true;
  const deadline = row.until === undefined ? row.expires_at : row.until;
  if (deadline !== null && (typeof deadline !== 'number' || !Number.isFinite(deadline) || deadline < 0)) return null;
  if (sticky && deadline !== null && deadline !== 0) return null;
  const until = deadline === null || deadline === 0 ? null : deadline * 1000;
  if (!sticky && row.mood !== 'idle' && until === null) return null;
  if (until !== null && until <= now) return { mood: 'idle', message: '', until: null, sticky: false };
  return { mood: row.mood as Mood, message: Array.from(String(row.message ?? '')).slice(0, 60).join(''), until, sticky };
}

export class Mochi {
  private value = '';
  private ambient?: PetMood;
  private lastIdle?: number;
  private reduced = false;
  private paused = true;
  private frame?: ReturnType<typeof setTimeout>;
  private blink?: ReturnType<typeof setTimeout>;
  private unblink?: ReturnType<typeof setTimeout>;
  private small?: ReturnType<typeof setTimeout>;
  private surface: HTMLElement;
  private orb: HTMLElement;
  constructor(surface: HTMLElement, orb: HTMLElement) {
    this.surface = surface; this.orb = orb;
  }
  get motionAllowed() { return !this.reduced && !this.paused; }
  replay() { this.restart(); }
  setMood(value: string, ambient?: PetMood) {
    if (value === this.value && ambient === this.ambient) return;
    this.value = value; this.ambient = ambient;
    this.surface.dataset.mood = value;
    this.orb.setAttribute('aria-label', `Mochi, ${value}`);
    this.restart();
  }
  comfort(reduced: boolean, paused: boolean) {
    this.surface.dataset.motionPaused = String(paused);
    if (this.reduced === reduced && this.paused === paused) return;
    this.reduced = reduced; this.paused = paused;
    this.restart();
  }
  private stop() {
    for (const timer of [this.frame, this.blink, this.unblink, this.small]) clearTimeout(timer);
    this.frame = this.blink = this.unblink = this.small = undefined;
    delete this.orb.dataset.blink; delete this.orb.dataset.behavior;
    for (const key of ['y', 'tilt', 'sx', 'sy', 'pulse', 'hand', 'z', 'spark', 'look']) this.orb.style.removeProperty(`--mochi-${key}`);
  }
  private restart() {
    this.stop();
    if (!this.motionAllowed) return;
    if (this.ambient === 'nap') return;
    if (this.ambient || this.value === 'idle') { this.scheduleBlink(); this.scheduleSmall(); return; }
    const duration = ({ happy: 900, curious: 800, worried: 900, alarmed: 850, sleepy: 5000,
      dozing: 6500, alert: 650, celebrating: 2400, waving: 1800 } as Record<string, number>)[this.value];
    if (duration) this.animate(duration, ['alarmed', 'sleepy', 'dozing'].includes(this.value));
  }
  private scheduleBlink() {
    const tired = this.ambient === 'tired';
    const blink = motion.blink;
    this.blink = setTimeout(() => {
      this.orb.dataset.blink = 'true';
      this.unblink = setTimeout(() => { delete this.orb.dataset.blink; this.scheduleBlink(); },
        blink.duration_ms * (tired ? blink.tired_duration_multiplier : 1));
    }, randomDelay(blink.min_ms, blink.max_ms) * (tired ? blink.tired_interval_multiplier : 1));
  }
  private scheduleSmall() {
    this.small = setTimeout(() => {
      this.lastIdle = nextVariant(3, this.lastIdle);
      const kind = ['look', this.ambient === 'bright' ? 'bounce' : 'stretch', 'yawn'][this.lastIdle];
      this.orb.dataset.behavior = kind;
      this.animate(1400, false, kind, () => { delete this.orb.dataset.behavior; this.scheduleSmall(); });
    }, randomDelay(20000, 60000));
  }
  private animate(duration: number, loop = false, kind = this.value, done = () => {}) {
    const start = performance.now();
    const interval = kind === 'dozing' || kind === 'sleepy' ? 250 : FRAME_MS;
    const set = (key: string, value: number, unit = '') => this.orb.style.setProperty(`--mochi-${key}`, value.toFixed(3) + unit);
    const tick = () => {
      if (!this.motionAllowed) return;
      const elapsed = performance.now() - start;
      const p = Math.min(1, (loop ? elapsed % duration : elapsed) / duration);
      const arc = Math.sin(Math.PI * p), wave = Math.sin(Math.PI * 2 * p);
      if (kind === 'happy' || kind === 'alert') set('y', -arc * (kind === 'alert' ? 3.5 : 2.5), 'px');
      if (kind === 'bounce') set('y', -arc * motion.bright_bounce_pixels, 'px');
      if (kind === 'curious') set('tilt', arc * 3, 'deg');
      if (kind === 'worried') set('tilt', -arc * 2, 'deg');
      if (kind === 'alarmed') set('pulse', 1 + .35 * (1 - Math.cos(2 * Math.PI * p)));
      if (kind === 'sleepy') set('z', -arc * 5, 'px');
      if (kind === 'dozing' || kind === 'stretch') { set('sx', 1 + arc * .025); set('sy', 1 - arc * .025); }
      if (kind === 'celebrating') { set('spark', arc); set('y', -arc * 1.5, 'px'); }
      if (kind === 'waving') set('hand', Math.sin(p * Math.PI * 6) * 13, 'deg');
      if (kind === 'look') set('look', wave * 2.5, 'px');
      if (loop || elapsed < duration) this.frame = setTimeout(tick, interval);
      else { this.frame = undefined; done(); }
    };
    this.frame = setTimeout(tick, interval);
  }
  close() { this.stop(); }
}
