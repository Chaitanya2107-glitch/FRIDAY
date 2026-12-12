import motion from './desk-pet.json' with { type: 'json' };

export const PET_POSES = ['idle', 'nap', 'perk', 'strain', 'droop', 'wake', 'tilt'] as const;
export type PetPose = typeof PET_POSES[number];
export type PetMood = 'calm' | 'tired' | 'bright' | 'nap';
interface PetView {
  id: number; pose: PetPose; display: string; cursor_follow: boolean; demo_gaze: boolean; expires_at: number | null;
}
interface Gaze { x: number; y: number }
export interface Anchor extends Gaze { radius: number }
export interface GazeHost {
  origin: () => Promise<{ x: number; y: number; scale: number }>;
  track: (anchor: Anchor | null) => Promise<boolean>;
}

export function readPet(value: unknown): PetView | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const { id, pose, display, cursor_follow, demo_gaze, expires_at } = value as Record<string, unknown>;
  if (typeof id !== 'number' || !Number.isSafeInteger(id) || id <= 0 || !PET_POSES.includes(pose as PetPose)
      || typeof display !== 'string' || !['unknown', 'on', 'dim', 'off', 'locked'].includes(display)
      || typeof cursor_follow !== 'boolean' || typeof demo_gaze !== 'boolean'
      || (expires_at !== null && (typeof expires_at !== 'number' || !Number.isFinite(expires_at) || expires_at < 0))) return;
  return { id, pose: pose as PetPose, display, cursor_follow, demo_gaze, expires_at };
}

export function nextVariant(count: number, previous: number | undefined, random = Math.random) {
  if (previous === undefined) return Math.floor(random() * count);
  const choice = Math.floor(random() * (count - 1));
  return choice >= previous ? choice + 1 : choice;
}

export function petMood(pose: PetPose, mood: string, weather?: string): PetMood {
  if (pose === 'nap') return 'nap';
  if (['tired', 'sleepy', 'dozing'].includes(mood) || ['tired', 'low_battery', 'lonely'].includes(weather ?? '')) return 'tired';
  if (['happy', 'celebrating'].includes(mood) || ['bright', 'playful'].includes(weather ?? '')) return 'bright';
  return 'calm';
}

export function readGaze(value: unknown): Gaze | undefined {
  if (!value || typeof value !== 'object') return;
  const { x, y } = value as Record<string, unknown>;
  if (typeof x === 'number' && Number.isFinite(x) && Math.abs(x) <= 1
      && typeof y === 'number' && Number.isFinite(y) && Math.abs(y) <= 1) return { x, y };
}

export class DeskPetMotion {
  private view?: PetView;
  private variants = new Map<PetPose, number>();
  private shown?: number;
  private animation?: Animation;
  private demoTimer?: ReturnType<typeof setTimeout>;
  private pending?: ReturnType<typeof setTimeout>;
  private tracking = false;
  private anchor = '';
  private generation = 0;
  private orb: HTMLElement;
  private host: GazeHost;
  constructor(orb: HTMLElement, host: GazeHost) { this.orb = orb; this.host = host; }

  receive(value: unknown) { this.view = readPet(value); }
  get off() { return this.view?.display === 'off' || this.view?.display === 'locked'; }

  update(available: boolean, reduced: boolean, mood: string, weather?: string): PetMood | undefined {
    const view = this.view;
    if (!available || !view || this.off) {
      this.clear(); return;
    }
    const pose = view.expires_at === null || view.expires_at * 1000 > Date.now() ? view.pose : 'idle';
    const permitted = view.cursor_follow && !reduced && view.display !== 'dim' && pose !== 'nap';
    if (permitted !== this.tracking) {
      this.tracking = permitted;
      if (permitted) this.layout(); else this.stopGaze();
    }
    if (this.tracking && !this.anchor && this.pending === undefined) this.layout();
    if (this.shown !== view.id || this.orb.dataset.petPose !== pose) {
      this.animation?.cancel(); clearTimeout(this.demoTimer);
      this.shown = view.id;
      const variant = nextVariant(motion.variant_size.length, this.variants.get(pose));
      this.variants.set(pose, variant);
      this.orb.dataset.petPose = pose;
      this.orb.dataset.petVariant = String(variant);
      this.play(pose, variant, reduced);
      if (view.demo_gaze && !reduced) {
        this.drawGaze({ x: -.8, y: .45 });
        this.demoTimer = setTimeout(() => this.drawGaze({ x: .7, y: -.5 }), motion.duration_ms.demo_gaze);
      } else if (!this.tracking) this.clearEyes();
    }
    if (reduced) { this.animation?.cancel(); clearTimeout(this.demoTimer); this.clearEyes(); }
    return petMood(pose, mood, weather);
  }

