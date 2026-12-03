"""Fan-out of events to the connected browsers."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

MAX_CLIENTS = 20
QUEUE_SIZE = 500

# None tells a client's sender to close the socket.
Queue = asyncio.Queue[dict[str, Any] | None]


class Hub:
    def __init__(self) -> None:
        self.queues: dict[Queue, str] = {}  # queue -> the session token that opened it

    def full(self) -> bool:
        return len(self.queues) >= MAX_CLIENTS

    @contextmanager
    def subscribe(self, token: str) -> Iterator[Queue]:
        queue: Queue = asyncio.Queue(QUEUE_SIZE)
        self.queues[queue] = token
        try:
            yield queue
        finally:
            self.queues.pop(queue, None)

    def _close(self, queue: Queue) -> None:
        self.queues.pop(queue, None)
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(None)

    def kick(self, token: str) -> None:
        """Closes the sockets of a session that just ended."""
        for queue in [q for q, owner in self.queues.items() if owner == token]:
            self._close(queue)

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self.queues):
            if queue.full():
                # A client this far behind is dropped; it reconnects and refetches.
                self._close(queue)
            else:
                queue.put_nowait(event)
