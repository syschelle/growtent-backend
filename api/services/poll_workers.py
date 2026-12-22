"""Bounded independent polling jobs: never queue or overlap a tent's polls."""
from concurrent.futures import ThreadPoolExecutor
import time


class PollWorkers:
    def __init__(self, interval, *, max_workers=4, clock=time.monotonic):
        self.interval = max(1, interval)
        self.max_workers = max_workers
        self.clock = clock
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="tent-poll")
        self.running = {}
        self.due = {}

    def _run(self, worker, tent):
        try:
            return worker(tent), None, self.clock()
        except Exception as exc:
            # Do not expose device URLs, payloads, or secrets in diagnostics.
            return None, type(exc).__name__, self.clock()

    def collect(self):
        completed = []
        for key, future in list(self.running.items()):
            if future.done():
                result, error, finished = future.result()
                del self.running[key]
                self.due[key] = finished + self.interval
                completed.append((key, result, error))
        return completed

    def dispatch(self, tents, worker, *, blocked=()):
        by_id = {int(tent["id"]): tent for tent in tents}
        for key in list(self.due):
            if key not in by_id and key not in self.running:
                del self.due[key]
        now = self.clock()
        ready = sorted(
            (key for key in by_id if key not in self.running and key not in blocked and self.due.get(key, 0) <= now),
            key=lambda key: (self.due.get(key, 0), key),
        )
        for key in ready[:max(0, self.max_workers-len(self.running))]:
            self.running[key] = self.executor.submit(self._run, worker, by_id[key])

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
