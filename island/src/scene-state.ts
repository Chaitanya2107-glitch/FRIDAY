/** Small local state model; scene names are always rendered as literal text. */
import type { BodyDouble } from './mochi';

export class SceneState {
  name = '';
  id = '';
  revision = 0;

  reset() { this.name = ''; this.id = ''; this.revision++; }

  status(value: Record<string, unknown>) {
    this.set(value.active, value.scene_id);
  }

  event(event: Record<string, unknown>) {
    if (!['scene.started', 'scene.ended', 'scene.state'].includes(String(event.topic))) return false;
    if (!event.payload || typeof event.payload !== 'object' || Array.isArray(event.payload)) return false;
    const data = event.payload as Record<string, unknown>;
    if (event.topic === 'scene.ended') {
      if (typeof data.scene_id !== 'string' || !this.id || data.scene_id === this.id) this.reset();
    } else this.set(data.name, data.scene_id);
    return true;
  }

  paint(surface: HTMLElement, chip: HTMLButtonElement, body?: BodyDouble) {
    surface.dataset.scene = String(!!(body || this.name));
    chip.hidden = !body && !this.name;
    if (!body) {
      chip.removeAttribute('data-body-double');
      chip.style.removeProperty('--shared-progress');
      chip.textContent = this.name ? `${this.name} mode` : '';
      chip.title = 'Show the active scene';
      chip.setAttribute('aria-label', this.name ? `Active scene: ${this.name}. Show controls.` : 'No active scene');
      return;
    }
    const label = body.phase === 'finished' ? 'Session complete' : body.phase === 'waiting' ? 'Waiting for task'
      : body.phase === 'break' ? 'On break' : body.task;
    const progress = body.phase === 'finished' ? 100 : Math.floor(body.progress * 100);
    chip.dataset.bodyDouble = body.phase;
    chip.style.setProperty('--shared-progress', `${progress}%`);
    chip.textContent = label;
    chip.title = body.phase === 'finished' ? label : `${label} · ${progress}% shared focus`;
    chip.setAttribute('aria-label', `Body Double. ${chip.title}. Show controls.`);
  }

  private set(name: unknown, id: unknown) {
    if (name === null || name === undefined) { this.reset(); return; }
    if (typeof name !== 'string' || !name.trim() || name.length > 48 || /[\x00-\x1f]/.test(name)) return;
    this.name = name; this.id = typeof id === 'string' ? id : ''; this.revision++;
  }
}
