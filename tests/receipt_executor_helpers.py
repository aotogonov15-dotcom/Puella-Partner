"""Compliant fault-injection owners; actual target.run always returns first."""
from threading import Thread
from PySide6.QtCore import QThreadPool
from time import monotonic

from PySide6.QtTest import QTest

from app.workers.chat_delivery_executor import ReceiptExecutor


class PoolProbeExecutor(ReceiptExecutor):
    """External drain of a test-owned pool. Fixture owns Qt object disposal.

    This deliberately shared test backend exercises legacy queue/callback
    probes. Production QtDeliveryExecutor uses one fixed-member pool per ticket.
    Drain of all pool members is stronger than return of the exact entered job.
    No accepted job is removed, moved, or resubmitted by this executor.
    """
    def __init__(self, pool):
        super().__init__()
        self.pool = pool

    def submit(self, reservation):
        ticket = self._claim(reservation)
        if ticket is None:
            return
        try:
            self.pool.start(ticket.target)
            self._accepted(ticket)
        finally:
            ticket.observer = Thread(target=self._drain, args=(reservation,), daemon=False)
            ticket.observer.start()

    def _drain(self, reservation):
        assert QThreadPool.waitForDone(self.pool, 10_000)
        self.publish_return(reservation)
        self.notify(reservation)

    def _dispose(self, ticket):
        ticket.target = ticket.notify = ticket.observer = None
        ticket.cleanup_done = True
        self._generation += 1


def drain_runner(runner, timeout_ms=3000):
    deadline = monotonic() + timeout_ms / 1000
    while monotonic() < deadline:
        runner.recover_executor_resources()
        if runner.all_executions_completed():
            return True
        QTest.qWait(1)
    return False


def wait_probe_pool(pool, timeout_ms):
    if not QThreadPool.waitForDone(pool, timeout_ms):
        return False
    for ticket in tuple(pool.receipt_executor._tickets.values()):
        if ticket.observer is not None:
            ticket.observer.join(timeout_ms / 1000)
            if ticket.observer.is_alive():
                return False
    return True
