"""Regression coverage for heap warning deduplication and thresholds."""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "api" / "app.py").read_text(encoding="utf-8")


def _helpers():
    tree = ast.parse(SOURCE)
    wanted = {"_heap_warning_ready_to_send", "_heap_warning_reason"}
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in wanted]
    assert len(selected) == len(wanted)
    mod = ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[]))

    def _to_float(value):
        try:
            if value is None or value == "":
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    env = {
        "datetime": datetime,
        "_to_float": _to_float,
        "HEAP_WARN_CONSECUTIVE_SAMPLES": 3,
        "HEAP_WARN_COOLDOWN_SECONDS": 3600,
        "HEAP_WARN_FREE_BYTES": 120000,
        "HEAP_WARN_LARGEST_BLOCK_BYTES": 60000,
        "HEAP_WARN_FRAGMENTATION_RATIO": 0.35,
    }
    exec(compile(mod, "app.py", "exec"), env)
    return env


def test_screenshot_values_trigger_only_largest_block_threshold():
    ns = _helpers()
    for free, minimum, largest in [(124880, 66792, 59380), (122648, 64188, 47092)]:
        problem, reason, metrics = ns["_heap_warning_reason"]({
            "sys.freeHeap": free,
            "sys.minFreeHeap": minimum,
            "sys.largestFreeHeapBlock": largest,
        })
        assert problem
        assert reason == f"largestFreeBlock low ({largest} B)"
        assert metrics["ratio"] > 0.35


def test_initial_warning_needs_three_consecutive_samples():
    ns = _helpers()
    t = datetime(2026, 11, 3, 20, 0, tzinfo=timezone.utc)
    for n in (0, 1, 2):
        assert not ns["_heap_warning_ready_to_send"]({}, n, t)
    assert ns["_heap_warning_ready_to_send"]({}, 3, t)


def test_active_episode_never_realerts_even_after_cooldown_expires():
    ns = _helpers()
    t = datetime(2026, 11, 3, 20, 0, tzinfo=timezone.utc)
    state = {"heap_warn_active": True, "heap_warn_sent_at": (t - timedelta(days=3)).isoformat()}
    assert not ns["_heap_warning_ready_to_send"](state, 3, t)
    assert not ns["_heap_warning_ready_to_send"](state, 1000, t)


def test_recovered_episode_can_alert_again_after_cooldown():
    ns = _helpers()
    t = datetime(2026, 11, 3, 20, 0, tzinfo=timezone.utc)
    state = {"heap_warn_active": False, "heap_warn_sent_at": (t - timedelta(hours=2)).isoformat()}
    assert ns["_heap_warning_ready_to_send"](state, 3, t)


def test_cooldown_still_prevents_rapid_repeat_after_recovery():
    ns = _helpers()
    t = datetime(2026, 11, 3, 20, 0, tzinfo=timezone.utc)
    state = {"heap_warn_active": False, "heap_warn_sent_at": (t - timedelta(minutes=5)).isoformat()}
    assert not ns["_heap_warning_ready_to_send"](state, 3, t)


def test_poller_checks_active_episode_and_rearms_on_stable_recovery():
    assert "if _heap_warning_ready_to_send(st, heap_count, now):" in SOURCE
    assert 'st["heap_warn_active"] = True' in SOURCE
    assert "heap_ok_count >= max(1, HEAP_RECOVER_CONSECUTIVE_SAMPLES)" in SOURCE
    assert 'st["heap_warn_active"] = False' in SOURCE
    assert "CanopyOps: heap recovered" in SOURCE



def test_heap_notification_opt_out():
    tree = ast.parse(SOURCE)
    helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_heap_alert_enabled")
    ns = {}
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "app.py", "exec"), ns)
    enabled = ns["_heap_alert_enabled"]
    assert enabled({})
    assert enabled({"heap_alert_enabled": True})
    assert not enabled({"heap_alert_enabled": False})
    assert "if not _heap_alert_enabled(tent):" in SOURCE


def test_heap_notification_poll_block_isolated_and_rearms():
    # Execute the actual poller branch without starting networking or a database.
    tree = ast.parse(SOURCE)
    branch = next(n for n in ast.walk(tree) if isinstance(n, ast.If)
                  and isinstance(n.test, ast.UnaryOp)
                  and isinstance(n.test.operand, ast.Call)
                  and isinstance(n.test.operand.func, ast.Name)
                  and n.test.operand.func.id == '_heap_alert_enabled')
    code = compile(ast.Module(body=[branch], type_ignores=[]), 'app.py', 'exec')
    ns = _helpers()
    sent = []
    ns.update(timezone=timezone, _heap_alert_enabled=lambda t: t.get('heap_alert_enabled', True),
              HEAP_RECOVER_CONSECUTIVE_SAMPLES=3, HEAP_RECOVER_COOLDOWN_SECONDS=3600,
              _send_pushover=lambda title, *a, **k: sent.append(title), label='Test')
    bad = {'sys.freeHeap': 100000, 'sys.largestFreeHeapBlock': 50000}
    good = {'sys.freeHeap': 200000, 'sys.largestFreeHeapBlock': 100000}
    a, b = {}, {}
    def poll(state, enabled, payload):
        ns.update(st=state, tent={'heap_alert_enabled': enabled}, payload=payload)
        exec(code, ns)
    for _ in range(3):
        poll(a, False, bad)
        poll(b, True, bad)
    assert sent == ['CanopyOps: heap warning']
    assert not a['heap_warn_active'] and b['heap_warn_active']
    for _ in range(3):
        poll(b, False, good)
    assert sent == ['CanopyOps: heap warning']
    for _ in range(3):
        poll(b, True, bad)
    assert sent == ['CanopyOps: heap warning'] * 2
    for _ in range(3):
        poll(b, True, good)
    assert sent[-1] == 'CanopyOps: heap recovered'


def test_backup_tent_insert_parameter_alignment():
    tree = ast.parse(SOURCE)
    restore = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name == 'import_config_backup')
    insert = next(n for n in ast.walk(restore) if isinstance(n, ast.Call)
                  and n.args and isinstance(n.args[0], ast.Constant)
                  and isinstance(n.args[0].value, str)
                  and 'INSERT INTO tents(' in n.args[0].value)
    sql = insert.args[0].value
    assert sql.count('%s') == len(insert.args[1].elts) == 19
    assert 'heap_alert_enabled' in sql
