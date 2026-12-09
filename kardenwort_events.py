"""Controller-owned queues for browser and native stage delivery."""
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any


STREAM_CLOSED = object()


class SubscriberQueue(queue.Queue):
    """The queued gap marker is the sole backlog state until the consumer reads it."""

    def __init__(self, maxsize=0, multiplexed=False):
        super().__init__(maxsize=maxsize)
        self.multiplexed = bool(multiplexed)

    def _overflow_payload(self, session_zid):
        if self.multiplexed:
            return dict(type='resync_required', session_zid=session_zid, scope='stream')
        return dict(type='resync_required', session_zid=session_zid)

    def _head_blocks_publish(self):
        if not self.queue:
            return False
        head = self.queue[0]
        return head is STREAM_CLOSED or head.get('type') == 'resync_required'

    def close(self):
        with self.not_empty:
            self.unfinished_tasks -= self._qsize()
            self.queue.clear()
            self.not_full.notify_all()
            self._put(STREAM_CLOSED)
            self.unfinished_tasks += 1
            self.not_empty.notify_all()

    def publish(self, payload):
        with self.not_empty:
            if self._head_blocks_publish():
                return
            if self.maxsize > 0 and self._qsize() >= self.maxsize:
                self.unfinished_tasks -= self._qsize()
                self.queue.clear()
                self.not_full.notify_all()
                payload = self._overflow_payload(payload['session_zid'])
            self._put(payload)
            self.unfinished_tasks += 1
            self.not_empty.notify()


