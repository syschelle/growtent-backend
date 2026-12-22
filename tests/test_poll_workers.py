"""Regression: an unavailable controller must not delay another tent."""
import ast
from pathlib import Path
import threading
import time
from services.poll_workers import PollWorkers


def _collect_until(pool, expected):
    end = time.monotonic() + 3
    results = []
    while time.monotonic() < end:
        results.extend(pool.collect())
        if len(results) >= expected:
            return results
        time.sleep(0.005)
    raise AssertionError(f"Expected {expected} completed jobs, got {results}")


def test_independent_tents_and_same_tent_cooldown():
    clock = [0.]
    release = threading.Event()
    entered = threading.Event()
    calls = []
    pool = PollWorkers(10, max_workers=2, clock=lambda: clock[0])
    tents = [{"id":1}, {"id":2}]
    def work(tent):
        key=tent["id"]
        calls.append(key)
        if key == 1:
            entered.set()
            assert release.wait(5)
        return key
    try:
        pool.dispatch(tents, work)
        assert entered.wait(1)
        assert _collect_until(pool, 1) == [(2, 2, None)]
        clock[0] = 9
        pool.dispatch(tents, work)
        assert calls.count(2) == 1
        clock[0] = 10
        pool.dispatch(tents, work)
        assert _collect_until(pool, 1) == [(2, 2, None)]
        assert calls.count(1) == 1
        release.set()
        assert _collect_until(pool, 1) == [(1, 1, None)]
    finally:
        release.set()
        pool.close()


def test_bounded_jobs_fair_order_and_blocked_notification():
    clock = [0.]
    pool = PollWorkers(10, max_workers=1, clock=lambda: clock[0])
    tents = [{"id":i} for i in range(1, 6)]
    try:
        pool.dispatch(tents, lambda t: t["id"], blocked={1})
        assert list(pool.running) == [2]
        assert _collect_until(pool, 1) == [(2, 2, None)]
        clock[0] = 10
        pool.dispatch(tents, lambda t: t["id"], blocked={1})
        assert list(pool.running) == [3]
        assert _collect_until(pool, 1) == [(3, 3, None)]
        pool.dispatch([{"id":5}], lambda t: t["id"])
        assert _collect_until(pool, 1) == [(5, 5, None)]
        assert 2 not in pool.due
    finally:
        pool.close()


def test_failed_job_does_not_log_secret_or_immediately_retry():
    pool=PollWorkers(10, clock=lambda:0)
    def fail(_):
        raise RuntimeError("private-device-url")
    try:
        pool.dispatch([{"id":1}], fail)
        assert _collect_until(pool, 1) == [(1, None, "RuntimeError")]
        pool.dispatch([{"id":1}], fail)
        assert not pool.running
    finally:
        pool.close()


def test_production_worker_separation():
    tree=ast.parse((Path(__file__).resolve().parents[1]/"api/app.py").read_text())
    functions={n.name:ast.unparse(n) for n in tree.body if isinstance(n,ast.FunctionDef)}
    assert "IrrigationStore().deliver(_send_pushover)" in functions["_irrigation_notification_loop"]
    assert "IrrigationStore().deliver" not in functions["_poll_tent"]
    assert "IrrigationStore().deliver" not in functions["poll_loop"]
    assert "workers.dispatch(tents, _poll_tent" in functions["poll_loop"]
    assert functions["_poll_tent"].count("_refresh_main_shelly_in_payload(") == 1
    assert "IrrigationService().sync(tent['id'])" in functions["_poll_tent"]
    assert "target=_irrigation_notification_loop" in functions["startup_event"]
