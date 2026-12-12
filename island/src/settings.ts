import { call, native } from './native';
import { element as el } from './state';
import { icon } from './icons';
import { startupSettings } from './startup-settings';
import { hudSettings } from './hud-settings';
import type { Config, NativeStatus, OpenAction, Pin, Project } from './types';
import type { Apps } from './apps';

type Section = 'appearance' | 'apps' | 'projects' | 'hotkeys' | 'connection' | 'hud' | 'world' | 'alive';
type WorldAction = 'world_settings' | 'world_city' | 'world_weather' | 'world_notices';
type AliveAction = 'alive_settings' | 'alive_save' | 'moment_history';
interface Host {
  config: () => Config;
  save: (next: Config) => Promise<void>;
  status: () => NativeStatus;
  online: () => boolean;
  reload: () => Promise<void>;
  message: (text: string, bad?: boolean) => void;
  apps: Apps;
  restart?: () => Promise<unknown>;
  pluginRequest: (path: string, method?: string, body?: Record<string, unknown>) => Promise<Record<string, unknown>>;
  worldRequest: (action: WorldAction, value?: string) => Promise<Record<string, unknown>>;
  aliveRequest: (action: AliveAction, value?: string) => Promise<Record<string, unknown>>;
}
export function button(label: string, glyph: string, action: () => unknown, className = 'icon-button'): HTMLButtonElement {
  const node = el('button', className);
  node.type = 'button';
  node.title = label;
  node.setAttribute('aria-label', label);
  node.append(icon(glyph));
  node.onclick = () => { try { Promise.resolve(action()).catch(error => console.error(String(error))); } catch (error) { console.error(String(error)); } };
  return node;
}
function textButton(text: string, action: () => unknown, glyph = 'plus') {
  const node = button(text, glyph, action, 'text-button');
  node.append(el('span', '', text));
  return node;
}
function field(label: string, control: HTMLElement, hint?: string) {
  const row = el('label', 'field');
  row.append(el('span', 'field-label', label), control);
  if (hint) row.append(el('small', 'muted', hint));
  return row;
}
function input(value: string, type = 'text') {
  const node = el('input'); node.type = type; node.value = value; return node;
}
function select(value: string, options: [string, string][]) {
  const node = el('select');
  for (const [key, text] of options) { const option = el('option', '', text); option.value = key; node.append(option); }
  node.value = value; return node;
}

export class Settings {
  section: Section = 'appearance';
  private editor?: Project;
  private confirmRemove?: string;
  private favourites?: HTMLElement;
  private worldSummary?: HTMLElement;
  private worldZone = 'UTC';
  constructor(private root: HTMLElement, private host: Host) {}

