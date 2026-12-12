import { element as el } from './state.ts';

const MONTH = /^\d{4}-(?:0[1-9]|1[0-2])$/;
const METRICS = {
  focus_hours: 'Focus hours', longest_focus_minutes: 'Longest focus (min)', best_active_streak: 'Best active streak (days)',
  best_focus_streak: 'Best focus streak (days)', active_days: 'Active days', late_nights: 'Late nights',
  assignments: 'Assignments', exams: 'Exams', focus_sessions: 'Focus sessions',
  jokes: 'Jokes landed', bets_won: 'Wagers won', bets_lost: 'Wagers lost',
  body_doubles: 'Body Double sessions', bond_tier_ups: 'Bond upgrades', apps_first_launched: 'First app launches',
} as const;
type Metric = keyof typeof METRICS;
type Wrapped = {
  month: string; metrics: Record<Metric, number>; apps: { name: string; seconds: number }[];
  favourite_app: string | null; favourite_song: string | null; busiest_day: string | null; busiest_seconds: number; take: string;
};
const number = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0;
const label = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0 && value.length <= 240;

export function readWrapped(value: unknown): Wrapped | undefined {
  if (!value || typeof value !== 'object') return;
  const row = value as Record<string, unknown>;
  const metrics = row.metrics as Record<string, unknown> | undefined;
  if (typeof row.month !== 'string' || !MONTH.test(row.month) || !metrics || !label(row.take)
      || !number(row.busiest_seconds) || !Array.isArray(row.apps) || row.apps.length > 12
      || !Object.keys(METRICS).every(key => number(metrics[key]))) return;
  const apps: Wrapped['apps'] = [];
  for (const entry of row.apps) {
    if (!entry || !label(entry.name) || !number(entry.seconds)) return;
    apps.push({ name: entry.name, seconds: entry.seconds });
  }
  return { month: row.month, metrics: metrics as Wrapped['metrics'], apps, take: row.take, busiest_seconds: row.busiest_seconds,
    busiest_day: typeof row.busiest_day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(row.busiest_day) ? row.busiest_day : null,
    favourite_app: label(row.favourite_app) ? row.favourite_app : null, favourite_song: label(row.favourite_song) ? row.favourite_song : null };
}

export function wrappedCard(request: (action: string, value?: string) => Promise<Record<string, unknown>>, close: () => void) {
  const root = el('section', 'friday-wrapped'); root.setAttribute('aria-label', 'Monthly Wrapped');
  const heading = el('div', 'wrapped-heading');
  const content = el('div', 'wrapped-content');
  const status = el('p', 'muted'); status.setAttribute('role', 'status');
  const controls = el('div', 'friday-controls');
  const month = el('input'); month.type = 'month'; month.setAttribute('aria-label', 'Report month');
  const button = (text: string) => { const node = el('button', 'text-button', text); node.type = 'button'; return node; };
  const closeButton = button('Close'); closeButton.onclick = close;
  const exportButton = button('Export Markdown');
  const toggle = button('Resume milestones');
  heading.append(el('h2', '', 'Monthly Wrapped'), closeButton);
  controls.append(month, exportButton, toggle);
  root.append(heading, controls, status, content);
  let current: string | undefined;
  let enabled = false, configured = true;
  const time = (seconds: number) => `${(seconds / 3600).toFixed(1)} h`;
  const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });

  const load = async (selected = '') => {
    month.disabled = exportButton.disabled = toggle.disabled = true;
    content.replaceChildren(); status.textContent = 'Loading your recap…'; current = undefined;
    try {
      const reply = await request('milestone_wrapped', selected);
      if (!root.isConnected) return;
      if (typeof reply.enabled === 'boolean') enabled = reply.enabled;
      if (typeof reply.configured === 'boolean') configured = reply.configured;
      const report = reply.ok === true ? readWrapped(reply.report) : undefined;
      if (!report) { status.textContent = String(reply.text ?? 'Monthly Wrapped is unavailable.'); return; }
      current = month.value = report.month;
      status.textContent = '';
      const metrics = el('div', 'wrapped-metrics');
      for (const [key, name] of Object.entries(METRICS)) {
        const tile = el('div'); tile.append(el('strong', '', format.format(report.metrics[key as Metric])), el('span', 'muted', name)); metrics.append(tile);
      }
      content.append(el('p', 'wrapped-take', `FRIDAY’s take · ${report.take}`), metrics);
      if (report.busiest_day) content.append(el('p', '', `Busiest day · ${report.busiest_day} · ${time(report.busiest_seconds)}`));
      if (report.favourite_song) content.append(el('p', '', `Favourite song · ${report.favourite_song}`));
      if (report.apps.length) {
        const list = el('ul', 'wrapped-apps');
        for (const app of report.apps) {
          const name = app.name === report.favourite_app ? `${app.name} · Favourite` : app.name;
          const row = el('li'); row.append(el('span', '', name), el('span', 'muted', time(app.seconds))); list.append(row);
        }
        content.append(el('h3', '', 'Top apps'), list);
      } else content.append(el('p', 'muted', 'No foreground app time in the timeline for this month.'));
    } catch (error) { status.textContent = String(error); }
    finally {
      month.disabled = false;
      toggle.disabled = !configured;
      exportButton.disabled = !current;
      toggle.textContent = enabled ? 'Pause milestones' : 'Resume milestones';
    }
  };
  month.onchange = () => { if (!month.value || MONTH.test(month.value)) void load(month.value); };
  exportButton.onclick = async () => {
    if (!current) return;
    exportButton.disabled = true;
    try { const reply = await request('milestone_export', current); status.textContent = String(reply.text ?? 'Export unavailable.'); }
    catch (error) { status.textContent = String(error); }
    finally { exportButton.disabled = !current; }
  };
  toggle.onclick = async () => {
    toggle.disabled = true;
    try {
      const reply = await request('milestone_switch', enabled ? 'off' : 'on');
      if (reply.ok !== true) { status.textContent = String(reply.text ?? 'Unable to change milestone settings.'); return; }
      await load(month.value);
    } catch (error) { status.textContent = String(error); }
    finally { toggle.disabled = !configured; }
  };
  queueMicrotask(() => { if (root.isConnected) void load(); });
  return root;
}
