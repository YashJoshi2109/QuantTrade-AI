import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


class CountingExecutor(ThreadPoolExecutor):
    """Default executor that records the largest number of jobs it held at one time.

    ``len(executor._threads)`` is not that number: ThreadPoolExecutor starts another thread whenever
    a job is submitted before the worker that just finished has marked itself idle, so the thread
    count can pass the concurrency limit while the limit is being respected.  ``peak`` counts jobs
    submitted and not yet finished, which is what a concurrency limit bounds.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._count_lock = threading.Lock()
        self.in_flight = 0
        self.peak = 0

    def submit(self, fn, /, *args, **kwargs):
        with self._count_lock:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            future = super().submit(fn, *args, **kwargs)
        except BaseException:
            self._finished(None)
            raise
        # Added before asyncio wraps the future, so the count drops before the event loop can react
        # to the result and submit the next job.
        future.add_done_callback(self._finished)
        return future

    def _finished(self, _future):
        with self._count_lock:
            self.in_flight -= 1


@pytest.fixture
async def pool_probe():
    """The running loop's default executor (asyncio.to_thread), replaced by a CountingExecutor."""
    executor = CountingExecutor()
    asyncio.get_running_loop().set_default_executor(executor)
    yield executor
    executor.shutdown(wait=False)
