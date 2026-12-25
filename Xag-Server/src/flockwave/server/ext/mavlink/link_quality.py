"""Telemetry link quality from MAVLink packet sequence numbers.

Every MAVLink packet carries a one-byte sequence number that the sender
increments by one for each packet it sends on a link. Gaps in the sequence
numbers seen by the ground station are lost packets. The link quality is the
share of packets received over a short sliding window, the same idea as
Mission Planner's ``linkqualitygcs``.

Nothing here sends anything; it only counts packets that already arrived.
"""

from collections import deque
from typing import Optional

__all__ = ("LinkQualityMeter",)

#: Largest forward jump that is still treated as lost packets. A larger jump
#: (seen modulo 256) is a late, reordered or duplicate packet and is ignored.
MAX_GAP = 200

#: Silence after which the next packet starts a new baseline: the counter wraps
#: at 256, so a long outage cannot be measured from the sequence numbers.
RESYNC_AFTER = 2.0


class LinkQualityMeter:
    """Counts received and lost packets of one sender on one connection over a
    sliding window made of one-second buckets.
    """

    def __init__(self, window: int = 5):
        self._window = int(window)
        self._buckets: deque[list[int]] = deque()  # [second, received, lost]
        self._last_seq: Optional[int] = None
        self._last_time: Optional[float] = None

    def add(self, seq: int, now: float) -> None:
        """Registers a packet with the given sequence number, received at the
        given (monotonic) time in seconds.
        """
        seq &= 0xFF
        lost = 0

        if (
            self._last_seq is None
            or self._last_time is None
            or now - self._last_time > RESYNC_AFTER
        ):
            pass  # new baseline
        else:
            gap = (seq - self._last_seq) & 0xFF
            if gap == 0 or gap > MAX_GAP:
                # Duplicate, or a late / reordered packet: ignore it
                return
            lost = gap - 1

        self._last_seq = seq
        self._last_time = now

        second = int(now)
        if self._buckets and self._buckets[-1][0] == second:
            bucket = self._buckets[-1]
            bucket[1] += 1
            bucket[2] += lost
        else:
            self._buckets.append([second, 1, lost])
        self._expire(now)

    def percent(self, now: float) -> Optional[int]:
        """Returns the link quality in percent (0-100) over the window, or
        ``None`` if no packet arrived within the window.
        """
        self._expire(now)
        received = sum(b[1] for b in self._buckets)
        if received == 0:
            return None
        lost = sum(b[2] for b in self._buckets)
        return int(round(100 * received / (received + lost)))

    def _expire(self, now: float) -> None:
        oldest = int(now) - self._window + 1
        while self._buckets and self._buckets[0][0] < oldest:
            self._buckets.popleft()