  async persist(next: Config) {
    try { await this.host.save(next); this.host.message('Saved'); this.render(); }
    catch (error) { this.host.message(String(error), true); }
  }
  change(edit: (config: Config) => void) {
    const next = structuredClone(this.host.config()); edit(next); return this.persist(next);
  }
  render() {
    this.root.replaceChildren();
    if (this.editor) { this.renderProjectEditor(this.editor); return; }
    const nav = el('div', 'settings-nav');
    for (const [key, label] of [['appearance', 'Look'], ['alive', 'Alive'], ['world', 'World'], ['apps', 'Pinned apps'], ['projects', 'Projects'], ['hud', 'HUD'], ['hotkeys', 'Hotkeys'], ['connection', 'Connection']] as const) {
      const node = el('button', this.section === key ? 'selected' : '', label);
      node.onclick = () => { this.section = key; this.render(); };
      nav.append(node);
    }
    this.root.append(nav);
    const config = this.host.config();
    if (this.section === 'appearance') {
      const glow = input(config.appearance.glow, 'color');
      glow.onchange = () => void this.change(c => { c.appearance.glow = glow.value; });
      const idle = select(config.appearance.idle_mode, [['always', 'Always visible'], ['auto-hide', 'Auto-hide when idle'], ['hover', 'Hidden until top-edge hover']]);
      idle.onchange = () => void this.change(c => { c.appearance.idle_mode = idle.value as Config['appearance']['idle_mode']; });
      const seconds = input(String(config.appearance.idle_seconds), 'number'); seconds.min = '5'; seconds.max = '3600';
      seconds.disabled = config.appearance.idle_mode !== 'auto-hide';
      seconds.onchange = () => void this.change(c => { c.appearance.idle_seconds = Number(seconds.value); });
      const snippet = input('', 'checkbox'); snippet.checked = config.appearance.snippet;
      snippet.onchange = () => void this.change(c => { c.appearance.snippet = snippet.checked; });
      const reduced = input('', 'checkbox'); reduced.checked = config.island?.reduced_motion ?? false;
      reduced.setAttribute('aria-label', 'Reduced motion');
      reduced.onchange = () => void this.change(c => { c.island = { boot_animation: true, ...c.island, reduced_motion: reduced.checked }; });
      const sample = el('div', 'theme-sample'); sample.append(el('span', 'sample-dot'), el('div', '', 'A little light. A little space.'));
      this.root.append(sample, field('Character glow', glow), field('When idle', idle), field('Auto-hide delay (seconds)', seconds), field('Near-class reminders', snippet), field('Reduced motion', reduced, 'Static Mochi poses. Windows motion preferences also apply.'));
      const boot = input('', 'checkbox'); boot.checked = config.island?.boot_animation !== false;
      boot.onchange = () => void this.change(c => { c.island = { ...c.island, boot_animation: boot.checked }; });
      const name = input(config.user_name ?? ''); name.maxLength = 80;
      name.onchange = () => void this.change(c => { c.user_name = name.value.trim(); });
      this.root.append(field('Startup animation', boot), field('Your name (optional greeting)', name));
      this.root.append(el('p', 'muted', this.host.status().reduce_motion ? 'Windows reduced motion is on.' : 'Animations follow Windows motion preferences.'));
    } else if (this.section === 'hud') {
      void hudSettings(this.root, this.host.pluginRequest);
    } else if (this.section === 'alive') {
      void this.renderAlive();
    } else if (this.section === 'world') {
      void this.renderWorld();
    } else if (this.section === 'apps') {
      this.root.append(el('p', 'muted', 'Your first eight visible apps appear in Peek. Drag to reorder.'));
      this.favourites = el('div', 'favourites-list'); this.root.append(this.favourites);
      this.renderList('pins', this.favourites);
      this.root.append(textButton('Add app', () => this.addPin()));
      this.host.apps.render(this.root);
    } else if (this.section === 'projects') {
      this.renderList('projects');
      this.root.append(textButton('Add project', () => this.addProject()));
    } else if (this.section === 'hotkeys') {
      for (const [key, title] of [['sneak', 'Sneak mode'], ['expand', 'Peek / expand'], ['hud', 'Toggle HUD'], ['dismiss', 'Dismiss (Escape or a modified key)']] as const) {
        const node = input(config.hotkeys[key] ?? 'Escape');
        node.onchange = () => void this.change(c => { c.hotkeys[key] = node.value; });
        this.root.append(field(title, node));
      }
      this.root.append(el('p', 'muted', 'Sneak is a persistent toggle. Esc dismisses its command bar; Peek / expand reopens only the bar until Sneak is turned off. Use Ctrl, Shift, Alt or Win + a letter, number, Space or F1–F24.'));
      for (const error of this.host.status().hotkey_errors) this.root.append(el('p', 'error-text', error));
    } else {
      const port = input(String(config.connection.port), 'number'); port.min = '1024'; port.max = '65535';
      port.onchange = () => void this.change(c => { c.connection.port = Number(port.value); });
      this.root.append(el('p', 'muted', `HTTP / events use FRIDAY’s advertised API port (${config.connection.api_port ?? 8000}).`));
      this.root.append(el('div', 'connection-label', this.host.online() ? '● FRIDAY connected' : '○ FRIDAY offline'), field('Backend port', port, '127.0.0.1 only. An owned bridge restarts when this changes.'));
      this.root.append(el('p', 'muted', native ? 'Apps, projects and settings work without the backend. Config lives in %APPDATA%\\FRIDAY\\island\\config.json.' : 'Browser preview. Launch with npm run tauri dev for desktop controls.'));
      this.root.append(startupSettings(config, next => this.persist(next), async () => { await this.host.reload(); this.render(); }, this.host.message, this.host.restart));
      this.root.append(el('p', 'muted', 'Transparent window · glass is drawn only on the island.'));
      this.root.append(textButton('Reload config', async () => { await this.host.reload(); this.host.message('Config reloaded'); this.render(); }, 'back'));
      this.root.append(textButton('Quit FRIDAY', () => call('quit'), 'power'));
    }
  }

