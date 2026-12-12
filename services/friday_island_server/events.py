"""Bounded live display events; reminder delivery receipts remain authoritative."""
from collections import deque
import threading
import time

_lock = threading.Lock()
_events = deque(maxlen=80)
_sequence = 0
_listeners = set()
_live_listeners = set()
_private = {}


def listen(owner, enabled):
    with _lock:
        if enabled:
            _listeners.add(owner)
            _private.setdefault(owner, deque(maxlen=6))
        else:
            _listeners.discard(owner)
            _live_listeners.discard(owner)
            _private.pop(owner, None)


def cursor_ready(owner):
    with _lock:
        if owner in _listeners:
            _live_listeners.add(owner)


def live_connected():
    with _lock:
        return bool(_live_listeners)


def publish_private(text, transient=False):
    with _lock:
        for queue in _private.values():
            queue.append({'text': str(text)[:4000], 'transient': transient, 'at': time.time()})


def take_private(owner):
    with _lock:
        queue = _private.get(owner)
        rows = [dict(row) for row in queue or [] if time.time() - row['at'] < 10]
        if queue is not None:
            queue.clear()
        return rows


def connected():
    with _lock:
        return bool(_listeners)


def publish(kind, text, *, title='FRIDAY', buttons=None, private=False, at=None,
            require_listener=False, **metadata):
    global _sequence
    if private:
        return False  # Private replies travel only to their requesting surface.
    with _lock:
        if require_listener and not _live_listeners:
            return False
        _sequence += 1
        _events.append({'id': _sequence, 'kind': kind, 'text': str(text)[:4000],
                        'title': str(title)[:120], 'at': time.time() if at is None else at,
                        'buttons': list(buttons or [])[:6], **metadata})
        return True


def snapshot(since=None, *, now=None):
    with _lock:
        stamp = time.time() if now is None else now
        rows = [] if since is None else [dict(row) for row in _events if row['id'] > since and stamp - row['at'] < 300
                                         and (row['kind'] != 'moment' or row['expires_at'] > stamp)][:6]
        return {'last': rows[-1]['id'] if rows else _sequence, 'events': rows}
