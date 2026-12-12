import { Conversation, readComputation } from './conversation';
import { calculationBody } from './computation-card';
import { element as el } from './state';
import type { Connection } from './connection';
import type { ActivityTimeline, CommandResult, FridayState, OddsCard } from './types';
import { activityTimelineView } from './timeline-card';
import { call } from './native';
import { searchCardBody } from './search-card';
import { DesktopTools } from './desktop-tools';
import { pluginCard } from './plugin-card';
import { wrappedCard } from './wrapped-card';

function oddsView(odds: OddsCard) {
  const root = el('div', 'odds-summary');
  const parts = [['On time', odds.probability], ['After deadline', odds.after],
    ['Beyond window', odds.beyond]] as const;
  const pct = (value: number) => `${Math.round(value * 100)}%`;
  const bar = el('div', 'odds-bar');
  bar.setAttribute('role', 'img');
  bar.setAttribute('aria-label', parts.map(([name, value]) => `${name} ${pct(value)}`).join(', '));
  const legend = el('div', 'odds-grid');
  for (const [name, value] of parts) {
    const segment = el('span');
    segment.style.flexGrow = String(value);
    bar.append(segment);
    legend.append(el('span', '', `${name} ${pct(value)}`));
  }
  legend.setAttribute('aria-hidden', 'true');
  root.append(bar, legend);
  const quantiles = el('div', 'odds-grid');
  for (const [name, at] of [['P10', odds.p10], ['P50', odds.p50], ['P90', odds.p90]]) {
    const item = el('span'); item.append(el('strong', '', name ?? ''), el('span', '', at ?? 'Beyond window'));
    quantiles.append(item);
  }
  root.append(quantiles, el('p', 'muted', odds.expected
    ? `Mean finish ${odds.expected}. ${odds.basis}`
    : `Window ends ${odds.horizon}. ${odds.basis}`));
  for (const scenario of odds.scenarios) {
    const points = Math.round(scenario.delta * 100);
    root.append(el('p', '', `${scenario.label} · ${pct(scenario.probability)} (${points > 0 ? '+' : ''}${points} pp)`));
  }
  return root;
}

export class FridayPanel {
  readonly conversation = new Conversation();
  state?: FridayState;
  private root = el('section', 'friday-panel');
  private status = el('p', 'friday-status', 'Connecting to FRIDAY…');
  private detail = el('p', 'muted');
  private timelineHost = el('div');
  private wrappedHost = el('div', 'wrapped-host');
  private wagerHost = el('section', 'friday-notice');
  private wagerSignature = '';
  private visibleTimeline?: ActivityTimeline;
  private log = el('div', 'friday-transcript');
  private notices = el('div', 'friday-notices');
  private automation = el('div', 'friday-automation');
  private controls = new Map<string, HTMLButtonElement>();
  private provider = el('select');
  private epoch = '';
  private cursor = 0;
  private displayed = new Set<string>();
  private online = false;
  private historyLoaded = false;
  private painted = '';
  private automationSignature?: string;
  private tools: DesktopTools;
  private toolsOpen = false;
  private computerApproval = false;