  refreshFavourites() {
    if (this.section === 'apps' && this.favourites?.isConnected) {
      this.favourites.replaceChildren(); this.renderList('pins', this.favourites);
    }
  }

  connectionChanged() {
    if (this.section === 'world' && this.worldSummary?.isConnected) this.render();
    if (this.section === 'alive' && this.root.querySelector('.alive-panel')) this.render();
    if (this.section !== 'connection') return;
    const label = this.root.querySelector('.connection-label');
    if (label) label.textContent = this.host.online() ? '● FRIDAY connected' : '○ FRIDAY offline';
  }
  private async renderAlive() {
    const panel = el('div', 'alive-panel');
    const status = el('p', 'muted', this.host.online() ? 'Loading Alive settings…' : 'Connect FRIDAY to view Alive settings.');
    status.setAttribute('role', 'status');
    panel.append(status);
    this.root.append(panel);
    if (!this.host.online()) return;
    const request = async (action: AliveAction, value?: string) => {
      const result = await this.host.aliveRequest(action, value);
      if (result.ok !== true) throw Error(String(result.text ?? 'The Alive request failed.'));
      return result;
    };
    try {
      const result = await request('alive_settings');
      const prefs = result.preferences as { chattiness: number; intimacy: number; quiet_day: boolean };
      const chat = input(String(prefs.chattiness * 100), 'range');
      const intimacy = input(String(prefs.intimacy * 100), 'range');
      const quiet = input('', 'checkbox');
      quiet.checked = prefs.quiet_day;
      const save = textButton('Save Alive settings', async () => {
        save.disabled = true;
        try {
          await request('alive_save', JSON.stringify({
            chattiness: chat.valueAsNumber / 100, intimacy: intimacy.valueAsNumber / 100, quiet_day: quiet.checked,
          }));
          status.textContent = 'Alive settings saved.';
        } catch (error) { status.textContent = String(error); }
        finally { save.disabled = false; }
      }, 'settings');
      const count = input('10', 'number');
      count.min = '1'; count.max = '100'; count.required = true;
      const records = el('div');
      records.setAttribute('aria-live', 'polite');
      const load = async () => {
        if (!count.reportValidity()) return;
        refresh.disabled = true;
        try {
          const data = await request('moment_history', count.value);
          const rows = data.decisions as Array<{ id: number; at: number; score: number; action: string;
            delivery: string | null; explanation: string; inputs: Record<string, unknown>; filters: Record<string, string> }>;
          records.replaceChildren();
          if (!rows.length) records.append(el('p', 'muted', 'No moment decisions recorded.'));
          for (const row of rows) {
            const entry = el('details');
            const time = new Date(row.at * 1000).toLocaleString();
            const heading = el('summary', '', `#${row.id} · ${row.inputs.feature} · ${row.action}${row.delivery ? ' / ' + row.delivery : ''} · ${time}`);
            const evidence = el('pre', 'muted', JSON.stringify({ score: row.score, inputs: row.inputs, filters: row.filters }, null, 2));
            evidence.style.whiteSpace = 'pre-wrap';
            evidence.style.overflowWrap = 'anywhere';
            entry.append(heading, el('p', '', row.explanation), evidence);
            records.append(entry);
          }
        } catch (error) { records.textContent = String(error); }
        finally { refresh.disabled = false; }
      };
      const refresh = textButton('Refresh decisions', load, 'back');
      status.textContent = '';
      panel.append(field('Chattiness', chat, 'Scales optional messages and the daily budget.'),
        field('Intimacy', intimacy, 'Limits how personal unsolicited moments can be.'),
        field('Quiet day', quiet, 'Pause optional messages until you turn this off.'), save,
        el('h3', '', 'Moment decisions'), field('Recent decisions to show', count), refresh, records);
      if (panel.isConnected) await load();
    } catch (error) { status.textContent = String(error); }
  }
  private async renderWorld() {
    const panel = el('div');
    const summary = el('p', 'muted', this.host.online() ? 'Loading world settings…' : 'Connect FRIDAY to choose your city.');
    this.root.append(panel);
    panel.append(summary);
    this.worldSummary = summary;
    if (!this.host.online()) return;
    const render = (data: Record<string, unknown>) => {
      if (data.ok !== true || typeof data.city !== 'string' || !Array.isArray(data.cities))
        throw Error(typeof data.text === 'string' ? data.text : 'World settings are unavailable.');
      const options = data.cities.filter((pair): pair is [string, string] => Array.isArray(pair) && pair.length === 2
        && typeof pair[0] === 'string' && typeof pair[1] === 'string' && pair[0].length <= 64 && pair[1].length <= 64);
      if (!options.some(([key]) => key === data.city)) throw Error('The saved city is unavailable.');
      if (!panel.isConnected) return;
      this.worldZone = typeof data.timezone === 'string' ? data.timezone : 'UTC';
      const city = select(data.city, options);
      const weather = input('', 'checkbox'); weather.checked = data.weather === true;
      const notices = input('', 'checkbox'); notices.checked = data.notices === true;
      notices.disabled = data.notices_allowed !== true;
      const update = async (action: WorldAction, value: string) => {
        city.disabled = weather.disabled = notices.disabled = true;
        try { render(await this.host.worldRequest(action, value)); }
        catch (error) {
          city.value = String(data.city); weather.checked = data.weather === true; notices.checked = data.notices === true;
          this.host.message(String(error), true);
        } finally { city.disabled = weather.disabled = false; notices.disabled = data.notices_allowed !== true; }
      };
      city.onchange = () => void update('world_city', city.value);
      weather.onchange = () => void update('world_weather', weather.checked ? 'on' : 'off');
      notices.onchange = () => void update('world_notices', notices.checked ? 'on' : 'off');
      panel.replaceChildren(field('City', city), field('Online weather', weather, 'Open-Meteo receives only the selected city’s coordinates.'),
        field('World notices', notices, data.notices_allowed === true ? 'Uses Bond and interruption settings.' : 'Enable sensors.world_state in your local alive config.'), summary);
      this.updateWorld(data.world);
    };
    try { render(await this.host.worldRequest('world_settings')); }
    catch (error) { summary.textContent = String(error).replace(/^Error: /, ''); }
  }
  updateWorld(value: unknown) {
    if (!this.worldSummary?.isConnected || !value || typeof value !== 'object') return;
    const world = value as Record<string, unknown>;
    const sun = world.sun as Record<string, unknown> | undefined;
    let formatter: Intl.DateTimeFormat;
    try { formatter = new Intl.DateTimeFormat(undefined, { timeZone: this.worldZone, hour: 'numeric', minute: '2-digit' }); }
    catch { return; }
    const parts = [];
    for (const [key, label] of [['dawn', 'Dawn'], ['sunrise', 'Sunrise'], ['sunset', 'Sunset'], ['dusk', 'Dusk']] as const) {
      const stamp = sun?.[key];
      if (typeof stamp === 'number' && Number.isFinite(stamp) && Math.abs(stamp) <= 8.64e12)
        parts.push(`${label} ${formatter.format(stamp * 1000)}`);
    }
    if (typeof world.daylight_left_seconds === 'number' && world.daylight_left_seconds > 0)
      parts.push(`${Math.ceil(world.daylight_left_seconds / 60)} min of daylight left`);
    if (typeof world.moon_phase === 'string' && /^[a-z_]{1,24}$/.test(world.moon_phase))
      parts.push(`Moon ${world.moon_phase.replaceAll('_', ' ')}`);
    if (typeof world.event_name === 'string' && world.event_name.length <= 64) parts.push(world.event_name);
    if (typeof world.temperature_c === 'number' && Number.isFinite(world.temperature_c) && typeof world.weather_label === 'string'
        && world.weather_label.length <= 64)
      parts.push(`${Math.round(world.temperature_c)}°C ${world.weather_label}${world.weather_source === 'cached' ? ' (cached)' : ''}`);
    else if (world.weather_source === 'offline') parts.push('Forecast unavailable');
    this.worldSummary.textContent = parts.join(' · ');
  }
  private renderList(kind: 'pins' | 'projects', target = this.root) {
    const config = this.host.config();
    const items = kind === 'pins' ? config.pins : config.projects;
    if (!items.length) target.append(el('p', 'empty', kind === 'pins' ? 'Keep your everyday apps close.' : 'Give your next idea a place.'));
    items.forEach((item, index) => {
      const row = el('div', 'config-row'); row.draggable = true;
      row.ondragstart = event => event.dataTransfer?.setData('text/plain', `${kind}:${item.id}`);
      row.ondragover = event => event.preventDefault();
      row.ondrop = event => {
        event.preventDefault();
        const id = event.dataTransfer?.getData('text/plain');
        const current = this.host.config()[kind];
        const from = current.findIndex(p => `${kind}:${p.id}` === id), to = current.findIndex(p => p.id === item.id);
        if (from >= 0 && to >= 0 && from !== to) void this.reorder(kind, from, to);
      };
      const grip = el('span', 'grip'); grip.append(icon('grip'));
      const name = input(item.name); name.maxLength = 80; name.setAttribute('aria-label', `${item.name} display name`);
      name.onchange = () => void this.change(c => { const found = c[kind].find(p => p.id === item.id); if (found) found.name = name.value; });
      row.append(grip, name);
      if (kind === 'pins') {
        const visible = input('', 'checkbox'); visible.checked = (item as Pin).visible; visible.title = 'Show in Island'; visible.setAttribute('aria-label', `Show ${item.name}`);
        visible.onchange = () => void this.change(c => { const found = c.pins.find(p => p.id === item.id); if (found) found.visible = visible.checked; });
        row.append(visible);
      } else row.append(button(`Edit ${item.name}`, 'edit', () => this.editProject(item as Project)));
      const move = (delta: number) => { const rows = this.host.config()[kind], from = rows.findIndex(p => p.id === item.id), to = from + delta; if (from >= 0 && to >= 0 && to < rows.length) return this.reorder(kind, from, to); };
      row.append(button(`Move ${item.name} up`, 'up', () => move(-1)),
        button(`Move ${item.name} down`, 'down', () => move(1)),
        button(`Remove ${item.name}`, this.confirmRemove === item.id ? 'close' : 'trash', () => {
          if (this.confirmRemove !== item.id) { this.confirmRemove = item.id; this.host.message('Click remove again to confirm'); this.render(); return; }
          this.confirmRemove = undefined;
          return this.change(c => { if (kind === 'pins') c.pins = c.pins.filter(p => p.id !== item.id); else c.projects = c.projects.filter(p => p.id !== item.id); });
        }));
      target.append(row);
    });
  }
  private reorder(kind: 'pins' | 'projects', from: number, to: number) {
    return this.change(c => {
      const rows = kind === 'pins' ? c.pins : c.projects;
      const [row] = rows.splice(from, 1); (rows as (Pin | Project)[]).splice(to, 0, row);
    });
  }
  async addPin() {
    try {
      const picked = await call<{ name: string; path: string } | null>('choose_path', { folder: false });
      if (picked) await this.change(c => c.pins.push({ ...picked, id: crypto.randomUUID(), visible: true }));
    } catch (error) { this.host.message(String(error), true); }
  }
  async addProject() {
    try {
      const picked = await call<{ name: string; path: string } | null>('choose_path', { folder: true });
      if (picked) { this.editor = { ...picked, id: crypto.randomUUID(), color: this.host.config().appearance.glow, last_opened: null, actions: [{ kind: 'folder' }] }; this.render(); }
    } catch (error) { this.host.message(String(error), true); }
  }
  editProject(project: Project) { this.section = 'projects'; this.editor = structuredClone(project); this.render(); }
  private renderProjectEditor(project: Project) {
    const heading = el('div', 'editor-heading');
    heading.append(button('Back to settings', 'back', () => { this.editor = undefined; this.render(); }), el('strong', '', 'Project details'));
    this.root.append(heading);
    const form = el('form', 'project-form');
    const name = input(project.name); name.required = true; name.maxLength = 80;
    const path = input(project.path); path.required = true;
    const color = input(project.color, 'color');
    form.append(field('Name', name), field('Folder', path), field('Accent', color), el('p', 'muted', 'Actions run in this order. Arguments are a JSON array; {path} inserts the folder. No shell is inserted automatically.'));
    const actions = el('div', 'action-list');
    const redraw = () => {
      actions.replaceChildren();
      project.actions.forEach((action, index) => {
        const group = el('div', 'action-editor');
        const kind = select(action.kind, [['folder', 'Open in Explorer'], ['editor', 'Open in editor'], ['terminal', 'New terminal / command'], ['url', 'Open URL']]);
        kind.setAttribute('aria-label', `Action ${index + 1} type`);
        kind.onchange = () => {
          project.actions[index] = kind.value === 'folder' ? { kind: 'folder' } : kind.value === 'url' ? { kind: 'url', url: '' }
            : { kind: kind.value as 'editor' | 'terminal', executable: '', args: kind.value === 'editor' ? ['{path}'] : [] };
          redraw();
        };
        const top = el('div', 'action-heading'); top.append(kind, button(`Remove action ${index + 1}`, 'trash', () => { project.actions.splice(index, 1); redraw(); })); group.append(top);
        if (action.kind === 'url') {
          const url = input(action.url, 'url'); url.placeholder = 'https://…'; url.required = true;
          url.oninput = () => { action.url = url.value; }; group.append(field('URL', url));
        } else if (action.kind !== 'folder') {
          const executable = input(action.executable); executable.placeholder = 'C:\\…\\editor.exe'; executable.required = true;
          executable.oninput = () => { action.executable = executable.value; };
          const args = input(JSON.stringify(action.args)); args.setAttribute('aria-label', 'Arguments as JSON array');
          args.oninput = () => {
            try { const parsed: unknown = JSON.parse(args.value); if (!Array.isArray(parsed) || !parsed.every(a => typeof a === 'string')) throw Error(); action.args = parsed; args.setCustomValidity(''); }
            catch { args.setCustomValidity('Enter a JSON array of strings'); }
          };
          const pick = textButton('Choose executable', async () => {
            try { const value = await call<{ path: string } | null>('choose_path', { folder: false }); if (value) { action.executable = value.path; executable.value = value.path; } }
            catch (error) { this.host.message(String(error), true); }
          }, 'folder');
          group.append(field('Executable (.exe)', executable), pick, field('Arguments', args));
        }
        actions.append(group);
      });
    };
    redraw(); form.append(actions, textButton('Add action', () => { if (project.actions.length < 8) { project.actions.push({ kind: 'folder' }); redraw(); } }));
    const save = el('button', 'primary-button', 'Save project'); save.type = 'submit'; form.append(save);
    form.onsubmit = async event => {
      event.preventDefault();
      const next = structuredClone(this.host.config());
      project.name = name.value.trim(); project.path = path.value.trim(); project.color = color.value;
      const index = next.projects.findIndex(p => p.id === project.id);
      if (index === -1) next.projects.push(project); else next.projects[index] = project;
      try { await this.host.save(next); this.editor = undefined; this.host.message('Project saved'); this.render(); }
      catch (error) { this.host.message(String(error), true); }
    };
    this.root.append(form);
  }
}
