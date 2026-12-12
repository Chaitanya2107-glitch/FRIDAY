import './timeline.css';
import { element as el } from './state';
import type { ActivitySegment, ActivityTimeline } from './types';

const categories = {
  coding: { name: 'Coding', color: '#ffb347' },
  writing: { name: 'Writing', color: '#b9a7e8' },
  browsing: { name: 'Browsing', color: '#79cdbb' },
  game: { name: 'Game', color: '#e58d7e' },
  media: { name: 'Media', color: '#8ebaf0' },
  chat: { name: 'Chat', color: '#e69fc4' },
  idle: { name: 'Idle', color: '#555863' },
  other: { name: 'Other', color: '#9599a4' },
};

function category(segment: ActivitySegment): keyof typeof categories {
  if (segment.idle) return 'idle';
  return Object.hasOwn(categories, segment.category) ? segment.category as keyof typeof categories : 'other';
}

function duration(seconds: number) {
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total % 3600 / 60);
  if (hours) return minutes ? `${hours}h ${minutes}m` : `${hours}h`;
  const remainder = total % 60;
  return minutes ? `${minutes}m${remainder ? ` ${remainder}s` : ''}` : total ? `${total}s` : '<1s';
}

export function activityTimelineView(timeline: ActivityTimeline, setLogging: (enabled: boolean) => Promise<boolean>) {
  const { start, end, segments, summary } = timeline;
  const span = end - start;
  const root = el('section', 'activity-timeline');
  root.setAttribute('aria-label', 'Activity timeline');
  const header = el('div', 'timeline-header');
  const toggle = el('button', 'text-button timeline-toggle');
  toggle.type = 'button';
  toggle.title = 'Keep a timeline of foreground activity on this device';
  let enabled = timeline.logging_enabled;
  const labelToggle = () => { toggle.textContent = enabled ? 'Pause logging' : 'Enable logging'; };
  const status = el('p', 'timeline-status muted');
  status.setAttribute('role', 'status');
  status.hidden = true;
  labelToggle();
  toggle.onclick = async () => {
    toggle.disabled = true;
    status.hidden = true;
    try {
      enabled = await setLogging(!enabled);
      labelToggle();
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : 'Unable to change activity logging.';
      status.hidden = false;
    } finally {
      toggle.disabled = false;
    }
  };
  header.append(el('strong', '', 'Activity timeline'), toggle);
  root.append(header, status);

  const formatter = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  const format = (seconds: number) => formatter.format(seconds * 1000);
  const bounds = el('div', 'timeline-bounds muted');
  bounds.append(el('span', '', format(start)), el('span', '', format(end)));
  if (!segments.length) {
    root.append(bounds, el('p', 'muted', 'No activity was recorded in this window.'));
    return root;
  }

  const track = el('div', 'timeline-track');
  const rail = el('div', 'timeline-rail');
  rail.setAttribute('aria-hidden', 'true');
  const chart = el('canvas', 'timeline-chart');
  chart.width = Math.max(1, Math.ceil(window.innerWidth * window.devicePixelRatio));
  chart.height = 1;
  const context = chart.getContext('2d');
  if (context) {
    const scale = chart.width / span;
    for (const segment of segments) {
      context.fillStyle = categories[category(segment)].color;
      context.fillRect((segment.start - start) * scale, 0, Math.max(1, (segment.end - segment.start) * scale), 1);
    }
  }
  rail.append(chart);
  const scrubber = el('input', 'timeline-scrubber');
  scrubber.type = 'range';
  scrubber.min = '0';
  scrubber.max = String(span);
  scrubber.step = 'any';
  scrubber.setAttribute('aria-label', 'Scrub activity timeline');
  track.append(rail, scrubber);
  root.append(track, bounds);

  const details = el('div', 'timeline-details');
  const cursor = el('p', 'timeline-cursor muted');
  const title = el('strong', 'timeline-title');
  const metadata = el('p', 'timeline-metadata muted');
  const file = el('p', 'timeline-file');
  const media = el('p', 'timeline-media');
  details.append(cursor, title, metadata, file, media);
  root.append(details);

  const after = (at: number, inclusive = false) => {
    let low = 0, high = segments.length;
    while (low < high) {
      const middle = Math.floor((low + high) / 2);
      const from = segments[middle].start;
      if (from > at || (inclusive && from === at)) high = middle; else low = middle + 1;
    }
    return low;
  };
  const show = (at: number, committed = false) => {
    const index = after(at) - 1;
    const segment = segments[index]?.end > at ? segments[index] : undefined;
    cursor.textContent = format(at);
    const idleLabel = segment?.screen === 'locked' ? 'Screen locked' : segment?.screen === 'off' ? 'Screen off' : 'Idle';
    title.textContent = segment
      ? segment.title || (segment.idle ? idleLabel : segment.app || categories[category(segment)].name)
      : 'No recorded activity';
    metadata.textContent = segment
      ? [categories[category(segment)].name, segment.app, duration(segment.end - segment.start),
          segment.focus ? 'Focus block' : ''].filter(Boolean).join(' · ')
      : '';
    file.textContent = segment?.file ?? '';
    file.hidden = !file.textContent;
    media.textContent = [segment?.media_title, segment?.media_artist].filter(Boolean).join(' · ');
    media.hidden = !media.textContent;
    if (committed) scrubber.setAttribute('aria-valuetext', [cursor.textContent, title.textContent, metadata.textContent, file.textContent, media.textContent].filter(Boolean).join(', '));
  };
  const current = () => start + scrubber.valueAsNumber;
  const jump = (at: number) => { scrubber.value = String(at - start); show(at, true); };
  scrubber.oninput = () => show(current(), true);
  scrubber.onpointermove = event => {
    if (event.pointerType !== 'mouse' || event.buttons) return;
    const box = rail.getBoundingClientRect();
    if (box.width) show(start + Math.max(0, Math.min(1, (event.clientX - box.left) / box.width)) * span);
  };
  scrubber.onpointerleave = () => show(current(), true);
  scrubber.onkeydown = event => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    const at = current();
    const next = segments[event.key === 'ArrowRight' ? after(at) : after(at, true) - 1];
    if (next) { event.preventDefault(); jump(next.start); }
  };
  jump(summary.first_activity ?? segments[0].start);

  const focus = summary.longest_focus_seconds ? `Longest focus ${duration(summary.longest_focus_seconds)}` : 'No focus block';
  const switches = `${summary.switches} ${summary.switches === 1 ? 'app switch' : 'app switches'}`;
  const moments = summary.first_activity === null || summary.last_activity === null ? []
    : [`First ${format(summary.first_activity)}`, `Last ${format(summary.last_activity)}`];
  root.append(el('p', 'timeline-summary muted', [focus, switches, ...moments].join(' · ')));
  return root;
}
