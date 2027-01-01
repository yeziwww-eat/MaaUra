import json
from collections import deque
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from queue import Empty, Queue
from threading import Lock


def encode(data):
    def convert(v): return v.isoformat() if isinstance(v, datetime) else asdict(v)
    return json.dumps(data, allow_nan=False, default=convert).encode()

def format_sse(event_type=None, data=None):
    if event_type is None:
        return b': heartbeat\n\n'
    return f'event: {event_type}\ndata: '.encode() + encode(data) + b'\n\n'

class EventHub:
    def __init__(self, capacity=256):
        if type(capacity) is not int or capacity < 1:
            raise ValueError(f'capacity={capacity!r} 应为正整数')
        self.capacity, self.clients, self.lock = capacity, set(), Lock()
        self._logs = deque(maxlen=200)
        self._closed = False

    def logs(self):
        with self.lock:
            return list(self._logs)

    def subscribe(self):
        client = Queue(self.capacity)
        # 回放与注册在同一临界区，避免历史请求和实时事件之间漏行或重复。
        with self.lock:
            if self._closed:
                client.put_nowait(None)
                return client
            for entry in list(self._logs)[-self.capacity:]:
                client.put_nowait(format_sse('log', entry))
            self.clients.add(client)
        return client

    def unsubscribe(self, client):
        with self.lock:
            self.clients.discard(client)

    def close(self):
        with self.lock:
            self._closed = True
            for client in self.clients:
                with suppress(Empty):
                    while not client.empty():
                        client.get_nowait()
                client.put_nowait(None)
            self.clients.clear()

    def publish(self, event_type, data):
        message = format_sse(event_type, data)
        with self.lock:
            if event_type == 'log':
                self._logs.append(data)
            for client in self.clients:
                if client.full():
                    with suppress(Empty):
                        client.get_nowait()
                client.put_nowait(message)
