"""In-process realtime pub/sub for user events (WebSocket push).

Single-instance only: queues live in this process's memory, so this
works while the backend runs as ONE uvicorn worker (the systemd unit
does). If it is ever scaled to multiple workers/instances, replace
this with Redis pub/sub (publish to a channel per user, each instance
forwards to its connected sockets) - the event payloads stay the same.

publish() is safe to call from sync endpoints (threadpool), async
endpoints, and the expiry worker: delivery is scheduled onto the
event loop captured when the user subscribed.
"""
import asyncio
import threading
from datetime import datetime, timezone


def _ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class EventBus:
    def __init__(self, max_queue=100):
        self._subs = {}  # user_id -> set[asyncio.Queue]
        self._lock = threading.Lock()
        self._loop = None
        self._max_queue = max_queue

    def subscribe(self, user_id):
        """Call from async context. Returns the queue to await on."""
        self._loop = asyncio.get_running_loop()
        q = asyncio.Queue(maxsize=self._max_queue)
        with self._lock:
            self._subs.setdefault(user_id, set()).add(q)
        return q

    def unsubscribe(self, user_id, q):
        with self._lock:
            subs = self._subs.get(user_id)
            if subs:
                subs.discard(q)
                if not subs:
                    self._subs.pop(user_id, None)

    def publish(self, user_id, event_type, data=None):
        """Fire-and-forget; no-op if the user has no app connected.
        The app re-syncs via REST on reconnect, so a dropped event
        (full queue / offline) never loses money or state."""
        if user_id is None or self._loop is None:
            return
        with self._lock:
            queues = list(self._subs.get(user_id, ()))
        if not queues:
            return
        payload = {"type": event_type, "data": data or {}, "ts": _ts()}

        def deliver():
            for q in queues:
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass  # slow client; REST re-sync covers it

        try:
            self._loop.call_soon_threadsafe(deliver)
        except RuntimeError:
            pass  # loop closed (shutdown/tests)
