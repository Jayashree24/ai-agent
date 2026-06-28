from __future__ import annotations

import heapq
import threading
from typing import Any

from src.orchestrator.state import TicketState


class PriorityQueue:
    """Thread-safe, in-memory priority queue for POC.  Can be swapped for
    Redis/SQS later without touching the orchestrator."""

    def __init__(self) -> None:
        self._heap: list[tuple[int, int, TicketState]] = []
        self._counter = 0
        self._lock = threading.Lock()
        self._seen: set[str] = set()

    def push(self, ticket: TicketState) -> bool:
        """Add a ticket.  Returns False if the ticket is already queued."""
        with self._lock:
            if ticket.ticket_id in self._seen:
                return False
            heapq.heappush(
                self._heap, (ticket.priority, self._counter, ticket)
            )
            self._counter += 1
            self._seen.add(ticket.ticket_id)
            return True

    def pop(self) -> TicketState | None:
        """Return the highest-priority ticket (lowest number = highest)."""
        with self._lock:
            if not self._heap:
                return None
            _, _, ticket = heapq.heappop(self._heap)
            self._seen.discard(ticket.ticket_id)
            return ticket

