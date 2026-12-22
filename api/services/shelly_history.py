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
