"""Local context projection and edge-triggered proposals from the paired handset."""
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)
CONFIG = Path(__file__).resolve().parents[2] / 'config' / 'phone_context.json'
PROXIMITY = ('wifi_proximity', 'bluetooth_proximity')
LATEST = (*PROXIMITY, 'screen', 'battery', 'motion', 'steps', 'notification_counts')
FEATURES = frozenset({'phone_distraction', 'phone_leaving', 'phone_returning', 'phone_battery'})


def settings():
    try:
        with CONFIG.open(encoding='utf-8') as source:
            rules = json.load(source)
        if not isinstance(rules, dict) or rules.get('enabled') is not True:
            return {'enabled': False}
        if not all(type(category) is int and -1 <= category <= 8 for category in rules['allowed_categories']):
            raise ValueError('Invalid phone category allowlist')
        for name, bounds in {'sample_fresh_seconds': (1, 3600), 'distraction_seconds': (1, 86400),
                             'usage_gap_seconds': (0, 300), 'low_battery_percent': (0, 100),
                             'urgency': (0, 1), 'return_urgency': (0, 1)}.items():
            if type(rules[name]) not in (int, float) or not bounds[0] <= rules[name] <= bounds[1]:
                raise ValueError(f'Invalid phone setting {name}')
        return rules
    except (OSError, KeyError, TypeError, ValueError):
        return {'enabled': False}


def sample(db, device, now, rules, task_since, enabled):
    cutoff = now - rules['sample_fresh_seconds']
    latest = {}
    for kind in LATEST:
        if enabled is not None and kind not in enabled:
            continue
        row = db.execute('SELECT timestamp,payload FROM phone_events WHERE device=? AND type=? '
                         'AND timestamp<=? ORDER BY timestamp DESC,rowid DESC LIMIT 1',
                         (device, kind, now)).fetchone()
        if row:
            latest[kind] = (row[0], json.loads(row[1]))
    nearby = [(payload['near'], payload.get('since', stamp)) for kind, (stamp, payload) in latest.items()
              if kind in PROXIMITY and stamp >= cutoff]
    arrivals = [since for near, since in nearby if near]
    proximity = 'near' if arrivals else 'away' if nearby else 'unknown'
    proximity_since = min(arrivals) if arrivals else max((since for _, since in nearby), default=now)
    screen_at, screen = latest.get('screen', (0, {}))
    attention = 0.
    intervals = db.execute("SELECT payload FROM phone_events WHERE device=? AND type='app_category' "
                           "AND timestamp<=? ORDER BY timestamp DESC,rowid DESC", (device, now))
    start = end = None
    for (encoded,) in intervals if enabled is None or 'app_category' in enabled else ():
        interval = json.loads(encoded)
        if interval['category'] not in rules['allowed_categories'] or interval['end'] > now:
            continue
        if start is None:
            if interval['end'] < cutoff or screen.get('state') == 'off' and interval['end'] <= screen_at:
                break
            start, end = interval['start'], interval['end']
        elif interval['end'] + rules['usage_gap_seconds'] < start:
            break
        else:
            start = min(start, interval['start'])
    if start is not None:
        attention = end - start
        if screen.get('state') == 'off':
            attention = min(attention, max(0., end - screen_at))
    if 'notification_counts' in latest:
        counts = latest['notification_counts'][1]['counts']
        for category in tuple(counts):
            if int(category) not in rules['allowed_categories']:
                del counts[category]
    task_overlap = min(attention, max(0., end - task_since)) if end is not None and task_since is not None else 0.
    view = dict(phone_attention=attention / 60,
                phone_distraction=task_overlap >= rules['distraction_seconds'],
                proximity=proximity, away_duration=0.,
                signals={kind: payload for kind, (_, payload) in latest.items()})
    return view, proximity_since, task_overlap


