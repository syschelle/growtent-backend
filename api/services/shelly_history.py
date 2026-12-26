"""Independent, timestamped Shelly observations (never controller commands)."""
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from services.tent_urls import validate_source_url
from services.vpd_channels import finite_number

INTERVAL_SECONDS = 30
CACHE_MAX_AGE_SECONDS = 120
ROLES = ("main", "light", "humidifier", "heater", "heatmat", "fan", "exhaust")
POWER_FIELDS = {"main": "mainW", "light": "lightW", "humidifier": "humidifierW",
                "heatmat": "heatmatW", "exhaust": "exhaustW"}


def create_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shelly_history (
            tent_id INTEGER NOT NULL REFERENCES tents(id) ON DELETE CASCADE,
            device TEXT NOT NULL,
            captured_at TIMESTAMPTZ NOT NULL,
            state JSONB,
            PRIMARY KEY (tent_id, device, captured_at)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_shelly_history_captured ON shelly_history(captured_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_shelly_history_tent_time ON shelly_history(tent_id, captured_at DESC)")


def clean_state(state, base, gen):
    if not isinstance(state, dict):
        return None
    return {"Watt": finite_number(state.get("Watt")),
            "Wh": finite_number(state.get("Wh")),
            "isOn": state.get("isOn") if isinstance(state.get("isOn"), bool) else None,
            "meteringOnly": state.get("meteringOnly") is True,
            "ip": base, "gen": gen}


def configured_devices(payload):
    """Use only the last controller configuration; bound dynamic device discovery."""
    dynamic = sorted({m.group(1) for key in payload
                      if (m := re.fullmatch(r"settings\.shelly\.([a-zA-Z0-9_-]{1,32})\.ip", str(key)))})
    return [key for key in dict.fromkeys((*ROLES, *dynamic[:16]))
            if str(payload.get(f"settings.shelly.{_configured_key(payload, key)}.ip") or "").strip()]


def _configured_key(payload, key):
    if key == "humidifier" and not str(payload.get("settings.shelly.humidifier.ip") or "").strip():
        return "hum"
    return key


def device_target(payload, key):
    key = _configured_key(payload, key)
    raw = str(payload.get(f"settings.shelly.{key}.ip") or "").strip()
    if not raw:
        raise ValueError("Missing Shelly host")
    base = raw if raw.startswith(("http://", "https://")) else f"http://{raw}"
    parsed = urlsplit(base)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username is not None or parsed.password is not None:
        raise ValueError("Shelly target must be an origin")
    return base.rstrip("/"), int(payload.get(f"settings.shelly.{key}.gen") or 2)


def collect_samples(payload, tent, read, *, clock=lambda: datetime.now(timezone.utc),
                    validate=lambda url: validate_source_url(url, resolve=True)):
    """One read per configured target within a tent, even for device aliases.

    A failed read is an explicit null, not a zero or an old measurement. Every
    sample retains its actual completed-read timestamp.
    """
    sampled = {}
    for key in configured_devices(payload):
        try:
            base, gen = device_target(payload, key)
            target = (base, gen)
            if target not in sampled:
                validate(base)
                normalized = {f"settings.shelly.{key}.ip": base,
                              f"settings.shelly.{key}.gen": gen}
                try:
                    state = read(normalized, tent, key)
                except Exception:
                    state = None
                sampled[target] = (clock(), clean_state(state, base, gen))
            ts, state = sampled[target]
        except Exception:
            ts, state = clock(), None
        yield key, ts, state


def fresh_states(rows, payload, now):
    """Latest attempts only, expiration and configuration identity checked."""
    states = {}
    for key, ts, state in rows:
        if not isinstance(state, dict) or not 0 <= (now - ts).total_seconds() <= CACHE_MAX_AGE_SECONDS:
            continue
        try:
            if device_target(payload, key) != (state.get("ip"), state.get("gen")):
                continue
        except (ValueError, TypeError):
            continue
        states[key] = {**state, "checked_at": ts.isoformat()}
    return states


def merge_power_history(legacy, rows, cutoffs):
    """Separate clocks for power and climate; legacy only before direct cutover.

    Failed direct attempts are nulls. Never copy or interpolate a measurement.
    """
    result = {}
    for device, field in POWER_FIELDS.items():
        cutoff = cutoffs.get(device)
        if cutoff is None:
            continue
        points = []
        for point in legacy:
            if datetime.fromisoformat(point["t"]) < cutoff:
                item = {"t": point["t"], field: finite_number(point.get(field))}
                if device == "main":
                    item["mainWh"] = finite_number(point.get("mainWh"))
                points.append(item)
        result[field] = points
    for device, ts, state in rows:
        field = POWER_FIELDS.get(device)
        if field is None:
            continue
        state = state or {}
        item = {"t": ts.isoformat(), field: finite_number(state.get("Watt"))}
        if device == "main":
            item["mainWh"] = finite_number(state.get("Wh"))
        result.setdefault(field, []).append(item)
    return result

# Configuration is deliberately retained separately from the prunable history.
MAIN_IP = "settings.shelly.main.ip"
MAIN_GEN = "settings.shelly.main.gen"
MAIN_METER = "cur.shelly.main.meteringOnly"


def main_config_from_payload(payload):
    """None means no configuration report; {} is an explicit removal/invalid target."""
    if MAIN_IP not in payload:
        return None
    try:
        base, gen = device_target(payload, "main")
        validate_source_url(base, resolve=False)
        if not 1 <= gen <= 10:
            return {}
    except (ValueError, TypeError, OverflowError):
        return {}
    config = {"ip": base, "gen": gen}
    if isinstance(payload.get(MAIN_METER), bool):
        config["meteringOnly"] = payload[MAIN_METER]
    return config


def merge_main_config(payload, config):
    """Overlay only main-device configuration, never stale measured values."""
    result = dict(payload or {})
    if config is None:
        return result
    for key in (MAIN_IP, MAIN_GEN, MAIN_METER):
        result.pop(key, None)
    if config:
        result[MAIN_IP] = config["ip"]
        result[MAIN_GEN] = config["gen"]
        if "meteringOnly" in config:
            result[MAIN_METER] = config["meteringOnly"]
    return result


def create_main_config_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shelly_main_config (
            tent_id INTEGER PRIMARY KEY REFERENCES tents(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            config JSONB NOT NULL,
            observed_at TIMESTAMPTZ NOT NULL
        )
    """)
    # Backfill once per tent from the newest explicit controller report,
    # including a blank IP (do not resurrect a removed device).
    cur.execute("""
        SELECT t.id, s.payload, s.captured_at
        FROM tents t
        LEFT JOIN shelly_main_config c ON c.tent_id=t.id
        CROSS JOIN LATERAL (
            SELECT payload, captured_at FROM tent_state
            WHERE tent_id=t.id AND payload ? 'settings.shelly.main.ip'
            ORDER BY captured_at DESC LIMIT 1
        ) s
        WHERE c.tent_id IS NULL
    """)
    for tent_id, payload, ts in cur.fetchall():
        remember_main_config(cur, tent_id, payload, ts, seed=True)
    # A v0.428 installation may have pruned the last ESP row but still
    # retain a direct main-meter observation. Seed only missing rows;
    # explicitly empty/removed configs from the first pass remain empty.
    cur.execute("""
        SELECT t.id, s.state, s.captured_at
        FROM tents t
        LEFT JOIN shelly_main_config c ON c.tent_id=t.id
        CROSS JOIN LATERAL (
            SELECT state, captured_at FROM shelly_history
            WHERE tent_id=t.id AND device='main' AND state IS NOT NULL
            ORDER BY captured_at DESC LIMIT 1
        ) s
        WHERE c.tent_id IS NULL
    """)
    for tent_id, state, ts in cur.fetchall():
        payload = {MAIN_IP: state.get("ip"), MAIN_GEN: state.get("gen"),
                   MAIN_METER: state.get("meteringOnly")}
        remember_main_config(cur, tent_id, payload, ts, seed=True)


def main_config_for_source(payload, config, stored_source, current_source):
    if config is not None:
        return config if stored_source == current_source else {}
    return main_config_from_payload(payload or {})


def remember_main_config(cur, tent_id, payload, ts, *, seed=False, source_url=None):
    import json
    config = main_config_from_payload(payload)
    if config is None:
        return
    conflict = "DO NOTHING" if seed else """
        DO UPDATE SET
          source_url=EXCLUDED.source_url,
          config=CASE
            WHEN shelly_main_config.source_url=EXCLUDED.source_url
              AND shelly_main_config.config->>'ip'=EXCLUDED.config->>'ip'
              AND shelly_main_config.config->>'gen'=EXCLUDED.config->>'gen'
            THEN shelly_main_config.config || EXCLUDED.config
            ELSE EXCLUDED.config END,
          observed_at=EXCLUDED.observed_at
        WHERE shelly_main_config.observed_at <= EXCLUDED.observed_at
          AND (shelly_main_config.source_url IS DISTINCT FROM EXCLUDED.source_url
            OR shelly_main_config.config->>'ip' IS DISTINCT FROM EXCLUDED.config->>'ip'
            OR shelly_main_config.config->>'gen' IS DISTINCT FROM EXCLUDED.config->>'gen'
            OR (EXCLUDED.config ? 'meteringOnly'
                AND shelly_main_config.config->'meteringOnly' IS DISTINCT FROM EXCLUDED.config->'meteringOnly'))
    """
    cur.execute("""
        INSERT INTO shelly_main_config(tent_id, source_url, config, observed_at)
        SELECT id, source_url, %s::jsonb, %s FROM tents
        WHERE id=%s AND (%s::text IS NULL OR source_url=%s)
        ON CONFLICT (tent_id) """ + conflict, (json.dumps(config), ts, tent_id, source_url, source_url))


def remember_main_metering_type(cur, tent_id, state):
    if not isinstance(state, dict) or not isinstance(state.get("meteringOnly"), bool):
        return
    import json
    cur.execute("""
        UPDATE shelly_main_config c
        SET config=c.config || %s::jsonb
        FROM tents t
        WHERE c.tent_id=%s AND t.id=c.tent_id AND t.source_url=c.source_url
          AND c.config->>'ip'=%s AND c.config->>'gen'=%s
          AND c.config->'meteringOnly' IS DISTINCT FROM %s::jsonb
    """, (json.dumps({"meteringOnly": state["meteringOnly"]}), tent_id,
          state.get("ip"), str(state.get("gen")), json.dumps(state["meteringOnly"])))