  constructor(private connection: () => Connection, private submit: (text: string) => Promise<void>,
              private message: (text: string, bad?: boolean) => void,
              private reveal: (event: FridayState['events'][number]) => void, private prepare: () => Promise<void>,
              private showMoment: (event: unknown) => void) {
    this.tools = new DesktopTools(connection, submit, message);
    this.log.setAttribute('role', 'log'); this.log.setAttribute('aria-label', 'FRIDAY conversation');
    this.log.setAttribute('aria-live', 'polite');
    this.timelineHost.hidden = true;
    this.wagerHost.hidden = true;
    this.wagerHost.setAttribute('aria-label', 'Wagers');
    this.root.append(this.status, this.detail, this.timelineHost, this.wrappedHost, this.wagerHost);
    const controls = el('div', 'friday-controls');
    for (const [action, label] of [['listen', 'Listen'], ['voice_stop', 'Stop listening'], ['speech_stop', 'Stop speaking'], ['automation_stop', 'Stop tasks'],
      ['wake', 'Hey Friday'], ['conversation', 'Conversation'], ['speech', 'Spoken replies'], ['speak_typed', 'Speak typed replies'],
      ['talk', 'Talk on her own'], ['microphone_stop', 'Stop microphone'], ['remote_off', 'Remote off']] as const) {
      const button = this.button(label, () => this.action(action)); controls.append(button); this.controls.set(action, button);
    }
    this.provider.setAttribute('aria-label', 'FRIDAY provider');
    for (const name of ['', 'ollama', 'openrouter', 'anthropic', 'openai']) {
      const option = el('option', '', name || 'Default provider'); option.value = name; this.provider.append(option);
    }
    this.provider.onchange = () => void this.action('provider', this.provider.value);
    controls.append(this.provider); this.root.append(controls, this.log, this.automation, this.notices);
    const features = el('div', 'friday-features');
    for (const [action, label] of [['college', 'College schedules'], ['productivity', 'Habits & To-do'],
      ['customization', 'Customize FRIDAY'], ['control_center', 'Control Center & Guide']] as const)
      features.append(this.button(label, () => this.action(action)));
    for (const [text, label] of [['read my notes', 'Notes'], ['list reminders', 'Reminders'], ['show deadlines', 'Deadlines'],
      ['screen awareness status', 'Screen awareness'], ['browser status', 'Browser & research'], ['phone status', 'Phone'],
      ['brain status', 'Memory & brain'], ['what mode am I in', 'Current mode'], ['reconstruct today', 'Activity timeline'],
      ['resume screen awareness', 'Resume screen awareness'], ['pause screen awareness', 'Pause screen awareness'],
      ['stop screen awareness', 'Stop screen awareness'], ['screen memory', 'Screen memory'],
      ['forget screen memory', 'Forget screen memory'], ['read my clipboard', 'Read clipboard'],
      ["what's on my screen?", 'Ask about my screen'],
      ['take a screenshot', 'Screenshot'], ['turn the volume up', 'Volume up'], ['turn the volume down', 'Volume down'],
      ['mute', 'Mute'], ['unmute', 'Unmute'], ["what's playing", 'Spotify status'], ['connect spotify', 'Connect Spotify'],
      ['disconnect spotify', 'Disconnect Spotify'], ['\\c status', 'Review computer task']] as const)
      features.append(this.button(label, () => this.submit(text)));
    features.append(this.button('Monthly Wrapped', async () => {
      const card = wrappedCard((action, value = '') => this.connection().request('runtime_action', { action, value }, 10000),
        () => this.wrappedHost.replaceChildren());
      this.wrappedHost.replaceChildren(card);
      card.scrollIntoView({ block: 'nearest' });
    }));
    features.append(this.button('Clear display', async () => { this.conversation.clear(); this.paintConversation(); }));
    features.append(this.button('Desktop tools', async () => { this.toolsOpen = !this.toolsOpen; if (this.toolsOpen) this.tools.mount(this.root); else this.tools.close(); }));
    features.append(this.button('Clear saved chat memory', async () => {
      if (window.confirm('Permanently delete conversation history? Reminders and saved facts are kept.')) {
        await this.action('history_clear'); this.conversation.clear(); this.paintConversation();
      }
    }));
    this.root.append(features);
    const lifecycle = el('div', 'friday-controls');
    const start = el('button', 'text-button', 'Start FRIDAY');
    start.onclick = () => void call('start_friday').then(() => this.message('Starting FRIDAY…')).catch(error => this.message(String(error), true));
    lifecycle.append(start);
    for (const [action, label] of [['restart', 'Restart FRIDAY'], ['stop', 'Stop FRIDAY'], ['quit', 'Quit FRIDAY']] as const)
      lifecycle.append(this.button(label, async () => {
        if (window.confirm(`${label}?`)) {
          if (action === 'quit') await call('quit');
          else if (!this.online && action === 'restart') await call('start_friday');
          else await this.action(action);
        }
      }));
    this.root.append(lifecycle);
  }
  private button(label: string, run: () => Promise<unknown>) {
    const button = el('button', 'text-button', label); button.type = 'button';
    button.onclick = () => { button.disabled = true; void run().catch(error => this.message(String(error), true)).finally(() => { button.disabled = false; this.paintState(); }); };
    return button;
  }
  mount(host: HTMLElement) { host.append(this.root); this.paintConversation(); this.paintState(); }
  close() { this.wrappedHost.replaceChildren(); this.computerApproval = false; this.conversation.close(); this.paintConversation(); if (this.toolsOpen) { this.tools.close(); this.toolsOpen = false; } }
  connected(online: boolean) {
    this.online = online;
    if (!online) { this.state = undefined; this.automationSignature = undefined; this.conversation.awaiting = false; this.close(); }
    this.paintState();
  }
  receive(frame: Record<string, unknown>): boolean {
    if (frame.type !== 'runtime_state' || frame.backend !== true || typeof frame.epoch !== 'string'
      || !frame.body || !frame.desktop || !frame.system || !Array.isArray(frame.events)) return false;
    const state = frame as unknown as FridayState;
    if (this.epoch !== state.epoch) { this.cursor = 0; this.displayed.clear(); this.historyLoaded = false; this.automationSignature = undefined; this.epoch = state.epoch; }
    this.state = state;
    for (const event of state.events) {
      if (typeof event.id !== 'number' || typeof event.text !== 'string' || event.id <= this.cursor) continue;
      this.cursor = event.id;
      const key = `${state.epoch}:${event.id}`;
      if (this.displayed.has(key)) continue;
      this.displayed.add(key);
      if (this.displayed.size > 160) this.displayed.delete(this.displayed.values().next().value!);
      if (event.kind === 'moment') { this.showMoment(event); continue; }
      if (event.kind === 'reply_state') {
        this.conversation.awaiting = event.awaiting_reply === true;
        this.reveal(event);
        continue;
      }
      if (!event.transient && event.kind !== 'notification') {
        if (this.conversation.turns.at(-1)?.content !== event.text)
          this.conversation.event(event.text, event.kind === 'question', readComputation(event.computation));
        else if (event.kind === 'question') this.conversation.awaiting = true;
      }
      if (event.kind === 'notification') this.notice(event);
      this.reveal(event);
    }
    const task = state.automation;
    const signature = JSON.stringify([task.job_id, task.active, task.state, task.response, task.awaiting_reply]);
    if (this.automationSignature !== undefined && signature !== this.automationSignature && task.response
        && task.state !== 'idle' && (!task.active || task.awaiting_reply))
      this.reveal({ id: 0, kind: 'work', text: task.response, title: 'Browser / research', at: Date.now() / 1000,
        buttons: [], awaiting_reply: task.awaiting_reply });
    this.automationSignature = signature;
    this.cursor = Math.max(this.cursor, state.last);
    if (!this.historyLoaded && !this.conversation.turns.length) {
      this.historyLoaded = true;
      void this.connection().request('history', {}, 5000).then(frame => {
        if (!this.conversation.turns.length) this.conversation.history(frame.items);
        this.paintConversation();
      }).catch(() => {});
    }
    this.paintState(); this.paintConversation(); return true;
  }
  accept(prompt: string, reply: CommandResult) {
    this.computerApproval = reply.model === 'computer_agent' && reply.private === true && reply.awaiting_reply === true;
    const shown = reply.model === 'briefings' && Array.from(this.notices.querySelectorAll('[data-plugin="briefings"] p'))
      .some(body => body.textContent === reply.text);
    if (shown) this.conversation.close(); else this.conversation.accept(prompt, reply);
    this.paintConversation();
  }
  pluginEvent(event: Record<string, unknown>) {
    const payload = event.payload;
    if (event.topic === 'activity.timeline_updated' && event.plugin_id === 'activity' && payload && typeof payload === 'object') {
      const { reason, start, end } = payload as Record<string, unknown>;
      if (reason === 'history cleared') this.conversation.invalidateTimeline();
      else if (reason === 'range wiped' && typeof start === 'number' && typeof end === 'number' && start < end)
        this.conversation.invalidateTimeline([start, end]);
      else return;
      this.paintConversation();
      return;
    }
    if (event.topic === 'briefing.dismissed' && event.plugin_id === 'briefings' && payload && typeof payload === 'object') {
      const id = (payload as Record<string, unknown>).card_id;
      for (const card of this.notices.querySelectorAll<HTMLElement>('[data-plugin="briefings"]')) {
        if (typeof id === 'string' && card.dataset.cardId === id) card.remove();
      }
      return;
    }
    if (event.topic !== 'ui.card' || typeof event.plugin_id !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(event.plugin_id)
      || !payload || typeof payload !== 'object' || Array.isArray(payload)) return;
    const value = payload as Record<string, unknown>;
    if (typeof value.title !== 'string' || value.title.length > 120 || typeof value.body !== 'string' || value.body.length > 4000) return;
    const owner = event.plugin_id;
    if (owner === 'briefings' && this.conversation.privateReply === value.body) {
      this.conversation.close(); this.paintConversation();
    }
    const card = el('div', 'friday-notice'); card.setAttribute('role', 'status');
    const replaceable = ['smart_clipboard', 'scenes', 'briefings', 'study'].includes(owner);
    if (replaceable) for (const previous of this.notices.querySelectorAll(`[data-plugin="${owner}"]`)) previous.remove();
    card.dataset.plugin = owner;
    if (owner === 'briefings' && typeof value.card_id === 'string') card.dataset.cardId = value.card_id;
    const body = el('p', '', value.body);
    card.append(el('strong', '', value.title));
    const computation = pluginCard(event)?.computation;
    if (computation) {
      const calculation = el('div', 'computation-card');
      calculationBody(calculation, computation); card.append(calculation);
    }
    card.append(body);
    void searchCardBody(owner, value, path => this.connection().pluginRequest(path)).then(text => {
      if (text !== undefined && card.isConnected) body.textContent = text;
    }).catch(() => { /* The safe filename card remains usable if the plugin was reloaded. */ });
    const color = owner === 'smart_clipboard' && value.title === 'Clipboard · Color'
      ? value.body.match(/^#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?(?=\s|$)/)?.[0] : undefined;
    if (color) {
      const swatch = el('span', 'clipboard-swatch'); swatch.style.backgroundColor = color;
      swatch.setAttribute('role', 'img'); swatch.setAttribute('aria-label', `Color ${color}`); card.append(swatch);
    }
    for (const action of (Array.isArray(value.actions) ? value.actions : []).slice(0, 6)) {
      if (!action || typeof action !== 'object' || typeof action.id !== 'string' || !/^[a-zA-Z0-9_-]{1,64}$/.test(action.id)
          || typeof action.label !== 'string' || action.label.length > 40) continue;
      card.append(this.button(action.label, async () => {
        const result = await this.connection().pluginRequest(`${owner}/actions/${action.id}`, 'POST', action.payload ?? {});
        this.message(String(result.text ?? 'Done'), result.ok === false);
        if (result.ok === true) card.remove();
      }));
    }
    card.append(this.button('Dismiss', async () => card.remove())); this.notices.prepend(card);
    while (this.notices.childElementCount > 3) this.notices.lastElementChild?.remove();
    const ttl = typeof value.ttl_s === 'number' && Number.isFinite(value.ttl_s) ? Math.max(1, Math.min(3600, value.ttl_s)) : 30;
    setTimeout(() => card.remove(), ttl * 1000);
    if (!replaceable) this.reveal({ id: Number(event.id) || 0, kind: 'notification', text: value.body, title: value.title,
      at: Number(event.at) || Date.now() / 1000, buttons: [] });
  }
  private paintConversation() {
    const odds = this.conversation.privateOdds;
    const timeline = this.conversation.privateTimeline;
    if (this.visibleTimeline !== timeline) {
      this.visibleTimeline = timeline;
      this.timelineHost.hidden = !timeline;
      this.timelineHost.replaceChildren();
      if (timeline) this.timelineHost.append(activityTimelineView(timeline, async enabled => {
        const reply = await this.connection().command(enabled ? 'activity logging on' : 'activity logging off');
        if (!reply.ok || reply.kind !== 'activity_logging' || reply.logging_enabled === undefined)
          throw Error(reply.text || 'Unable to change activity logging.');
        return reply.logging_enabled;
      }));
    }
    const signature = JSON.stringify([this.conversation.turns, this.conversation.privateReply, odds, !!timeline, this.conversation.awaiting, this.computerApproval]);
    if (this.painted === signature) return;
    this.painted = signature;
    this.log.replaceChildren();
    for (const turn of this.conversation.turns) {
      const row = el('div', `friday-turn ${turn.role}`);
      row.append(el('strong', '', turn.role === 'user' ? 'You' : 'FRIDAY'));
      if (turn.computation) {
        const calculation = el('div', 'computation-card');
        calculationBody(calculation, turn.computation); row.append(calculation);
      }
      row.append(el('p', '', turn.content)); this.log.append(row);
    }
    if (this.conversation.privateReply && !timeline) {
      const row = el('div', 'friday-turn private');
      row.append(el('strong', '', 'Private · clears when closed'),
        el('p', '', odds ? this.conversation.privateReply.split('\n', 1)[0] : this.conversation.privateReply));
      if (odds) row.append(oddsView(odds));
      this.log.append(row);
      if (this.computerApproval) row.append(this.button('Approve this step', () => this.submit('\\c yes')),
        this.button('Cancel computer task', () => this.submit('\\c no')));
    }
    if (this.conversation.awaiting) this.log.append(el('p', 'friday-pending', 'FRIDAY is waiting for your reply. Type or speak your answer.'));
    if (!this.log.childElementCount && !timeline) this.log.append(el('p', 'muted', 'Ask FRIDAY or run any of your usual commands.'));
    this.log.hidden = !!timeline && !this.log.childElementCount;
    this.log.scrollTop = this.log.scrollHeight;
  }
  private paintState() {
    const state = this.state;
    this.paintWagers(state?.wagers);
    this.status.textContent = !this.online ? 'FRIDAY disconnected' : !state ? 'Bridge connected · checking FRIDAY…'
      : state.body.listening ? 'Listening' : state.body.speaking ? 'Speaking' : state.body.thinking ? 'Thinking' : 'FRIDAY ready';
    this.detail.textContent = state ? `${state.system.mode.name ?? 'Mode unavailable'} · ${state.desktop.provider || state.provider} · Screen: ${state.system.screen_watch.state ?? 'off'}${state.desktop.connected ? '' : ' · Desktop controls unavailable'}` : '';
    for (const [action, button] of this.controls) {
      const active = action === 'listen' ? state?.body.listening : action === 'wake' ? state?.desktop.wake
        : action === 'conversation' ? state?.desktop.conversation : action === 'speech' ? state?.desktop.speak
        : action === 'speak_typed' ? state?.desktop.speak_typed : action === 'talk' ? state?.desktop.talk : false;
      button.setAttribute('aria-pressed', String(!!active));
      button.disabled = !this.online || (!action.endsWith('_stop') && !state?.desktop.connected);
    }
    if (document.activeElement !== this.provider) this.provider.value = state?.desktop.provider ?? '';
    this.provider.disabled = !state?.desktop.connected;
    const progress = state?.automation;
    const browser = progress?.state && progress.state !== 'idle' ? progress.response ?? progress.state : '';
    const computer = state?.computer;
    if (this.computerApproval && computer && !computer.awaiting) { this.computerApproval = false; this.paintConversation(); }
    const text = [browser && `Browser / research\n${browser}`, computer?.active ? `Supervised desktop task · ${computer.steps} completed steps · ${computer.planning ? 'Planning' : computer.awaiting ? 'Waiting for approval' : 'Step expired; review the task'}` : ''].filter(Boolean).join('\n\n');
    if (this.automation.dataset.text !== text) {
      this.automation.dataset.text = text; this.automation.replaceChildren();
      if (text) {
        this.automation.append(el('strong', '', 'Task progress'), el('p', '', text));
      }
    }
  }
  private paintWagers(value: unknown) {
    const wager = value && typeof value === 'object' ? value as Record<string, unknown> : undefined;
    const score = (item: unknown): item is number => typeof item === 'number' && Number.isSafeInteger(item) && item >= 0;
    this.wagerHost.hidden = !wager || !score(wager.me) || !score(wager.friday);
    const signature = this.wagerHost.hidden ? '' : JSON.stringify(wager);
    if (signature === this.wagerSignature) return;
    this.wagerSignature = signature;
    this.wagerHost.replaceChildren();
    if (!signature || !wager) return;
    this.wagerHost.append(el('strong', '', 'Wagers'), el('p', '', `You ${wager.me} · FRIDAY ${wager.friday}`));
    const streak = wager.streak as Record<string, unknown> | null;
    if (streak && score(streak.length) && streak.length > 1 && (streak.side === 'me' || streak.side === 'friday'))
      this.wagerHost.append(el('p', 'muted', `${streak.side === 'me' ? 'Your' : 'FRIDAY’s'} win streak · ${streak.length}`));
    const open = wager.open as Record<string, unknown> | null;
    if (open && score(open.id) && open.id > 0 && (open.state === 'offered' || open.state === 'active')
        && typeof open.terms === 'string' && open.terms.length <= 300 && typeof open.forfeit === 'string' && open.forfeit.length <= 140) {
      this.wagerHost.append(el('p', '', open.terms));
      const chance = typeof open.probability === 'number' && open.probability >= 0 && open.probability <= 1
        ? ` · Estimated chance ${Math.round(open.probability * 100)}%` : '';
      this.wagerHost.append(el('p', 'muted', `Optional forfeit · ${open.forfeit}${chance}`));
      if (open.state === 'offered') {
        const id = String(open.id);
        this.wagerHost.append(this.button('Bet', () => this.action('wager_accept', id)),
          this.button('Decline', () => this.action('wager_decline', id)));
      }
    }
    const last = wager.last as Record<string, unknown> | null;
    if (last && typeof last.reason === 'string' && last.reason.length <= 120) {
      const result = last.winner === 'me' ? 'You won' : last.winner === 'friday' ? 'FRIDAY won' : last.winner === 'void' ? 'Wager void' : '';
      if (result) this.wagerHost.append(el('p', 'muted', `${result} · ${last.reason}`));
    }
    if (score(wager.collect) && wager.collect > 0) {
      const id = String(wager.collect);
      this.wagerHost.append(this.button('Collect forfeit', () => this.action('wager_collect', id)));
    }
  }
  private async action(action: string, value = '') {
    if (['listen', 'wake', 'conversation'].includes(action)) await this.prepare();
    const result = await this.connection().request('runtime_action', { action, value }, 10000);
    if (result.ok === false) throw Error(String(result.text));
    if (action === 'automation_stop') { this.conversation.awaiting = false; this.paintConversation(); }
    this.message(String(result.text ?? 'Requested'));
  }
  private notice(event: FridayState['events'][number]) {
    if ([...this.notices.children].some(card => (card as HTMLElement).dataset.text === event.text
        && Math.abs(Number((card as HTMLElement).dataset.at) - event.at) < 3)) return;
    const card = el('div', 'friday-notice'); card.append(el('strong', '', event.title || 'FRIDAY'), el('p', '', event.text));
    card.dataset.text = event.text; card.dataset.at = String(event.at);
    for (const pair of Array.isArray(event.buttons) ? event.buttons : []) {
      if (!Array.isArray(pair) || typeof pair[0] !== 'string' || typeof pair[1] !== 'string' || !pair[1].startsWith('friday://')) continue;
      const action = this.button(pair[0], async () => { await this.action('notification', pair[1]); card.remove(); }); card.append(action);
    }
    card.append(this.button('Dismiss', async () => card.remove())); this.notices.prepend(card);
    while (this.notices.childElementCount > 3) this.notices.lastElementChild?.remove();
  }
}
