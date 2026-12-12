import type { ActivitySegment, ActivityTimeline, CommandResult, ComputationCard, OddsCard } from './types.ts';

export interface Turn { role: string; content: string; computation?: ComputationCard }
export const MAX_ACTIVITY_SEGMENTS = 24000;
export function readComputation(value: unknown): ComputationCard | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const { verification, latex, clarification } = value as Record<string, unknown>;
  if (!verification || typeof verification !== 'object' || Array.isArray(verification)
    || typeof latex !== 'string' || latex.length > 8000) return;
  const { status, reason } = verification as Record<string, unknown>;
  if (status !== 'verified' && status !== 'unverified' && status !== 'failed') return;
  if (typeof reason !== 'string' || !reason.trim() || reason.length > 700) return;
  return { verification: { status, reason }, latex, clarification: clarification === true };
}

const numberIn = (value: unknown, low: number, high: number): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= low && value <= high;
const label = (value: unknown): value is string =>
  typeof value === 'string' && value.trim().length > 0 && value.length <= 240;
const time = (value: unknown): value is string | null => value === null || label(value);

function readOdds(value: unknown): OddsCard | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const { probability, after, beyond, p10, p50, p90, expected, horizon, basis, samples, scenarios } =
    value as Record<string, unknown>;
  if (!numberIn(probability, 0, 1) || !numberIn(after, 0, 1) || !numberIn(beyond, 0, 1)
    || Math.abs(probability + after + beyond - 1) > 0.000001
    || !time(p10) || !time(p50) || !time(p90) || !time(expected) || !label(horizon) || !label(basis)
    || !numberIn(samples, 100, 100000) || !Number.isInteger(samples)
    || !Array.isArray(scenarios) || scenarios.length > 3) return;
  const comparisons = [];
  for (const entry of scenarios) {
    if (!entry || !label(entry.label) || !numberIn(entry.probability, 0, 1) || !numberIn(entry.delta, -1, 1)
      || Math.abs(entry.probability - probability - entry.delta) > 0.000001) return;
    comparisons.push({ label: entry.label, probability: entry.probability, delta: entry.delta });
  }
  return { probability, after, beyond, p10, p50, p90, expected, horizon, basis, samples, scenarios: comparisons };
}

function readActivityTimeline(value: unknown): ActivityTimeline | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return;
  const { start, end, logging_enabled, segments, summary } = value as Record<string, unknown>;
  const dateLimit = 8.64e12; // JavaScript Date bounds in seconds.
  if (!numberIn(start, -dateLimit, dateLimit) || !numberIn(end, start, dateLimit) || end === start
    || typeof logging_enabled !== 'boolean' || !Array.isArray(segments) || segments.length > MAX_ACTIVITY_SEGMENTS
    || !summary || typeof summary !== 'object' || Array.isArray(summary)) return;
  const { longest_focus_seconds, switches, first_activity, last_activity } = summary as Record<string, unknown>;
  if (!numberIn(longest_focus_seconds, 0, end - start) || !numberIn(switches, 0, Number.MAX_SAFE_INTEGER)
    || !Number.isInteger(switches) || (first_activity !== null && !numberIn(first_activity, start, end))
    || (last_activity !== null && !numberIn(last_activity, start, end))) return;

  const rows: ActivitySegment[] = [];
  let previousEnd = start;
  for (const row of segments) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return;
    const { start: from, end: to, app, title, file, media_title, media_artist, idle, screen, category, focus } =
      row as Record<string, unknown>;
    if (!numberIn(from, previousEnd, end) || !numberIn(to, from, end) || from === to || typeof app !== 'string'
      || typeof title !== 'string' || typeof file !== 'string' || typeof media_title !== 'string'
      || typeof media_artist !== 'string' || typeof idle !== 'boolean' || typeof screen !== 'string'
      || typeof category !== 'string' || [app, title, file, media_title, media_artist, screen, category].some(text => text.length > 2048)) return;
    rows.push({ start: from, end: to, app, title, file, media_title, media_artist, idle, screen, category,
      ...(focus === true ? { focus: true } : {}) });
    previousEnd = to;
  }
  return { start, end, logging_enabled, segments: rows,
    summary: { longest_focus_seconds, switches, first_activity, last_activity } };
}

