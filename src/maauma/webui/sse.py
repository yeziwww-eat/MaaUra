import json
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from queue import Empty, Queue
from threading import Lock

def encode(data):
    def convert(v): return v.isoformat() if isinstance(v, datetime) else asdict(v)
    return json.dumps(data, allow_nan=False, default=convert).encode()

def format_sse(event_type=None, data=None):
    if event_type is None: return b': heartbeat\n\n'
    return f'event: {event_type}\ndata: '.encode() + encode(data) + b'\n\n'

class EventHub:
    def __init__(self, capacity=64):
        if type(capacity) is not int or capacity < 1:
            raise ValueError(f'capacity={capacity!r} 应为正整数')
        self.capacity, self.clients, self.lock = capacity, set(), Lock()

    def subscribe(self):
        client = Queue(self.capacity)
        with self.lock: self.clients.add(client)
        return client

    def unsubscribe(self, client):
        with self.lock: self.clients.discard(client)

    def publish(self, event_type, data):
        message = format_sse(event_type, data)
        with self.lock:
            for client in self.clients:
                if client.full():
                    with suppress(Empty):
                        client.get_nowait()
                client.put_nowait(message)