  private play(pose: PetPose, variant: number, reduced: boolean) {
    const d = motion.distances, size = motion.variant_size[variant], direction = variant === 1 ? 1 : -1;
    if (pose === 'nap' || pose === 'droop') {
      this.orb.style.setProperty('--pet-rest-y', `${size * (pose === 'nap' ? d.nap_y : d.droop_y)}px`);
      this.orb.style.setProperty('--pet-rest-scale', String(pose === 'nap' ? 1 + (d.nap_scale - 1) * size : 1));
      this.orb.style.setProperty('--pet-rest-tilt', `${pose === 'droop' ? size * direction * d.droop_tilt : 0}deg`);
      return;
    }
    this.clearPose();
    if (reduced || pose === 'idle') return;
    const shape = this.orb.querySelector<SVGElement>('.orb-body');
    const zero = { translate: '0px 0px', scale: '1', rotate: '0deg' };
    const sway = (factor: number) => ({ translate: `${direction * size * d.strain_x * factor}px 0px` });
    const frames = pose === 'perk' ? [{ translate: `0px ${-size * d.perk_y}px` }, { translate: `0px ${size}px` }] :
      pose === 'strain' ? [sway(1), sway(-.85), sway(.65), sway(-.4)] :
      pose === 'wake' ? [{ scale: `${1 + size * d.wake_scale} ${1 - size * d.wake_scale}` }, { scale: '.99 1.04' }] :
      [{ rotate: `${direction * size * d.tilt_degrees}deg` }];
    this.animation = shape?.animate([zero, ...frames, zero], { duration: motion.duration_ms[pose], easing: 'ease-in-out' });
  }

  layout() {
    if (!this.tracking) return;
    clearTimeout(this.pending);
    const version = ++this.generation;
    this.pending = setTimeout(async () => {
      try {
        const origin = await this.host.origin();
        if (version !== this.generation || !this.tracking || origin.scale <= 0) return;
        const rect = this.orb.getBoundingClientRect();
        const anchor = { x: origin.x + (rect.x + rect.width / 2) * origin.scale,
          y: origin.y + (rect.y + rect.height / 2) * origin.scale, radius: motion.gaze.radius_pixels * origin.scale };
        const key = JSON.stringify(anchor);
        if (key === this.anchor) return;
        this.anchor = key;
        if (!await this.host.track(anchor) && version === this.generation) this.anchor = '';
      } catch { if (version === this.generation) this.anchor = ''; }
      finally { if (version === this.generation) this.pending = undefined; }
    }, motion.geometry_settle_ms);
  }

  gaze(value: unknown) {
    if (value && typeof value === 'object' && 'paused' in value && value.paused === true) {
      this.anchor = '';
      this.clearEyes();
      return;
    }
    const gaze = readGaze(value);
    if (this.tracking && gaze) this.drawGaze(gaze);
  }
  private drawGaze(gaze: Gaze) {
    this.orb.dataset.petGaze = 'true';
    this.orb.style.setProperty('--eye-x', `${gaze.x * motion.gaze.pixels}px`);
    this.orb.style.setProperty('--eye-y', `${gaze.y * motion.gaze.pixels}px`);
    this.orb.style.setProperty('--pet-lag', `${motion.gaze.lag_ms}ms`);
  }
  private clearEyes() {
    if (!this.orb.dataset.petGaze) return;
    delete this.orb.dataset.petGaze;
    this.orb.style.removeProperty('--eye-x'); this.orb.style.removeProperty('--eye-y');
  }
  private clearPose() {
    for (const name of ['y', 'scale', 'tilt']) this.orb.style.removeProperty(`--pet-rest-${name}`);
  }
  private stopGaze() {
    this.generation++;
    clearTimeout(this.pending);
    this.pending = undefined;
    if (this.anchor) void this.host.track(null).catch(() => {});
    this.anchor = '';
    this.clearEyes();
  }
  private clear() {
    if (this.tracking) { this.tracking = false; this.stopGaze(); }
    if (this.shown === undefined) return;
    this.shown = undefined;
    this.animation?.cancel(); clearTimeout(this.demoTimer);
    delete this.orb.dataset.petPose; delete this.orb.dataset.petVariant;
    this.clearEyes(); this.clearPose();
  }
  reset() { this.view = undefined; this.clear(); }
}
