"""Dead-letter port — where a sink parks records it cannot store.

A record that does not fit the sink's schema (a poison pill) would otherwise fail
every flush and crash-loop the consumer, stalling the whole topic behind it. The
sink hands such records here with the reason and moves on. Only DATA errors go
here: an unreachable store is an outage, and must stop the sink so the batch is
replayed. Zero dependencies.
"""

from abc import ABC, abstractmethod


class IDeadLetter(ABC):
    @abstractmethod
    def send(self, record: dict, reason: str) -> None:
        """Queue one rejected record with a human-readable reason."""

    @abstractmethod
    def flush(self) -> None:
        """Block until every queued record is durably stored; raise if any failed.

        The caller commits source offsets only after this returns, so a record
        is never acknowledged without landing either in the sink or here.
        """