def evaluate(store, device, rules, *, task_open, plugged, update=False):
    now = store.clock()
    with store.connect() as db:
        if update:
            db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state FROM phone_context WHERE device=?', (device,)).fetchone()
        previous = json.loads(row[0]) if row else {}
        task_since = previous.get('task_since') if task_open else None
        if task_open and (task_since is None or task_since > now):
            task_since = now
        phone = db.execute('SELECT heartbeat,metadata FROM phones WHERE device=?', (device,)).fetchone()
        active = json.loads(phone[1]) if phone and phone[1] else {}
        view, proximity_since, task_overlap = sample(db, device, now, rules, task_since, active.get('signals'))
        proximity = view['proximity']
        last = previous.get('proximity')
        away_since = previous.get('away_since')
        if not phone or phone[0] is None or now - phone[0] > rules['sample_fresh_seconds']:
            active = {}
        battery = active.get('battery')
        low = bool(plugged and (not battery['charging'] and battery['level'] <= rules['low_battery_percent']
                               if battery else previous.get('low')))
        decisions = []
        if proximity == 'away' and last == 'near':
            away_since = proximity_since
            decisions.append(('leaving', None))
        elif proximity == 'near' and away_since is not None:
            decisions.append(('returning', max(0., proximity_since - away_since) / 60))
            away_since = None
        if away_since is not None and proximity == 'away':
            view['away_duration'] = max(0., now - away_since) / 60
        if view['phone_distraction'] and not previous.get('distraction'):
            decisions.append(('distraction', task_overlap / 60))
        if battery and low and not previous.get('low'):
            decisions.append(('battery', battery['level']))
        if update:
            state = dict(proximity=last if proximity == 'unknown' else proximity, away_since=away_since,
                         low=low, distraction=view['phone_distraction'], task_since=task_since)
            if state != previous:
                db.execute('INSERT OR REPLACE INTO phone_context VALUES (?,?)', (device, json.dumps(state)))
                logger.info('Phone context transition %s with attention %.2f min, task open %s, laptop plugged %s; candidates %s',
                            state, view['phone_attention'], task_open, plugged, decisions)
    return view, decisions


def local_source():
    from services.remote import current
    from services.remote.phone_handoff import selected
    from .remote import store

    rules = settings()
    if not rules.get('enabled'):
        return None
    service = current()
    if not service.enabled.is_set() or service.stopped.is_set():
        return None
    device = selected(service)
    return (store(service), device['id'], rules) if device else None


def task_open():
    from services.mind.state import focus_state
    from services.mind.workspace import workspace

    return focus_state()[2] or any(task['status'] == 'active' for task in workspace.tasks())


def snapshot():
    source = local_source()
    return evaluate(*source, task_open=task_open(), plugged=False)[0] if source else None


def tick(policy):
    from services.briefing_context import battery
    from services.mind.moments import IslandNotice, MomentCandidate

    source = local_source()
    if not source:
        return
    _, decisions = evaluate(*source, task_open=task_open(), plugged=(battery() or {}).get('plugged') is True,
                            update=True)
    candidates = []
    for kind, value in decisions:
        if kind == 'distraction':
            lines = {
                'gentle': 'Your task is still open. Ready to put the phone down and get back to it?',
                'evidence': f'You’ve been on your phone for about {round(value)} minutes with your task open.',
            }
            style, receipt = policy.push.phone_style(tuple(lines)) if policy.push else ('gentle', '')
            line, reason = lines[style], f'Continuous phone use: {value:.2f} minutes with a task open. {receipt}'
        elif kind == 'leaving':
            line, reason = 'See you soon.', 'The paired phone left the configured proximity range.'
        elif kind == 'returning':
            minutes = int(value)
            duration = 'less than a minute' if not minutes else ('1 minute' if minutes == 1 else f'{minutes} minutes')
            line, reason = f'Welcome back. You were gone {duration}.', f'Phone returned after {value:.2f} minutes away.'
        else:
            line = f'Your phone is at {value}%. The laptop is plugged in if you want to charge it here.'
            reason = f'Phone battery at {value}%, phone unplugged and laptop on AC power.'
        feature = 'phone_' + kind
        urgency = source[2]['return_urgency' if kind == 'returning' else 'urgency']
        candidates.append(MomentCandidate(feature, IslandNotice(line), urgency, 0, (), feature, reason.strip()))
    if candidates:
        policy.submit(*candidates)
