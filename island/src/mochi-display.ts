import './mochi.css';
import { Mochi, motionReduced, readBodyDouble, readInnerWeather, readMoment, readMood, readWorldAmbience,
  type BodyDouble, type InnerWeatherVisuals, type IslandMoment, type MomentFeedback, type MoodState } from './mochi';
import type { Config, Mode, NativeStatus } from './types';
import { DeskPetMotion, type GazeHost } from './desk-pet';

interface Host {
  config: () => Config; status: () => NativeStatus; mode: () => Mode;
  available: () => boolean; peek: () => Promise<void>; restore: () => Promise<void>;
  refresh: () => void; layout: () => void;
  present: (mode: 'peek' | 'expanded') => Promise<boolean>;
  restoreMoment: (from: Mode, previous: Mode) => void;
  feedback: (proposal: number, outcome: MomentFeedback) => void;
  gaze: GazeHost;
}

/** Display only: the backend owns priority, sticky contexts and rule cooldowns. */
export class MochiDisplay {
  readonly character: Mochi;
  readonly deskPet: DeskPetMotion;
  private state?: MoodState;
  private weather?: InnerWeatherVisuals;
  doubleView?: BodyDouble;
  private expiry?: ReturnType<typeof setTimeout>;
  private bubbleTimer?: ReturnType<typeof setTimeout>;
  private bubble = document.createElement('div');
  private notice = document.createElement('div');
  private moment?: IslandMoment;
  private momentTimer?: ReturnType<typeof setTimeout>;
  private momentMode?: 'peek' | 'expanded';
  private previousMode?: Mode;
  private media = matchMedia('(prefers-reduced-motion: reduce)');
  private autoPeek = false;
  private mood = 'idle';
  private ambient = false;
  constructor(private surface: HTMLElement, private orb: HTMLElement, private host: Host) {
    this.character = new Mochi(surface, orb);
    this.deskPet = new DeskPetMotion(orb, host.gaze);
    this.bubble.className = 'mood-bubble'; this.bubble.hidden = true;
    this.bubble.setAttribute('role', 'status'); this.bubble.setAttribute('aria-live', 'polite');
    surface.insertBefore(this.bubble, surface.children[1] ?? null);
    this.notice.className = 'mood-bubble etiquette-notice'; this.notice.hidden = true;
    surface.insertBefore(this.notice, this.bubble.nextSibling);
    this.media.addEventListener('change', () => this.comfort());
    document.addEventListener('visibilitychange', () => this.comfort());
    window.addEventListener('pagehide', () => this.close());
  }
  get reduced() { return motionReduced(this.host.config().island?.reduced_motion, this.host.status().reduce_motion, this.media.matches); }
  get hasState() { return this.state !== undefined; }
  get momentOpen() { return !!this.momentMode; }
  private paused() {
    const status = this.host.status(), mode = this.host.mode();
    return document.hidden || this.deskPet.off || mode === 'hidden' || mode === 'sneak'
      || this.surface.dataset.mode === 'hidden' || this.surface.dataset.mode === 'sneak'
      || status.fullscreen_front === true || status.desktop_locked === true;
  }
  comfort() {
    document.documentElement.classList.toggle('reduce-motion', this.reduced);
    const paused = this.paused();
    this.character.comfort(this.reduced, paused);
    const pet = this.deskPet.update(this.ambient && !paused && this.host.available(), this.reduced,
      this.mood, this.weather?.label);
    this.character.setMood(this.mood, pet);
    if (this.moment && (this.paused() || (this.momentMode && this.host.mode() !== this.momentMode))) this.clearMoment(false);
  }
  innerWeather(value: unknown) {
    this.weather = readInnerWeather(value);
  }
  worldState(value: unknown) {
    const world = readWorldAmbience(value);
    const data = this.orb.dataset;
    for (const [key, style] of [['skyPhase', world?.phase], ['precipitation', world?.precipitation], ['accessory', world?.accessory]] as const) {
      if (!style) delete data[key];
      else if (data[key] !== style) data[key] = style;
    }
  }
  bodyDouble(value: unknown) {
    const previous = this.doubleView, next = readBodyDouble(value);
    this.doubleView = next;
    if (next) this.orb.dataset.bodyDouble = next.phase;
    else delete this.orb.dataset.bodyDouble;
    this.orb.toggleAttribute('data-body-double-sleepy', !!next && next.phase !== 'finished' && next.sleepy);
    if (!previous || !next || previous.phase === 'finished' || next.phase === 'finished') return previous?.phase !== next?.phase;
    return previous.phase !== next.phase || previous.task !== next.task || previous.progress !== next.progress || previous.sleepy !== next.sleepy;
  }
  update(fallback: string, override = false) {
    const state = this.state;
    const valid = state && (state.until === null || state.until > Date.now());
    const reaction = !override && valid && (state.mood !== 'idle' || state.until !== null || state.sticky);
    const body = override ? undefined : this.doubleView;
    const bodyMood = body?.phase === 'finished' ? 'celebrating' : body?.sleepy ? 'sleepy' : body?.phase === 'focus' ? 'focused' : body ? 'idle' : undefined;
    const weather = !override && !reaction && !body && fallback === 'idle' ? this.weather : undefined;
    if (weather) {
      this.orb.dataset.innerWeather = weather.label;
      this.orb.style.setProperty('--mochi-weather-color', weather.glow_color);
      this.orb.style.setProperty('--mochi-weather-brightness', String(weather.brightness));
      this.orb.style.setProperty('--mochi-weather-period', `${weather.pulse_seconds}s`);
    } else {
      delete this.orb.dataset.innerWeather;
    }
    this.mood = body?.phase === 'finished' ? 'celebrating' : reaction ? state!.mood : bodyMood ?? weather?.idle_set ?? fallback;
    this.ambient = !override && !body;
    this.comfort();
  }
  receive(event: Record<string, unknown>) {
    if (event.topic !== 'mood.changed') return;
    const state = readMood(event.payload);
    if (!state) return;
    this.state = state;
    clearTimeout(this.expiry);
    if (state.until !== null) this.expiry = setTimeout(() => this.host.refresh(), Math.max(0, state.until - Date.now()));
    this.host.refresh();
    if (this.surface.dataset.mood === state.mood) this.character.replay();
    if (state.message) this.showMessage(state.message);
  }
  private showMessage(text: string) {
    clearTimeout(this.bubbleTimer);
    this.bubble.textContent = text; this.bubble.hidden = false;
    if (!this.paused() && this.host.mode() === 'rest' && this.host.available()) {
      this.autoPeek = true;
      void this.host.peek();
    }
    this.host.layout();
    this.bubbleTimer = setTimeout(() => {
      this.bubble.hidden = true;
      if (this.autoPeek && this.host.mode() === 'peek' && this.host.available()) void this.host.restore();
      this.autoPeek = false; this.host.layout();
    }, 4000);
  }
  async showMoment(value: unknown) {
    const moment = readMoment(value);
    if (!moment || this.moment || this.paused() || !this.host.available()) return;
    this.moment = moment;
    if (moment.level === 1) {
      this.orb.dataset.momentGlow = 'true';
    } else {
      this.previousMode = this.host.mode();
      this.momentMode = moment.level === 2 ? 'peek' : 'expanded';
      try {
        if (!await this.host.present(this.momentMode) || this.paused() || moment.expires <= Date.now()) {
          this.clearMoment(true); return;
        }
      } catch { this.clearMoment(true); return; }
      if (this.moment !== moment) return;
      if (moment.milestoneMajor) this.orb.dataset.milestoneMajor = 'true';
      const line = document.createElement('p'); line.textContent = moment.text; line.setAttribute('role', 'status');
      const actions = document.createElement('div');
      const options: readonly (readonly [string, MomentFeedback])[] = moment.wagerOffer
        ? [['Bet', 'accepted'], ['Decline', 'dismissed']] : moment.wager ? [['Close', 'dismissed']]
          : [['Accept', 'accepted'], ['Snooze', 'snoozed'], ['Dismiss', 'dismissed']];
      for (const [label, reaction] of options) {
        const button = document.createElement('button'); button.type = 'button'; button.textContent = label;
        button.onclick = () => this.respond(reaction); actions.append(button);
      }
      this.notice.replaceChildren(line, actions); this.notice.hidden = false; this.host.layout();
    }
    this.host.feedback(moment.proposal, 'shown');
    this.momentTimer = setTimeout(() => this.clearMoment(true), Math.max(0, moment.expires - Date.now()));
  }
  dismissMoment() { return this.momentOpen && this.respond('dismissed'); }
  clearWager() { if (this.moment?.wager) this.clearMoment(true); }
  acceptGlow() { if (this.moment?.level === 1) this.respond('accepted'); }
  private respond(reaction: MomentFeedback) {
    if (!this.moment) return false;
    if (this.moment.expires > Date.now()) this.host.feedback(this.moment.proposal, reaction);
    this.clearMoment(true);
    return true;
  }
  private clearMoment(restore: boolean) {
    const from = this.momentMode, previous = this.previousMode;
    this.moment = this.momentMode = this.previousMode = undefined;
    clearTimeout(this.momentTimer);
    delete this.orb.dataset.momentGlow;
    delete this.orb.dataset.milestoneMajor;
    this.notice.hidden = true; this.notice.replaceChildren();
    if (restore && from && previous) this.host.restoreMoment(from, previous);
    if (from) this.host.layout();
  }
  reset() {
    this.deskPet.reset();
    this.bodyDouble(null);
    this.clearMoment(false);
    this.state = undefined; this.weather = undefined; this.autoPeek = false;
    this.worldState(null);
    delete this.orb.dataset.innerWeather;
    clearTimeout(this.expiry); clearTimeout(this.bubbleTimer);
    this.bubble.hidden = true; this.host.layout();
  }
  close() { this.reset(); this.character.close(); }
}