class EventDispatcher:
    """
    Thread-safe Server-Sent Events (SSE) dispatcher for session-scoped in-memory streams.
    Manages subscriber queues without requiring disk-based update files.
    """
    _instance: Optional["EventDispatcher"] = None
    _singleton_lock = threading.Lock()

    def __init__(self):
        self.controller_owned = False
        self._polling_clients = {}
        self._subscribers: Dict[str, List[queue.Queue]] = {}
        self._streams: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "EventDispatcher":
        with cls._singleton_lock:
            if cls._instance is None:
                cls._instance = EventDispatcher()
            return cls._instance

    @staticmethod
    def _normalize_zids(session_zids) -> List[str]:
        seen = set()
        result = []
        for raw in session_zids:
            zid = str(raw or "").strip()
            if zid and zid not in seen:
                seen.add(zid)
                result.append(zid)
        return result

    def _attach_queue_locked(self, session_zid: str, q: queue.Queue) -> None:
        subscribers = self._subscribers.setdefault(session_zid, [])
        if q not in subscribers:
            subscribers.append(q)

    def _detach_queue_locked(self, session_zid: str, q: queue.Queue) -> None:
        subscribers = self._subscribers.get(session_zid)
        if not subscribers:
            return
        if q in subscribers:
            subscribers.remove(q)
        if not subscribers:
            del self._subscribers[session_zid]

    def _detach_stream_locked(self, q: queue.Queue, zids) -> None:
        for zid in zids:
            self._detach_queue_locked(zid, q)

    def register(self, session_zid: str) -> queue.Queue:
        q = SubscriberQueue(maxsize=1000)
        with self._lock:
            if session_zid not in self._subscribers:
                self._subscribers[session_zid] = []
            self._subscribers[session_zid].append(q)
        return q

    def unregister(self, session_zid: str, q: queue.Queue):
        with self._lock:
            if session_zid in self._subscribers:
                try:
                    self._subscribers[session_zid].remove(q)
                    if not self._subscribers[session_zid]:
                        del self._subscribers[session_zid]
                except ValueError:
                    pass

    def register_stream(self, stream_id: str, session_zids) -> SubscriberQueue:
        if not isinstance(stream_id, str) or not stream_id.strip():
            raise ValueError("stream_id must be a non-empty string")
        zids = self._normalize_zids(session_zids)
        q = SubscriberQueue(maxsize=1000, multiplexed=True)
        previous_queue = None
        with self._lock:
            previous = self._streams.pop(stream_id, None)
            if previous is not None:
                previous_queue = previous[0]
                self._detach_stream_locked(previous_queue, previous[1])
            for zid in zids:
                self._attach_queue_locked(zid, q)
            self._streams[stream_id] = (q, set(zids))
        if previous_queue is not None:
            previous_queue.close()
        return q

    def update_stream_sessions(self, stream_id: str, session_zids) -> bool:
        desired = set(self._normalize_zids(session_zids))
        with self._lock:
            entry = self._streams.get(stream_id)
            if entry is None:
                return False
            q, current = entry
            for zid in current - desired:
                self._detach_queue_locked(zid, q)
            for zid in desired - current:
                self._attach_queue_locked(zid, q)
            self._streams[stream_id] = (q, desired)
        return True

    def unregister_stream(self, stream_id: str, q: Optional[queue.Queue] = None) -> None:
        with self._lock:
            entry = self._streams.get(stream_id)
            if entry is None or (q is not None and entry[0] is not q):
                return
            self._streams.pop(stream_id, None)
            self._detach_stream_locked(entry[0], entry[1])

    def poll_events(self, session_zid, client_id, accept=True, close=False):
        """Expose the same bounded subscriber queues to authenticated native hosts."""
        key = (session_zid, client_id)
        with self._lock:
            self._prune_polling_clients(time.monotonic())
            if close:
                self._remove_polling_client(key)
                return []
            if key not in self._polling_clients:
                channel = SubscriberQueue(maxsize=1000)
                self._subscribers.setdefault(session_zid, []).append(channel)
                self._polling_clients[key] = (channel, 0)
            channel = self._polling_clients[key][0]
            self._polling_clients[key] = (channel, time.monotonic())
        return self._drain_events(channel) if accept else []

    def _remove_polling_client(self, key):
        subscription = self._polling_clients.pop(key, None)
        if subscription is None:
            return
        channels = self._subscribers.get(key[0], [])
        if subscription[0] in channels:
            channels.remove(subscription[0])
        if not channels:
            self._subscribers.pop(key[0], None)

    def _prune_polling_clients(self, now):
        expired = [key for key, value in self._polling_clients.items() if now - value[1] > 60]
        for key in expired:
            self._remove_polling_client(key)

    def prune_polling_clients(self):
        """Called by the controller's bounded serve_forever maintenance cycle."""
        with self._lock:
            self._prune_polling_clients(time.monotonic())

    @staticmethod
    def _drain_events(channel):
        events = []
        for _ in range(channel.maxsize):
            try:
                event = channel.get_nowait()
            except queue.Empty:
                return events
            if event is STREAM_CLOSED:
                return events
            if event.get('type') == 'resync_required':
                return [event]
            events.append(event)
        return events

    def has_subscribers(self, session_zid: str) -> bool:
        with self._lock:
            return bool(self._subscribers.get(session_zid))

    @staticmethod
    def _build_payload(session_zid: str, event_data: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(event_data)
        if "timestamp" not in payload:
            payload["timestamp"] = datetime.now(timezone.utc).isoformat()
        payload["session_zid"] = session_zid
        return payload

    @staticmethod
    def _deliver_unique_queues(queues, payload, seen_queues):
        for q in queues:
            q_id = id(q)
            if q_id not in seen_queues:
                seen_queues.add(q_id)
                q.publish(payload)

    def publish_global(self, event_data):
        with self._lock:
            snapshots = [(session, list(queues)) for session, queues in self._subscribers.items()]
            stream_queues = [q for q, _ in self._streams.values()]
        seen_queues = set()
        for session, queues in snapshots:
            payload = self._build_payload(session, event_data)
            self._deliver_unique_queues(queues, payload, seen_queues)
        global_payload = self._build_payload("", event_data)
        self._deliver_unique_queues(stream_queues, global_payload, seen_queues)

    def publish(self, session_zid: str, event_data: Dict[str, Any]):
        payload = self._build_payload(session_zid, event_data)
        with self._lock:
            queues = list(self._subscribers.get(session_zid, []))
        for q in queues:
            q.publish(payload)