export function readReply(frame: Record<string, unknown>): CommandResult {
  if (typeof frame.text !== 'string' || frame.text.length > 32000 || typeof frame.ok !== 'boolean')
    throw Error('Invalid FRIDAY reply. Check its state before repeating an action.');
  const result: CommandResult = { text: frame.text, ok: frame.ok };
  for (const key of ['private', 'awaiting_reply'] as const) if (typeof frame[key] === 'boolean') result[key] = frame[key];
  for (const key of ['provider', 'model', 'keyboard_token', 'automation_job'] as const)
    if (typeof frame[key] === 'string' && (frame[key] as string).length <= 128) result[key] = frame[key] as string;
  if (typeof frame.action_success === 'boolean' || frame.action_success === null) result.action_success = frame.action_success;
  if (frame.model === 'computation_engine' || frame.model === 'study') {
    const computation = readComputation(frame.computation);
    if (computation) result.computation = computation;
  }
  if (frame.model === 'odds' && result.private) {
    const odds = readOdds(frame.odds);
    if (odds) result.odds = odds;
  }
  if (result.private && (frame.kind === 'activity_timeline' || frame.kind === 'activity_logging' || frame.kind === 'activity_wiped' || frame.kind === 'activity_command')) {
    result.kind = frame.kind;
    if (frame.kind === 'activity_timeline') {
      result.activity_timeline = readActivityTimeline(frame.activity_timeline);
      if (result.ok && !result.activity_timeline) throw Error('Invalid activity timeline response.');
    }
    if (typeof frame.logging_enabled === 'boolean') result.logging_enabled = frame.logging_enabled;
  }
  if (frame.action && typeof frame.action === 'object') result.action = frame.action as CommandResult['action'];
  return result;
}

export class Conversation {
  turns: Turn[] = [];
  privateReply = '';
  privateOdds?: OddsCard;
  privateTimeline?: ActivityTimeline;
  timelineRevision = 0;
  awaiting = false;
  accept(prompt: string, reply: CommandResult) {
    this.close();
    if (!reply.kind) this.awaiting = reply.awaiting_reply === true;
    if (reply.private) {
      this.privateReply = reply.text;
      this.privateOdds = reply.odds;
      this.privateTimeline = reply.activity_timeline;
      return;
    }
    if (prompt) this.turns.push({ role: 'user', content: prompt });
    this.event(reply.text, false, reply.computation);
  }
  close() { this.privateReply = ''; this.privateOdds = undefined; this.privateTimeline = undefined; }
  invalidateTimeline(range?: [number, number]) {
    this.timelineRevision++;
    const timeline = this.privateTimeline;
    if (timeline && (!range || (range[0] < timeline.end && range[1] > timeline.start))) this.close();
  }
  event(text: string, question = false, computation?: ComputationCard) {
    this.turns.push({ role: 'assistant', content: text, ...(computation ? { computation } : {}) }); this.trim();
    if (question) this.awaiting = true;
  }
  clear() { this.turns = []; this.awaiting = false; this.close(); }
  history(items: unknown) {
    if (!Array.isArray(items)) return;
    this.turns = items.filter((item): item is Turn => item && ['user', 'assistant'].includes(item.role)
      && typeof item.content === 'string').slice(-6).map(item => ({ role: item.role, content: item.content.slice(0, 32000) }));
    this.trim();
  }
  private trim() {
    let replies = 0;
    for (let i = this.turns.length - 1; i >= 0; i--) {
      if (this.turns[i].role === 'assistant' && ++replies > 3) { this.turns = this.turns.slice(i + 1); break; }
    }
    this.turns = this.turns.slice(-6);
  }
}
