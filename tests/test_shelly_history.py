"""Independent direct Shelly acquisition, cache and clock regression tests."""
import ast
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from services import shelly_history as sh

NOW = datetime.now(timezone.utc)
APP = Path(__file__).parents[1] / "api/app.py"


def configuration():
    return {
        "settings.shelly.main.ip": "192.168.1.1",
        "settings.shelly.light.ip": "192.168.1.2",
        "settings.shelly.hum.ip": "192.168.1.3",
        "settings.shelly.heatmat.ip": "192.168.1.4",
        "settings.shelly.exhaust.ip": "192.168.1.5",
        "settings.shelly.fan.ip": "192.168.1.5",  # alias; no extra status query
    }


def extract(*names, **namespace):
    tree = ast.parse(APP.read_text())
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    for n in body:
        n.decorator_list = []
    ns = {"shelly_history": sh, "datetime": datetime, "timezone": timezone, "json": json, **namespace}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(APP), "exec"), ns)
    return ns


class ShellyHistoryTests(unittest.TestCase):
    def test_independent_reading_zero_failure_alias_and_precision(self):
        calls = []
        def read(payload, tent, key):
            calls.append(key)
            if key == "light":
                raise TimeoutError()
            return {"Watt": 0 if key == "humidifier" else 44.37, "Wh": 123.45,
                    "isOn": True, "secret": "not stored"}
        times = iter(NOW + timedelta(seconds=i) for i in range(10))
        rows = list(sh.collect_samples(configuration(), {"id": 3}, read, clock=lambda: next(times)))
        states = {key: (ts, state) for key, ts, state in rows}
        self.assertEqual(len(calls), 5)
        self.assertIsNone(states["light"][1])
        self.assertEqual(states["humidifier"][1]["Watt"], 0)
        self.assertEqual(states["main"][1]["Watt"], 44.37)
        self.assertNotIn("secret", states["main"][1])
        self.assertEqual(states["fan"], states["exhaust"])
        self.assertEqual(states["hum"], states["humidifier"])
        self.assertGreater(states["heatmat"][0], states["light"][0])

    def test_unsafe_targets_are_not_read(self):
        bad = ["127.0.0.1", "169.254.169.254", "http://192.168.0.3/extra",
               "http://user:pw@192.168.0.3", "https://8.8.8.8", "http://db"]
        for target in bad:
            rows = list(sh.collect_samples({"settings.shelly.main.ip": target}, {},
                                           lambda *args: self.fail("unsafe read")))
            self.assertIsNone(rows[0][2], target)

    def test_cache_expires_and_rejects_reconfigured_devices(self):
        rows = list(sh.collect_samples(configuration(), {}, lambda *args: {"Watt": 0, "isOn": False},
                                       clock=lambda: NOW))
        fresh = sh.fresh_states(rows, configuration(), NOW)
        self.assertEqual(fresh["main"]["Watt"], 0)
        self.assertEqual(fresh["main"]["checked_at"], NOW.isoformat())
        self.assertEqual(sh.fresh_states(rows, configuration(), NOW + timedelta(seconds=121)), {})
        modified = configuration()
        modified["settings.shelly.main.ip"] = "192.168.1.99"
        self.assertNotIn("main", sh.fresh_states(rows, modified, NOW))

    def test_history_separate_timestamp_null_and_legacy_cutover(self):
        earlier = NOW - timedelta(seconds=10)
        later = NOW + timedelta(seconds=10)
        legacy = [{"t": earlier.isoformat(), "mainW": 7.1, "mainWh": 200.1},
                  {"t": later.isoformat(), "mainW": 999, "mainWh": 999}]
        rows = [("main", NOW, {"Watt": 0, "Wh": 200.2}),
                ("main", later, None),
                ("light", later, {"Watt": 27.1})]
        result = sh.merge_power_history(legacy, rows, {"main": NOW, "light": later})
        self.assertEqual([p["mainW"] for p in result["mainW"]], [7.1, 0, None])
        self.assertEqual([p["mainWh"] for p in result["mainW"]], [200.1, 200.2, None])
        self.assertEqual(result["mainW"][1]["t"], NOW.isoformat())
        self.assertEqual(result["lightW"][-1]["lightW"], 27.1)
        self.assertNotIn("heatmatW", result)  # legacy fallback in UI
        self.assertEqual(sh.merge_power_history([], rows, {"main": NOW, "light": later})["mainW"][0]["mainW"], 0)

    def test_production_worker_and_cached_endpoint(self):
        calls = []
        def read(payload, tent, key):
            return {"Watt": 1.2, "Wh": 2.3, "isOn": True}
        ns = extract("_poll_shelly_history", "shelly_direct_all_state", "_refresh_main_shelly_in_payload",
                     get_latest_payload_for_tent=lambda _: configuration(),
                     get_tent_by_id=lambda _: {"id": 3},
                     _get_shelly_direct_state_for_key=read,
                     _store_shelly_sample=lambda *args: calls.append(args),
                     _latest_shelly_cache=lambda *args, **kwargs: {"main": {"Watt": 1.2, "Wh": 2.3, "checked_at": NOW.isoformat()}})
        ns["_poll_shelly_history"]({"id": 3})
        self.assertEqual(len(calls), 7)  # five physical devices, aliases persisted
        ns["_get_shelly_direct_state_for_key"] = lambda *args: self.fail("dashboard performed device I/O")
        self.assertEqual(ns["shelly_direct_all_state"](3)["states"]["main"]["Watt"], 1.2)
        p = {}
        ns["_refresh_main_shelly_in_payload"](p, {"id": 3})
        self.assertEqual(p["cur.shelly.main.Wh"], 2.3)
        source = APP.read_text()
        self.assertIn("shelly_workers = PollWorkers(shelly_history.INTERVAL_SECONDS)", source)
        self.assertIn("shelly_workers.dispatch(tents, _poll_shelly_history)", source)
        self.assertEqual(sh.INTERVAL_SECONDS, 30)


    def test_persistent_main_configuration_does_not_depend_on_sensor_history(self):
        target = sh.main_config_from_payload(configuration())
        self.assertEqual(target, {"ip": "http://192.168.1.1", "gen": 2})
        self.assertIsNone(sh.main_config_from_payload({}))
        self.assertEqual(sh.main_config_from_payload({sh.MAIN_IP: ""}), {})
        self.assertEqual(sh.main_config_from_payload({sh.MAIN_IP: "127.0.0.1"}), {})
        self.assertEqual(sh.merge_main_config(None, target), {
            sh.MAIN_IP: "http://192.168.1.1", sh.MAIN_GEN: 2})
        self.assertEqual(sh.main_config_for_source(configuration(), target, "old", "new"), {})
        self.assertEqual(sh.main_config_for_source(configuration(), {}, "same", "same"), {})
        self.assertNotIn(sh.MAIN_IP, sh.merge_main_config(configuration(), {}))

    def test_main_toggle_uses_saved_target_without_esp(self):
        from fastapi import HTTPException
        from types import SimpleNamespace
        target = sh.main_config_from_payload(configuration())
        payload = sh.merge_main_config(None, target)
        calls = []
        class Client:
            def __init__(self, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def get(self, *args, **kwargs):
                raise AssertionError("unexpected ESP request")
            def post(self, url, **kwargs):
                calls.append(url)
                return SimpleNamespace(raise_for_status=lambda: None)
        ns = extract("_extract_main_shelly_conn", "toggle_main_shelly_direct",
                     HTTPException=HTTPException,
                     get_tent_by_id=lambda _: {"id": 3, "source_url": "http://192.168.1.10/api/state"},
                     get_latest_payload_for_tent=lambda _: payload,
                     validate_source_url=lambda *args, **kwargs: None,
                     _stored_shelly_main_password=lambda _: "",
                     _shelly_auth_candidates=lambda *args: [None],
                     httpx=SimpleNamespace(Client=Client),
                     get_main_shelly_direct_state=lambda _: {"isOn": True},
                     _remember_shelly_action_reading=lambda *args: None)
        self.assertTrue(ns["toggle_main_shelly_direct"](3)["isOn"])
        self.assertEqual(calls, ["http://192.168.1.1/rpc/Switch.Toggle"])
        payload[sh.MAIN_METER] = True
        with self.assertRaises(HTTPException):
            ns["toggle_main_shelly_direct"](3)
        self.assertEqual(len(calls), 1)


@unittest.skipUnless(os.getenv("IRRIGATION_TEST_DATABASE_URL"), "requires isolated PostgreSQL")
class PostgreSQLHistoryTests(unittest.TestCase):
    def test_migration_persistence_cache_and_cascade(self):
        import psycopg2
        import uuid
        schema = "shelly_" + uuid.uuid4().hex
        conn = psycopg2.connect(os.environ["IRRIGATION_TEST_DATABASE_URL"])
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("CREATE SCHEMA " + schema)
                    cur.execute("SET search_path TO " + schema)
                    cur.execute("CREATE TABLE tents(id INTEGER PRIMARY KEY, source_url TEXT NOT NULL DEFAULT 'http://192.168.1.10')")
                    cur.execute("INSERT INTO tents(id) VALUES (3), (4)")
                    cur.execute("CREATE TABLE tent_state(tent_id INTEGER REFERENCES tents(id) ON DELETE CASCADE, captured_at TIMESTAMPTZ, payload JSONB)")
                    sh.create_tables(cur)
                    sh.create_tables(cur)
                    cur.execute("INSERT INTO tent_state VALUES (3, %s, %s::jsonb)", (NOW, json.dumps(configuration())))
                    cur.execute("INSERT INTO shelly_history VALUES (4, 'main', %s, %s::jsonb)",
                                (NOW, json.dumps({"ip":"http://192.168.1.2","gen":2,"meteringOnly":False})))
                    sh.create_main_config_table(cur)
                    sh.create_main_config_table(cur)
                    cur.execute("DELETE FROM tent_state")
                    cur.execute("DELETE FROM shelly_history")
            ns = extract("_store_shelly_sample", "_latest_shelly_cache", "_power_history",
                         "get_latest_payload_for_tent",
                         get_conn=lambda: conn)
            now = datetime.now(timezone.utc)
            self.assertEqual(ns["get_latest_payload_for_tent"](3)[sh.MAIN_IP], "http://192.168.1.1")
            self.assertEqual(ns["get_latest_payload_for_tent"](4)[sh.MAIN_IP], "http://192.168.1.2")
            # Persist explicit removal and source changes without reviving old targets.
            with conn:
                with conn.cursor() as cur:
                    sh.remember_main_config(cur, 4, configuration(), now)
                    sh.remember_main_config(cur, 4, {sh.MAIN_IP: ""}, now + timedelta(seconds=1))
            self.assertNotIn(sh.MAIN_IP, ns["get_latest_payload_for_tent"](4))
            with conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE tents SET source_url='http://192.168.1.11' WHERE id=4")
                    sh.remember_main_config(cur, 4, configuration(), now + timedelta(seconds=2),
                                            source_url="http://192.168.1.10")
            self.assertNotIn(sh.MAIN_IP, ns["get_latest_payload_for_tent"](4))
            state = sh.clean_state({"Watt": 44.37, "Wh": 99.1, "isOn": True}, "http://192.168.1.1", 2)
            ns["_store_shelly_sample"](3, "main", now - timedelta(seconds=2), state)
            ns["_store_shelly_sample"](4, "main", now, state)
            self.assertEqual(ns["_latest_shelly_cache"](3, configuration())["main"]["Watt"], 44.37)
            ns["_store_shelly_sample"](3, "main", now - timedelta(seconds=1), None)
            self.assertEqual(ns["_latest_shelly_cache"](3, configuration()), {})
            # Dashboard grace alone retains the actual last successful value.
            grace = ns["_latest_shelly_cache"](3, configuration(), dashboard_grace=True)
            self.assertEqual(grace["main"]["Watt"], 44.37)
            self.assertEqual(grace["main"]["checked_at"], (now - timedelta(seconds=2)).isoformat())
            with conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE shelly_history SET captured_at=captured_at - INTERVAL '121 seconds' WHERE tent_id=3")
            self.assertEqual(ns["_latest_shelly_cache"](3, configuration(), dashboard_grace=True), {})
            series = ns["_power_history"](3, 60, [])["mainW"]
            self.assertEqual([p["mainW"] for p in series], [44.37, None])
            with conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM tents WHERE id=3")
                    cur.execute("SELECT COUNT(*) FROM shelly_history")
                    self.assertEqual(cur.fetchone()[0], 1)
                    cur.execute("SELECT COUNT(*) FROM shelly_main_config WHERE tent_id=3")
                    self.assertEqual(cur.fetchone()[0], 0)
        finally:
            conn.rollback()
            with conn:
                with conn.cursor() as cur:
                    cur.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
            conn.close()


if __name__ == "__main__":
    unittest.main()
