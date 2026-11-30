"""Хаб событий реального времени (Server-Sent Events).

У каждого открытого окна своя очередь, привязанная к сессии: можно отправить событие
одному устройству (секретные чаты) и разорвать поток при завершении сессии.
"""
import queue
import threading

MAX_QUEUE = 1000
MAX_STREAMS = 20      # открытых окон на одного пользователя
CLOSE = ("__close__", None)


class Hub:
    def __init__(self):
        self._subs = {}  # user_id -> {Queue: session_id}
        self._lock = threading.Lock()

    def subscribe(self, user_id, session_id):
        """(очередь, стал_ли_пользователь_онлайн) или (None, False), если окон слишком много."""
        q = queue.Queue(maxsize=MAX_QUEUE)
        with self._lock:
            subs = self._subs.setdefault(user_id, {})
            if len(subs) >= MAX_STREAMS:
                return None, False
            became_online = not subs
            subs[q] = session_id
        return q, became_online

    def unsubscribe(self, user_id, q):
        """True, если это было последнее окно (пользователь ушёл в офлайн)."""
        with self._lock:
            subs = self._subs.get(user_id)
            if not subs or q not in subs:
                return False
            del subs[q]
            if not subs:
                del self._subs[user_id]
                return True
            return False

    def is_online(self, user_id):
        with self._lock:
            return bool(self._subs.get(user_id))

    def send(self, user_id, event, data, session_id=None):
        with self._lock:
            targets = [q for q, sid in self._subs.get(user_id, {}).items() if session_id in (None, sid)]
        for q in targets:
            try:
                q.put_nowait((event, data))
            except queue.Full:
                self._force_close(q)      # клиент не успевает читать — пусть переподключится

    def send_many(self, user_ids, event, data):
        for uid in set(user_ids):
            self.send(uid, event, data)

    def close_session(self, session_id):
        """Разорвать потоки завершённой или заблокированной сессии."""
        with self._lock:
            targets = [q for subs in self._subs.values() for q, sid in subs.items() if sid == session_id]
        for q in targets:
            self._force_close(q)

    @staticmethod
    def _force_close(q):
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(CLOSE)
        except queue.Full:
            pass
