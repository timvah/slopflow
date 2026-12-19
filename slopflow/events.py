"""In-memory SSE event hub."""

from __future__ import annotations

import json
import threading
from typing import Any

class EventHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[list[str]] = []

    def subscribe(self) -> list[str]:
        q: list[str] = []
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: list[str]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def broadcast(self, event: str, data: dict[str, Any]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data)}\n\n"
        with self._lock:
            for q in list(self._clients):
                q.append(payload)


HUB = EventHub()
