"""Per-tab cancellation bookkeeping for superseded comparison requests.

The compare page lets one browser tab submit repeatedly while changing the
selected streets.  Only the *last* submission of a tab may produce a result:

* when a newer submission for the same tab arrives, the in-flight older
  request is signalled to stop its denominator search cooperatively;
* an older request that reaches the server after a newer one was registered
  skips the bounds calculation entirely -- even when the newer one has
  already finished, because the highest sequence number seen for the tab is
  retained;
* submissions carrying different tab identifiers never cancel each other.

The registry lives inside one server process.  The production deployment runs
a single Gunicorn worker with several threads, which is exactly the scope in
which this in-process registry is valid.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, Optional

# Idle tabs whose latest submission finished this long ago are eligible for
# pruning.  Tab identifiers are per page-load, so a real tab re-submits far
# within this window; the limit only bounds registry memory.
IDLE_TAB_TTL_SECONDS = 3600.0


class ComparisonSuperseded(Exception):
    """Raised when a comparison request is no longer the latest for its tab.

    Two distinct cases share this exception so the HTTP layer can answer with
    one status code without ever returning partial bounds:

    * ``late=True`` -- the request lost the race before calculation started,
      so no denominator search is performed at all;
    * ``late=False`` -- a newer submission for the same tab arrived while the
      denominator search was running and the search was aborted.
    """

    def __init__(self, tab_id: str, seq: int, latest_seq: Optional[int], late: bool):
        self.tab_id = tab_id
        self.seq = seq
        self.latest_seq = latest_seq
        self.late = late
        if late:
            message = (
                f"本标签页已有更新的比较请求（序号 {latest_seq}），"
                f"序号 {seq} 的旧请求跳过求界。"
            )
        else:
            message = (
                f"本标签页序号 {seq} 的求界已被序号 {latest_seq} 的新请求取代，"
                "已停止剩余分母搜索，不返回部分上下界。"
            )
        super().__init__(message)
        self.message = message


class ComparisonRegistry:
    """Tracks, per browser tab, the highest sequence and the active event.

    ``_latest`` is intentionally *not* cleared when a request completes:
    remembering the highest sequence seen for each tab is what allows a late
    retransmission to be rejected after the newer request has already
    finished.  Only the transient cancellation event is removed on
    completion.  Idle tabs are pruned by timestamp.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: Dict[str, int] = {}
        self._events: Dict[str, threading.Event] = {}
        self._last_seen: Dict[str, float] = {}

    def register(
        self, tab_id: str, seq: int
    ) -> threading.Event:
        """Register a submission and return its cooperative cancel event.

        Raises ``ComparisonSuperseded`` (with ``late=True``) when another
        submission with a greater sequence number has already been seen for
        the same tab.  Such a late request must never start the bounds search.
        """

        with self._lock:
            self._prune_locked()
            current = self._latest.get(tab_id)
            if current is not None and seq <= current:
                # Remember that this tab is still alive, then reject the
                # stale request without touching the active newer event.
                self._last_seen[tab_id] = time.monotonic()
                raise ComparisonSuperseded(tab_id, seq, current, late=True)

            previous_event = self._events.get(tab_id)
            self._latest[tab_id] = seq
            self._last_seen[tab_id] = time.monotonic()
            cancel_event = threading.Event()
            self._events[tab_id] = cancel_event
            if previous_event is not None:
                # Cooperatively stop the denominator search of the request
                # that was in flight for this tab.
                previous_event.set()
            return cancel_event

    def complete(self, tab_id: str, seq: int) -> None:
        """Drop the transient event of a finished request.

        The highest seen sequence is retained so a late retransmission is
        still rejected afterwards.  If a newer request already replaced this
        one, its event is left untouched.
        """

        with self._lock:
            if self._events.get(tab_id) is not None and self._latest.get(tab_id) == seq:
                self._events.pop(tab_id, None)
            self._last_seen[tab_id] = time.monotonic()

    def latest_seq(self, tab_id: str) -> Optional[int]:
        with self._lock:
            return self._latest.get(tab_id)

    def _prune_locked(self) -> None:
        now = time.monotonic()
        stale = [
            tab_id
            for tab_id, seen_at in self._last_seen.items()
            if now - seen_at > IDLE_TAB_TTL_SECONDS
        ]
        for tab_id in stale:
            self._latest.pop(tab_id, None)
            self._events.pop(tab_id, None)
            self._last_seen.pop(tab_id, None)

    def reset(self) -> None:
        """Test helper: forget every tab."""

        with self._lock:
            self._latest.clear()
            self._events.clear()
            self._last_seen.clear()
